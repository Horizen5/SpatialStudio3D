package com.spatialstudio.capture

import android.Manifest
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ColorFilter
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.RectF
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Bundle
import android.text.InputType
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import kotlin.math.max

/**
 * 原生采集页（View 版，2026-12 重构）。
 *
 * 界面全部来自 `res/layout/activity_main.xml`，视觉（圆角、描边、状态色）一律在
 * [applyStyles] 里用 GradientDrawable 画，不依赖任何 shape/drawable 资源文件，
 * 所以不存在 "resource not found" 之类编译期报错。
 *
 * 三个关键点：
 * 1. 相机权限先申请、后绑定，`onCreate` 里绝不再出现 "相机启动失败: null"；
 * 2. 点画面 = 对该点 AF/AE 对焦并锁定，琥珀色胶囊同步高亮；
 * 3. 扫码/深链进来的 ip + port + token 直接连 `ws://ip:port/ws/phone?token=`，
 *    推流走单槽位纯二进制 JPEG。
 */
class MainActivity : ComponentActivity() {

    private companion object {
        // 颜色不是编译期常量（都超过 Int 字面量范围），所以用 val 而不是 const
        val C_PANEL = 0xCC101014.toInt()
        val C_STROKE = 0x24FFFFFF
        val C_TEXT = 0xFFFAFAFA.toInt()
        val C_SUB = 0xFFA1A1AA.toInt()
        val C_INK = 0xFF18181B.toInt()
        val C_GREEN = 0xFF34D399.toInt()
        val C_RED = 0xFFEF4444.toInt()
        val C_AMBER = 0xFFF59E0B.toInt()
        val C_GRAY = 0xFF8B95A4.toInt()
        val WHITE = 0xFFFFFFFF.toInt()

        /** 电脑端默认目标帧数；服务端 status 里带 target 会覆盖它。 */
        const val DEFAULT_TARGET = 65

        /** 到几帧才允许点「完成建模」。 */
        const val FINISH_MIN_FRAMES = 5
    }

    private lateinit var previewView: PreviewView
    private lateinit var gridOverlay: View
    private lateinit var focusRing: View
    private lateinit var pillStatus: LinearLayout
    private lateinit var statusDot: View
    private lateinit var tvConn: TextView
    private lateinit var btnScanQr: TextView
    private lateinit var btnLens: TextView
    private lateinit var btnAeLock: TextView
    private lateinit var bottomDock: LinearLayout
    private lateinit var ringProgress: ProgressBar
    private lateinit var tvCount: TextView
    private lateinit var tvTitle: TextView
    private lateinit var tvHint: TextView
    private lateinit var thumbStrip: LinearLayout
    private lateinit var btnToggleScan: TextView
    private lateinit var btnFinish: TextView
    private lateinit var qrOverlay: FrameLayout
    private lateinit var qrBox: View
    private lateinit var btnCancelQr: TextView
    private lateinit var btnManualIp: TextView
    private lateinit var tvVersion: TextView

    private var engine: CameraEngine? = null
    private var client: StreamClient? = null

    private var cameraStarted = false
    private var connected = false
    private var pushing = false
    private var locked = false
    private var accepted = 0
    private var target = DEFAULT_TARGET
    private var statusShort = "未连接"

    private var lastHost = ""
    private var lastToken = ""

    private val hideRing = Runnable {
        focusRing.animate().alpha(0f).setDuration(220)
            .withEndAction { focusRing.visibility = View.GONE }
            .start()
    }

    private val cameraPermissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            if (granted) {
                startCameraPreview()
            } else {
                statusShort = "无权限"
                renderState()
                tvHint.text = "没有相机权限：设置 → 应用 → Spatial Capture → 权限 → 相机 里打开"
                Toast.makeText(this, "请授予相机权限以扫描房间和二维码", Toast.LENGTH_LONG).show()
            }
        }

    private val camListener = object : CameraEngine.Listener {
        override fun onJpeg(bytes: ByteArray) {
            client?.sendJpeg(bytes)
        }

        override fun onInfo(text: String) {
            runOnUiThread {
                tvHint.text = text
                // 绑定失败时放开标志位：用户回前台 / 再点扫码会自动重试一次
                if (text.startsWith("相机启动失败") || text.startsWith("相机服务不可用")) {
                    cameraStarted = false
                }
            }
        }
    }

    // ------------------------------------------------------------------ 生命周期
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowInsetsControllerCompat(window, window.decorView).apply {
            hide(WindowInsetsCompat.Type.systemBars())
            systemBarsBehavior =
                WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }

        setContentView(R.layout.activity_main)
        bindViews()
        applyStyles()
        wireActions()
        renderState()
        renderProgress()
        renderLock()

        engine = CameraEngine(this)

        // 一进页面就申请权限：授权立刻把相机绑到 preview_view，不等任何网络状态
        if (hasCameraPermission()) {
            startCameraPreview()
        } else {
            tvConn.text = "待授权"
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }

        // 深链 spatialcapture://pair?ip=&port=&token=
        Pairing.parse(intent?.data?.toString())?.let { connect(it) }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        Pairing.parse(intent.data?.toString())?.let { connect(it) }
    }

    override fun onResume() {
        super.onResume()
        // 用户可能刚从系统设置里手动开了权限再切回来：这里补一次，
        // 画面立刻亮起，不用退出去重进
        if (hasCameraPermission() && !cameraStarted) startCameraPreview()
    }

    override fun onDestroy() {
        super.onDestroy()
        engine?.qrListener = null
        engine?.stop()
        client?.close()
    }

    // ------------------------------------------------------------------ 绑定 / 样式
    private fun bindViews() {
        previewView = findViewById(R.id.preview_view)
        gridOverlay = findViewById(R.id.grid_overlay)
        focusRing = findViewById(R.id.focus_ring)
        pillStatus = findViewById(R.id.pill_status)
        statusDot = findViewById(R.id.status_dot)
        tvConn = findViewById(R.id.tv_conn_status)
        btnScanQr = findViewById(R.id.btn_scan_qr)
        btnLens = findViewById(R.id.btn_lens_toggle)
        btnAeLock = findViewById(R.id.btn_ae_lock)
        bottomDock = findViewById(R.id.bottom_dock)
        ringProgress = findViewById(R.id.ring_progress)
        tvCount = findViewById(R.id.tv_frame_count)
        tvTitle = findViewById(R.id.tv_progress_title)
        tvHint = findViewById(R.id.tv_quality_hint)
        thumbStrip = findViewById(R.id.thumb_strip)
        btnToggleScan = findViewById(R.id.btn_toggle_scan)
        btnFinish = findViewById(R.id.btn_finish_build)
        qrOverlay = findViewById(R.id.qr_scanner_overlay)
        qrBox = findViewById(R.id.qr_box)
        btnCancelQr = findViewById(R.id.btn_cancel_qr)
        btnManualIp = findViewById(R.id.btn_manual_ip)
        tvVersion = findViewById(R.id.tv_version)

        // 版本号来自 build.gradle.kts 的 versionName，不在代码里写死
        tvVersion.text = "v${BuildConfig.VERSION_NAME} · build ${BuildConfig.VERSION_CODE}"

        // ★ 强制走 TextureView 渲染：SurfaceView 在小米 HyperOS / MIUI 的全屏沉浸
        //   模式下经常打不出画面（黑屏，但 ImageAnalysis 还在正常跑），COMPATIBLE 最稳
        previewView.implementationMode = PreviewView.ImplementationMode.COMPATIBLE
        previewView.scaleType = PreviewView.ScaleType.FILL_CENTER
        // 绑定失败的原因要能看全，别被两行截断
        tvHint.maxLines = 3
        tvHint.ellipsize = android.text.TextUtils.TruncateAt.END
    }

    private fun applyStyles() {
        // 顶部胶囊组：半透明玻璃 + 1px 描边
        pillStatus.background = pill(C_PANEL)
        btnScanQr.background = pill(C_PANEL)
        btnAeLock.background = pill(C_PANEL)
        btnLens.background = pill(WHITE, 18f, null)
        btnLens.setTextColor(C_INK)

        // 底部操作坞
        bottomDock.background = pill(C_PANEL, 24f)

        // 主按钮
        btnToggleScan.background = pill(WHITE, 14f, null)
        btnToggleScan.setTextColor(C_INK)
        renderFinish()

        // 九宫格：代码画的极细白线
        gridOverlay.background = GridDrawable(hairline() * 2)
        gridOverlay.isClickable = false

        // 对焦环
        focusRing.background = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.TRANSPARENT)
            setStroke(max(1, dp(1.4f)), 0xF2FFFFFF.toInt())
        }
        focusRing.alpha = 0f

        // 圆环进度：ProgressBar 只当容器用，圆环自己画（progressDrawable 置空，别让它再画一根线）
        ringProgress.progressDrawable = ColorDrawable(Color.TRANSPARENT)
        ringProgress.background = RingDrawable(dp(3f).toFloat())
        ringProgress.max = target

        // 扫码浮层：半透明浅暗遮罩，绝不能盖死底下的实时取景器
        qrOverlay.setBackgroundColor(0x55000000)
        // 取景框：3dp 纯白描边 + 20dp 圆角
        qrBox.background = pill(Color.TRANSPARENT, 20f, WHITE, 3f)

        // 状态点
        statusDot.background = oval(C_GRAY)

        // 指针反馈
        listOf<View>(btnScanQr, btnLens, btnAeLock, btnToggleScan, btnFinish, btnCancelQr, btnManualIp)
            .forEach { tappable(it) }
    }

    private fun wireActions() {
        btnScanQr.setOnClickListener {
            // 还没授权就先要权限，别让用户对着黑屏扫码
            if (!hasCameraPermission()) {
                cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
                return@setOnClickListener
            }
            if (!cameraStarted) startCameraPreview()
            openQrOverlay()
        }
        btnCancelQr.setOnClickListener { closeQrOverlay() }
        btnManualIp.setOnClickListener { askManualIp() }

        btnLens.setOnClickListener {
            val eng = engine ?: return@setOnClickListener
            eng.switchLens()
            btnLens.text = eng.currentLabel()
            // 多镜头机型才展示 ID/焦距；单摄由引擎自己给"只有一颗后置"的提示
            if (eng.lenses().size >= 2) {
                eng.currentLens()?.let { lens ->
                    tvHint.text =
                        "已切换至${lens.name}镜头 (ID: ${lens.id}, ${"%.2f".format(lens.focal)}mm)"
                }
            }
        }

        btnAeLock.setOnClickListener {
            engine?.toggleLock(camListener)
        }

        btnToggleScan.setOnClickListener {
            if (!connected) {
                tvHint.text = "还没连上电脑：先点右上角「扫码」对准电脑上的二维码"
                return@setOnClickListener
            }
            pushing = !pushing
            engine?.pushing = pushing
            if (pushing) {
                client?.start(target)
                tvHint.text = "扫描中，请贴墙慢走，保持画面重叠"
            } else {
                client?.pause()
                tvHint.text = "已暂停"
            }
            renderScanButton()
        }

        btnFinish.setOnClickListener {
            if (accepted < FINISH_MIN_FRAMES) {
                tvHint.text = "至少采 $FINISH_MIN_FRAMES 帧才能建模"
                return@setOnClickListener
            }
            pushing = false
            engine?.pushing = false
            renderScanButton()
            client?.finish()
            tvHint.text = "已提交，电脑端开始训练…"
        }
    }

    // ------------------------------------------------------------------ 相机
    private fun hasCameraPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) ==
            PackageManager.PERMISSION_GRANTED

    private fun startCameraPreview() {
        val eng = engine ?: return
        if (cameraStarted) return
        cameraStarted = true

        eng.start(this, previewView, camListener)
        eng.onLockChanged = { on ->
            runOnUiThread {
                locked = on
                renderLock()
            }
        }
        // 镜头枚举完成 / 切换成功：顶部胶囊显示当前倍率
        eng.onLensChanged = { lens ->
            runOnUiThread { btnLens.text = lens.label }
        }

        previewView.setOnTouchListener { _, ev ->
            if (ev.actionMasked == MotionEvent.ACTION_UP) {
                showFocusRing(ev.x, ev.y)
                eng.toggleLockAt(ev.x, ev.y, previewView, camListener)
            }
            true
        }
    }

    private fun showFocusRing(x: Float, y: Float) {
        val r = focusRing
        if (r.width == 0) return
        r.visibility = View.VISIBLE
        r.animate().cancel()
        r.removeCallbacks(hideRing)
        r.alpha = 0.6f
        r.scaleX = 1.28f
        r.scaleY = 1.28f
        r.translationX = x - r.width / 2f
        r.translationY = y - r.height / 2f
        r.animate().alpha(1f).scaleX(1f).scaleY(1f).setDuration(170).start()
        r.postDelayed(hideRing, 900)
    }

    // ------------------------------------------------------------------ 连接
    private fun connect(info: PairInfo) {
        lastHost = info.host
        lastToken = info.token

        client?.close()
        // 每次连接都用全新的 StreamClient：旧实例的发送线程已经退出，不能复用
        val c = StreamClient(
            onState = { ok, text -> runOnUiThread { onConnState(ok, text) } },
            onFrameResult = { acc, tgt, msg -> runOnUiThread { onFrameResult(acc, tgt, msg) } },
        )
        client = c
        c.connect(info.host, info.token, info.secure, "Android 原生")
        tvHint.text = "正在连接 ${info.ip}:${info.port}"
        if (qrOverlay.visibility == View.VISIBLE) closeQrOverlay()
    }

    private fun onConnState(ok: Boolean, text: String) {
        connected = ok
        statusShort = when {
            ok -> "已连接"
            text.contains("令牌") -> "令牌失效"
            text.contains("失败") -> "连接失败"
            text.contains("正在") -> "配对中"
            text.contains("关闭") -> "已断开"
            else -> "未连接"
        }
        renderState()
        if (!ok && text.isNotBlank()) tvHint.text = text
    }

    private fun onFrameResult(acc: Int, tgt: Int, msg: String) {
        if (tgt > 0) target = tgt
        if (acc >= 0) {
            if (acc > accepted) appendThumb()
            accepted = acc
        }
        if (msg.isNotBlank()) tvHint.text = msg
        renderProgress()
    }

    private fun appendThumb() {
        val bmp = engine?.thumb(dp(116), dp(88)) ?: return
        val iv = ImageView(this).apply {
            layoutParams = LinearLayout.LayoutParams(dp(58), dp(44)).apply { marginEnd = dp(8) }
            scaleType = ImageView.ScaleType.CENTER_CROP
            setImageBitmap(bmp)
            background = GradientDrawable().apply {
                cornerRadius = dp(8).toFloat()
                setColor(0xFF1A1A1F.toInt())
            }
            clipToOutline = true
        }
        thumbStrip.addView(iv)
        while (thumbStrip.childCount > 12) thumbStrip.removeViewAt(0)
    }

    // ------------------------------------------------------------------ 扫码
    private fun openQrOverlay() {
        qrOverlay.visibility = View.VISIBLE
        qrOverlay.alpha = 0f
        qrOverlay.animate().alpha(1f).setDuration(160).start()
        // 复用主取景流做识别：不重绑 CameraX，不会和推流抢摄像头
        engine?.qrListener = { raw -> runOnUiThread { onQrDetected(raw) } }
        tvHint.text = "把二维码放进白框，识别成功后自动连接"
    }

    private fun closeQrOverlay() {
        engine?.qrListener = null
        qrOverlay.animate().alpha(0f).setDuration(140)
            .withEndAction { qrOverlay.visibility = View.GONE }
            .start()
    }

    private fun onQrDetected(raw: String) {
        if (qrOverlay.visibility != View.VISIBLE) return
        closeQrOverlay()
        val info = Pairing.parse(raw)
        if (info == null) {
            tvHint.text = "这张码里没有配对信息，请扫电脑端弹窗里的二维码"
            return
        }
        connect(info)
    }

    private fun askManualIp() {
        val input = EditText(this).apply {
            hint = "192.168.1.5:8000"
            setText(lastHost)
            setSelection(text.length)
            inputType = InputType.TYPE_CLASS_TEXT
        }
        val box = FrameLayout(this).apply {
            val pad = dp(20)
            setPadding(pad, dp(8), pad, 0)
            addView(input)
        }
        AlertDialog.Builder(this)
            .setTitle("手动输入电脑地址")
            .setMessage("格式：IP:端口，例如 192.168.1.5:8000")
            .setView(box)
            .setNegativeButton("取消", null)
            .setPositiveButton("连接") { _, _ ->
                val info = Pairing.parseHostPort(input.text.toString(), lastToken)
                if (info == null) {
                    tvHint.text = "地址不对，应该像 192.168.1.5:8000"
                } else {
                    connect(info)
                }
            }
            .show()
    }

    // ------------------------------------------------------------------ 渲染
    private fun renderState() {
        tvConn.text = if (connected) "已连接" else statusShort
        statusDot.background = oval(if (connected) C_GREEN else C_GRAY)
    }

    private fun renderProgress() {
        tvCount.text = accepted.toString()
        tvTitle.text = "已采集 $accepted / $target 帧"
        (ringProgress.background as? RingDrawable)?.setFraction(
            accepted.toFloat() / target.coerceAtLeast(1)
        )
        renderFinish()
    }

    private fun renderScanButton() {
        btnToggleScan.text = if (pushing) "暂停" else "开始扫描"
        btnToggleScan.background = pill(if (pushing) C_RED else WHITE, 14f, null)
        btnToggleScan.setTextColor(if (pushing) WHITE else C_INK)
    }

    private fun renderFinish() {
        val ready = accepted >= FINISH_MIN_FRAMES
        btnFinish.isEnabled = ready
        btnFinish.background =
            if (ready) pill(WHITE, 14f, null) else pill(0x1FFFFFFF, 14f, 0x26FFFFFF)
        btnFinish.setTextColor(if (ready) C_INK else C_SUB)
    }

    private fun renderLock() {
        btnAeLock.text = if (locked) "已锁定" else "曝光锁定"
        btnAeLock.background =
            if (locked) pill(0x33F59E0B, 18f, C_AMBER) else pill(C_PANEL)
        btnAeLock.setTextColor(if (locked) C_AMBER else C_TEXT)
    }

    // ------------------------------------------------------------------ 绘制工具
    private fun dp(v: Float): Int = (v * resources.displayMetrics.density + 0.5f).toInt()

    private fun dp(v: Int): Int = dp(v.toFloat())

    private fun hairline(): Int = max(1, dp(0.7f))

    private fun pill(
        fill: Int,
        radiusDp: Float = 18f,
        stroke: Int? = C_STROKE,
        strokeWidthDp: Float = 0.7f,
    ): GradientDrawable =
        GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dp(radiusDp).toFloat()
            setColor(fill)
            stroke?.let { setStroke(max(1, dp(strokeWidthDp)), it) }
        }

    private fun oval(color: Int): GradientDrawable = GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setColor(color)
    }

    private fun tappable(v: View) {
        v.isClickable = true
        v.isFocusable = true
        v.foreground = RippleDrawable(ColorStateList.valueOf(0x33FFFFFF), null, null)
    }
}

/** 极细九宫格：两条竖线两条横线，直接画，不占资源文件。 */
private class GridDrawable(private val strokePx: Int) : Drawable() {

    private val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0x33FFFFFF
        strokeWidth = strokePx.toFloat()
    }

    override fun draw(canvas: Canvas) {
        val b = bounds
        if (b.isEmpty) return
        val w = b.width().toFloat()
        val h = b.height().toFloat()
        for (i in 1..2) {
            val x = w * i / 3f
            val y = h * i / 3f
            canvas.drawLine(x, 0f, x, h, paint)
            canvas.drawLine(0f, y, w, y, paint)
        }
    }

    override fun setAlpha(alpha: Int) {
        paint.alpha = alpha
    }

    override fun setColorFilter(colorFilter: ColorFilter?) {
        paint.colorFilter = colorFilter
    }

    override fun getOpacity(): Int = PixelFormat.TRANSLUCENT
}

/** 采集进度圆环：轨道 + 白色进度弧，进度由 [setFraction] 驱动。 */
private class RingDrawable(strokePx: Float) : Drawable() {

    private val track = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        color = 0x33FFFFFF
        strokeWidth = strokePx
    }

    private val bar = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        color = 0xFFFFFFFF.toInt()
        strokeWidth = strokePx
        strokeCap = Paint.Cap.ROUND
    }

    private val rect = RectF()
    private var fraction = 0f

    fun setFraction(f: Float) {
        val clamped = f.coerceIn(0f, 1f)
        if (clamped == fraction) return
        fraction = clamped
        invalidateSelf()
    }

    override fun draw(canvas: Canvas) {
        val b = bounds
        if (b.isEmpty) return
        val d = minOf(b.width(), b.height()).toFloat()
        val inset = track.strokeWidth / 2f + 1f
        rect.set(b.left + inset, b.top + inset, b.left + inset + d - inset * 2, b.top + inset + d - inset * 2)
        canvas.drawArc(rect, 0f, 360f, false, track)
        if (fraction > 0f) canvas.drawArc(rect, -90f, 360f * fraction, false, bar)
    }

    override fun setAlpha(alpha: Int) {
        track.alpha = alpha
        bar.alpha = alpha
    }

    override fun setColorFilter(colorFilter: ColorFilter?) {
        track.colorFilter = colorFilter
        bar.colorFilter = colorFilter
    }

    override fun getOpacity(): Int = PixelFormat.TRANSLUCENT
}
