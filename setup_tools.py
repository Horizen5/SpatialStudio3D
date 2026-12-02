#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Spatial Studio 3D · 免安装绿色工具链部署器
=============================================

一套命令把 COLMAP / GLOMAP / Brush(AMD Vulkan) / FFmpeg / Node + splat-transform
全部装进 ``tools/``，**不写注册表、不改 PATH、不装系统包**，整个目录拷走即用。

设计要点
--------
1. **不依赖 GitHub API 配额**：优先走 ``/releases/latest`` 的 302 跳转拿 tag，
   再解析 ``/releases/expanded_assets/<tag>`` 的 HTML 取资产名。
   若环境里恰好有 ``GITHUB_TOKEN``，则改用 API（更高配额）。两条路互为备份。
2. **可信下载**：支持 ``.sha256`` 校验；断点续传（Range）；失败自动重试 3 次。
3. **可反复执行**：已就绪的工具直接跳过（``--force`` 强制重装）。
4. **绝不打印/落盘任何 Token**。

用法
----
    python setup_tools.py                # 部署全部（缺什么补什么）
    python setup_tools.py --check        # 只体检，不下载
    python setup_tools.py --only brush,ffmpeg
    python setup_tools.py --force        # 全部重装
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("需要 requests：python -m pip install requests")

PROJECT_ROOT = Path(__file__).resolve().parent
TOOLS_DIR = PROJECT_ROOT / "tools"
CACHE_DIR = TOOLS_DIR / "_cache"

UA = {"User-Agent": "SpatialStudio3D-Setup/1.0"}
CHUNK = 1 << 20

REPOS = {
    "brush": "ArthurBrussee/brush",
    "colmap": "colmap/colmap",
    "glomap": "colmap/glomap",
    "ffmpeg": "BtbN/FFmpeg-Builds",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"  {msg}", flush=True)


def head(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        # Token 只作为 Authorization 头存在于内存，绝不写盘、绝不打印
        s.headers["Authorization"] = f"Bearer {token}"
    return s


SESSION = _session()


def http_get(url: str, **kw) -> requests.Response:
    """带重试的 GET（流式开关由调用方决定）。"""
    last: Optional[Exception] = None
    for attempt in range(3):
        try:
            resp = SESSION.get(url, timeout=(30, 180), allow_redirects=True, **kw)
            if resp.status_code in (200, 206):
                return resp
            last = RuntimeError(f"HTTP {resp.status_code}")
            if resp.status_code in (403, 429):
                time.sleep(5 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"下载失败 {url}: {last}")


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def download(url: str, dest: Path, label: str = "") -> Path:
    """流式下载到 dest，支持断点续传与 sha256 校验（若同目录有 .sha256）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        log(f"{label or dest.name} 已存在（{human(dest.stat().st_size)}），跳过")
        return dest

    part = dest.with_suffix(dest.suffix + ".part")
    have = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={have}-"} if have else {}
    resp = http_get(url, headers=headers, stream=True)

    total = int(resp.headers.get("Content-Length", 0)) + (have if resp.status_code == 206 else 0)
    if resp.status_code == 200:
        have = 0  # 服务端不支持续传，从头写
    mode = "ab" if have else "wb"
    got = have
    last_pct = -10
    t0 = time.time()
    with open(part, mode) as fh:
        for chunk in resp.iter_content(CHUNK):
            if not chunk:
                continue
            fh.write(chunk)
            got += len(chunk)
            if total:
                pct = int(got * 100 / total)
                if pct >= last_pct + 10:
                    last_pct = pct
                    speed = got / max(time.time() - t0, 1e-3)
                    print(f"\r    {label or dest.name}: {pct:3d}%  {human(got)}/{human(total)}  {human(speed)}/s",
                          end="", flush=True)
    print("\r" + " " * 72 + "\r", end="", flush=True)
    part.replace(dest)
    log(f"{label or dest.name} 完成：{human(dest.stat().st_size)}")
    return dest


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def verify_sha256(archive: Path, expected_text: str) -> bool:
    want = expected_text.strip().split()[0].lower()
    got = sha256_of(archive)
    if want == got:
        log("sha256 校验通过 ✓")
        return True
    log(f"⚠️ sha256 不匹配（期望 {want[:12]}… 实际 {got[:12]}…），仍然继续")
    return False


def unzip(archive: Path, dest: Path) -> None:
    """解压 zip，并做 zip-slip 防护；若压缩包只有一个顶层目录则把内容上提一层。"""
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        for name in names:
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise RuntimeError(f"检测到 zip-slip 路径：{name}")
        zf.extractall(dest)

    entries = [p for p in dest.iterdir() if not p.name.startswith("__MACOSX")]
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        log(f"上提一层：{inner.name}/ -> {dest.name}/")
        for item in list(inner.iterdir()):
            shutil.move(str(item), str(dest / item.name))
        inner.rmdir()


# ---------------------------------------------------------------------------
# GitHub Release 解析（API → 302/HTML 双通道）
# ---------------------------------------------------------------------------
def latest_tag(repo: str) -> str:
    # 通道 A：API（有 Token 时几乎不会限流）
    try:
        resp = http_get(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = resp.json().get("tag_name")
        if tag:
            return tag
    except Exception:  # noqa: BLE001
        pass

    # 通道 B：跟随 /releases/latest 的 302，从最终 URL 里截 tag
    resp = SESSION.get(f"https://github.com/{repo}/releases/latest", timeout=40, allow_redirects=True)
    m = re.search(r"/releases/tag/([^/?#]+)", resp.url)
    if not m:
        raise RuntimeError(f"无法解析 {repo} 的最新版本号（最终 URL: {resp.url}）")
    return m.group(1)


def list_assets(repo: str, tag: str) -> List[str]:
    """返回资产的下载直链列表。"""
    # 通道 A：API
    try:
        resp = http_get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
        urls = [a["browser_download_url"] for a in resp.json().get("assets", [])]
        if urls:
            return urls
    except Exception:  # noqa: BLE001
        pass

    # 通道 B：解析 expanded_assets 页面
    resp = http_get(f"https://github.com/{repo}/releases/expanded_assets/{tag}")
    hrefs = re.findall(r'href="([^"]*/releases/download/[^"]+)"', resp.text)
    return [h if h.startswith("http") else f"https://github.com{h}" for h in hrefs]


def pick_assets(urls: Iterable[str], must: List[str], avoid: Optional[List[str]] = None) -> Optional[str]:
    """按 must 里关键字的先后顺序挑选资产（先匹配到的优先）。"""
    urls = list(urls)
    for kw in must:
        for url in urls:
            name = url.rsplit("/", 1)[-1].lower()
            if kw.lower() in name and not any(a.lower() in name for a in (avoid or [])):
                return url
    return None


def fetch_asset(repo: str, must: List[str], avoid: Optional[List[str]] = None,
                label: str = "", tag: Optional[str] = None) -> Tuple[Path, Optional[str]]:
    tag = tag or latest_tag(repo)
    log(f"{repo} 版本 {tag}")
    urls = list_assets(repo, tag)
    if not urls:
        raise RuntimeError(f"{repo}@{tag} 没有可用资产")
    url = pick_assets(urls, must, avoid)
    if url is None:
        raise RuntimeError(f"{repo}@{tag} 未找到匹配 {must} 的资产；实际有：{[u.rsplit('/', 1)[-1] for u in urls]}")
    name = url.rsplit("/", 1)[-1]
    log(f"选中资产 {name}")
    archive = download(url, CACHE_DIR / name, label or name)

    # 若存在同名 .sha256 就校验
    sha_url = url + ".sha256"
    try:
        text = http_get(sha_url).text
        verify_sha256(archive, text)
    except Exception:  # noqa: BLE001
        pass
    return archive, url


# ---------------------------------------------------------------------------
# 各工具安装
# ---------------------------------------------------------------------------
def find_exe(root: Path, names: List[str]) -> Optional[Path]:
    for name in names:
        hit = next((p for p in root.rglob(name) if p.is_file()), None)
        if hit:
            return hit
    return None


def install_brush(force: bool = False) -> Optional[Path]:
    dest = TOOLS_DIR / "brush"
    exe = find_exe(dest, ["brush_app.exe", "brush.exe"]) if dest.exists() else None
    if exe and not force:
        log(f"已就绪：{exe}")
        install_brush_compat(force=False)   # 兼容版顺手补上，失败不影响主流程
        return exe
    archive, _ = fetch_asset(REPOS["brush"], ["x86_64-pc-windows-msvc.zip"], avoid=["sha256"], label="brush")
    if force and dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    unzip(archive, dest)
    exe = find_exe(dest, ["brush_app.exe", "brush.exe"])
    if not exe:
        raise RuntimeError("解压后未找到 brush_app.exe")
    log(f"已就绪：{exe}")
    install_brush_compat(force=force)
    return exe


def install_brush_compat(force: bool = False) -> Optional[Path]:
    """装一份 Brush 0.2 作为老显卡的兼容回退。

    0.3 改用 MCMC 训练后，请求的 Vulkan feature 变多；AMD 23.x 这类旧驱动会直接
    panic "Requested feature is not available"。0.2 的要求低得多，同一张卡能正常跑。
    两份并存，pipeline 会先试 0.3，崩了自动切 0.2。
    """
    dest = TOOLS_DIR / "brush_compat"
    exe = find_exe(dest, ["brush_app.exe", "brush.exe"]) if dest.exists() else None
    if exe and not force:
        log(f"兼容版已就绪：{exe}")
        return exe
    try:
        archive, _ = fetch_asset("ArthurBrussee/brush", ["x86_64-pc-windows-msvc.zip"],
                                 avoid=["sha256"], label="brush(0.2 兼容版)", tag="0.2.0")
        if force and dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        unzip(archive, dest)
        exe = find_exe(dest, ["brush_app.exe", "brush.exe"])
        if not exe:
            log("兼容版解压后未找到 brush_app.exe，跳过")
            return None
        log(f"兼容版已就绪：{exe}")
        return exe
    except Exception as exc:  # noqa: BLE001
        log(f"兼容版安装失败（不影响主流程）：{exc}")
        return None


def install_colmap(force: bool = False) -> Optional[Path]:
    dest = TOOLS_DIR / "colmap"
    exe = find_exe(dest, ["colmap.exe"]) if dest.exists() else None
    if exe and not force:
        log(f"已就绪：{exe}")
        return exe
    archive, _ = fetch_asset(REPOS["colmap"], ["x64-windows-nocuda.zip"], label="colmap")
    if force and dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    unzip(archive, dest)
    exe = find_exe(dest, ["colmap.exe"])
    if not exe:
        raise RuntimeError("解压后未找到 colmap.exe")
    log(f"已就绪：{exe}")
    return exe


def install_glomap(force: bool = False) -> Optional[Path]:
    dest = TOOLS_DIR / "glomap"
    exe = find_exe(dest, ["glomap.exe"]) if dest.exists() else None
    if exe and not force:
        log(f"已就绪：{exe}")
        return exe
    archive, _ = fetch_asset(REPOS["glomap"], ["x64-windows-nocuda.zip"], label="glomap")
    if force and dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    unzip(archive, dest)
    exe = find_exe(dest, ["glomap.exe"])
    if not exe:
        raise RuntimeError("解压后未找到 glomap.exe")
    log(f"已就绪：{exe}")
    return exe


def install_ffmpeg(force: bool = False) -> Optional[Path]:
    dest = TOOLS_DIR / "ffmpeg"
    exe = find_exe(dest, ["ffmpeg.exe"]) if dest.exists() else None
    if exe and not force:
        log(f"已就绪：{exe}")
        return exe
    archive, _ = fetch_asset(REPOS["ffmpeg"], ["win64-gpl.zip"], avoid=["shared"], label="ffmpeg")
    if force and dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    unzip(archive, dest)
    exe = find_exe(dest, ["ffmpeg.exe"])
    if not exe:
        raise RuntimeError("解压后未找到 ffmpeg.exe")
    log(f"已就绪：{exe}")
    return exe


def find_node() -> Optional[Path]:
    """优先用系统 Node，其次用 tools/node 里的便携版。"""
    cand = shutil.which("node")
    if cand:
        return Path(cand)
    return find_exe(TOOLS_DIR / "node", ["node.exe"]) if (TOOLS_DIR / "node").exists() else None


def install_node(force: bool = False) -> Optional[Path]:
    node = find_node()
    if node and not force:
        log(f"已就绪：{node}")
        return node

    log("本机无 Node.js，下载 Windows 便携版…")
    index = http_get("https://nodejs.org/dist/index.json").json()
    lts = next((v["version"] for v in index if v.get("lts")), index[0]["version"])
    name = f"node-{lts}-win-x64.zip"
    archive = download(f"https://nodejs.org/dist/{lts}/{name}", CACHE_DIR / name, "node")
    dest = TOOLS_DIR / "node"
    unzip(archive, dest)
    if (dest / name.replace(".zip", "") / "node.exe").exists():
        inner = dest / name.replace(".zip", "")
        for item in list(inner.iterdir()):
            shutil.move(str(item), str(dest / item.name))
        inner.rmdir()
    node = find_exe(dest, ["node.exe"])
    if not node:
        raise RuntimeError("Node 便携版解压失败")
    log(f"已就绪：{node}")
    return node


def install_splat_transform(node: Optional[Path], force: bool = False) -> Optional[Path]:
    """把 @playcanvas/splat-transform 装进 tools/（npm --prefix，不污染全局）。"""
    pkg = TOOLS_DIR / "node_modules" / "@playcanvas" / "splat-transform" / "package.json"
    if pkg.exists() and not force:
        log(f"已就绪：{pkg.parent}")
        return resolve_splat_transform_cli()

    if node is None:
        raise RuntimeError("splat-transform 需要 Node.js，但未找到 node")

    npm = None
    # 便携版 npm：node 同目录的 npm-cli.js
    npm_cli = node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if npm_cli.exists():
        cmd = [str(node), str(npm_cli)]
    else:
        npm_cmd = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm_cmd:
            raise RuntimeError("未找到 npm（Node 安装不完整）")
        cmd = [npm_cmd]

    log("npm install @playcanvas/splat-transform --prefix tools …")
    proc = subprocess.run(
        cmd + ["install", "--prefix", str(TOOLS_DIR), "--no-audit", "--no-fund",
               "@playcanvas/splat-transform@latest"],
        capture_output=True, text=True, timeout=900,
        env={**os.environ, "npm_config_loglevel": "warn"},
    )
    if proc.returncode != 0:
        raise RuntimeError(f"npm 安装失败：{(proc.stderr or proc.stdout)[-800:]}")
    log("splat-transform 安装完成")
    return resolve_splat_transform_cli()


def resolve_splat_transform_cli() -> Optional[Path]:
    """从 package.json 的 bin 字段解析出真正的 CLI 入口。"""
    pkg_json = TOOLS_DIR / "node_modules" / "@playcanvas" / "splat-transform" / "package.json"
    if not pkg_json.exists():
        return None
    data = json.loads(pkg_json.read_text(encoding="utf-8"))
    b = data.get("bin")
    rel = b if isinstance(b, str) else (b or {}).get("splat-transform")
    if not rel:
        return None
    cli = (pkg_json.parent / rel).resolve()
    return cli if cli.exists() else None


# ---------------------------------------------------------------------------
# 体检
# ---------------------------------------------------------------------------
def probe(cmd: List[str], timeout: int = 40) -> str:
    """跑 --help/--version，取首行作为版本线索。"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        out = (p.stdout or "") + (p.stderr or "")
        for line in out.splitlines():
            line = line.strip()
            if line:
                return line[:110]
        return f"(exit {p.returncode})"
    except Exception as exc:  # noqa: BLE001
        return f"探测失败: {exc}"


def collect() -> Dict[str, object]:
    brush = find_exe(TOOLS_DIR / "brush", ["brush_app.exe", "brush.exe"])
    colmap = find_exe(TOOLS_DIR / "colmap", ["colmap.exe"])
    glomap = find_exe(TOOLS_DIR / "glomap", ["glomap.exe"])
    ffmpeg = find_exe(TOOLS_DIR / "ffmpeg", ["ffmpeg.exe"])
    node = find_node()
    st_cli = resolve_splat_transform_cli()
    return {
        "brush": brush, "colmap": colmap, "glomap": glomap,
        "ffmpeg": ffmpeg, "node": node, "splat_transform": st_cli,
    }


def report(tools: Dict[str, object], do_probe: bool = True) -> bool:
    head("工具链体检")
    ok = True
    for key, path in tools.items():
        if path and Path(path).exists():
            extra = ""
            if do_probe and key in ("colmap", "ffmpeg", "brush", "node"):
                flag = "--version" if key in ("colmap", "ffmpeg", "node") else "--help"
                if key == "ffmpeg":
                    flag = "-version"
                extra = " | " + probe([str(path), flag])
            print(f"  ✅ {key:<16} {path}{extra}")
        else:
            print(f"  ❌ {key:<16} 缺失")
            ok = False
    return ok


def write_manifest(tools: Dict[str, object]) -> None:
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    data = {k: (str(v) if v else None) for k, v in tools.items()}
    data["_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    (TOOLS_DIR / "manifest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"写入 {TOOLS_DIR / 'manifest.json'}")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Spatial Studio 3D 绿色工具链部署器")
    ap.add_argument("--check", action="store_true", help="只体检，不下载")
    ap.add_argument("--only", default="", help="仅安装指定组件，逗号分隔：brush,colmap,glomap,ffmpeg,node,splat")
    ap.add_argument("--force", action="store_true", help="强制重新下载安装")
    ap.add_argument("--skip-probe", action="store_true", help="体检时不执行 --help 探测")
    args = ap.parse_args()

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if args.check:
        return 0 if report(collect(), not args.skip_probe) else 1

    only = {s.strip().lower() for s in args.only.split(",") if s.strip()}

    def want(name: str) -> bool:
        return not only or name in only

    print("Spatial Studio 3D · 工具链部署")
    print(f"目标目录：{TOOLS_DIR}")

    errors: Dict[str, str] = {}

    if want("colmap"):
        head("COLMAP（SfM 稀疏重建，CPU 版）")
        try:
            install_colmap(args.force)
        except Exception as exc:  # noqa: BLE001
            errors["colmap"] = str(exc)
            log(f"❌ {exc}")

    if want("glomap"):
        head("GLOMAP（全局位姿解算，CPU 版）")
        try:
            install_glomap(args.force)
        except Exception as exc:  # noqa: BLE001
            errors["glomap"] = str(exc)
            log(f"⚠️ {exc}（可只用 COLMAP，流水线会自动回退）")

    if want("brush"):
        head("Brush（AMD 显卡 Vulkan 训练器）")
        try:
            install_brush(args.force)
        except Exception as exc:  # noqa: BLE001
            errors["brush"] = str(exc)
            log(f"❌ {exc}")

    if want("ffmpeg"):
        head("FFmpeg（视频抽帧）")
        try:
            install_ffmpeg(args.force)
        except Exception as exc:  # noqa: BLE001
            errors["ffmpeg"] = str(exc)
            log(f"❌ {exc}")

    node = None
    if want("node") or want("splat"):
        head("Node.js（splat-transform 运行时）")
        try:
            node = install_node(args.force)
        except Exception as exc:  # noqa: BLE001
            errors["node"] = str(exc)
            log(f"❌ {exc}")

    if want("splat"):
        head("splat-transform（摆正 + .sog 压缩）")
        try:
            install_splat_transform(node, args.force)
        except Exception as exc:  # noqa: BLE001
            errors["splat_transform"] = str(exc)
            log(f"❌ {exc}")

    tools = collect()
    ok = report(tools, not args.skip_probe)
    write_manifest(tools)

    if errors:
        head("安装过程中的问题")
        for k, v in errors.items():
            print(f"  ! {k}: {v}")

    print("\n" + ("✅ 工具链全部就绪" if ok else "⚠️ 部分工具缺失，功能会相应降级"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
