#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · Windows 11 右键菜单注册
=============================================

全部写在 ``HKCU\\Software\\Classes`` 下，**不需要管理员权限、不弹 UAC**：

* ``.mp4`` → “使用 Spatial Studio 3D 重建房间”
* ``.sog`` / ``.ply`` → “使用 Spatial Studio 3D 预览”

卸载用 ``--unregister``（幂等，重复执行无副作用）。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
APP_NAME = "Spatial Studio 3D"
ICON = PROJECT_ROOT / "assets" / "app.ico"


def launch_command() -> str:
    """返回写进注册表的命令行模板（%1 是系统替换的文件路径）。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" "%1"'
    # 若已打包出 exe，优先指向它：右键时不再依赖 pythonw 与源码目录是否还在。
    built = PROJECT_ROOT / "SpatialStudio3D.exe"
    if built.exists():
        return f'"{built}" "%1"'
    # 开发态：优先用 pythonw.exe，避免点右键时闪一个黑框
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    runner = pyw if pyw.exists() else exe
    return f'"{runner}" "{PROJECT_ROOT / "desktop_app.py"}" "%1"'


# ---------------------------------------------------------------------------
# 注册表操作
# ---------------------------------------------------------------------------
def _set(key, name: str, value: str) -> None:
    import winreg

    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def register(icon: Path = ICON) -> int:
    if os.name != "nt":
        print("仅支持 Windows")
        return 1
    import winreg

    cmd = launch_command()
    icon_ref = f'"{icon}",0' if icon.exists() else f'"{sys.executable}",0'

    targets = [
        # (扩展名, 菜单键名, 显示文字)
        (".mp4", "SpatialStudio3DRebuild", "使用 Spatial Studio 3D 重建房间"),
        (".sog", "SpatialStudio3DPreview", "使用 Spatial Studio 3D 预览"),
        (".ply", "SpatialStudio3DPreview", "使用 Spatial Studio 3D 预览"),
    ]

    for ext, key_name, label in targets:
        base = rf"Software\Classes\SystemFileAssociations\{ext}\shell\{key_name}"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, base, 0, winreg.KEY_WRITE) as key:
            _set(key, "MUIVerb", label)
            _set(key, "Icon", icon_ref)
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, base + r"\command", 0,
                                winreg.KEY_WRITE) as key:
            _set(key, "", cmd)
        print(f"  ✅ {ext:<5} {label}")

    # 让 .sog 在资源管理器里显示成"有主"的文件类型（可选但更好看）
    for ext in (".sog", ".ply"):
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                rf"Software\Classes\{ext}\OpenWithProgids", 0, winreg.KEY_WRITE,
            ) as key:
                winreg.SetValueEx(key, "SpatialStudio3D.Model", 0, winreg.REG_NONE, b"")
        except OSError:
            pass

    print("\n右键菜单注册完成（HKCU，无需管理员权限）")
    print(f"  命令：{cmd}")
    return 0


def unregister() -> int:
    if os.name != "nt":
        return 1
    import winreg

    for ext in (".mp4", ".sog", ".ply"):
        for key_name in ("SpatialStudio3DRebuild", "SpatialStudio3DPreview"):
            path = rf"Software\Classes\SystemFileAssociations\{ext}\shell\{key_name}"
            _delete_tree(winreg.HKEY_CURRENT_USER, path)
    print("右键菜单已移除")
    return 0


def _delete_tree(root, path: str) -> None:
    import winreg

    def _recurse(sub: str) -> None:
        try:
            with winreg.OpenKey(root, sub, 0, winreg.KEY_READ) as key:
                children = []
                i = 0
                while True:
                    try:
                        children.append(winreg.EnumKey(key, i))
                        i += 1
                    except OSError:
                        break
            for child in children:
                _recurse(sub + "\\" + child)
            winreg.DeleteKey(root, sub)
        except FileNotFoundError:
            pass

    _recurse(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Spatial Studio 3D 右键菜单")
    ap.add_argument("--unregister", action="store_true", help="移除右键菜单")
    args = ap.parse_args()
    return unregister() if args.unregister else register()


if __name__ == "__main__":
    raise SystemExit(main())
