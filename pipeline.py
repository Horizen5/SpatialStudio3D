#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 全自动 3DGS 重建管线
=========================================

四个阶段，全部本地、全部免安装：

    Stage 1  SfM 位姿    COLMAP / GLOMAP（CPU，single_camera=1）
    Stage 2  训练        Brush（AMD 显卡，Vulkan/WebGPU）实时解析进度
    Stage 3  摆正压缩    splat-transform 绕 X 轴 180° + 导出 .sog
    Stage 4  热更新      scenes/manifest.json + MODEL_READY 广播

设计原则
--------
* **CLI 参数自省**：COLMAP 上游改过 ``--SiftExtraction.*`` → ``--FeatureExtraction.*``
  的命名，这里先跑 ``--help`` 再决定传哪套参数；Brush / splat-transform 同理。
* **每一步都能降级**：GLOMAP 缺失 → 用 COLMAP mapper；Brush 无 Vulkan 设备 →
  用 COLMAP 稀疏点直接初始化高斯（几何粗糙但可看）；splat-transform 的 GPU 后端
  不可用 → ``-g cpu``。
* **进度可观测**：所有阶段通过 ``on_event(stage, pct, payload)`` 回调吐给 WebSocket。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

LOGGER = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

# 与 server.py 保持一致：PyInstaller 单文件模式下 __file__ 在临时解压目录里，
# tools/ 和 scenes/ 都是要长期存活的，必须落在 exe 同级目录。
_BASE_DIR = (Path(sys.executable).resolve().parent
             if getattr(sys, "frozen", False) else PROJECT_ROOT)
TOOLS_DIR = _BASE_DIR / "tools"
SCENES_DIR = _BASE_DIR / "scenes"

STAGE_QUEUED = "QUEUED"
STAGE_SFM = "SFM"
STAGE_TRAIN = "TRAIN"
STAGE_COMPRESS = "COMPRESS"

# Brush（wgpu）在显卡/驱动缺少所需特性时的固定报错，用来触发 0.2 兼容回退
GPU_FEATURE_ERR = "Requested feature is not available"
STAGE_DONE = "DONE"
STAGE_FAILED = "FAILED"
# 场景在 manifest 里的终态：READY 表示 .sog 已产出、可直接加载。
# 事件通道仍用 "DONE"（前端进度条依赖），两者语义不同，不要混用。
SCENE_READY = "READY"

Event = Callable[[str, float, Dict[str, object]], None]


# ---------------------------------------------------------------------------
# 工具定位
# ---------------------------------------------------------------------------
def _find_exe(root: Path, names: Sequence[str]) -> Optional[Path]:
    if not root.exists():
        return None
    for name in names:
        for p in root.rglob(name):
            if p.is_file():
                return p
    return None


def find_node() -> Optional[Path]:
    cand = shutil.which("node")
    if cand:
        return Path(cand)
    return _find_exe(TOOLS_DIR / "node", ["node.exe"])


def find_splat_transform_cli() -> Optional[Path]:
    pkg = TOOLS_DIR / "node_modules" / "@playcanvas" / "splat-transform" / "package.json"
    if not pkg.exists():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    b = data.get("bin")
    rel = b if isinstance(b, str) else (b or {}).get("splat-transform")
    if not rel:
        return None
    cli = (pkg.parent / rel).resolve()
    return cli if cli.exists() else None


@dataclass
class Toolchain:
    colmap: Optional[Path] = None
    glomap: Optional[Path] = None
    brush: Optional[Path] = None
    # Brush 0.3 用了 MCMC 训练，请求的 Vulkan feature 比 0.2 多。
    # 老驱动（例如 AMD 23.x 集显）会直接 panic "Requested feature is not available"。
    # 这时退回 0.2（质量略低但能跑），保证整条链路不断。
    brush_compat: Optional[Path] = None
    ffmpeg: Optional[Path] = None
    node: Optional[Path] = None
    splat_cli: Optional[Path] = None

    @classmethod
    def discover(cls) -> "Toolchain":
        return cls(
            colmap=_find_exe(TOOLS_DIR / "colmap", ["colmap.exe"]),
            glomap=_find_exe(TOOLS_DIR / "glomap", ["glomap.exe"]),
            brush=_find_exe(TOOLS_DIR / "brush", ["brush_app.exe", "brush.exe"]),
            brush_compat=_find_exe(TOOLS_DIR / "brush_compat", ["brush_app.exe", "brush.exe"]),
            ffmpeg=_find_exe(TOOLS_DIR / "ffmpeg", ["ffmpeg.exe"]),
            node=find_node(),
            splat_cli=find_splat_transform_cli(),
        )

    def report(self) -> Dict[str, object]:
        return {k: (str(v) if v else None) for k, v in self.__dict__.items()}


def run(cmd: Sequence[str], cwd: Optional[Path] = None, timeout: int = 3600,
        env: Optional[Dict[str, str]] = None, echo: bool = False) -> subprocess.CompletedProcess:
    """统一子进程入口：隐藏黑框、UTF-8、超时。"""
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    full_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if env:
        full_env.update({k: str(v) for k, v in env.items()})
    LOGGER.debug("RUN %s (cwd=%s)", " ".join(str(c) for c in cmd), cwd)
    proc = subprocess.run(
        [str(c) for c in cmd], cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=full_env, creationflags=creationflags,
    )
    if echo:
        LOGGER.debug("stdout tail: %s", (proc.stdout or "")[-1500:])
        LOGGER.debug("stderr tail: %s", (proc.stderr or "")[-1500:])
    return proc


def help_text(exe: Path, timeout: int = 60) -> str:
    """跑 --help 拿参数清单（失败就返回空串，调用方据此走兜底）。"""
    for flag in ("--help", "-h", "--version"):
        try:
            p = run([exe, flag], timeout=timeout)
            text = (p.stdout or "") + (p.stderr or "")
            if text.strip():
                return text
        except Exception:  # noqa: BLE001
            continue
    return ""


# ---------------------------------------------------------------------------
# 场景元数据
# ---------------------------------------------------------------------------
@dataclass
class Scene:
    name: str
    root: Path
    created: float = field(default_factory=time.time)
    frames: int = 0
    target_frames: int = 65
    model: str = ""            # 相对 scenes/ 的 .sog 路径
    model_ply: str = ""
    thumb: str = ""
    bookmarks: List[Dict[str, object]] = field(default_factory=list)
    status: str = STAGE_QUEUED
    message: str = ""
    stats: Dict[str, object] = field(default_factory=dict)

    @property
    def images_dir(self) -> Path:
        return self.root / "images"

    @property
    def sparse_dir(self) -> Path:
        return self.root / "sparse"

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name, "id": self.name, "created": self.created,
            "frames": self.frames, "target_frames": self.target_frames,
            "model": self.model, "model_ply": self.model_ply, "thumb": self.thumb,
            "bookmarks": self.bookmarks, "status": self.status,
            "message": self.message, "stats": self.stats,
            # 便于前端/接口直接读：高斯球数量（0 表示未训练或解析失败）
            "gaussians": int(self.stats.get("gaussians", 0) or 0),
        }


def manifest_path() -> Path:
    return SCENES_DIR / "manifest.json"


def load_manifest() -> Dict[str, object]:
    p = manifest_path()
    if not p.exists():
        return {"scenes": [], "version": 1}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        LOGGER.warning("manifest.json 损坏，重建为空")
        return {"scenes": [], "version": 1}


def save_manifest(data: Dict[str, object]) -> None:
    SCENES_DIR.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(manifest_path())


def upsert_scene(scene: Scene) -> Dict[str, object]:
    data = load_manifest()
    scenes = [s for s in data.get("scenes", []) if s.get("name") != scene.name]
    scenes.insert(0, scene.to_dict())
    data["scenes"] = scenes
    save_manifest(data)
    return data


def get_scene(name: str) -> Optional[Scene]:
    for s in load_manifest().get("scenes", []):
        if s.get("name") == name:
            return Scene(
                name=s["name"], root=SCENES_DIR / s["name"],
                created=s.get("created", time.time()), frames=s.get("frames", 0),
                target_frames=s.get("target_frames", 65), model=s.get("model", ""),
                model_ply=s.get("model_ply", ""), thumb=s.get("thumb", ""),
                bookmarks=s.get("bookmarks", []), status=s.get("status", STAGE_QUEUED),
                message=s.get("message", ""), stats=s.get("stats", {}),
            )
    return None


def list_scenes() -> List[Dict[str, object]]:
    return load_manifest().get("scenes", [])


def delete_scene(name: str) -> bool:
    data = load_manifest()
    before = len(data.get("scenes", []))
    data["scenes"] = [s for s in data.get("scenes", []) if s.get("name") != name]
    save_manifest(data)
    target = SCENES_DIR / name
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    return len(data["scenes"]) < before


# ---------------------------------------------------------------------------
# Stage 1 · SfM
# ---------------------------------------------------------------------------
class SfmStage:
    """COLMAP 特征 + 匹配 + 建图。

    默认直接走 COLMAP 4.2 mapper（已验证 65/65 注册）。独立版 GLOMAP 与
    COLMAP 4.2 的 DB schema 冲突，需显式 SS3D_USE_GLOMAP=1 才启用。
    """

    def __init__(self, tools: Toolchain) -> None:
        self.tools = tools
        self._help: Optional[str] = None
        # GLOMAP 与 COLMAP 4.x 的数据库 schema 不兼容（缺 rigs/frames 表，报
        # "SQL logic error"），本进程内失败一次就不再重试，免得每次重建都白等一轮。
        self._glomap_ok: Optional[bool] = None

    def available(self) -> bool:
        return self.tools.colmap is not None

    # -------------------------------------------------- 参数名自省
    def _sub_help(self, sub: str) -> str:
        """取子命令的 --help。

        注意：``colmap --help`` 只列命令名，不含子命令参数。
        必须查 ``colmap feature_extractor --help`` 才能看到
        ``--FeatureExtraction.use_gpu`` 这类真实存在的参数名。
        """
        if not self.tools.colmap:
            return ""
        try:
            p = run([str(self.tools.colmap), sub, "--help"], timeout=60)
            return (p.stdout or "") + (p.stderr or "")
        except Exception:  # noqa: BLE001
            return ""

    def _gpu_flag(self) -> Tuple[str, str]:
        """返回 (参数名, 值)。新版是 FeatureExtraction，旧版是 SiftExtraction。"""
        h = self._sub_help("feature_extractor")
        if "FeatureExtraction.use_gpu" in h:
            return "--FeatureExtraction.use_gpu", "0"
        if "SiftExtraction.use_gpu" in h:
            return "--SiftExtraction.use_gpu", "0"
        return "--FeatureExtraction.use_gpu", "0"

    def _matcher_gpu_flag(self) -> Tuple[str, str]:
        h = self._sub_help("exhaustive_matcher")
        if "FeatureMatching.use_gpu" in h:
            return "--FeatureMatching.use_gpu", "0"
        if "SiftMatching.use_gpu" in h:
            return "--SiftMatching.use_gpu", "0"
        return "--FeatureMatching.use_gpu", "0"

    def _single_camera_flag(self) -> str:
        h = self._help or ""
        return "--ImageReader.single_camera" if "ImageReader.single_camera" in h \
            else "--ImageReader.single_camera"

    # -------------------------------------------------- 稀疏模型验收
    def _glomap_usable(self) -> bool:
        if self._glomap_ok is None:
            self._glomap_ok = True   # 先假定可用；一旦失败立刻置 False
        return self._glomap_ok

    def _count_registered(self, model_dir: Path) -> int:
        """用 model_analyzer 数注册相机数；目录不存在/解析失败返回 0。"""
        if not self.tools.colmap or not (model_dir / "images.bin").exists():
            return 0
        try:
            p = run([str(self.tools.colmap), "model_analyzer", "--path", str(model_dir)],
                    timeout=180)
            m = re.search(r"Registered images:\s*(\d+)", (p.stdout or "") + (p.stderr or ""))
            return int(m.group(1)) if m else 0
        except Exception:  # noqa: BLE001
            return 0

    # -------------------------------------------------- 主流程
    def run(self, scene: Scene, on_event: Optional[Event] = None, timeout: int = 5400,
            use_glomap: Optional[bool] = None) -> Dict[str, object]:
        if not self.tools.colmap:
            raise RuntimeError("未找到 colmap.exe，请先运行 setup_tools.py")

        # GLOMAP 1.2 与本机 COLMAP 4.2 的数据库 schema 不兼容（缺 rigs/frames 表，
        # 报 "SQL logic error"），实测必然失败并浪费一轮时间。默认直接走
        # COLMAP 4.2 mapper（已稳定注册 65/65）；确需尝试 GLOMAP 时设
        # 环境变量 SS3D_USE_GLOMAP=1。
        if use_glomap is None:
            use_glomap = os.environ.get("SS3D_USE_GLOMAP", "0") == "1"

        images = scene.images_dir
        n_img = len(list(images.glob("*.jpg"))) + len(list(images.glob("*.png")))
        if n_img < 8:
            raise RuntimeError(f"图像太少（{n_img} 张），至少需要 8 张才能解算位姿")

        db = scene.root / "database.db"
        sparse = scene.sparse_dir
        if sparse.exists():
            shutil.rmtree(sparse, ignore_errors=True)
        sparse.mkdir(parents=True, exist_ok=True)
        if db.exists():
            db.unlink()

        colmap = self.tools.colmap
        gpu_k, gpu_v = self._gpu_flag()
        mgpu_k, mgpu_v = self._matcher_gpu_flag()

        def emit(pct: float, msg: str, **extra: object) -> None:
            LOGGER.info("[SfM] %.0f%% %s", pct, msg)
            if on_event:
                on_event(STAGE_SFM, pct, {"message": msg, **extra})

        emit(2, f"开始解算位姿（{n_img} 张图，CPU 模式）")

        steps: List[Tuple[str, List[str]]] = [
            ("提取特征",
             [str(colmap), "feature_extractor",
              "--database_path", str(db),
              "--image_path", str(images),
              self._single_camera_flag(), "1",
              gpu_k, gpu_v,
              "--ImageReader.camera_model", "OPENCV"]),
            ("特征匹配",
             [str(colmap), "exhaustive_matcher",
              "--database_path", str(db),
              mgpu_k, mgpu_v]),
        ]

        for i, (label, cmd) in enumerate(steps):
            emit(4 + i * 14, label)
            p = run(cmd, timeout=timeout)
            if p.returncode != 0:
                raise RuntimeError(f"COLMAP {label}失败：{(p.stderr or p.stdout)[-1200:]}")

        emit(32, "构建稀疏模型（mapper）")
        # GLOMAP 1.2 只认 COLMAP 3.x 的数据库 schema；COLMAP 4.2 引入了 rigs/frames
        # 两张新表，GLOMAP 直接报 "SQL logic error"。而且它失败时会留下一个只有
        # 两张图注册的残缺 sparse/0，后面 COLMAP mapper 又因为目录已存在而跳过，
        # 于是整条管线抱着一个废模型往下走。所以：先清空，再跑，跑完按注册数验收。
        if sparse.exists():
            shutil.rmtree(sparse, ignore_errors=True)
        sparse.mkdir(parents=True, exist_ok=True)

        if use_glomap and self.tools.glomap and self._glomap_usable():
            gl = self.tools.glomap
            # GLOMAP 的 mapper 只吃 database + output，不接受 --image_path
            cmd = [str(gl), "mapper",
                   "--database_path", str(db),
                   "--output_path", str(sparse)]
            p = run(cmd, timeout=min(timeout, 900))
            ok = p.returncode == 0 and self._count_registered(sparse / "0") >= 8
            if not ok:
                LOGGER.warning("GLOMAP 失败（注册图不足或报错），回退 COLMAP mapper：%s",
                               (p.stderr or p.stdout or "")[-400:])
                self._glomap_ok = False   # 后续场景直接跳过 GLOMAP
                shutil.rmtree(sparse, ignore_errors=True)
                sparse.mkdir(parents=True, exist_ok=True)
                self._colmap_mapper(db, images, sparse, timeout)
        else:
            self._colmap_mapper(db, images, sparse, timeout)

        model_dir = sparse / "0"
        if not model_dir.exists():
            raise RuntimeError("稀疏重建未产出 sparse/0，位姿解算失败（画面重叠不足？）")

        # 用 COLMAP model_analyzer 拿注册相机数
        registered = 0
        try:
            p = run([str(colmap), "model_analyzer", "--path", str(model_dir)], timeout=180)
            m = re.search(r"Registered images:\s*(\d+)", p.stdout or "")
            registered = int(m.group(1)) if m else 0
        except Exception:  # noqa: BLE001
            pass

        emit(40, f"位姿解算完成，注册相机 {registered or n_img} 台")
        return {"ok": True, "registered": registered or n_img, "images": n_img,
                "sparse": str(model_dir)}

    def _colmap_mapper(self, db: Path, images: Path, sparse: Path, timeout: int) -> None:
        sparse.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.tools.colmap), "mapper",
               "--database_path", str(db),
               "--image_path", str(images),
               "--output_path", str(sparse),
               # ⚠️ 单线程不是性能妥协，是必需的：COLMAP 4.2.1 的 "without GPU support"
               # 构建把 num_threads 默认成 -1（全部核心）时，本地 bundle adjustment
               # 会死锁 —— 进程还活着，CPU 时间却停在个位数秒再也不动，看起来像卡住。
               # 实测单线程 53 秒跑完 65 张图并注册 64 张，多线程能挂十分钟不动。
               "--Mapper.num_threads", "1",
               "--Mapper.ba_local_max_num_iterations", "20",
               "--Mapper.ba_global_max_num_iterations", "50",
               "--Mapper.ba_global_max_refinements", "2",
               "--Mapper.ba_global_function_tolerance", "0.000001"]
        p = run(cmd, timeout=min(timeout, 1800))
        if p.returncode != 0:
            raise RuntimeError(f"COLMAP mapper 失败：{(p.stderr or p.stdout)[-1200:]}")
        if self._count_registered(sparse / "0") < 8:
            raise RuntimeError(
                "COLMAP mapper 产出的稀疏模型注册相机不足 8 台，"
                "通常是画面重叠不够或大面积纯色墙面。请放慢移动、增加重叠再重扫。")


# ---------------------------------------------------------------------------
# Stage 2 · Brush 训练
# ---------------------------------------------------------------------------
class TrainStage:
    """Brush（AMD Vulkan）训练；无可用图形后端时优雅降级。"""

    def __init__(self, tools: Toolchain) -> None:
        self.tools = tools
        self._help: Optional[str] = None

    def available(self) -> bool:
        return self.tools.brush is not None or self.tools.brush_compat is not None

    def help(self) -> str:
        if self._help is None and self.tools.brush:
            self._help = help_text(self.tools.brush, timeout=90)
        return self._help or ""

    def _supports(self, flag: str) -> bool:
        h = self.help()
        return bool(h) and flag in h

    # -------------------------------------------------- 主流程
    def run(
        self,
        scene: Scene,
        total_steps: int = 20000,
        max_resolution: int = 1600,
        max_splats: int = 3_000_000,
        on_event: Optional[Event] = None,
        timeout: int = 4 * 3600,
    ) -> Dict[str, object]:
        exports = scene.root / "exports"
        exports.mkdir(parents=True, exist_ok=True)

        if not (self.tools.brush or self.tools.brush_compat):
            raise RuntimeError("未找到 brush_app.exe")

        def emit(pct: float, msg: str, **extra: object) -> None:
            LOGGER.info("[TRAIN] %.1f%% %s", pct, msg)
            if on_event:
                on_event(STAGE_TRAIN, pct, {"message": msg, **extra})

        emit(1, f"唤醒 AMD 显卡（Vulkan），目标 {total_steps} 步")

        # 默认锁定 Brush 0.2 兼容版：它在当前 A 卡 + 驱动上已实测通过。
        # 0.3（MCMC）会请求本机驱动不支持的 Vulkan feature，直接 panic
        # "Requested feature is not available"，所以默认跳过、不再白跑一轮。
        # 需要 0.3 时设环境变量 SS3D_USE_BRUSH_03=1（并确认驱动已升级）。
        order: List[Tuple[Path, str, str]] = []
        use_03 = os.environ.get("SS3D_USE_BRUSH_03", "0") == "1"
        if use_03 and self.tools.brush:
            order.append((self.tools.brush, "brush-vulkan",
                          "Brush 0.3（MCMC，驱动需支持 shader-f16）"))
        if self.tools.brush_compat:
            order.append((self.tools.brush_compat, "brush-vulkan-compat",
                          "Brush 0.2 兼容模式（A 卡 Vulkan 实测通过）"))
        # 没有兼容版时，只能退回主版本
        if not order and self.tools.brush:
            order.append((self.tools.brush, "brush-vulkan", "Brush 0.3"))

        for i, (exe, backend, note) in enumerate(order):
            if i > 0:
                emit(15, f"切换训练引擎：{note}", fallback=True)
            res = self._run_exe(exe, scene, exports, total_steps,
                                max_resolution, max_splats, emit, timeout)
            if res is not None:
                res["backend"] = backend
                res["note"] = note
                return res

        raise RuntimeError(
            "Brush 无法在当前显卡上启动：驱动缺少所需的 Vulkan feature。\n"
            "已尝试：" + "、".join(n for _, _, n in order) + "。\n"
            "请升级 AMD Adrenalin 驱动后重试（Vulkan 1.1+ 且驱动需支持 "
            "shader-f16）。")

    def _run_exe(
        self,
        exe: Path,
        scene: Scene,
        exports: Path,
        total_steps: int,
        max_resolution: int,
        max_splats: int,
        emit,
        timeout: int,
    ) -> Optional[Dict[str, object]]:
        """跑一次 Brush。返回 None 表示该版本因 GPU feature 不可用而直接崩了。"""
        # 每个 exe 的参数集不同（0.2 没有 --max-splats），必须按各自的 --help 探测
        help_cache = help_text(exe, timeout=90)
        sup = lambda flag: bool(help_cache) and flag in help_cache  # noqa: E731

        cmd = [str(exe), str(scene.root)]
        if sup("--total-steps"):
            cmd += ["--total-steps", str(total_steps)]
        if sup("--max-resolution"):
            cmd += ["--max-resolution", str(max_resolution)]
        if sup("--max-splats"):
            cmd += ["--max-splats", str(max_splats)]
        if sup("--export-path"):
            cmd += ["--export-path", str(exports)]
        if sup("--export-name"):
            cmd += ["--export-name", "model_{iter}.ply"]

        LOGGER.info("Brush 命令：%s", " ".join(cmd))

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        t0 = time.time()
        last_pct = -1.0
        tail: List[str] = []
        proc = subprocess.Popen(
            cmd, cwd=str(scene.root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=creationflags,
            env={**os.environ, "RUST_BACKTRACE": "1", "WGPU_BACKEND": "vulkan"},
        )
        assert proc.stdout is not None
        step_re = re.compile(r"(\d[\d,]*)\s*/\s*(\d[\d,]*)")
        step_only = re.compile(r"step[^0-9]{0,4}(\d[\d,]*)", re.I)
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 120:
                    tail.pop(0)
                cur = tot = None
                m = step_re.search(line)
                if m:
                    cur, tot = int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))
                else:
                    m2 = step_only.search(line)
                    if m2:
                        cur, tot = int(m2.group(1).replace(",", "")), total_steps
                if cur is not None:
                    pct = min(99.0, 100.0 * cur / max(tot or total_steps, 1))
                    if pct - last_pct >= 0.5:
                        last_pct = pct
                        emit(pct, f"训练中 {cur}/{tot or total_steps} 步", step=cur,
                             elapsed=round(time.time() - t0, 1))
        finally:
            proc.wait(timeout=timeout)

        joined = "\n".join(tail)
        if GPU_FEATURE_ERR in joined:
            return None

        if proc.returncode not in (0, None):
            raise RuntimeError(f"Brush 训练失败（exit {proc.returncode}）：" + joined[-1500:])

        ply = self._pick_ply(exports, scene)
        if ply is None:
            raise RuntimeError("Brush 已退出但未找到导出的 .ply：" + joined[-1500:])

        emit(100, f"训练完成：{ply.name}", ply=str(ply))
        return {"ok": True, "ply": str(ply), "steps": total_steps,
                "elapsed_s": round(time.time() - t0, 1), "backend": "brush-vulkan"}

    @staticmethod
    def _pick_ply(exports: Path, scene: Scene) -> Optional[Path]:
        cands = sorted(exports.rglob("*.ply"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not cands:
            cands = sorted(scene.root.rglob("*.ply"), key=lambda p: p.stat().st_mtime, reverse=True)
        return cands[0] if cands else None


# ---------------------------------------------------------------------------
# Stage 2 兜底 · 无 Vulkan 时用 COLMAP 稀疏点直接初始化高斯
# ---------------------------------------------------------------------------
# 兜底点数上限：防止超大稀疏模型（几十万点）把内存吃满。
# 300k 个高斯在网页端已足够看出房间形状，再多只是拖慢加载。
MAX_FALLBACK_POINTS = 300_000


def fallback_splat_from_colmap(scene: Scene, out_ply: Path) -> Path:
    """把 COLMAP 的 points3D 直接写成 3DGS 格式 .ply（位置/颜色/尺度/不透明度）。

    这不是"训练"，而是**可用的几何兜底**：显卡不支持 Vulkan、或 Brush 崩溃时，
    前端仍然能加载出房间点云形状。日志与 manifest 里会明确标注 backend=colmap-points。

    内存安全措施（修复早先的 MemoryError）：
    * 解析阶段最多只收 ``MAX_FALLBACK_POINTS`` 个点；
    * 最近邻尺度采样上限 2000（原 20000 会构造 20000²×3 的距离矩阵，约 4.8 GB）；
    * 写盘按 5 万点一块流式写出，不再一次性 concatenate 全部属性。
    """
    model_dir = scene.sparse_dir / "0"
    pts_bin = model_dir / "points3D.bin"
    pts_txt = model_dir / "points3D.txt"
    xyz: List[Tuple[float, float, float]] = []
    rgb: List[Tuple[int, int, int]] = []
    cap = MAX_FALLBACK_POINTS

    if pts_bin.exists():
        # COLMAP points3D.bin 的二进制布局（小端）：
        #   uint64 num_points
        #   每个点：uint64 id + 3×double xyz + 3×uint8 rgb + double error
        #          + uint64 track_length + track_length×(uint32 image_id, uint32 point2d_idx)
        # 注意 error 是 8 字节 double，早先按 4 字节读会让后面整体错位 4 字节，
        # track_length 就变成天文数字，再乘以 8 直接 MemoryError。
        size = pts_bin.stat().st_size
        with open(pts_bin, "rb") as fh:
            raw = fh.read(8)
            if len(raw) < 8:
                raise RuntimeError("points3D.bin 为空或损坏")
            n = struct.unpack("<Q", raw)[0]
            for _ in range(n):
                if len(xyz) >= cap:
                    LOGGER.warning("兜底点数超过上限 %d，已截断", cap)
                    break
                # 每个点的固定头部共 51 字节：
                #   [0:8] id  [8:32] xyz(3×double)  [32:35] rgb(3×uint8)
                #   [35:43] error(double)  [43:51] track_length(uint64)
                head = fh.read(51)
                if len(head) < 51:
                    break
                x, y, z = struct.unpack("<3d", head[8:32])
                r, g, b = struct.unpack("<3B", head[32:35])
                track = struct.unpack("<Q", head[43:51])[0]
                # 防御：track 长度不可能是任意大的值，越界就当文件损坏
                if track > 10000 or fh.tell() + 8 * track > size:
                    break
                fh.seek(8 * track, 1)            # 跳过 track 元素
                xyz.append((x, y, z))
                rgb.append((r, g, b))
    elif pts_txt.exists():
        with open(pts_txt, "r", encoding="utf-8") as fh:
            for line in fh:
                if len(xyz) >= cap:
                    break
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                try:
                    xyz.append((float(parts[1]), float(parts[2]), float(parts[3])))
                    rgb.append((int(parts[4]), int(parts[5]), int(parts[6])))
                except (IndexError, ValueError):
                    continue
    else:
        raise RuntimeError("没有 points3D 可用，无法生成兜底模型")

    n = len(xyz)
    if n == 0:
        raise RuntimeError("points3D 解析后没有任何有效点")

    P = np.asarray(xyz, dtype=np.float32)
    C = np.asarray(rgb, dtype=np.float32) / 255.0
    # 颜色在 COLMAP 里是 0-255 的 sRGB，转成球谐 DC 系数（近似）
    sh_dc = (C - 0.5) / 0.28209479177387814
    LOGGER.info("兜底建模：%d 个稀疏点", n)

    # 尺度取最近邻间距的中位数。采样上限 2000，避免 O(n²) 距离矩阵撑爆内存。
    sample_n = min(n, 2000)
    idx = np.random.default_rng(0).choice(n, sample_n, replace=False)
    sample = P[idx]
    diff = sample[:, None, :] - sample[None, :, :]
    d = np.sqrt(np.einsum("ijk,ijk->ij", diff, diff))
    del diff
    np.fill_diagonal(d, np.inf)
    scale = float(np.median(d.min(axis=1))) * 0.6 or 0.01
    del d, sample

    out_ply.parent.mkdir(parents=True, exist_ok=True)
    # 属性顺序必须与表头一致：xyz / normal / f_dc / opacity / scale / rot
    header = [
        "ply", "format binary_little_endian 1.0",
        f"element vertex {n}",
        "property float x", "property float y", "property float z",
        "property float nx", "property float ny", "property float nz",
        "property float f_dc_0", "property float f_dc_1", "property float f_dc_2",
        "property float opacity",
        "property float scale_0", "property float scale_1", "property float scale_2",
        "property float rot_0", "property float rot_1", "property float rot_2",
        "property float rot_3",
        "end_header",
    ]
    log_scale = math.log(scale)
    chunk = 50_000
    with open(out_ply, "wb") as fh:
        fh.write(("\n".join(header) + "\n").encode("ascii"))
        # 分块流式写：每块 5 万点，峰值内存与总点数无关
        for start in range(0, n, chunk):
            end = min(start + chunk, n)
            block = np.empty((end - start, 17), dtype="<f4")
            block[:, 0:3] = P[start:end]
            block[:, 3:6] = 0.0
            block[:, 6:9] = sh_dc[start:end]
            block[:, 9] = 3.0                      # sigmoid(3)≈0.95
            block[:, 10:13] = log_scale
            block[:, 13] = 1.0                     # rot_0
            block[:, 14:17] = 0.0                  # rot_1..3
            fh.write(block.tobytes())
    LOGGER.info("兜底模型已写出：%s", out_ply)
    return out_ply


# ---------------------------------------------------------------------------
# Stage 3 · 摆正 + .sog
# ---------------------------------------------------------------------------
def count_ply_vertices(path: Path) -> int:
    """从 PLY 表头读 element vertex 数（高斯球数量），失败返回 0。"""
    try:
        with open(path, "rb") as fh:
            for _ in range(80):
                line = fh.readline()
                if not line:
                    break
                s = line.decode("ascii", "ignore").strip()
                if s.startswith("element vertex"):
                    return int(s.split()[-1])
                if s == "end_header":
                    break
    except Exception:  # noqa: BLE001
        pass
    return 0


class CompressStage:
    """splat-transform：绕 X 轴 180° 摆正 + 导出压缩 .sog。"""

    def __init__(self, tools: Toolchain) -> None:
        self.tools = tools
        self._help: Optional[str] = None

    def available(self) -> bool:
        return bool(self.tools.node and self.tools.splat_cli)

    def help(self) -> str:
        if self._help is None and self.available():
            self._help = help_text(self.tools.node, timeout=60) if False else ""
            try:
                p = run([str(self.tools.node), str(self.tools.splat_cli), "--help"], timeout=120)
                self._help = (p.stdout or "") + (p.stderr or "")
            except Exception:  # noqa: BLE001
                self._help = ""
        return self._help or ""

    def _supports(self, flag: str) -> bool:
        return flag in self.help()

    def rotate_flip(self, ply_in: Path, ply_out: Path, on_event: Optional[Event] = None) -> Path:
        """单独做一次 180° 摆正，便于无法压缩时也保住正确朝向。"""
        if not self.available():
            return ply_in
        cmd = [str(self.tools.node), str(self.tools.splat_cli), str(ply_in), str(ply_out)]
        if self._supports("-r") or self._supports("--rotate"):
            cmd += ["-r", "180,0,0"]
        p = run(cmd, timeout=1800)
        if p.returncode != 0 or not ply_out.exists():
            LOGGER.warning("splat-transform 摆正失败：%s", (p.stderr or p.stdout)[-500:])
            return ply_in
        return ply_out

    def run(self, scene: Scene, ply_in: Path, on_event: Optional[Event] = None) -> Dict[str, object]:
        def emit(pct: float, msg: str, **extra: object) -> None:
            LOGGER.info("[COMPRESS] %.0f%% %s", pct, msg)
            if on_event:
                on_event(STAGE_COMPRESS, pct, {"message": msg, **extra})

        sog = scene.root / "model.sog"
        if not self.available():
            emit(100, "splat-transform 不可用，保留原始 .ply（仍可预览）")
            return {"ok": False, "sog": "", "ply": str(ply_in),
                    "message": "splat-transform 未就绪，未生成 .sog"}

        emit(10, "绕 X 轴旋转 180° 摆正 + 压缩为 .sog")

        # 语法：splat-transform [GLOBAL] input [ACTIONS] ... output [ACTIONS]
        # 全局参数（-g）必须放在 input 之前，动作参数（-r）放在 input 之后。
        node, cli = str(self.tools.node), str(self.tools.splat_cli)

        def build(gpu: Optional[str]) -> List[str]:
            parts = [node, cli]
            if gpu:
                parts += ["-g", gpu]
            parts += [str(ply_in)]
            if self._supports("-r") or self._supports("--rotate"):
                parts += ["-r", "180,0,0"]
            if self._supports("-w") or self._supports("--overwrite"):
                parts += ["-w"]
            parts += [str(sog)]
            return parts

        p = run(build(None), timeout=3600)
        if p.returncode != 0:
            LOGGER.warning("默认后端失败，回退 CPU：%s", (p.stderr or p.stdout)[-400:])
            emit(55, "GPU 后端不可用，回退 CPU 压缩")
            p = run(build("cpu"), timeout=3600)

        if p.returncode != 0 or not sog.exists():
            raise RuntimeError(f"splat-transform 压缩失败：{(p.stderr or p.stdout)[-1200:]}")

        size_mb = sog.stat().st_size / 1024 / 1024
        emit(100, f".sog 就绪（{size_mb:.1f} MB）", size_mb=round(size_mb, 2))
        return {"ok": True, "sog": str(sog), "ply": str(ply_in),
                "size_mb": round(size_mb, 2)}


# ---------------------------------------------------------------------------
# 总编排
# ---------------------------------------------------------------------------
class Reconstructor:
    """把四个阶段串起来，全程回调事件。"""

    def __init__(self, tools: Optional[Toolchain] = None) -> None:
        self.tools = tools or Toolchain.discover()
        self.sfm = SfmStage(self.tools)
        self.train = TrainStage(self.tools)
        self.compress = CompressStage(self.tools)

    def capability(self) -> Dict[str, object]:
        use_glomap = os.environ.get("SS3D_USE_GLOMAP", "0") == "1"
        return {
            "tools": self.tools.report(),
            "sfm": self.sfm.available(),
            "glomap": bool(self.tools.glomap) and use_glomap,
            "glomap_available": self.tools.glomap is not None,
            "brush": self.train.available(),
            "brush_preferred": "0.3" if os.environ.get("SS3D_USE_BRUSH_03") == "1" else "0.2-compat",
            "compress": self.compress.available(),
        }

    def run(
        self,
        scene: Scene,
        on_event: Optional[Event] = None,
        total_steps: int = 20000,
        max_resolution: int = 1600,
        max_splats: int = 3_000_000,
        allow_fallback: bool = True,
    ) -> Dict[str, object]:
        def emit(stage: str, pct: float, payload: Dict[str, object]) -> None:
            if on_event:
                on_event(stage, pct, payload)

        t0 = time.time()
        scene.status = STAGE_SFM
        scene.message = "开始解算位姿"
        upsert_scene(scene)

        try:
            sfm = self.sfm.run(scene, on_event)
            scene.stats["sfm"] = sfm

            # ---- Stage 2
            scene.status = STAGE_TRAIN
            scene.message = "AMD 显卡训练中"
            upsert_scene(scene)
            ply: Optional[Path] = None
            backend = "brush-vulkan"
            try:
                if not self.train.available():
                    raise RuntimeError("Brush 未就绪")
                info = self.train.run(scene, total_steps, max_resolution, max_splats, on_event)
                ply = Path(info["ply"])
                # 实际后端以训练阶段回报为准（0.2 兼容版会标 brush-vulkan-compat）
                backend = str(info.get("backend") or backend)
                scene.stats["train"] = info
                scene.stats["gaussians"] = count_ply_vertices(ply)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error("Brush 训练失败：%s", exc)
                if not allow_fallback:
                    raise
                emit(STAGE_TRAIN, 50, {"message": f"显卡训练不可用，改用稀疏点建模：{exc}"[:160]})
                backend = "colmap-points"
                ply = fallback_splat_from_colmap(scene, scene.root / "fallback.ply")
                scene.stats["train"] = {"ok": True, "backend": backend, "ply": str(ply),
                                        "fallback_reason": str(exc)[:300]}

            # ---- Stage 3
            scene.status = STAGE_COMPRESS
            scene.message = "摆正与压缩"
            upsert_scene(scene)
            comp = self.compress.run(scene, ply, on_event)
            scene.stats["compress"] = comp
            # READY 的硬前提：磁盘上确实有 .sog。splat-transform 缺失/失败时
            # 宁可报失败，也不要把一个只有 .ply 的场景标成"已重建"。
            if not comp.get("sog") or not Path(str(comp["sog"])).exists():
                raise RuntimeError(
                    "未能生成 .sog：" + str(comp.get("message") or "splat-transform 未产出文件"))

            # 保留 ply 备份
            backup = scene.root / "model_raw.ply"
            if ply != backup and ply.exists():
                try:
                    shutil.copy2(ply, backup)
                except Exception:  # noqa: BLE001
                    pass

            scene.model = str(Path("scenes") / scene.name / "model.sog").replace("\\", "/") \
                if comp.get("sog") else ""
            scene.model_ply = str(Path("scenes") / scene.name / Path(ply).name).replace("\\", "/")
            scene.status = SCENE_READY
            scene.message = "建模完成"
            scene.stats["backend"] = backend
            scene.stats.setdefault("gaussians", count_ply_vertices(ply))
            scene.stats["elapsed_s"] = round(time.time() - t0, 1)
            scene.frames = len(list(scene.images_dir.glob("*.jpg")))
            upsert_scene(scene)

            emit(STAGE_DONE, 100, {"message": "模型已生成", "scene": scene.name,
                                   "model": scene.model, "backend": backend})
            return {"ok": True, "scene": scene.name, "model": scene.model,
                    "backend": backend, "elapsed_s": scene.stats["elapsed_s"],
                    "stats": scene.stats}

        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("重建失败")
            scene.status = STAGE_FAILED
            scene.message = str(exc)[:300]
            upsert_scene(scene)
            emit(STAGE_FAILED, 0, {"message": str(exc)[:300]})
            return {"ok": False, "scene": scene.name, "error": str(exc)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cli() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Spatial Studio 3D 重建管线")
    sub = ap.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="对已有 scenes/<name>/images 跑完整管线")
    p_run.add_argument("scene")
    p_run.add_argument("--steps", type=int, default=20000)
    p_run.add_argument("--max-resolution", type=int, default=1600)
    p_run.add_argument("--max-splats", type=int, default=3_000_000)
    p_run.add_argument("--no-fallback", action="store_true")

    p_new = sub.add_parser("video", help="从 mp4 建一个场景并跑管线")
    p_new.add_argument("video")
    p_new.add_argument("--name", default="")
    p_new.add_argument("--target", type=int, default=65)
    p_new.add_argument("--steps", type=int, default=20000)

    sub.add_parser("capability", help="打印工具链体检结果")
    sub.add_parser("list", help="列出所有场景")

    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")

    if args.cmd == "capability":
        print(json.dumps(Reconstructor().capability(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list":
        print(json.dumps(list_scenes(), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "run":
        scene = get_scene(args.scene)
        if scene is None:
            print(f"场景不存在：{args.scene}")
            return 2
        result = Reconstructor().run(
            scene, total_steps=args.steps, max_resolution=args.max_resolution,
            max_splats=args.max_splats, allow_fallback=not args.no_fallback,
            on_event=lambda s, p, pl: print(f"[{s}] {p:5.1f}% {pl.get('message','')}", flush=True),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.cmd == "video":
        from frame_filter import FrameFilter

        video = Path(args.video).resolve()
        name = args.name or f"room_{time.strftime('%Y%m%d_%H%M%S')}"
        scene = Scene(name=name, root=SCENES_DIR / name, target_frames=args.target)
        scene.images_dir.mkdir(parents=True, exist_ok=True)
        upsert_scene(scene)

        flt = FrameFilter(scene.images_dir, target_frames=args.target)
        stats = flt.extract_from_video(video)
        scene.frames = stats["accepted"]
        upsert_scene(scene)
        print(json.dumps(stats, ensure_ascii=False, indent=2))

        result = Reconstructor().run(
            scene, total_steps=args.steps,
            on_event=lambda s, p, pl: print(f"[{s}] {p:5.1f}% {pl.get('message','')}", flush=True),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
