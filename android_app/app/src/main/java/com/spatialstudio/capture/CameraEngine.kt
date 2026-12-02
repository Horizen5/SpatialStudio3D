package com.spatialstudio.capture

import android.content.Context
import android.graphics.Bitmap
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CaptureRequest
import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.camera.camera2.interop.Camera2CameraControl
import androidx.camera.camera2.interop.Camera2CameraInfo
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
import kotlin.math.roundToInt

/**
 * 原生采集引擎：多后置镜头枚举 + 物理焦距切换 + 点击锁定 AE/AF + JPEG 输出。
 *
 * 为什么不再靠 setZoomRatio(0.5f) 硬掰？
 * 逻辑相机能不能回到 0.5x 完全看厂商 HAL：小米 11 Ultra 的 zoomRange 是 0.5–10，
 * 而很多机型只给 1–10，`setZoomRatio(minZoom)` 在后者上等于什么都没做，画面还是
 * 主摄裁切。所以这里直接枚举 **物理镜头**，用焦距判断谁是超广角，切换时换
 * CameraSelector 重绑 —— 不依赖 ROM 的写法。
 *
 * 取帧仍是 RGBA_8888 → Bitmap（YUV 转换在机型间 pixelStride 差异太大）。
 */
class CameraEngine(private val context: Context) {

    companion object {
        private const val TAG = "CameraEngine"

        private const val TARGET_W = 1440
        private const val JPEG_QUALITY = 80
        private const val LOCK_DELAY_MS = 700L
    }

    /**
     * 一颗可用的后置镜头。
     *
     * @param id      Camera2 物理 cameraId（小米 11 Ultra 上是 0 / 2 / 3）
     * @param focal   最小物理焦距，单位 mm
     * @param minZoom 这颗镜头自己的最小变焦倍率；< 0.7 说明它把超广角合进了逻辑相机
     * @param label   按钮上显示的倍率，如 "0.5x" / "1x"
     * @param name    人话名称：超广角 / 主摄 / 长焦
     */
    data class Lens(
        val id: String,
        val focal: Float,
        val minZoom: Float,
        val label: String,
        val name: String,
    ) {
        val isUltra: Boolean get() = label == "0.5x"
    }

    interface Listener {
        fun onJpeg(bytes: ByteArray)
        fun onInfo(text: String)
    }

    /** 锁定状态变化回调（UI 用它画"已锁定"角标）。 */
    var onLockChanged: ((Boolean) -> Unit)? = null

    /** 镜头就绪 / 切换完成回调，UI 用它刷新顶部胶囊文字。 */
    var onLensChanged: ((Lens) -> Unit)? = null

    private val executor = Executors.newSingleThreadExecutor()
    private val mainExecutor by lazy { ContextCompat.getMainExecutor(context) }
    private val mainHandler by lazy { Handler(Looper.getMainLooper()) }

    private var provider: ProcessCameraProvider? = null
    private var imageAnalysis: ImageAnalysis? = null
    private var camera: Camera? = null
    private var camera2Control: Camera2CameraControl? = null
    private val busy = AtomicBoolean(false)

    // 重绑需要的上下文
    private var owner: LifecycleOwner? = null
    private var previewView: PreviewView? = null
    private var listener: Listener? = null

    private var lensList: List<Lens> = emptyList()
    private var lensIndex = 0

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

    var pushing: Boolean = false

    /** 取帧最小间隔。66ms ≈ 15 FPS 采集上限。 */
    var minIntervalMs: Long = 66L

    var minZoomRatio: Float = 1f
        private set
    var maxZoomRatio: Float = 1f
        private set
    var zoomRatio: Float = 1f
        private set
    var locked: Boolean = false
        private set

    fun lenses(): List<Lens> = lensList

    fun currentLens(): Lens? = lensList.getOrNull(lensIndex)

    // ---------------------------------------------------------------- 镜头枚举
    /**
     * 遍历 CameraX 暴露的所有相机，挑出后置物理镜头，按焦距升序排。
     *
     * 同一焦距会重复出现（厂商把多摄合成成多个 logical camera，小米 11 Ultra 有
     * 4/5/6/8/9 五颗都是 7.59mm），这里按焦距去重，只留 cameraId 最小的那颗。
     */
    @OptIn(ExperimentalCamera2Interop::class)
    private fun scanBackLenses(p: ProcessCameraProvider): List<Lens> {
        data class Raw(val id: String, val focal: Float, val minZoom: Float)

        val raws = mutableListOf<Raw>()
        for (info in p.availableCameraInfos) {
            val c2 = runCatching { Camera2CameraInfo.from(info) }.getOrNull() ?: continue
            val facing = c2.getCameraCharacteristic(CameraCharacteristics.LENS_FACING)
            if (facing != CameraCharacteristics.LENS_FACING_BACK) continue
            val focals = c2.getCameraCharacteristic(
                CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS
            )
            val f = focals?.minOrNull() ?: 0f
            if (f <= 0f) continue
            // zoomState 首帧前可能为空，兜底 1x
            val zMin = info.zoomState.value?.minZoomRatio ?: 1f
            raws += Raw(c2.cameraId, f, zMin)
        }

        // ★ 去重时优先保留 minZoom 最小的那颗：
        //   小米 11 Ultra 的 0/4/5/6/8/9 焦距都是 7.59mm，但只有 4~9 的
        //   zoomRange 是 0.5–10，ID 0 是 1–10。按 id 最小时会恰好丢掉带超广角的那颗。
        val unique = raws
            .groupBy { "%.2f".format(it.focal) }
            .mapNotNull { (_, group) ->
                group.minWithOrNull(
                    compareBy({ it.minZoom }, { it.id.toIntOrNull() ?: Int.MAX_VALUE })
                )
            }
            .sortedBy { it.focal }
        if (unique.isEmpty()) return emptyList()

        // 主摄 = CameraX 默认后置选中的那颗，比按焦距猜可靠得多
        val defaultId = runCatching {
            CameraSelector.DEFAULT_BACK_CAMERA.filter(p.availableCameraInfos)
                .firstOrNull()?.let { Camera2CameraInfo.from(it).cameraId }
        }.getOrNull()
        val mainFocal = unique.firstOrNull { it.id == defaultId }?.focal
            ?: unique.getOrNull(1)?.focal
            ?: unique[0].focal

        return unique.mapIndexed { i, raw ->
            val ratio = if (mainFocal > 0f) raw.focal / mainFocal else 1f
            // 焦距比够小，或者这台逻辑相机自己就能退到 0.5x，都算超广角槽位
            val ultra = ratio < 0.75f || raw.minZoom <= 0.6f
            val (label, name) = when {
                ultra && i == 0 -> "0.5x" to "超广角"
                ratio < 1.35f -> "1x" to "主摄"
                else -> "${ratio.roundToInt()}x" to "长焦"
            }
            Lens(raw.id, raw.focal, raw.minZoom, label, name)
        }
    }

    // ---------------------------------------------------------------- 绑定
    fun start(owner: LifecycleOwner, previewView: PreviewView, listener: Listener) {
        this.owner = owner
        this.previewView = previewView
        this.listener = listener

        val future = ProcessCameraProvider.getInstance(context)
        future.addListener({
            val p = try {
                future.get()
            } catch (e: Exception) {
                Log.e(TAG, "相机服务不可用", e)
                listener.onInfo("相机服务不可用：${e.message ?: e.javaClass.simpleName}")
                return@addListener
            }
            provider = p
            try {
                p.unbindAll()
                lensList = scanBackLenses(p)
                Log.i(
                    TAG,
                    "后置镜头 ${lensList.size} 颗: " + lensList.joinToString {
                        "id=${it.id} ${"%.2f".format(it.focal)}mm z≥${it.minZoom} → ${it.label}/${it.name}"
                    }
                )
                // 默认压到最广那颗（超广角），对 SfM 重叠度最友好
                lensIndex = lensList.indexOfFirst { it.isUltra }.let { if (it >= 0) it else 0 }
                bind(lensList.getOrNull(lensIndex)?.id)
            } catch (e: Exception) {
                Log.e(TAG, "相机启动失败", e)
                listener.onInfo("相机启动失败：${e.message ?: e.javaClass.simpleName}")
            }
        }, mainExecutor)
    }

    /**
     * 用指定物理镜头重绑 Preview + ImageAnalysis。
     *
     * cameraId 为 null 时退回 `DEFAULT_BACK_CAMERA`（单摄机型的正常路径）。
     * 任何异常都必须把 message 回给 UI —— 静默黑屏是最难查的故障。
     */
    @OptIn(ExperimentalCamera2Interop::class)
    private fun bind(cameraId: String?) {
        val p = provider ?: return
        val own = owner ?: return
        val pv = previewView ?: return
        val cb = listener ?: return

        try {
            p.unbindAll()
            imageAnalysis?.clearAnalyzer()

            val selector = if (cameraId != null) {
                CameraSelector.Builder()
                    .addCameraFilter { infos ->
                        infos.filter { info ->
                            runCatching {
                                Camera2CameraInfo.from(info).cameraId == cameraId
                            }.getOrDefault(false)
                        }
                    }
                    .build()
            } else {
                CameraSelector.DEFAULT_BACK_CAMERA
            }

            // PreviewView 必须在绑定前拿到 surfaceProvider
            val preview = Preview.Builder().build().also {
                it.setSurfaceProvider(pv.surfaceProvider)
            }
            val analysis = ImageAnalysis.Builder()
                .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_RGBA_8888)
                .build()
            analysis.setAnalyzer(executor) { proxy -> handleFrame(proxy, cb) }
            imageAnalysis = analysis

            val cam = p.bindToLifecycle(own, selector, preview, analysis)
            camera = cam
            camera2Control = Camera2CameraControl.from(cam.cameraControl)

            // 绑定后读一次变焦能力，首帧前可能为 null，一律兜底 1x，绝不 !!
            val zs = cam.cameraInfo.zoomState.value
            minZoomRatio = zs?.minZoomRatio ?: 1f
            maxZoomRatio = zs?.maxZoomRatio ?: 1f
            runCatching { cam.cameraControl.setZoomRatio(minZoomRatio) }
                .onFailure { Log.w(TAG, "初始变焦失败: ${it.message}") }
            zoomRatio = minZoomRatio

            currentLens()?.let { onLensChanged?.invoke(it) }
            cb.onInfo(describeCurrent())
        } catch (e: Exception) {
            Log.e(TAG, "相机绑定失败", e)
            cb.onInfo("相机启动失败：${e.message ?: e.javaClass.simpleName}")
        }
    }

    /** 切到下一颗后置镜头（循环）。单摄机型退回数字变焦。 */
    fun switchLens(): Lens? {
        if (lensList.size < 2) {
            // 单摄：没有物理镜头可换，只在 1x 与最广之间来回
            val zs = camera?.cameraInfo?.zoomState?.value
            val minZ = zs?.minZoomRatio ?: 1f
            val maxZ = zs?.maxZoomRatio ?: 1f
            val next = if (zoomRatio > minZ + 0.05f) minZ else 1f
            runCatching { camera?.cameraControl?.setZoomRatio(next.coerceIn(minZ, maxZ)) }
            zoomRatio = next
            listener?.onInfo(
                if (next <= minZ + 0.05f) "这机器只有一颗后置，已切到最广 ${"%.1f".format(minZ)}x"
                else "这机器只有一颗后置，已切回 1x"
            )
            return currentLens()
        }
        lensIndex = (lensIndex + 1) % lensList.size
        val lens = lensList[lensIndex]
        bind(lens.id)
        return lens
    }

    private fun describeCurrent(): String {
        val lens = currentLens()
            ?: return "相机就绪（未识别到后置镜头）"
        val zoom = if (minZoomRatio < 0.99f) " ｜ 最广 ${"%.1f".format(minZoomRatio)}x" else ""
        return "${lens.name} (ID: ${lens.id}, ${"%.2f".format(lens.focal)}mm)$zoom"
    }

    /** 按钮上应该显示的倍率文字（物理镜头切换和纯数字变焦两条路径统一走这里）。 */
    fun currentLabel(): String {
        if (lensList.size >= 2) return currentLens()?.label ?: "1x"
        return if (minZoomRatio < 0.99f && zoomRatio <= minZoomRatio + 0.05f) "0.5x" else "1x"
    }

    // ---------------------------------------------------------------- 变焦
    /** 纯数字变焦（物理镜头切换之外的手动微调）。 */
    fun zoomTo(ratio: Float) {
        val cam = camera ?: return
        val r = ratio.coerceIn(minZoomRatio, maxZoomRatio)
        runCatching { cam.cameraControl.setZoomRatio(r) }
        zoomRatio = r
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
