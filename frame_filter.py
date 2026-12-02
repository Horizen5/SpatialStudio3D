#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 智能筛帧器
================================

两个入口，一套判据：

* :meth:`FrameFilter.accept` —— 手机 WebSocket 实时推送的单帧 JPEG；
* :meth:`FrameFilter.extract_from_video` —— 用户拖进来的 ``.mp4``。

双重质量门控
------------
1. **运动模糊**：灰度图 3×3 拉普拉斯响应的方差。模糊帧高频能量塌陷，
   方差会从几百掉到几十。阈值随分辨率归一化（默认在长边 640 上测）。
2. **原地停滞**：与"上一张已接受的帧"做 LK 稀疏光流，取位移中位数作视差。
   视差太小说明用户站着没动，重复帧对 SfM 有害无益（会污染特征匹配）。

通过两道门的帧会被缩放到长边 1600px 存盘——1600 是细节与显存的安全交点：
再大 Brush 的 ``--max-resolution`` 就要跟着涨，12GB 显存容易 OOM。
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

LOGGER = logging.getLogger(__name__)

BLUR_OK = "OK"
BLUR_BLURRY = "BLURRY"
BLUR_STATIC = "STATIC"
BLUR_TOO_SOON = "TOO_SOON"


@dataclass
class FrameDecision:
    accepted: bool
    reason: str = BLUR_OK
    blur_score: float = 0.0
    parallax_px: float = 0.0
    index: int = 0            # 已接受帧序号（0 表示未接受）
    saved_path: Optional[str] = None
    message: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "blur_score": round(self.blur_score, 2),
            "parallax_px": round(self.parallax_px, 2),
            "index": self.index,
            "saved_path": self.saved_path,
            "message": self.message,
        }


@dataclass
class FilterStats:
    seen: int = 0
    accepted: int = 0
    rejected_blur: int = 0
    rejected_static: int = 0
    rejected_soon: int = 0
    blur_history: List[float] = field(default_factory=list)

    def as_dict(self) -> Dict[str, object]:
        return {
            "seen": self.seen,
            "accepted": self.accepted,
            "rejected_blur": self.rejected_blur,
            "rejected_static": self.rejected_static,
            "rejected_soon": self.rejected_soon,
            "accept_ratio": round(self.accepted / max(self.seen, 1), 3),
        }


class FrameFilter:
    """模糊 + 视差双门控的关键帧筛选器。"""

    def __init__(
        self,
        output_dir: str | Path,
        target_frames: int = 65,
        blur_threshold: float = 90.0,
        min_parallax_px: float = 6.0,
        long_edge: int = 1600,
        min_interval_s: float = 0.30,
        jpeg_quality: int = 95,
        prefix: str = "frame",
        respect_wall_clock: bool = True,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.target_frames = int(target_frames)
        self.blur_threshold = float(blur_threshold)
        self.min_parallax_px = float(min_parallax_px)
        self.long_edge = int(long_edge)
        self.min_interval_s = float(min_interval_s)
        self.jpeg_quality = int(jpeg_quality)
        self.prefix = prefix
        # 实时推流才需要"墙上时钟节流"；从视频抽帧时帧与帧的间隔由视频自身决定，
        # 若仍然按墙钟限速，1 秒处理 90 帧会被误判成 TOO_SOON 全丢。
        self.respect_wall_clock = bool(respect_wall_clock)

        self.stats = FilterStats()
        self._prev_gray: Optional[np.ndarray] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._last_accept_ts = 0.0
        self._accepted = 0
        self._lut_features: Optional[np.ndarray] = None

    # ------------------------------------------------------------------ 判据
    @staticmethod
    def blur_variance(gray: np.ndarray) -> float:
        """拉普拉斯方差：越大越清晰。"""
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())

    def _flow_parallax(self, gray: np.ndarray) -> float:
        """与上一帧的稀疏光流位移中位数（像素）。"""
        if self._prev_gray is None or self._prev_gray.shape != gray.shape:
            return 999.0  # 首帧视为视差充足
        pts = cv2.goodFeaturesToTrack(
            self._prev_gray, maxCorners=400, qualityLevel=0.01, minDistance=8, blockSize=7
        )
        if pts is None or len(pts) < 20:
            # 纹理不足（纯白墙）时退回相位相关，至少能识别"完全没动"
            try:
                (dx, dy), _ = cv2.phaseCorrelate(
                    np.float32(self._prev_gray), np.float32(gray)
                )
                return float(math.hypot(dx, dy))
            except cv2.error:
                return 999.0
        nxt, status, _err = cv2.calcOpticalFlowPyrLK(self._prev_gray, gray, pts, None)
        if nxt is None or status is None:
            return 999.0
        good = status.reshape(-1) == 1
        if good.sum() < 10:
            return 999.0
        d = np.linalg.norm(nxt.reshape(-1, 2)[good] - pts.reshape(-1, 2)[good], axis=1)
        return float(np.median(d))

    @staticmethod
    def _prepare_gray(bgr: np.ndarray, long_edge: int = 640) -> np.ndarray:
        h, w = bgr.shape[:2]
        scale = long_edge / max(h, w)
        small = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) \
            if scale < 1.0 else bgr
        return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    def resize_for_export(self, bgr: np.ndarray) -> np.ndarray:
        h, w = bgr.shape[:2]
        scale = self.long_edge / max(h, w)
        if scale >= 1.0:
            return bgr
        return cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))),
                          interpolation=cv2.INTER_AREA)

    # ------------------------------------------------------------------ 主入口
    def accept(self, bgr: np.ndarray, force: bool = False) -> FrameDecision:
        """判断这一帧是否值得留下。"""
        if bgr is None or bgr.size == 0:
            return FrameDecision(False, BLUR_BLURRY, message="空帧")

        self.stats.seen += 1
        gray = self._prepare_gray(bgr)
        score = self.blur_variance(gray)
        self.stats.blur_history.append(score)
        if len(self.stats.blur_history) > 240:
            self.stats.blur_history.pop(0)

        parallax = self._flow_parallax(gray)
        now = time.time()

        if not force:
            if score < self.blur_threshold:
                self.stats.rejected_blur += 1
                return FrameDecision(False, BLUR_BLURRY, score, parallax,
                                     message=f"画面偏糊（清晰度 {score:.0f} < {self.blur_threshold:.0f}），请放慢移动")
            if self.respect_wall_clock and now - self._last_accept_ts < self.min_interval_s:
                self.stats.rejected_soon += 1
                return FrameDecision(False, BLUR_TOO_SOON, score, parallax,
                                     message="采集节流中")
            if parallax < self.min_parallax_px:
                self.stats.rejected_static += 1
                return FrameDecision(False, BLUR_STATIC, score, parallax,
                                     message=f"几乎没移动（视差 {parallax:.1f}px），请继续走动")
            if self._accepted >= self.target_frames:
                return FrameDecision(False, BLUR_TOO_SOON, score, parallax,
                                     message="已达目标帧数，可以开始建模")

        path = self._save(bgr)
        self._accepted += 1
        self.stats.accepted += 1
        self._prev_gray = gray
        self._last_accept_ts = now
        self._prev_thumb = self._thumb(bgr)

        return FrameDecision(True, BLUR_OK, score, parallax,
                             index=self._accepted, saved_path=str(path),
                             message=f"已捕获第 {self._accepted}/{self.target_frames} 帧")

    def _save(self, bgr: np.ndarray) -> Path:
        out = self.resize_for_export(bgr)
        path = self.output_dir / f"{self.prefix}_{self._accepted + 1:04d}.jpg"
        cv2.imwrite(str(path), out, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
        return path

    @staticmethod
    def _thumb(bgr: np.ndarray, width: int = 160) -> np.ndarray:
        h, w = bgr.shape[:2]
        th = int(h * width / max(w, 1))
        return cv2.resize(bgr, (width, max(th, 1)), interpolation=cv2.INTER_AREA)

    # ------------------------------------------------------------------ 视频
    def extract_from_video(
        self,
        video_path: str | Path,
        on_progress: Optional[Callable[[int, int, Dict[str, object]], None]] = None,
        max_seconds: Optional[float] = None,
        sample_fps: float = 6.0,
    ) -> Dict[str, object]:
        """从 mp4 抽帧。按 sample_fps 均匀采样，再逐帧过双门控。"""
        video_path = Path(video_path)
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise RuntimeError(f"无法打开视频：{video_path}")

        src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        step = max(int(round(src_fps / max(sample_fps, 0.1))), 1)
        t0 = time.time()
        idx = -1

        LOGGER.info("视频 %s：%.1ffps / %d 帧，每 %d 帧取 1 帧", video_path.name, src_fps, total, step)
        # 视频抽帧时帧间隔由视频帧率决定，墙上时钟节流毫无意义：
        # 解一个 12 秒的视频只需 1 秒多，按墙钟限速会把除首帧外的所有帧判成 TOO_SOON。
        # 这里在方法内部强制关闭，避免调用方漏传参数。
        prev_wall_clock = self.respect_wall_clock
        self.respect_wall_clock = False
        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                idx += 1
                if idx % step:
                    continue
                if max_seconds and (idx / src_fps) > max_seconds:
                    break
                decision = self.accept(frame)
                if on_progress:
                    on_progress(idx, total, decision.to_dict())
                if self._accepted >= self.target_frames:
                    LOGGER.info("已采集 %d 帧，提前结束", self._accepted)
                    break
        finally:
            self.respect_wall_clock = prev_wall_clock
            cap.release()

        result = {
            "ok": self._accepted > 0,
            "video": str(video_path),
            "elapsed_s": round(time.time() - t0, 2),
            "accepted": self._accepted,
            "target": self.target_frames,
            "frames_dir": str(self.output_dir),
            "stats": self.stats.as_dict(),
        }
        LOGGER.info("抽帧完成：%s", result)
        return result

    # ------------------------------------------------------------------ 状态
    @property
    def progress(self) -> float:
        return min(1.0, self._accepted / max(self.target_frames, 1))

    def status(self) -> Dict[str, object]:
        recent = self.stats.blur_history[-30:]
        return {
            "accepted": self._accepted,
            "target": self.target_frames,
            "progress": round(self.progress, 4),
            "blur_score": round(float(np.mean(recent)) if recent else 0.0, 1),
            "stats": self.stats.as_dict(),
        }

    def thumbnail_b64(self, quality: int = 70) -> Optional[str]:
        """最新关键帧的 base64 缩略图（给前端做"最近捕获"预览条）。"""
        import base64

        if self._prev_thumb is None:
            return None
        ok, buf = cv2.imencode(".jpg", self._prev_thumb,
                               [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            return None
        return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")
