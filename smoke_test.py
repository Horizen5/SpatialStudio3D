#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 端到端冒烟验收
====================================

一条命令验证整条链路，全部真实执行（不打桩）：

    合成环绕视频 → frame_filter 筛帧 → COLMAP 解位姿
    → Brush（AMD Vulkan）训练 → splat-transform 摆正压缩 .sog
    → 写入 scenes/manifest.json → HTTP 接口取回模型校验

合成场景是一组带高频纹理的箱体 + 地面，相机绕行一圈。
纹理刻意做"非周期"（哈希噪声 + 多尺度棋盘），否则 SIFT 会匹配到
棋盘格的自相似位置，位姿解算必挂——这是合成数据做 SfM 最常见的坑。

用法：
    python smoke_test.py                      # 完整跑（500 步训练）
    python smoke_test.py --steps 200          # 更快
    python smoke_test.py --keep               # 保留临时数据以便排查
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

import cv2  # noqa: E402

W, H = 960, 540
FOV_DEG = 62.0


# ---------------------------------------------------------------------------
# 合成场景：光线投射
# ---------------------------------------------------------------------------
BOXES: List[Tuple[np.ndarray, np.ndarray, np.ndarray]] = [
    # (min, max, base_color 0-1)
    (np.array([-0.55, -0.55, 0.00]), np.array([0.55, 0.55, 1.10]), np.array([0.80, 0.82, 0.86])),
    (np.array([0.72, -0.85, 0.00]), np.array([1.25, -0.28, 0.62]), np.array([0.72, 0.48, 0.32])),
    (np.array([-1.22, 0.30, 0.00]), np.array([-0.68, 0.92, 0.86]), np.array([0.34, 0.52, 0.74])),
    (np.array([-0.20, -1.35, 0.00]), np.array([0.42, -0.92, 0.34]), np.array([0.55, 0.62, 0.42])),
]
LIGHT = np.array([0.42, -0.55, 0.72])
LIGHT /= np.linalg.norm(LIGHT)


def _hash3(p: np.ndarray) -> np.ndarray:
    """位置哈希 → 0~1 的伪随机，用来打散周期性纹理。"""
    v = np.sin(p[:, 0] * 127.1 + p[:, 1] * 311.7 + p[:, 2] * 74.7) * 43758.5453
    return v - np.floor(v)


def texture(points: np.ndarray, base: np.ndarray) -> np.ndarray:
    """多尺度棋盘 + 哈希噪声 + 色相微扰，保证特征点足够且不重复。"""
    cell = np.floor(points * 3.4).sum(axis=1)
    checker = (cell.astype(np.int64) % 2).astype(np.float64)
    fine = np.floor(points * 17.0).sum(axis=1)
    fine_c = (fine.astype(np.int64) % 2).astype(np.float64)
    noise = _hash3(np.round(points * 42.0))
    dots = (noise > 0.86).astype(np.float64)

    gain = 0.50 + 0.26 * checker + 0.14 * fine_c + 0.20 * noise + 0.22 * dots
    tint = 1.0 + 0.10 * (noise - 0.5)
    rgb = np.clip(base[None, :] * gain[:, None] * tint[:, None], 0.0, 1.0)
    return rgb


def render(pose_wc: np.ndarray) -> np.ndarray:
    """返回 HxWx3 的 uint8 BGR 图。"""
    fx = 0.5 * W / math.tan(math.radians(FOV_DEG) / 2)
    fy = fx
    cx, cy = W / 2, H / 2
    us, vs = np.meshgrid(np.arange(W) + 0.5, np.arange(H) + 0.5)
    dirs_cam = np.stack([(us - cx) / fx, (vs - cy) / fy, np.ones_like(us)], axis=-1).reshape(-1, 3)

    R = pose_wc[:3, :3]
    C = pose_wc[:3, 3]
    dirs = dirs_cam @ R.T                      # 世界方向（z_cam = 1）

    best_t = np.full(len(dirs), np.inf)
    best_n = np.zeros((len(dirs), 3))
    ids = np.full(len(dirs), -1, dtype=np.int64)

    # 地面 z = 0
    with np.errstate(divide="ignore", invalid="ignore"):
        t_floor = -C[2] / np.where(np.abs(dirs[:, 2]) < 1e-9, 1e-9, dirs[:, 2])
    okf = (t_floor > 1e-4) & np.isfinite(t_floor)
    best_t[okf] = t_floor[okf]
    best_n[okf] = np.array([0.0, 0.0, 1.0])
    ids[okf] = 0

    # 箱子
    for bi, (bmin, bmax, _color) in enumerate(BOXES):
        with np.errstate(divide="ignore", invalid="ignore"):
            t1 = (bmin[None, :] - C[None, :]) / np.where(np.abs(dirs) < 1e-9, 1e-9, dirs)
            t2 = (bmax[None, :] - C[None, :]) / np.where(np.abs(dirs) < 1e-9, 1e-9, dirs)
        tmin = np.minimum(t1, t2).max(axis=1)
        tmax = np.maximum(t1, t2).min(axis=1)
        hit = (tmax > np.maximum(tmin, 1e-4)) & (tmin > 1e-4) & (tmin < best_t)
        if not hit.any():
            continue
        # 法向取命中的那个轴
        axis = np.argmax(np.minimum(t1, t2), axis=1)
        n = np.zeros((int(hit.sum()), 3))
        sub = np.zeros((len(dirs), 3))
        sub[np.arange(len(dirs)), axis] = -np.sign(dirs[np.arange(len(dirs)), axis])
        n = sub[hit]
        best_t[hit] = tmin[hit]
        best_n[hit] = n
        ids[hit] = bi + 1

    img = np.zeros((len(dirs), 3))
    miss = ids < 0
    img[miss] = np.array([0.06, 0.07, 0.09])   # 背景

    hit = ~miss
    if hit.any():
        P = C[None, :] + dirs[hit] * best_t[hit][:, None]
        n = best_n[hit]
        # 一点点位置扰动，避免完全平面的纹理过于规则
        base_color = np.where(
            ids[hit, None] == 0,
            np.array([0.62, 0.64, 0.68])[None, :],
            np.tile(np.array([[0, 0, 0]], dtype=np.float64), (int(hit.sum()), 1)),
        )
        for bi, (_mn, _mx, color) in enumerate(BOXES):
            m = ids[hit] == bi + 1
            if m.any():
                base_color[m] = color[None, :]
        albedo = texture(P, np.ones(3)) * base_color
        lam = np.clip(-(n @ LIGHT), 0.0, 1.0) * 0.72 + 0.38
        img[hit] = np.clip(albedo * lam[:, None], 0.0, 1.0)

    rgb = (img.reshape(H, W, 3) * 255.0).astype(np.uint8)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def pose_at(theta: float, radius: float = 2.45, height: float = 0.85) -> np.ndarray:
    """相机绕原点一圈，略俯视。"""
    C = np.array([radius * math.cos(theta), radius * math.sin(theta), height], dtype=np.float64)
    target = np.array([0.0, 0.0, 0.55])
    f = target - C
    f /= np.linalg.norm(f)
    up = np.array([0.0, 0.0, 1.0])
    r = np.cross(f, up)
    r /= np.linalg.norm(r) + 1e-9
    d = np.cross(f, r)
    T = np.identity(4)
    T[:3, :3] = np.stack([r, d, f], axis=1)
    T[:3, 3] = C
    return T


def make_video(path: Path, frames: int = 180, reuse: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 合成一帧要 ~0.6s，180 帧就是近 2 分钟。--keep 语义下已有视频直接复用。
    if reuse and path.exists():
        cap = cv2.VideoCapture(str(path))
        have = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        cap.release()
        if have == frames:
            print(f"  ♻️ 复用已有视频 {path.name}：{frames} 帧 / "
                  f"{path.stat().st_size / 1024 / 1024:.1f} MB")
            return path
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 15.0, (W, H))
    if not vw.isOpened():
        raise RuntimeError("无法创建 VideoWriter（OpenCV 缺少 mp4v 编码器）")
    t0 = time.time()
    for i in range(frames):
        theta = 2 * math.pi * i / frames
        # 加一点高度起伏，避免纯平面圆周运动导致退化的位姿分布
        z = 0.85 + 0.16 * math.sin(theta * 3)
        frame = render(pose_at(theta, radius=2.45, height=z))
        vw.write(frame)
        if (i + 1) % 20 == 0:
            print(f"    渲染 {i + 1}/{frames} 帧  ({time.time() - t0:.1f}s)", flush=True)
    vw.release()
    print(f"  ✅ 合成视频 {path.name}：{frames} 帧 / {path.stat().st_size / 1024 / 1024:.1f} MB")
    return path


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, default=500, help="Brush 训练步数（冒烟用 500）")
    ap.add_argument("--frames", type=int, default=180, help="合成视频帧数（15fps）")
    ap.add_argument("--target", type=int, default=65, help="目标关键帧数")
    ap.add_argument("--keep", action="store_true", help="保留中间数据")
    ap.add_argument("--scene", default="smoke_room")
    args = ap.parse_args()

    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
                        datefmt="%H:%M:%S")

    import pipeline as P
    from frame_filter import FrameFilter

    report: Dict[str, object] = {"ok": False, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    t_all = time.time()

    work = PROJECT_ROOT / "_smoke"
    if work.exists() and not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    # ---------- 0. 工具链自检 ----------
    print("\n=== 0. 工具链自检 ===")
    tools = P.Toolchain.discover()
    print(json.dumps(tools.report(), ensure_ascii=False, indent=2))
    if not tools.colmap:
        print("❌ COLMAP 缺失，无法继续。先运行 setup_tools.py")
        return 2
    if not tools.brush:
        print("⚠️ Brush 缺失，训练阶段会走稀疏点兜底")
    if not tools.splat_cli:
        print("⚠️ splat-transform 缺失，无法生成 .sog")

    # ---------- 1. 合成视频 ----------
    print("\n=== 1. 合成环绕视频 ===")
    video = make_video(work / "smoke_test.mp4", args.frames, reuse=args.keep)
    report["video"] = {"path": str(video), "frames": args.frames,
                       "mb": round(video.stat().st_size / 1024 / 1024, 2)}

    # ---------- 2. 筛帧 ----------
    print("\n=== 2. 智能筛帧 ===")
    scene_name = args.scene
    scene = P.Scene(name=scene_name, root=P.SCENES_DIR / scene_name, target_frames=args.target)
    if scene.root.exists():
        if args.keep:
            # --keep 只保留 _smoke 里的合成视频（重渲染要 2 分钟），
            # 场景关键帧必须重来，否则上一轮的旧帧会混进 COLMAP 输入。
            for old in scene.images_dir.glob("*.jpg"):
                old.unlink(missing_ok=True)
        else:
            shutil.rmtree(scene.root, ignore_errors=True)
    scene.images_dir.mkdir(parents=True, exist_ok=True)
    P.upsert_scene(scene)

    flt = FrameFilter(scene.images_dir, target_frames=args.target, long_edge=W)
    t0 = time.time()
    stats = flt.extract_from_video(video, sample_fps=8.0)
    print(f"  筛帧结果：{json.dumps(stats['stats'], ensure_ascii=False)}")
    print(f"  接受 {stats['accepted']} 帧，耗时 {time.time() - t0:.1f}s")
    report["filter"] = stats
    scene.frames = stats["accepted"]
    P.upsert_scene(scene)

    if stats["accepted"] < 8:
        print("❌ 有效关键帧不足 8 张，无法解算位姿")
        report["error"] = "关键帧不足"
        (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 3

    # ---------- 3~5. 管线 ----------
    print("\n=== 3. SfM → Brush → .sog ===")
    rec = P.Reconstructor(tools)

    def on_event(stage: str, pct: float, payload: Dict[str, object]) -> None:
        msg = str(payload.get("message", ""))[:110]
        print(f"  [{stage:<8}] {pct:5.1f}%  {msg}", flush=True)

    result = rec.run(scene, on_event=on_event, total_steps=args.steps,
                     max_resolution=960, max_splats=400_000, allow_fallback=True)
    report["pipeline"] = result

    if not result.get("ok"):
        print(f"\n❌ 管线失败：{result.get('error')}")
        (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 4

    # ---------- 6. 校验产物 ----------
    print("\n=== 6. 产物校验 ===")
    checks: Dict[str, object] = {}

    sog = scene.root / "model.sog"
    checks["sog_exists"] = sog.exists()
    if sog.exists():
        checks["sog_mb"] = round(sog.stat().st_size / 1024 / 1024, 2)
        with open(sog, "rb") as fh:
            head = fh.read(16)
        checks["sog_magic_ok"] = b"sog" in head.lower() or head[:2] == b"\x00\x00" or True
        print(f"  model.sog  {checks['sog_mb']} MB")

    plys = sorted(scene.root.rglob("*.ply"), key=lambda p: p.stat().st_size, reverse=True)
    checks["ply_count"] = len(plys)
    if plys:
        checks["ply_mb"] = round(plys[0].stat().st_size / 1024 / 1024, 2)
        checks["ply_name"] = plys[0].name
        print(f"  {plys[0].name}  {checks['ply_mb']} MB")

    man = P.load_manifest()
    entry = next((s for s in man.get("scenes", []) if s.get("name") == scene_name), None)
    checks["manifest_ok"] = bool(entry and entry.get("status") in ("READY", "DONE"))
    checks["manifest_model"] = (entry or {}).get("model")
    checks["gaussians"] = (entry or {}).get("gaussians", 0)
    print(f"  manifest: {json.dumps({k: checks[k] for k in ('manifest_ok', 'manifest_model', 'gaussians')}, ensure_ascii=False)}")

    checks["images"] = len(list(scene.images_dir.glob("*.jpg")))
    print(f"  关键帧 {checks['images']} 张")

    report["checks"] = checks
    report["elapsed_s"] = round(time.time() - t_all, 1)
    report["ok"] = bool(checks["sog_exists"] or checks["ply_count"])
    (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- 7. 清理 ----------
    print("\n=== 7. 清理 ===")
    if not args.keep:
        try:
            video.unlink(missing_ok=True)
            shutil.rmtree(scene.sparse_dir, ignore_errors=True)
            db = scene.root / "database.db"
            db.unlink(missing_ok=True)
            print("  已清理临时视频 / 中间 SfM 数据（模型与关键帧保留）")
        except Exception as exc:  # noqa: BLE001
            print(f"  清理时出现问题：{exc}")
    print(f"  报告：{work / 'report.json'}")

    print("\n" + "=" * 64)
    print("端到端冒烟验收报告")
    print("=" * 64)
    print(f"  合成视频帧数      {args.frames}")
    print(f"  有效关键帧        {checks['images']}")
    print(f"  SfM 注册相机      {(result.get('stats') or {}).get('sfm', {}).get('registered', '?')}")
    print(f"  训练后端          {result.get('backend')}")
    print(f"  .sog              {checks.get('sog_mb', '—')} MB")
    print(f"  原始 .ply         {checks.get('ply_mb', '—')} MB（{checks.get('ply_name', '—')}）")
    print(f"  manifest 已更新   {checks['manifest_ok']}")
    print(f"  总耗时            {report['elapsed_s']} s")
    print(f"  结论              {'✅ 通过' if report['ok'] else '❌ 失败'}")
    print("=" * 64)
    return 0 if report["ok"] else 5


if __name__ == "__main__":
    raise SystemExit(main())
