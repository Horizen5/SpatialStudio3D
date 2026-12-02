#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 双协议后台服务
====================================

一个 app，两个监听：

* ``http://127.0.0.1:8000``  —— 只给本机桌面客户端用，**没有证书警告**，即点即开；
* ``https://0.0.0.0:8443``   —— 给局域网手机用。浏览器只在安全上下文里放行
  ``getUserMedia``，所以手机端必须走 HTTPS；证书是启动时自签的（存 ``assets/``）。

为什么不用一个端口通吃？本机 8000 走 HTTP 才能让 pywebview 里的页面无杂音，
而手机 8443 必须是 HTTPS，两者证书策略天然冲突，分开最省事。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional, Set

import numpy as np
from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import pipeline as P
from frame_filter import FrameFilter

LOGGER = logging.getLogger("server")

PROJECT_ROOT = Path(__file__).resolve().parent

# PyInstaller 单文件模式下，__file__ 指向解压出来的临时目录（_MEIPASS），
# 进程一退出整棵树就没了。所以必须把两类路径分开：
#   · 只读资源（web 前端、图标）→ 从 _MEIPASS 读，随包走；
#   · 用户数据（scenes、自签名证书、tools）→ 写到 exe 同级目录，才能持久化。
# 不这么分的话，用户扫完一间房、关掉程序，模型就凭空消失了。
if getattr(sys, "frozen", False):
    RES_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
    DATA_DIR = Path(sys.executable).resolve().parent
else:
    RES_DIR = DATA_DIR = PROJECT_ROOT

WEB_DIR = RES_DIR / "web"
ASSETS_DIR = DATA_DIR / "assets"
SCENES_DIR = DATA_DIR / "scenes"
UPLOAD_DIR = SCENES_DIR / "_uploads"

HTTP_PORT = int(os.environ.get("SS3D_HTTP_PORT", "8000"))
HTTPS_PORT = int(os.environ.get("SS3D_HTTPS_PORT", "8443"))

VIRTUAL_HINTS = (
    "vmware", "virtualbox", "vethernet", "hyper-v", "wsl", "clash", "tap-", "tap ",
    "tun", "loopback", "parsec", "gameviewer", "zerotier", "tailscale", "radmin",
    "npcap", "docker", "vpn", "bluetooth",
)


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------
def detect_lan_ip() -> str:
    """挑一个"真的能连"的局域网 IPv4，排掉 VMware / WSL / Clash 这些虚拟网卡。"""
    candidates: List[str] = []

    # 1) 路由表法：UDP connect 不会真的发包，但会选好出口网卡
    for probe in ("8.8.8.8", "223.5.5.5", "1.1.1.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.4)
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127."):
                candidates.append(ip)
        except Exception:  # noqa: BLE001
            pass

    # 2) 主机名解析法（补上多网卡场景）
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                candidates.append(ip)
    except Exception:  # noqa: BLE001
        pass

    # 3) 用 psutil 拿网卡名，直接排除虚拟网卡（装了就用，没装就跳过）
    virtual_ips: Set[str] = set()
    try:
        import psutil  # type: ignore

        for name, addrs in psutil.net_if_addrs().items():
            low = name.lower()
            if any(h in low for h in VIRTUAL_HINTS):
                for a in addrs:
                    if a.family == socket.AF_INET:
                        virtual_ips.add(a.address)
    except Exception:  # noqa: BLE001
        pass

    def rank(ip: str) -> int:
        score = 0
        if ip.startswith("192.168."):
            score += 30
        elif ip.startswith("10."):
            score += 20
        elif re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip):
            score += 10
        else:
            score -= 50
        if ip in virtual_ips:
            score -= 100
        return score

    uniq = list(dict.fromkeys(candidates))
    if not uniq:
        return "127.0.0.1"
    uniq.sort(key=rank, reverse=True)
    return uniq[0]


def ensure_firewall(ports=(HTTP_PORT, HTTPS_PORT)) -> List[str]:
    """尝试放行入站端口；非管理员会失败，只记日志不影响主流程。"""
    done: List[str] = []
    if os.name != "nt":
        return done
    for port in ports:
        for name in (f"SpatialStudio3D-{port}", f"SpatialStudio3D-{port}"):
            cmd = ["netsh", "advfirewall", "firewall", "add", "rule",
                   f"name={name}", "dir=in", "action=allow", "protocol=TCP",
                   f"localport={port}"]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if p.returncode == 0:
                    done.append(str(port))
                    break
            except Exception:  # noqa: BLE001
                pass
    return done


# ---------------------------------------------------------------------------
# 自签名证书
# ---------------------------------------------------------------------------
def ensure_cert(cert_path: Optional[Path] = None, key_path: Optional[Path] = None) -> tuple[Path, Path]:
    """生成自签名证书（SAN 里带上本机所有 IPv4 + localhost）。"""
    cert_path = cert_path or (ASSETS_DIR / "cert.pem")
    key_path = key_path or (ASSETS_DIR / "key.pem")
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        import datetime
        import ipaddress

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "生成 HTTPS 证书需要 cryptography：python -m pip install cryptography"
        ) from exc

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    san_names: List[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    lan = detect_lan_ip()
    for ip in {lan, "0.0.0.0"}:
        try:
            san_names.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Spatial Studio 3D"),
        x509.NameAttribute(NameOID.COMMON_NAME, "SpatialStudio3D Local"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(san_names), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    LOGGER.info("已生成自签名证书：%s / %s", cert_path.name, key_path.name)
    return cert_path, key_path


def qr_png_base64(text: str) -> str:
    import qrcode

    qr = qrcode.QRCode(version=None, box_size=8, border=2,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#111318", back_color="white").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# 动态配对令牌：30 秒轮换 + 旧令牌 10 秒宽限
# ---------------------------------------------------------------------------
PAIR_TTL = 30.0        # 每个令牌的有效期
PAIR_GRACE = 10.0      # 轮换后旧令牌的宽限期（防止扫码临界点失效）
PAIR_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"   # 去掉了 0/O/1/I 这类糊在一起的字形


class PairingTokens:
    """6 位动态配对令牌。

    为什么不用固定 token：二维码贴在屏幕上会被路过的人瞄到，固定 token 等于长期通行证。
    30 秒轮换 + 10 秒宽限，既能保证「扫码那一刻一定有效」，又把窗口压到最小。

    所有时间比较都走 ``time.monotonic()``，避免用户改系统时间把令牌卡死。
    """

    def __init__(self, ttl: float = PAIR_TTL, grace: float = PAIR_GRACE) -> None:
        self.ttl = ttl
        self.grace = grace
        self._lock = threading.Lock()
        self._current = ""
        self._current_exp = 0.0
        self._previous = ""
        self._previous_exp = 0.0
        self._generation = 0

    def _mint(self) -> str:
        return "".join(secrets.choice(PAIR_ALPHABET) for _ in range(6))

    def _rotate_locked(self, now: float) -> None:
        if self._current:
            self._previous = self._current
            self._previous_exp = now + self.grace
        self._current = self._mint()
        self._current_exp = now + self.ttl
        self._generation += 1
        LOGGER.info("配对令牌轮换：%s（%d 秒后失效，上一枚宽限 %d 秒）",
                    self._current, int(self.ttl), int(self.grace))

    def current(self) -> str:
        """取当前令牌，过期就就地轮换（懒轮换，不需要额外线程）。"""
        now = time.monotonic()
        with self._lock:
            if not self._current or now >= self._current_exp:
                self._rotate_locked(now)
            return self._current

    def snapshot(self) -> Dict[str, object]:
        """返回令牌与剩余秒数，供 /api/qr-pairing 使用。"""
        now = time.monotonic()
        with self._lock:
            if not self._current or now >= self._current_exp:
                self._rotate_locked(now)
            return {
                "token": self._current,
                "expires_in": max(0, int(round(self._current_exp - now))),
                "ttl": int(self.ttl),
                "generation": self._generation,
            }

    def is_valid(self, token: Optional[str]) -> bool:
        """当前令牌或还在宽限期内的上一枚令牌都算有效。"""
        if not token:
            return False
        token = token.strip().upper()
        now = time.monotonic()
        with self._lock:
            if not self._current or now >= self._current_exp:
                self._rotate_locked(now)
            if secrets.compare_digest(token, self._current) and now < self._current_exp:
                return True
            if (self._previous
                    and secrets.compare_digest(token, self._previous)
                    and now < self._previous_exp):
                return True
            return False


PAIR = PairingTokens()



# ---------------------------------------------------------------------------
# 运行时状态
# ---------------------------------------------------------------------------
class StudioState:
    """全局单例：当前采集会话 + 流水线状态 + WebSocket 广播。"""

    def __init__(self) -> None:
        self.lan_ip = detect_lan_ip()
        self.http_port = HTTP_PORT
        self.https_port = HTTPS_PORT
        self.started_at = time.time()

        self.scene: Optional[P.Scene] = None
        self.filter: Optional[FrameFilter] = None
        self.mode = "idle"                 # idle | capturing | training
        self.pipeline_state: Dict[str, object] = {"stage": "IDLE", "pct": 0.0, "message": ""}
        self.device: Dict[str, object] = {}
        self.recent_thumbs: List[str] = []

        self._studio_ws: Set[WebSocket] = set()
        self._capture_ws: Set[WebSocket] = set()
        self._preview_ws: Set[WebSocket] = set()
        self._phone_ws: Optional[WebSocket] = None
        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # ---- 零拷贝图传 ----
        # latest_frame 是唯一槽位：新帧直接覆盖旧帧，永远不排队、不积压。
        # 抽帧线程只按 4 FPS 去取它，所以哪怕手机推 30 FPS，CPU 也只处理 4 帧/秒。
        self.latest_frame: Optional[bytes] = None
        self.latest_seq = 0
        self.filtered_seq = 0
        self.preview_frames = 0
        self.preview_fps = 0.0
        self._fps_mark = time.monotonic()
        self._fps_count = 0

    # -------------------------------------------------- WS 集合
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def register_studio(self, ws: WebSocket) -> None:
        self._studio_ws.add(ws)

    async def unregister_studio(self, ws: WebSocket) -> None:
        self._studio_ws.discard(ws)

    async def register_capture(self, ws: WebSocket) -> None:
        self._capture_ws.add(ws)

    async def unregister_capture(self, ws: WebSocket) -> None:
        self._capture_ws.discard(ws)

    @property
    def phone_connected(self) -> bool:
        """网页版(/ws/capture) 或原生 App(/ws/phone) 任一连上，都算手机在线。"""
        return bool(self._capture_ws) or self._phone_ws is not None

    # -------------------------------------------------- 广播
    async def broadcast(self, event, payload: Optional[Dict[str, object]] = None) -> None:
        """广播给所有 PC 工作台连接。

        同时接受两种写法：``broadcast("FRAME", {...})`` 与
        ``broadcast({"event": "FRAME", "payload": {...}})``，避免调用点来回改。
        """
        if payload is None and isinstance(event, dict):
            payload = event.get("payload") or {}
            event = event.get("event") or "MESSAGE"
        msg = json.dumps({"event": event, "payload": payload or {}}, ensure_ascii=False)
        dead = []
        for ws in list(self._studio_ws):
            try:
                await ws.send_text(msg)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self._studio_ws.discard(ws)

    def emit(self, event: str, payload: Dict[str, object]) -> None:
        """从任意线程安全地广播（线程 → asyncio 循环）。"""
        if self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.broadcast(event, payload), self._loop)
        except Exception:  # noqa: BLE001
            pass

    async def broadcast_capture(self, payload: Dict[str, object]) -> None:
        msg = json.dumps(payload, ensure_ascii=False)
        dead = []
        for ws in list(self._capture_ws):
            try:
                await ws.send_text(msg)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self._capture_ws.discard(ws)

    # -------------------------------------------------- 手机 → PC 零拷贝图传
    async def register_preview(self, ws: WebSocket) -> None:
        self._preview_ws.add(ws)

    async def unregister_preview(self, ws: WebSocket) -> None:
        self._preview_ws.discard(ws)

    @property
    def phone_paired(self) -> bool:
        return self._phone_ws is not None

    def set_phone(self, ws: Optional[WebSocket]) -> None:
        self._phone_ws = ws

    async def push_frame(self, data: bytes) -> None:
        """手机推来一帧：写进单槽位 + 原字节透传给 PC 前端。

        这里**不做任何解码/重编码**——``data`` 就是手机端编码好的 JPEG 字节流，
        直接 ``send_bytes`` 转发。解码只发生在 4 FPS 抽帧线程里，且只处理最新那一帧。
        """
        with self._lock:
            self.latest_frame = data
            self.latest_seq += 1
            self.preview_frames += 1
            self._fps_count += 1
            now = time.monotonic()
            span = now - self._fps_mark
            if span >= 1.0:
                self.preview_fps = round(self._fps_count / span, 1)
                self._fps_mark = now
                self._fps_count = 0

        dead = []
        for ws in list(self._preview_ws):
            try:
                await ws.send_bytes(data)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self._preview_ws.discard(ws)

    async def preview_text(self, payload: Dict[str, object]) -> None:
        """把控制/状态类 JSON 同步给所有预览端（不含图像数据）。"""
        msg = json.dumps(payload, ensure_ascii=False)
        dead = []
        for ws in list(self._preview_ws):
            try:
                await ws.send_text(msg)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self._preview_ws.discard(ws)

    async def send_phone_text(self, payload: Dict[str, object]) -> bool:
        ws = self._phone_ws
        if ws is None:
            return False
        try:
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception:  # noqa: BLE001
            return False

    def take_frame(self) -> Optional[bytes]:
        """给 4 FPS 抽帧线程用：有未处理的新帧就取走，否则返回 None。"""
        with self._lock:
            if self.latest_frame is None or self.latest_seq == self.filtered_seq:
                return None
            self.filtered_seq = self.latest_seq
            return self.latest_frame

    # -------------------------------------------------- 采集会话
    def ensure_scene(self, name: Optional[str] = None, target: int = 65) -> P.Scene:
        with self._lock:
            if self.scene and self.filter and (name is None or self.scene.name == name):
                return self.scene
            name = name or f"room_{time.strftime('%Y%m%d_%H%M%S')}"
            scene = P.Scene(name=name, root=SCENES_DIR / name, target_frames=target)
            scene.images_dir.mkdir(parents=True, exist_ok=True)
            P.upsert_scene(scene)
            self.scene = scene
            self.filter = FrameFilter(scene.images_dir, target_frames=target)
            self.recent_thumbs = []
            return scene

    def reset_capture(self) -> None:
        with self._lock:
            self.scene = None
            self.filter = None
            self.recent_thumbs = []
            self.mode = "idle"

    def status(self) -> Dict[str, object]:
        with self._lock:
            data: Dict[str, object] = {
                "mode": self.mode,
                "phone_connected": self.phone_connected,
                "device": self.device,
                "scene": self.scene.name if self.scene else None,
                "pipeline": self.pipeline_state,
                "lan_ip": self.lan_ip,
                "http_port": self.http_port,
                "https_port": self.https_port,
                "capture_url": f"https://{self.lan_ip}:{self.https_port}/capture",
            }
            if self.filter:
                data["capture"] = self.filter.status()
            return data


STATE = StudioState()
_RECON: Optional[P.Reconstructor] = None


def reconstructor() -> P.Reconstructor:
    global _RECON
    if _RECON is None:
        _RECON = P.Reconstructor()
    return _RECON


# ---------------------------------------------------------------------------
# 流水线调度（后台线程）
# ---------------------------------------------------------------------------
def start_pipeline(scene: P.Scene, steps: int = 20000) -> Dict[str, object]:
    rec = reconstructor()
    if not rec.sfm.available():
        return {"ok": False, "error": "COLMAP 未就绪，请先运行 setup_tools.py"}

    STATE.mode = "training"
    STATE.pipeline_state = {"stage": "QUEUED", "pct": 0.0, "message": "已排队"}

    def on_event(stage: str, pct: float, payload: Dict[str, object]) -> None:
        STATE.pipeline_state = {"stage": stage, "pct": round(pct, 1),
                                "message": payload.get("message", "")}
        STATE.emit("PROGRESS", {"stage": stage, "pct": round(pct, 1), **payload})

    def worker() -> None:
        try:
            result = rec.run(scene, on_event=on_event, total_steps=steps)
            STATE.mode = "idle"
            if result.get("ok"):
                STATE.emit("MODEL_READY", {
                    "scene": scene.name,
                    "model": result.get("model"),
                    "backend": result.get("backend"),
                    "elapsed_s": result.get("elapsed_s"),
                })
            else:
                STATE.emit("PIPELINE_FAILED", {"scene": scene.name,
                                               "error": result.get("error", "")})
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("流水线异常")
            STATE.mode = "idle"
            STATE.emit("PIPELINE_FAILED", {"scene": scene.name, "error": str(exc)[:300]})

    threading.Thread(target=worker, name="pipeline", daemon=True).start()
    return {"ok": True, "scene": scene.name}


# ---------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    STATE.bind_loop(asyncio.get_running_loop())
    SCENES_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    worker = asyncio.create_task(_filter_worker())
    LOGGER.info("局域网地址 %s，手机端 %s", STATE.lan_ip, STATE.status()["capture_url"])
    LOGGER.info("手机扫码走 http://%s:%d/pair（30 秒动态令牌）", STATE.lan_ip, HTTP_PORT)
    try:
        threading.Thread(target=ensure_firewall, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass
    try:
        yield
    finally:
        worker.cancel()


app = FastAPI(title="Spatial Studio 3D", version="1.0.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# 局域网访问白名单
# ---------------------------------------------------------------------------
# 8000 现在绑 0.0.0.0（手机要能打开 /pair 引导页、下 APK、连 /ws/phone），
# 但整套 API 里有删场景、读任意本地模型这类动作用，不能对邻居开放。
# 规则：非回环来源只放行下面这些"手机真的需要"的路径，其余一律 403。
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
LAN_OPEN_PREFIXES = (
    "/pair",
    "/api/qr-pairing",
    "/api/download-apk",
    "/api/health",
    "/api/status",
    "/capture",
    "/qr",
    "/static/",
    "/ws/phone",
)


@app.middleware("http")
async def lan_guard(request: Request, call_next):
    host = request.client.host if request.client else ""
    if host in LOOPBACK_HOSTS:
        return await call_next(request)
    path = request.url.path
    if any(path == p or path.startswith(p) for p in LAN_OPEN_PREFIXES):
        return await call_next(request)
    LOGGER.warning("拒绝局域网访问 %s %s（来源 %s）", request.method, path, host)
    return JSONResponse({"error": "该接口只对本机开放", "path": path}, status_code=403)


@app.get("/api/health")
def health() -> Dict[str, object]:
    return {"ok": True, "uptime_s": round(time.time() - STATE.started_at, 1),
            "version": "1.0.0"}


@app.get("/api/capability")
def capability() -> Dict[str, object]:
    return reconstructor().capability()


@app.get("/api/connection-info")
def connection_info(request: Request) -> Dict[str, object]:
    url = f"https://{STATE.lan_ip}:{STATE.https_port}/capture"
    return {
        "lan_ip": STATE.lan_ip,
        "http_port": STATE.http_port,
        "https_port": STATE.https_port,
        "capture_url": url,
        "qr": qr_png_base64(url),
        "phone_connected": STATE.phone_connected,
        "device": STATE.device,
        "mode": STATE.mode,
        "client_host": request.client.host if request.client else "",
    }


@app.get("/api/status")
def status() -> Dict[str, object]:
    data = STATE.status()
    data["recent_thumb"] = STATE.recent_thumbs[-1] if STATE.recent_thumbs else None
    return data


# ---------------------------------------------------------------- 场景管理
@app.get("/api/scenes")
def api_scenes() -> Dict[str, object]:
    return {"scenes": P.list_scenes()}


@app.get("/api/scenes/{name}")
def api_scene(name: str) -> Dict[str, object]:
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    return scene.to_dict()


@app.patch("/api/scenes/{name}")
def api_rename(name: str, payload: Dict[str, str] = Body(...)) -> Dict[str, object]:
    new_name = (payload.get("name") or "").strip()
    if not new_name or not re.match(r"^[\w\-]{1,64}$", new_name):
        raise HTTPException(400, "名称只能包含字母/数字/下划线/短横线，长度 1-64")
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    src, dst = SCENES_DIR / name, SCENES_DIR / new_name
    if dst.exists() and dst != src:
        raise HTTPException(409, "目标名称已存在")
    if src.exists():
        src.rename(dst)
    scene.name, scene.root = new_name, dst
    if scene.model:
        scene.model = str(Path("scenes") / new_name / "model.sog").replace("\\", "/")
    P.delete_scene(name)
    P.upsert_scene(scene)
    return {"ok": True, "scene": scene.to_dict()}


@app.delete("/api/scenes/{name}")
def api_delete(name: str) -> Dict[str, object]:
    ok = P.delete_scene(name)
    if not ok:
        raise HTTPException(404, "场景不存在")
    if STATE.scene and STATE.scene.name == name:
        STATE.reset_capture()
    return {"ok": True}


@app.post("/api/scenes/{name}/rebuild")
def api_rebuild(name: str, payload: Dict[str, object] = Body(default={})) -> Dict[str, object]:
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    steps = int(payload.get("steps", 20000) or 20000)
    return start_pipeline(scene, steps)


@app.get("/api/scenes/{name}/model")
def api_model(name: str):
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    for rel in (scene.model, scene.model_ply):
        if rel:
            # 模型属于用户数据，在 DATA_DIR 下（打包后是 exe 同级目录）
            path = DATA_DIR / rel
            if path.exists():
                media = {".sog": "application/octet-stream", ".ply": "application/octet-stream"}
                return FileResponse(path, media_type=media.get(path.suffix, "application/octet-stream"),
                                    filename=path.name)
    raise HTTPException(404, "该场景还没有可用模型")


@app.get("/api/local-model")
def api_local_model(path: str):
    """桌面客户端用命令行打开本地 .sog/.ply 时，把它们喂给内嵌浏览器。

    只允许模型类扩展名，且必须是真实存在的文件——不提供任意路径读取能力。
    """
    p = Path(path).expanduser()
    try:
        p = p.resolve()
    except OSError:
        raise HTTPException(400, "路径非法")
    if p.suffix.lower() not in (".sog", ".ply", ".spz"):
        raise HTTPException(400, "只支持 .sog / .ply / .spz")
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, media_type="application/octet-stream", filename=p.name)


# ---------------------------------------------------------------- 书签
@app.post("/api/scenes/{name}/bookmarks")
def api_add_bookmark(name: str, payload: Dict[str, object] = Body(...)) -> Dict[str, object]:
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    bm = {
        "id": f"bm_{int(time.time() * 1000)}",
        "name": str(payload.get("name") or f"视角 {len(scene.bookmarks) + 1}"),
        "position": payload.get("position") or [0, 0, 0],
        "target": payload.get("target") or [0, 0, 0],
        "created": time.time(),
    }
    scene.bookmarks.append(bm)
    P.upsert_scene(scene)
    return {"ok": True, "bookmark": bm, "bookmarks": scene.bookmarks}


@app.delete("/api/scenes/{name}/bookmarks/{bm_id}")
def api_del_bookmark(name: str, bm_id: str) -> Dict[str, object]:
    scene = P.get_scene(name)
    if scene is None:
        raise HTTPException(404, "场景不存在")
    scene.bookmarks = [b for b in scene.bookmarks if b.get("id") != bm_id]
    P.upsert_scene(scene)
    return {"ok": True, "bookmarks": scene.bookmarks}


# ---------------------------------------------------------------- 视频上传
@app.post("/api/upload-video")
async def api_upload_video(file: UploadFile = File(...), target: int = 65,
                           steps: int = 20000) -> Dict[str, object]:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.\-]", "_", file.filename or "upload.mp4")
    dest = UPLOAD_DIR / f"{time.strftime('%H%M%S')}_{safe}"
    with open(dest, "wb") as fh:
        while chunk := await file.read(1 << 20):
            fh.write(chunk)
    if dest.stat().st_size < 1024:
        raise HTTPException(400, "文件为空或过小")

    name = f"video_{time.strftime('%Y%m%d_%H%M%S')}"
    scene = P.Scene(name=name, root=SCENES_DIR / name, target_frames=int(target))
    scene.images_dir.mkdir(parents=True, exist_ok=True)
    P.upsert_scene(scene)
    STATE.scene = scene
    STATE.mode = "training"
    STATE.pipeline_state = {"stage": "EXTRACT", "pct": 0.0, "message": "正在抽帧"}

    def worker() -> None:
        flt = FrameFilter(scene.images_dir, target_frames=int(target))
        try:
            def on_prog(idx: int, total: int, decision: Dict[str, object]) -> None:
                pct = min(35.0, 35.0 * idx / max(total, 1))
                STATE.pipeline_state = {"stage": "EXTRACT", "pct": round(pct, 1),
                                        "message": str(decision.get("message", ""))}
                STATE.emit("PROGRESS", {"stage": "EXTRACT", "pct": round(pct, 1),
                                        "message": decision.get("message", ""),
                                        "accepted": flt.stats.accepted})
                if decision.get("accepted"):
                    STATE.emit("FRAME", {"index": decision.get("index"),
                                         "thumb": flt.thumbnail_b64()})

            flt.extract_from_video(dest, on_progress=on_prog, sample_fps=6.0)
            scene.frames = flt.stats.accepted
            P.upsert_scene(scene)
            if scene.frames < 8:
                STATE.mode = "idle"
                STATE.emit("PIPELINE_FAILED", {"scene": scene.name,
                                               "error": f"只筛出 {scene.frames} 帧，不足以解算位姿"})
                return
            rec = reconstructor()

            def on_event(stage: str, pct: float, payload: Dict[str, object]) -> None:
                STATE.pipeline_state = {"stage": stage, "pct": round(pct, 1),
                                        "message": payload.get("message", "")}
                STATE.emit("PROGRESS", {"stage": stage, "pct": round(pct, 1), **payload})

            result = rec.run(scene, on_event=on_event, total_steps=int(steps))
            STATE.mode = "idle"
            if result.get("ok"):
                STATE.emit("MODEL_READY", {"scene": scene.name, "model": result.get("model"),
                                           "backend": result.get("backend"),
                                           "elapsed_s": result.get("elapsed_s")})
            else:
                STATE.emit("PIPELINE_FAILED", {"scene": scene.name, "error": result.get("error", "")})
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("上传视频处理失败")
            STATE.mode = "idle"
            STATE.emit("PIPELINE_FAILED", {"scene": scene.name, "error": str(exc)[:300]})
        finally:
            try:
                dest.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=worker, name="video", daemon=True).start()
    return {"ok": True, "scene": name, "upload_bytes": dest.stat().st_size}


# ---------------------------------------------------------------- WebSocket · PC 工作台
@app.websocket("/ws/studio")
async def ws_studio(ws: WebSocket) -> None:
    await ws.accept()
    await STATE.register_studio(ws)
    try:
        await ws.send_text(json.dumps({"event": "HELLO", "payload": STATE.status()},
                                      ensure_ascii=False))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            cmd = msg.get("cmd") or msg.get("type")
            if cmd == "ping":
                await ws.send_text(json.dumps({"event": "PONG", "payload": {}}))
            elif cmd == "status":
                await ws.send_text(json.dumps({"event": "STATUS", "payload": STATE.status()},
                                              ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        await STATE.unregister_studio(ws)


# ---------------------------------------------------------------- WebSocket · 手机推流
@app.websocket("/ws/capture")
async def ws_capture(ws: WebSocket) -> None:
    await ws.accept()
    await STATE.register_capture(ws)
    LOGGER.info("手机已连接：%s", ws.client)
    try:
        await ws.send_text(json.dumps({"type": "ready", "status": STATE.status()},
                                      ensure_ascii=False))
        STATE.emit("PHONE_CONNECTED", {"client": str(ws.client)})
        await STATE.broadcast({"event": "PHONE_CONNECTED", "payload": {"client": str(ws.client)}})

        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            if msg.get("text"):
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type") or data.get("cmd")

                if mtype == "hello":
                    STATE.device = {
                        "model": data.get("device", "unknown"),
                        "label": data.get("label", ""),
                        "width": data.get("width"), "height": data.get("height"),
                        "torch": data.get("torch", False),
                    }
                    STATE.ensure_scene(data.get("scene"), int(data.get("target", 65)))
                    await STATE.broadcast({"event": "HANDSHAKE", "payload": STATE.device})
                    await ws.send_text(json.dumps({"type": "ack", "device": STATE.device},
                                                  ensure_ascii=False))

                elif mtype == "start":
                    scene = STATE.ensure_scene(data.get("scene"), int(data.get("target", 65)))
                    STATE.mode = "capturing"
                    await STATE.broadcast({"event": "CAPTURE_START",
                                           "payload": {"scene": scene.name}})
                    await ws.send_text(json.dumps({"type": "started", "scene": scene.name}))

                elif mtype == "pause":
                    STATE.mode = "idle"
                    await STATE.broadcast({"event": "CAPTURE_PAUSE", "payload": {}})

                elif mtype == "finish":
                    scene = STATE.scene
                    await ws.send_text(json.dumps({"type": "finishing",
                                                   "accepted": STATE.filter.stats.accepted
                                                   if STATE.filter else 0}))
                    if scene is None:
                        await ws.send_text(json.dumps({"type": "error", "message": "没有正在采集的场景"}))
                        continue
                    scene.frames = STATE.filter.stats.accepted if STATE.filter else 0
                    P.upsert_scene(scene)
                    STATE.mode = "training"
                    if scene.frames < 8:
                        STATE.mode = "idle"
                        await STATE.broadcast({"event": "PIPELINE_FAILED",
                                               "payload": {"error": f"只采集到 {scene.frames} 帧，至少要 8 帧"}})
                        await ws.send_text(json.dumps({"type": "error",
                                                       "message": "帧数不足，请重新扫描"}))
                    else:
                        start_pipeline(scene, int(data.get("steps", 20000)))
                        await STATE.broadcast({"event": "CAPTURE_DONE",
                                               "payload": {"scene": scene.name,
                                                           "frames": scene.frames}})

                elif mtype == "ping":
                    await ws.send_text(json.dumps({"type": "pong", "t": time.time()}))

            elif msg.get("bytes"):
                payload = msg["bytes"]
                if STATE.mode != "capturing" or STATE.filter is None:
                    # 不在采集态时也要回一帧状态，让手机端进度条别卡住
                    await ws.send_text(json.dumps({"type": "status",
                                                   "capturing": False,
                                                   "accepted": STATE.filter.stats.accepted if STATE.filter else 0},
                                                  ensure_ascii=False))
                    continue
                buf = np.frombuffer(payload, dtype=np.uint8)
                import cv2

                frame = cv2.imdecode(buf, cv2.IMREAD_COLOR)
                if frame is None:
                    await ws.send_text(json.dumps({"type": "error", "message": "JPEG 解码失败"}))
                    continue

                decision = STATE.filter.accept(frame)
                thumb = None
                if decision.accepted:
                    thumb = STATE.filter.thumbnail_b64()
                    STATE.recent_thumbs.append(thumb)  # type: ignore[arg-type]
                    if len(STATE.recent_thumbs) > 12:
                        STATE.recent_thumbs.pop(0)
                    await STATE.broadcast({"event": "FRAME",
                                           "payload": {"index": decision.index,
                                                       "thumb": thumb,
                                                       "progress": STATE.filter.progress}})

                await ws.send_text(json.dumps({
                    "type": "frame_result",
                    **decision.to_dict(),
                    "accepted_total": STATE.filter.stats.accepted,
                    "target": STATE.filter.target_frames,
                    "progress": round(STATE.filter.progress, 4),
                    "thumb": thumb,
                }, ensure_ascii=False))

    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        LOGGER.exception("采集连接异常")
    finally:
        await STATE.unregister_capture(ws)
        STATE.emit("PHONE_DISCONNECTED", {})
        try:
            await STATE.broadcast({"event": "PHONE_DISCONNECTED", "payload": {}})
        except Exception:  # noqa: BLE001
            pass
        LOGGER.info("手机已断开：%s", ws.client)


# ---------------------------------------------------------------- 扫码配对
RELEASE_DIR = DATA_DIR / "release"
PAIR_TARGET_FPS = 4.0     # 抽帧线程的上限：手机推 30 FPS，CPU 只处理 4 帧/秒


def latest_apk() -> Optional[Path]:
    """release/ 下按版本命名的安装包（SpatialCapture-v1.1.0.apk），取最新的那个。

    以前文件名写死 SpatialCapture-debug.apk，一升级就得改服务端常量；
    现在 Gradle 的 exportApk 任务负责按 versionName 导出，这里只认文件名前缀。
    """
    if not RELEASE_DIR.is_dir():
        return None
    apks = [
        p for p in RELEASE_DIR.glob("SpatialCapture-*.apk")
        if p.is_file() and ".prev." not in p.name
    ]
    if not apks:
        return None
    return max(apks, key=lambda p: p.stat().st_mtime)


def _pair_payload() -> Dict[str, object]:
    snap = PAIR.snapshot()
    ip = STATE.lan_ip
    port = HTTP_PORT
    url = f"http://{ip}:{port}/pair?t={snap['token']}"
    return {
        "url": url,
        "token": snap["token"],
        "expires_in": snap["expires_in"],
        "ttl": snap["ttl"],
        "lan_ip": ip,
        "port": port,
        "ws_phone": f"ws://{ip}:{port}/ws/phone?token={snap['token']}",
        "pair_scheme": f"spatialcapture://pair?ip={ip}&port={port}&token={snap['token']}",
        "qr": qr_png_base64(url),
    }


@app.get("/api/qr-pairing")
def api_qr_pairing() -> Dict[str, object]:
    """30 秒动态二维码：每次调用都可能拿到新令牌（旧令牌另有 10 秒宽限）。"""
    payload = _pair_payload()
    LOGGER.info("下发配对二维码 t=%s（剩 %ss）", payload["token"], payload["expires_in"])
    return payload


@app.get("/api/download-apk")
def api_download_apk():
    """局域网直接下发 Android 安装包（避免走外网）。"""
    apk = latest_apk()
    if apk is None:
        return JSONResponse(
            {"error": "APK 尚未编译", "dir": str(RELEASE_DIR)},
            status_code=404,
        )
    return FileResponse(
        apk,
        media_type="application/vnd.android.package-archive",
        filename=apk.name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------- 抽帧（4 FPS）
def _decode_jpeg(data: bytes):
    import cv2

    buf = np.frombuffer(data, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


async def _filter_worker() -> None:
    """最高 4 FPS 从单槽位取"最新"那一帧去筛选。

    手机哪怕推 30 FPS，这里每 250ms 只取一次 ``STATE.latest_frame``：
    中间被覆盖掉的帧直接丢弃，所以队列长度恒为 1，内存不会涨，CPU 也不会被
    JPEG 解码吃满。
    """
    interval = 1.0 / PAIR_TARGET_FPS
    while True:
        try:
            await asyncio.sleep(interval)
            if STATE.mode != "capturing" or STATE.filter is None:
                continue
            data = STATE.take_frame()
            if data is None:
                continue

            frame = await asyncio.to_thread(_decode_jpeg, data)
            if frame is None:
                continue

            flt = STATE.filter
            decision = await asyncio.to_thread(flt.accept, frame)
            thumb = None
            if decision.accepted:
                thumb = flt.thumbnail_b64()
                if thumb:
                    STATE.recent_thumbs.append(thumb)
                    if len(STATE.recent_thumbs) > 12:
                        STATE.recent_thumbs.pop(0)
                await STATE.broadcast({"event": "FRAME",
                                       "payload": {"index": decision.index,
                                                   "thumb": thumb,
                                                   "progress": flt.progress}})

            status = {
                "type": "status",
                "captured": flt.stats.accepted,
                "target": flt.target_frames,
                "blur_ok": decision.reason == "OK",
                "reason": decision.reason,
                "blur_score": round(decision.blur_score, 1),
                "progress": round(flt.progress, 4),
                "fps": STATE.preview_fps,
            }
            await STATE.send_phone_text(status)
            await STATE.preview_text(status)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            LOGGER.exception("抽帧线程异常（已跳过该帧）")
            await asyncio.sleep(0.3)


async def _cmd_start(payload: Dict[str, object]) -> Dict[str, object]:
    scene = STATE.ensure_scene(payload.get("scene"), int(payload.get("target", 65) or 65))
    STATE.mode = "capturing"
    await STATE.broadcast({"event": "CAPTURE_START", "payload": {"scene": scene.name}})
    reply = {"type": "status", "mode": "capturing", "scene": scene.name,
             "captured": 0, "target": scene.target_frames, "blur_ok": True}
    await STATE.preview_text(reply)
    return {"type": "started", "scene": scene.name, "target": scene.target_frames}


async def _cmd_finish(payload: Dict[str, object]) -> Dict[str, object]:
    scene = STATE.scene
    frames = STATE.filter.stats.accepted if STATE.filter else 0
    if scene is None:
        return {"type": "error", "message": "没有正在采集的场景"}
    scene.frames = frames
    P.upsert_scene(scene)
    if frames < 8:
        STATE.mode = "idle"
        await STATE.broadcast({"event": "PIPELINE_FAILED",
                               "payload": {"error": f"只采集到 {frames} 帧，至少要 8 帧"}})
        return {"type": "error", "message": f"只采集到 {frames} 帧，至少要 8 帧"}
    STATE.mode = "training"
    start_pipeline(scene, int(payload.get("steps", 20000) or 20000))
    await STATE.broadcast({"event": "CAPTURE_DONE",
                           "payload": {"scene": scene.name, "frames": frames}})
    return {"type": "finishing", "scene": scene.name, "frames": frames}


# ---------------------------------------------------------------- WebSocket · 手机（二进制零拷贝）
@app.websocket("/ws/phone")
async def ws_phone(ws: WebSocket) -> None:
    """手机原生 App 专用通道。

    ``?token=`` 必须是当前（或宽限期内上一枚）配对令牌，否则 4401 直接拒。
    二进制帧原样转发给 PC 前端，**不解码、不重编码**。
    """
    token = ws.query_params.get("token")
    if not PAIR.is_valid(token):
        # 先 accept 再 close，客户端才能拿到 4401 这个业务码（未 accept 直接断会变成 HTTP 403）
        await ws.accept()
        await ws.close(code=4401, reason="pair token invalid")
        LOGGER.warning("手机配对失败：令牌 %r 已失效（来源 %s）", token, ws.client)
        return

    await ws.accept()
    STATE.set_phone(ws)
    LOGGER.info("手机已配对：%s", ws.client)

    try:
        await ws.send_text(json.dumps({"type": "paired", "status": STATE.status()},
                                      ensure_ascii=False))
        await STATE.broadcast({"event": "PHONE_PAIRED",
                               "payload": {"client": str(ws.client),
                                           "lan_ip": STATE.lan_ip,
                                           "port": HTTP_PORT}})
        await STATE.preview_text({"type": "PHONE_PAIRED",
                                  "client": str(ws.client),
                                  "lan_ip": STATE.lan_ip,
                                  "port": HTTP_PORT})

        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            data = msg.get("bytes")
            if data is not None:
                # ★ 核心：直接透传，主循环里绝不碰 OpenCV
                await STATE.push_frame(data)
                continue

            text = msg.get("text")
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            cmd = payload.get("cmd") or payload.get("type")

            if cmd in ("hello", "pair"):
                STATE.device = {
                    "model": payload.get("device", "android"),
                    "label": payload.get("label", ""),
                    "width": payload.get("width"), "height": payload.get("height"),
                    "torch": payload.get("torch", False),
                    "native": True,
                }
                await STATE.broadcast({"event": "HANDSHAKE", "payload": STATE.device})
                await ws.send_text(json.dumps({"type": "ack", "device": STATE.device},
                                              ensure_ascii=False))
            elif cmd == "start":
                await ws.send_text(json.dumps(await _cmd_start(payload), ensure_ascii=False))
            elif cmd == "pause":
                STATE.mode = "idle"
                await STATE.broadcast({"event": "CAPTURE_PAUSE", "payload": {}})
                await ws.send_text(json.dumps({"type": "paused"}, ensure_ascii=False))
            elif cmd in ("finish", "stop_build"):
                await ws.send_text(json.dumps(await _cmd_finish(payload), ensure_ascii=False))
            elif cmd == "ping":
                await ws.send_text(json.dumps({"type": "pong", "t": time.time()}))

    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        LOGGER.exception("手机通道异常")
    finally:
        STATE.set_phone(None)
        await STATE.preview_text({"type": "PHONE_DISCONNECTED"})
        await STATE.broadcast({"event": "PHONE_DISCONNECTED", "payload": {}})
        LOGGER.info("手机已断开：%s", ws.client)


# ---------------------------------------------------------------- WebSocket · PC 实时取景
@app.websocket("/ws/pc_preview")
async def ws_pc_preview(ws: WebSocket) -> None:
    """PC 工作台取景通道：收二进制 JPEG 帧 + 双向控制命令。"""
    await ws.accept()
    await STATE.register_preview(ws)
    try:
        await ws.send_text(json.dumps({
            "type": "hello",
            "phone_paired": STATE.phone_paired,
            "fps": STATE.preview_fps,
            "status": STATE.status(),
        }, ensure_ascii=False))

        while True:
            text = await ws.receive_text()
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            cmd = payload.get("cmd") or payload.get("type")

            if cmd == "start":
                reply = await _cmd_start(payload)
                await STATE.send_phone_text({"cmd": "start",
                                             "target": reply.get("target", 65)})
                await ws.send_text(json.dumps(reply, ensure_ascii=False))
            elif cmd == "stop_build":
                await STATE.send_phone_text({"cmd": "stop_build"})
                reply = await _cmd_finish(payload)
                await ws.send_text(json.dumps(reply, ensure_ascii=False))
            elif cmd == "pause":
                STATE.mode = "idle"
                await STATE.send_phone_text({"cmd": "pause"})
                await ws.send_text(json.dumps({"type": "paused"}, ensure_ascii=False))
            elif cmd == "ping":
                await ws.send_text(json.dumps({"type": "pong", "fps": STATE.preview_fps,
                                               "phone_paired": STATE.phone_paired},
                                              ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        await STATE.unregister_preview(ws)


# ---------------------------------------------------------------- 静态站点
@app.get("/")
def root():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/capture")
def capture_page():
    return FileResponse(WEB_DIR / "capture.html")


@app.get("/pair")
def pair_page():
    """手机扫码落地页：原生 App / 网页版二选一（纯 HTTP，不会弹证书警告）。"""
    page = WEB_DIR / "pair.html"
    if not page.exists():
        return JSONResponse({"error": "pair.html 缺失", "path": str(page)}, status_code=404)
    return FileResponse(page, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@app.get("/qr")
def qr_only():
    url = f"https://{STATE.lan_ip}:{STATE.https_port}/capture"
    return JSONResponse({"url": url, "qr": qr_png_base64(url)})


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


# ---------------------------------------------------------------------------
# 启动器：两个监听各一个线程
# ---------------------------------------------------------------------------
def serve(http_port: int = HTTP_PORT, https_port: int = HTTPS_PORT, cert: bool = True) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
                        datefmt="%H:%M:%S")

    # 8000 必须绑 0.0.0.0：手机要用 http://<LAN_IP>:8000/pair 打开引导页、
    # 下 APK、连 /ws/phone。对局域网暴露的范围由 lan_guard 中间件白名单收口。
    cfg_http = uvicorn.Config(app, host="0.0.0.0", port=http_port, log_level="warning",
                              access_log=False)
    server_http = uvicorn.Server(cfg_http)

    servers = [(server_http, "HTTP", http_port)]
    if cert:
        try:
            cert_path, key_path = ensure_cert()
            cfg_https = uvicorn.Config(
                app, host="0.0.0.0", port=https_port, log_level="warning", access_log=False,
                ssl_certfile=str(cert_path), ssl_keyfile=str(key_path),
            )
            servers.append((uvicorn.Server(cfg_https), "HTTPS", https_port))
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("HTTPS 启动失败（手机扫码不可用）：%s", exc)

    def run_one(server, label: str, port: int) -> None:
        try:
            LOGGER.info("%s 服务监听 %d", label, port)
            server.run()
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("%s 服务异常：%s", label, exc)

    threads = []
    for server, label, port in servers[1:]:
        t = threading.Thread(target=run_one, args=(server, label, port), daemon=True,
                             name=f"uvicorn-{label}")
        t.start()
        threads.append(t)

    LOGGER.info("HTTP 服务监听 %d（本机桌面端）", http_port)
    servers[0][0].run()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Spatial Studio 3D 后台服务")
    ap.add_argument("--http-port", type=int, default=HTTP_PORT)
    ap.add_argument("--https-port", type=int, default=HTTPS_PORT)
    ap.add_argument("--no-https", action="store_true")
    args = ap.parse_args()
    serve(args.http_port, args.https_port, cert=not args.no_https)
