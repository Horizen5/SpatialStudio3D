package com.spatialstudio.capture

import android.content.Context
import android.graphics.Bitmap
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.util.Size
import androidx.camera.camera2.interop.Camera2CameraControl
import androidx.camera.camera2.interop.Camera2Interop
import androidx.camera.camera2.interop.CaptureRequestOptions
import androidx.camera.camera2.interop.ExperimentalCamera2Interop
import androidx.camera.core.Camera
import androidx.camera.core.CameraSelector
import androidx.camera.core.FocusMeteringAction
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleOwner
import com.google.mlkit.vision.barcode.BarcodeScanner
import com.google.mlkit.vision.barcode.BarcodeScannerOptions
import com.google.mlkit.vision.barcode.BarcodeScanning
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.common.InputImage
import java.io.ByteArrayOutputStream
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 原生采集引擎：超广角优选 + 点击锁定 AE/AF + JPEG 输出。
 *
 * 为什么用 ImageAnalysis 的 RGBA_8888 而不是 YUV？
 * CameraX 的 YUV→JPEG 需要手写 YuvImage 转换，不同机型 pixelStride 差异极大；
 * RGBA 直接 copyPixelsFromBuffer 就能拿到 Bitmap，稳定性高得多。
 * 代价是多一次格式转换，但 720p@8fps 完全扛得住。
 *
 * 关于曝光锁定：**不再开机就硬锁**。之前把 CONTROL_AE_LOCK 直接焊死在
 * Preview 上，AE 还没收敛就锁，首帧常常偏暗；现在改为用户点击画面时
 * 才「先对焦收敛 → 再锁 AE/AWB」，走 Camera2CameraControl 运行时下发。
 */
class CameraEngine(private val context: Context) {

    companion object {
        private const val TAG = "CameraEngine"

        // 4:3 才是手机传感器的原生宽高比，16:9 是裁切出来的，边缘画质更差。
        private const val TARGET_W = 1440
        private const val TARGET_H = 1080
        private const val JPEG_QUALITY = 80
        private const val LOCK_DELAY_MS = 700L
    }

    interface Listener {
        fun onJpeg(bytes: ByteArray)
        fun onInfo(text: String)
    }

    /** 锁定状态变化回调（UI 用它画"已锁定"角标）。 */
    var onLockChanged: ((Boolean) -> Unit)? = null

    private val executor = Executors.newSingleThreadExecutor()
    private val mainExecutor by lazy { ContextCompat.getMainExecutor(context) }
    private val mainHandler by lazy { Handler(Looper.getMainLooper()) }

    private var provider: ProcessCameraProvider? = null
    private var imageAnalysis: ImageAnalysis? = null
    private var camera: Camera? = null
    private var camera2Control: Camera2CameraControl? = null
    private val busy = AtomicBoolean(false)
    private var autoWidened = false

    private val qrBusy = AtomicBoolean(false)
    private var qrScanner: BarcodeScanner? = null
    private var lastQrMs = 0L

    /** 扫码识别回调：非 null 时每帧顺带做一次二维码识别（只在扫码头浮层打开时挂上）。 */
    @Volatile
    var qrListener: ((String) -> Unit)? = null

    /** 最近一帧的预览位图，UI 拿去做抓拍缩略图，零额外拷贝。 */
    @Volatile
    var lastBitmap: Bitmap? = null
        private set

    /** true = 当前压在物理最广端（0.5x 超广角）。 */
    var ultraWide: Boolean = true
        private set

    var pushing: Boolean = false

    /**
     * 取帧最小间隔。66ms ≈ 15 FPS 采集上限；
     * 真正的"发多少"由 StreamClient 的单槽位丢弃器决定（网络慢就自动降帧）。
     */
    var minIntervalMs: Long = 66L

    var lensLabel: String = "未选择"
        private set
    var minZoomRatio: Float = 1f
        private set
    var maxZoomRatio: Float = 1f
        private set
    var zoomRatio: Float = 1f
        private set
    var locked: Boolean = false
        private set

    // ---------------------------------------------------------------- 相机优选
    @OptIn(ExperimentalCamera2Interop::class)
    fun pickWidestBackCamera(): String? {
        val cm = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
        var best: Pair<String, Float>? = null
        for (id in cm.cameraIdList) {
            val ch = cm.getCameraCharacteristics(id)
            val facing = ch.get(CameraCharacteristics.LENS_FACING)
            if (facing != CameraCharacteristics.LENS_FACING_BACK) continue
            val focals = ch.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS) ?: continue
            val f = focals.minOrNull() ?: continue
            val sensor = ch.get(CameraCharacteristics.SENSOR_INFO_PHYSICAL_SIZE)
            // 等效焦距 ≈ 焦距 / 传感器宽度：越小越广
            val eq = if (sensor != null && sensor.width > 0f) f / sensor.width else f
            val current = best
            if (current == null || eq < current.second) best = id to eq
        }
        return best?.first
    }

    // ---------------------------------------------------------------- 绑定
    @OptIn(ExperimentalCamera2Interop::class)
    fun start(owner: LifecycleOwner, previewView: PreviewView, listener: Listener) {
        val future = ProcessCameraProvider.getInstance(context)
        future.addListener({
            try {
                val p = future.get()
                provider = p
                p.unbindAll()

                val cameraId = pickWidestBackCamera()
                val selector = if (cameraId != null) {
                    CameraSelector.Builder()
                        .addCameraFilter { infos ->
                            infos.filter { info ->
                                runCatching {
                                    info.getCameraIdCompat() == cameraId
                                }.getOrDefault(false)
                            }.ifEmpty { infos }
                        }
                        .build()
                } else {
                    CameraSelector.DEFAULT_BACK_CAMERA
                }
                lensLabel = cameraId ?: "默认后置"

                val previewBuilder = Preview.Builder()
                    .setTargetResolution(Size(TARGET_W, TARGET_H))
                val analysisBuilder = ImageAnalysis.Builder()
                    .setTargetResolution(Size(TARGET_W, TARGET_H))
                    .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                    .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_RGBA_8888)

                val analysis = analysisBuilder.build()
                analysis.setAnalyzer(executor) { proxy ->
                    handleFrame(proxy, listener)
                }
                imageAnalysis = analysis

                // PreviewView 必须在绑定前拿到 surfaceProvider，否则取景器是黑的
                val preview = previewBuilder.build().also {
                    it.setSurfaceProvider(previewView.surfaceProvider)
                }

                val cam = p.bindToLifecycle(owner, selector, preview, analysis)
                camera = cam
                camera2Control = Camera2CameraControl.from(cam.cameraControl)

                // 读取真实变焦能力（部分机型超广角是 0.5x，minZoomRatio 会 < 1）
                cam.cameraInfo.zoomState.observe(owner) { zs ->
                    minZoomRatio = zs.minZoomRatio
                    maxZoomRatio = zs.maxZoomRatio
                    zoomRatio = zs.zoomRatio
                    // ★ 第一次拿到变焦能力就压到物理最广：0.5x 超广角能大幅提高 SfM 重叠度
                    if (!autoWidened) {
                        autoWidened = true
                        applyZoom(ultraWide)
                    }
                    listener.onInfo(describeLens())
                }

                // 点击画面 = 对焦该点并锁定曝光（touch 由 Activity 接管，为了同步画对焦环）
                listener.onInfo("镜头：$lensLabel ｜ 点画面锁定曝光")
            } catch (e: Exception) {
                Log.e(TAG, "相机启动失败", e)
                // 只给用户看人话，不要把 NPE 的 "null" 甩到界面上
                listener.onInfo("相机未就绪：请确认已授权相机、且没有别的应用占着摄像头")
            }
        }, mainExecutor)
    }

    private fun describeLens(): String {
        val wide = if (minZoomRatio < 0.99f) "（含超广角 ${"%.1f".format(minZoomRatio)}x）" else "（${"%.0f".format(minZoomRatio)}x）"
        return "镜头 $lensLabel$wide ｜ 点击=锁定曝光"
    }

    // ---------------------------------------------------------------- 变焦
    /**
     * 压到物理最广（useUltraWide=true）或回到 1x 主摄。
     *
     * zoomState 在相机刚绑定、还没出第一帧时可能是 null，这里一律按 1x 兜底，
     * 绝不 `!!` 强解包 —— 之前「相机启动失败: null」就是这种空值炸出来的。
     */
    fun applyZoom(useUltraWide: Boolean) {
        val cam = camera ?: return
        val zoomState = cam.cameraInfo.zoomState.value
        val minZoom = zoomState?.minZoomRatio ?: 1.0f
        val maxZoom = zoomState?.maxZoomRatio ?: 1.0f
        val target = if (useUltraWide) minZoom else 1.0f
        val applied = target.coerceIn(minZoom, maxZoom)
        runCatching { cam.cameraControl.setZoomRatio(applied) }
            .onFailure { Log.w(TAG, "变焦失败: ${it.message}") }
        zoomRatio = applied
    }

    /** 0.5x ⇄ 1x 切换，返回切换后的状态。 */
    fun toggleLens(): Boolean {
        ultraWide = !ultraWide
        applyZoom(ultraWide)
        return ultraWide
    }

    /** 切到物理最广视角（等价于用户点 0.5x）。 */
    fun zoomTo(ratio: Float) {
        val cam = camera ?: return
        val r = ratio.coerceIn(minZoomRatio, maxZoomRatio)
        runCatching { cam.cameraControl.setZoomRatio(r) }
    }

    /** 把最近一帧缩成抓拍缩略图给 UI，和推流用的是同一张位图，不额外抓帧。 */
    fun thumb(width: Int, height: Int): Bitmap? =
        lastBitmap?.let { bmp ->
            runCatching { Bitmap.createScaledBitmap(bmp, width, height, true) }.getOrNull()
        }

    // ---------------------------------------------------------------- 锁定
    /** 点击锁定：先对焦到该点，等收敛后锁 AE/AWB；再点一次解锁。 */
    @OptIn(ExperimentalCamera2Interop::class)
    fun toggleLockAt(x: Float, y: Float, previewView: PreviewView, listener: Listener) {
        if (locked) {
            applyLock(false, listener)
            return
        }
        val cam = camera ?: return
        runCatching {
            val point = previewView.meteringPointFactory.createPoint(x, y)
            val action = FocusMeteringAction.Builder(
                point,
                FocusMeteringAction.FLAG_AF or FocusMeteringAction.FLAG_AE,
            )
                .setAutoCancelDuration(5, TimeUnit.SECONDS)
                .build()
            cam.cameraControl.startFocusAndMetering(action)
        }.onFailure { Log.w(TAG, "对焦失败: ${it.message}") }

        // 留 700ms 让 AE 收敛，避免锁在"还没亮起来"的瞬间
        mainHandler.postDelayed({ applyLock(true, listener) }, LOCK_DELAY_MS)
    }

    /** 不指位置，直接锁当前曝光（给 UI 按钮用）。 */
    fun toggleLock(listener: Listener? = null) {
        applyLock(!locked, listener)
    }

    @OptIn(ExperimentalCamera2Interop::class)
    private fun applyLock(lock: Boolean, listener: Listener?) {
        val c2 = camera2Control
        if (c2 == null) {
            listener?.onInfo("当前设备不支持运行时锁定")
            return
        }
        runCatching {
            val opts = CaptureRequestOptions.Builder()
                .setCaptureRequestOption(CaptureRequest.CONTROL_AE_LOCK, lock)
                .setCaptureRequestOption(CaptureRequest.CONTROL_AWB_LOCK, lock)
                .setCaptureRequestOption(
                    CaptureRequest.CONTROL_AF_MODE,
                    if (lock) CaptureRequest.CONTROL_AF_MODE_AUTO
                    else CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE,
                )
                .build()
            c2.setCaptureRequestOptions(opts)
            locked = lock
            onLockChanged?.invoke(lock)
            listener?.onInfo(if (lock) "曝光/对焦已锁定" else "曝光/对焦已解锁")
        }.onFailure {
            Log.w(TAG, "锁定失败: ${it.message}")
            listener?.onInfo("锁定失败：${it.message}")
        }
    }

    // ---------------------------------------------------------------- 取帧
    private fun handleFrame(proxy: ImageProxy, listener: Listener) {
        try {
            // 扫码头优先：浮层开着时，即使没在推流也要认二维码
            qrListener?.let { cb -> tryScanQr(proxy, cb) }
            if (!pushing) return
            if (!busy.compareAndSet(false, true)) return
            val now = System.currentTimeMillis()
            if (now - lastSent < minIntervalMs) return

            val bitmap = proxy.toBitmap()
            val scaled = if (bitmap.width > TARGET_W) {
                Bitmap.createScaledBitmap(
                    bitmap,
                    TARGET_W,
                    (bitmap.height * TARGET_W / bitmap.width).coerceAtLeast(1),
                    true,
                )
            } else bitmap
            lastBitmap = scaled

            val out = ByteArrayOutputStream(256 * 1024)
            scaled.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, out)
            lastSent = now
            listener.onJpeg(out.toByteArray())
        } catch (e: Exception) {
            Log.w(TAG, "取帧失败: ${e.message}")
        } finally {
            busy.set(false)
            proxy.close()
        }
    }

    /**
     * 每隔 ~260ms 取一帧做二维码识别：单飞（上一次没跑完就跳过）+ 节流，
     * 不阻塞推流线程，也不给 ML Kit 堆任务。
     */
    private fun tryScanQr(proxy: ImageProxy, cb: (String) -> Unit) {
        val now = System.currentTimeMillis()
        if (now - lastQrMs < 260) return
        if (!qrBusy.compareAndSet(false, true)) return
        lastQrMs = now
        val degrees = proxy.imageInfo.rotationDegrees
        val bmp = runCatching { proxy.toBitmap() }.getOrNull()
        if (bmp == null) {
            qrBusy.set(false)
            return
        }
        val scanner = qrScanner ?: BarcodeScanning.getClient(
            BarcodeScannerOptions.Builder()
                .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
                .build()
        ).also { qrScanner = it }
        scanner.process(InputImage.fromBitmap(bmp, degrees))
            .addOnSuccessListener { codes -> codes.firstOrNull()?.rawValue?.let(cb) }
            .addOnCompleteListener { qrBusy.set(false) }
    }

    private var lastSent = 0L

    fun stop() {
        pushing = false
        qrListener = null
        runCatching { qrScanner?.close() }
        qrScanner = null
        runCatching { provider?.unbindAll() }
        runCatching { imageAnalysis?.clearAnalyzer() }
    }
}

/** CameraX 1.4+ 的 CameraInfo 有 getCameraId()；用反射兜住老版本。 */
private fun androidx.camera.core.CameraInfo.getCameraIdCompat(): String? = runCatching {
    androidx.camera.core.CameraInfo::class.java.getMethod("getCameraId").invoke(this) as? String
}.getOrNull()
