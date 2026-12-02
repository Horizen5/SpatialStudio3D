#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 原生桌面客户端
====================================

彻底没有黑框、没有 `.bat`、没有命令行闪烁。三件事：

1. **图标**：Pillow 现画一个极简 3D 立方体（等轴测三面 + 冷色渐变），存 ``assets/app.ico``；
2. **窗口**：``pywebview`` 起一个原生 WebView2 窗口，加载 ``http://127.0.0.1:8000``。
   后台的 ``server.py`` 跑在守护线程里，stdout/stderr 全部丢弃，不弹控制台；
3. **托盘**：``pystray`` 常驻右下角。点右上角 × 默认**收进托盘**而不是退出——
   因为关窗时很可能正在跑显卡训练，误关一次要重来两小时。

命令行路由
----------
    SpatialStudio3D.exe                      正常启动
    SpatialStudio3D.exe --minimized          开机自启：只进托盘，不弹窗
    SpatialStudio3D.exe D:\\room.mp4         启动并自动开始重建
    SpatialStudio3D.exe D:\\room.sog         启动并直接载入预览
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
ASSETS_DIR = PROJECT_ROOT / "assets"
APP_ICON = ASSETS_DIR / "app.ico"
APP_NAME = "Spatial Studio 3D"
HTTP_PORT = int(os.environ.get("SS3D_HTTP_PORT", "8000"))
BASE_URL = f"http://127.0.0.1:{HTTP_PORT}"

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "SpatialStudio3D"


# ---------------------------------------------------------------------------
# 图标
# ---------------------------------------------------------------------------
def make_icon(path: Path = APP_ICON, size: int = 256) -> Path:
    """画一个等轴测立方体：顶面最亮、左面中间调、右面最暗，外加柔和描边。"""
    if path.exists():
        return path
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    s = size
    cx, cy = s / 2, s / 2
    r = s * 0.36                      # 外接半径
    # 六边形顶点（等轴测立方体轮廓）
    import math

    top = (cx, cy - r)
    upper_right = (cx + r * 0.866, cy - r * 0.5)
    lower_right = (cx + r * 0.866, cy + r * 0.5)
    bottom = (cx, cy + r)
    lower_left = (cx - r * 0.866, cy + r * 0.5)
    upper_left = (cx - r * 0.866, cy - r * 0.5)
    center = (cx, cy)

    d.polygon([top, upper_right, center, upper_left], fill=(152, 197, 255, 255))      # 顶面
    d.polygon([upper_left, center, bottom, lower_left], fill=(88, 132, 214, 255))      # 左面
    d.polygon([upper_right, lower_right, bottom, center], fill=(52, 86, 156, 255))     # 右面
    d.line([top, upper_right, center, upper_left, top], fill=(232, 242, 255, 235), width=max(2, s // 64))
    d.line([upper_left, bottom, lower_right], fill=(200, 218, 245, 200), width=max(2, s // 80))

    img.save(path, format="ICO",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return path


def load_pil_image(path: Path):
    from PIL import Image

    return Image.open(path).convert("RGBA")


# ---------------------------------------------------------------------------
# 后台服务
# ---------------------------------------------------------------------------
def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def wait_http(url: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status < 500:
                    return True
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(0.35)
    return False


def ensure_std_streams() -> None:
    """补齐 stdout/stderr。

    用 pythonw.exe 启动（无控制台）时 ``sys.stdout`` / ``sys.stderr`` 都是 ``None``，
    uvicorn 的 ``logging.StreamHandler`` 往空流写会直接抛 ``AttributeError``，
    整个服务线程静默死掉，表现就是托盘图标在但工作台永远打不开。
    这里先把两个流指向 devnull，保证任何启动方式都不会因为日志而崩。
    """
    global _DEVNULL_STREAM
    if sys.stdout is not None and sys.stderr is not None:
        return
    if _DEVNULL_STREAM is None:
        _DEVNULL_STREAM = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = _DEVNULL_STREAM
    if sys.stderr is None:
        sys.stderr = _DEVNULL_STREAM


def start_server_thread() -> None:
    """在守护线程里跑 uvicorn；把 stdout/stderr 接到 devnull，避免任何控制台输出。"""
    if port_open(HTTP_PORT):
        print(f"[desktop] 端口 {HTTP_PORT} 已在监听，复用现有服务")
        return

    devnull = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = devnull
    sys.stderr = devnull

    import server as ss3d_server

    def runner() -> None:
        try:
            ss3d_server.serve()
        except Exception:  # noqa: BLE001
            pass

    t = threading.Thread(target=runner, name="ss3d-server", daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# 单实例
# ---------------------------------------------------------------------------
_SINGLETON_SOCKET: Optional[socket.socket] = None
_DEVNULL_STREAM = None
SINGLETON_PORT = 8756


def acquire_single_instance() -> bool:
    """用本地端口当互斥锁：拿到 True 表示我是第一个实例。"""
    global _SINGLETON_SOCKET
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", SINGLETON_PORT))
        s.listen(1)
        _SINGLETON_SOCKET = s
        return True
    except OSError:
        s.close()
        return False


def notify_running_instance(arg: str = "") -> None:
    """把启动参数（文件路径）递给已存在的实例，让它去处理。"""
    try:
        with socket.create_connection(("127.0.0.1", SINGLETON_PORT), timeout=1.0) as c:
            c.sendall(arg.encode("utf-8")[:2048])
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 自启注册表
# ---------------------------------------------------------------------------
def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return bool(value)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_autostart(enable: bool) -> bool:
    if os.name != "nt":
        return False
    import winreg

    target = sys.executable
    if getattr(sys, "frozen", False):
        cmd = f'"{target}" --minimized'
    else:
        script = Path(__file__).resolve()
        cmd = f'"{target}" "{script}" --minimized'

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 主应用
# ---------------------------------------------------------------------------
class DesktopApp:
    def __init__(self, open_file: Optional[Path] = None, minimized: bool = False,
                 no_server: bool = False) -> None:
        self.icon_path = make_icon()
        self.open_file = open_file
        self.minimized = minimized
        self.no_server = no_server
        self.window = None
        self.tray = None
        self._quitting = False

    # -------------------------------------------------- 托盘
    def _build_tray_menu(self):
        import pystray

        return pystray.Menu(
            pystray.MenuItem("打开工作台", lambda: self.show_window(), default=True),
            pystray.MenuItem("显示手机扫码", lambda: self.show_window(query="?qr=1")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "开机静默自启",
                lambda: set_autostart(not autostart_enabled()),
                checked=lambda _item: autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("彻底退出", lambda: self.quit()),
        )

    def start_tray(self) -> None:
        import pystray

        image = load_pil_image(self.icon_path)
        self.tray = pystray.Icon("SpatialStudio3D", image, APP_NAME, self._build_tray_menu())
        threading.Thread(target=self.tray.run, name="tray", daemon=True).start()

    def refresh_tray_menu(self) -> None:
        if self.tray:
            try:
                self.tray.update_menu()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------- 窗口
    def create_window(self, hidden: bool = False):
        import webview

        url = BASE_URL + "/"
        if self.open_file:
            url += f"?open={urllib.parse.quote(str(self.open_file))}"

        window = webview.create_window(
            APP_NAME, url,
            width=1280, height=820, min_size=(1024, 680),
            background_color="#F5F6F8",
            text_select=False,
            hidden=hidden,
        )
        window.events.closing += self._on_closing
        self.window = window
        return window

    def _on_closing(self):
        """点 × 不退出，收进托盘。"""
        if self._quitting:
            return True
        try:
            self.window.hide()
        except Exception:  # noqa: BLE001
            pass
        self.refresh_tray_menu()
        return False  # 阻止真正关闭

    def show_window(self, query: str = "") -> None:
        if self.window is None:
            return
        try:
            if query:
                self.window.load_url(BASE_URL + "/" + query)
            self.window.show()
            self.window.restore()
        except Exception:  # noqa: BLE001
            pass

    def quit(self) -> None:
        self._quitting = True
        try:
            if self.tray:
                self.tray.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.window:
                self.window.destroy()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    # -------------------------------------------------- 启动
    def run(self) -> int:
        # 服务先起，窗口后开：避免首屏白屏
        if not self.no_server:
            start_server_thread()
        if not wait_http(f"{BASE_URL}/api/health", timeout=40):
            # 服务没起来也要给用户一个可读的反馈，而不是静默什么都不发生
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    0, "后台服务启动失败。请检查端口 8000 是否被占用，或查看 logs/server.log。",
                    APP_NAME, 0x10,
                )
            except Exception:  # noqa: BLE001
                pass
            return 1

        self.start_tray()

        import webview

        # --minimized（开机自启）也要把窗口对象建出来，只是初始不显示。
        # 否则 self.window 恒为 None，托盘「打开工作台」/「显示手机扫码」全部失效。
        self.create_window(hidden=self.minimized)
        try:
            webview.start(debug=False, private_mode=False)
        finally:
            self._quitting = True
        return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("file", nargs="?", default=None, help=".mp4 / .sog / .ply")
    ap.add_argument("--minimized", action="store_true", help="只进托盘")
    ap.add_argument("--no-server", action="store_true", help="不自启后台服务（调试用）")
    args, _unknown = ap.parse_known_args(argv)
    return args


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    ensure_std_streams()
    make_icon()

    open_file = Path(args.file).resolve() if args.file else None
    if open_file and not open_file.exists():
        open_file = None

    if not acquire_single_instance():
        # 已有实例在跑：把文件路径递过去，自己退出
        notify_running_instance(str(open_file) if open_file else "")
        return 0

    app = DesktopApp(open_file=open_file, minimized=args.minimized, no_server=args.no_server)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
