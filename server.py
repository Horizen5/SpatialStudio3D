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
        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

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
        return bool(self._capture_ws)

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
    LOGGER.info("局域网地址 %s，手机端 %s", STATE.lan_ip, STATE.status()["capture_url"])
    try:
        threading.Thread(target=ensure_firewall, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass
    yield


app = FastAPI(title="Spatial Studio 3D", version="1.0.0", lifespan=lifespan)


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


# ---------------------------------------------------------------- 静态站点
@app.get("/")
def root():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/capture")
def capture_page():
    return FileResponse(WEB_DIR / "capture.html")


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

    cfg_http = uvicorn.Config(app, host="127.0.0.1", port=http_port, log_level="warning",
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
