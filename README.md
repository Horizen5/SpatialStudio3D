# Spatial Studio 3D

**无线局域网 3D 高斯泼溅（3DGS）全自动扫描重建与原生桌面工作台 · AMD 显卡优化版**

手机扫个码，绕房间走一圈，电脑自动算出位姿、唤醒 AMD 显卡训练、压成 `15~25 MB` 的 `.sog`，
然后在 Apple / Linear 风格的毛玻璃界面里 60 帧漫游刚建好的房间。

没有 `.bat`，没有黑色命令行窗口。

> 已打包版请直接看 **[使用说明_最终.md](使用说明_最终.md)**。引擎默认已锁定为
> **Brush 0.2 兼容版 + COLMAP 4.2**（GLOMAP 默认跳过），端到端冒烟已通过：
> 65/65 帧、65 台相机、500 步训练、`.sog` 239 KB / 16,120 高斯、manifest `READY`。

---

## 三步使用

### 1. 双击启动

双击根目录的 **`SpatialStudio3D.exe`**（可右键固定到任务栏）。

- 毛玻璃主界面秒开，**不弹任何控制台窗口**；
- 点窗口右上角 `×` **不会退出**，而是缩到右下角系统托盘继续待命
  （避免手滑关窗打断正在跑的显卡训练）；
- 托盘右键：打开工作台 / 显示手机扫码 / 开机静默自启 / 彻底退出。

### 2. 手机一扫开拍

点工作台右上角 **「连接手机」** 胶囊按钮 → 中央弹出毛玻璃二维码卡片。

手机连上**同一个 5GHz Wi-Fi**，扫码打开：

```
https://<电脑局域网IP>:8443/capture
```

首次打开浏览器会提示证书不受信任，点 **「高级」→「继续前往」** 即可。
（这一步必须过，因为浏览器只在 HTTPS 安全上下文里才允许调用摄像头；
自签名证书是本机自动生成的，只用于局域网内加密传输，不上传任何地方。）

解锁后页面会自动优选 **0.5x 超广角**后置镜头，并提供镜头切换器。
点「开始扫描」，**锁定对焦与曝光**（点击画面中央准星对焦一次即可），
沿墙慢走一圈，攒够 ~65 帧后点 **「完成并开始 3D 建模」**。

> 手机端也可以不装 App —— `capture.html` 是零安装网页。
> 想用原生 App 的话，`android_app/` 里是完整的 Kotlin + CameraX 工程，
> 支持硬件级 AE/AF 锁定，编译产物见 `release/`。

### 3. 自动出图漫游

电脑自动接力：

| 阶段 | 做的事 | 大致耗时（65 帧） |
|---|---|---|
| 关键帧采集 | 拉普拉斯去模糊 + 光流视差去重 | 实时 |
| 位姿解算 | COLMAP / GLOMAP 稀疏重建（CPU） | 3~8 分钟 |
| Vulkan 训练 | Brush 调 AMD 显卡，20000 步 | 5~15 分钟（看显卡） |
| 模型压缩 | 绕 X 轴摆正 + 转 `.sog` | 10~40 秒 |

进度条走满后，刚建好的房间会自动淡入。

**漫游操作**

| 操作 | 效果 |
|---|---|
| 左键拖拽 | 旋转 |
| 右键拖拽 | 平移 |
| 滚轮 | 缩放 |
| `W` `A` `S` `D` | 第一人称移动 |
| `Shift` + 移动 | 加速 |
| `H` | 隐藏所有 HUD，进入壁纸级纯净模式 |
| 底部 Dock `+` | 存当前视角为书签，点击书签平滑飞过去 |

也支持**直接把 `.mp4` 拖进窗口**启动重建，或把 `.sog` / `.ply` 拖进来直接预览。

---

## 30~40 平米房间走位口诀

> **「贴墙慢走一圈，镜头微俯一点，转角多停两秒，走廊来回补一遍。」**

拆开讲：

1. **贴墙慢走**：离墙 0.8~1.5 m，太近容易糊、太远纹理不够；
2. **镜头微俯 10~15°**：让地面和墙面同时入画，SfM 才不会在纯白墙上失锁；
3. **转角多停两秒**：转角是位姿最容易断的地方，停一下多攒几帧重叠；
4. **走廊来回补**：狭长区域单程容易漏，回程再走一遍，重叠度才够；
5. **别原地转圈**：绕着房间中心转会被视差门控全部丢掉（判为「原地停滞」）；
6. **慢就是快**：移动速度控制在 0.3 m/s 左右，画面清晰度能量条保持在绿区。

---

## 目录结构

```text
SpatialStudio3D/
├── desktop_app.py            # 原生桌面端（pywebview 窗口 + pystray 托盘 + CLI 路由）
├── server.py                 # FastAPI：HTTP 8000（本机）+ HTTPS 8443（手机）
├── frame_filter.py           # 拉普拉斯去模糊 + 光流视差去重 + 1600px 归一
├── pipeline.py               # COLMAP/GLOMAP → Brush(Vulkan) → splat-transform
├── setup_tools.py            # 绿色工具链自动下载（brush/colmap/glomap/ffmpeg/node）
├── register_context_menu.py  # Win11 右键菜单（HKCU，无需管理员）
├── smoke_test.py             # 端到端冒烟：合成视频 → 全流程 → 清理
├── assets/                   # app.ico + 自动生成的自签名证书
├── web/
│   ├── index.html            # 毛玻璃工作台（Three.js + SparkRenderer）
│   ├── capture.html          # 手机端零安装推流页
│   └── vendor/               # three / spark 本地化副本（离线可用）
├── android_app/              # 可选 Kotlin + CameraX 原生推流工程
├── tools/                    # 下载的绿色工具链（不入库）
└── scenes/                   # 各房间数据 + manifest.json（不入库）
```

---

## 命令行用法

```powershell
# 直接打开某个模型预览
SpatialStudio3D.exe D:\scans\livingroom.sog

# 用视频直接启动重建
SpatialStudio3D.exe D:\videos\room_tour.mp4

# 只进托盘（开机自启用的就是这个）
SpatialStudio3D.exe --minimized

# 换端口（默认 8000 / 8443）
$env:SS3D_HTTP_PORT=9000; $env:SS3D_HTTPS_PORT=9443; .\SpatialStudio3D.exe
```

**注册右键菜单**（只需一次）：

```powershell
.\.venv\Scripts\python.exe register_context_menu.py
```

之后在资源管理器里：

- `.mp4` → **「使用 Spatial Studio 3D 重建房间」**
- `.sog` / `.ply` → **「使用 Spatial Studio 3D 预览」**

**从源码运行**：

```powershell
.\.venv\Scripts\python.exe setup_tools.py      # 首次：下载工具链
.\.venv\Scripts\python.exe desktop_app.py      # 启动
```

**重新打包 exe**：

```powershell
pyinstaller --noconsole --onefile --icon=assets/app.ico --name SpatialStudio3D `
  --add-data "web;web" --add-data "assets;assets" desktop_app.py
```

---

## 端到端自检

不想等手机？跑一遍合成场景，验证整条链路：

```powershell
.\.venv\Scripts\python.exe smoke_test.py --steps 500
```

它会内存渲染一个带棋盘纹理和三个家具的合成房间，让虚拟相机绕行 360°，
编码成 H.264 视频，再走完整的「筛帧 → SfM → Brush → `.sog`」流程，
最后校验模型文件能通过 HTTP 取回，然后清理临时数据。

---

## 常见问题

**手机扫不开 / 一直转圈**
电脑和手机不在同一个 Wi-Fi，或路由器开了「AP 隔离」。
关掉 AP 隔离，或让手机连电脑开的热点。

**证书提示「不安全」**
这是**本机自动生成**的自签名证书（`assets/cert.pem`），只在局域网内用。
点「高级 → 继续前往」即可；也可在系统证书管理里把它装进「受信任的根证书」。

**训练阶段报 Vulkan 相关错误**
先确认显卡驱动是最新的（AMD Adrenalin），且 `C:\Windows\System32\vulkan-1.dll` 存在。
Brush 需要 Vulkan 1.1+；老显卡可能要走 CPU 兜底（会比较慢）。

**SfM 提示「未找到足够匹配」**
典型的纯白墙 / 玻璃 / 大面积纯色地板。解决：拍摄时让画面里同时有墙角、门框、
家具边缘这类有纹理的东西；走慢一点，重叠度提到 70% 以上。

**模型是倒着的**
`splat-transform` 的 180° 摆正没生效。检查 `tools/node_modules/@playcanvas/splat-transform`
是否安装完整（重跑 `setup_tools.py` 即可修复）。

**端口被占用**
`$env:SS3D_HTTP_PORT` / `$env:SS3D_HTTPS_PORT` 换个值，或先关掉占用 8000 的程序。

---

## 技术栈

| 层 | 选型 |
|---|---|
| 桌面壳 | pywebview（EdgeWebView2）+ pystray 托盘 |
| 服务 | FastAPI + uvicorn（HTTP 8000 / HTTPS 8443 双协议并存） |
| 相机位姿 | COLMAP 4.2（新版 `FeatureExtraction.use_gpu`）优先，GLOMAP 可选 |
| 训练 | Brush（Vulkan / WebGPU，原生调 AMD 显卡） |
| 压缩 | @playcanvas/splat-transform → `.sog` |
| 前端 | Three.js + @sparkjsdev/spark（`SparkRenderer` + `SplatMesh`，动态 LoD） |
| 筛帧 | OpenCV：Laplacian 方差 + LK 光流 / phaseCorrelate |
| 手机端 | 网页（零安装）或 Kotlin + CameraX 1.4（可选） |
