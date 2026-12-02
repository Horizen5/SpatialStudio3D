package com.spatialstudio.capture

import android.content.Context
import android.graphics.Bitmap
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraManager
import android.util.Log
import android.util.Size
import androidx.camera.camera2.interop.Camera2Interop
import androidx.camera.camera2.interop.ExperimentalCamera2Interop
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleOwner
import java.io.ByteArrayOutputStream
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 原生采集引擎：超广角优选 + AE/AWB 锁定 + JPEG 输出。
 *
 * 为什么用 ImageAnalysis 的 RGBA_8888 而不是 YUV？
 * CameraX 的 YUV→JPEG 需要手写 YuvImage 转换，不同机型 pixelStride 差异极大；
 * RGBA 直接 copyPixelsFromBuffer 就能拿到 Bitmap，稳定性高得多。
 * 代价是多一次格式转换，但 720p@8fps 完全扛得住。
 */
class CameraEngine(private val context: Context) {

    companion object {
        private const val TAG = "CameraEngine"
        private const val TARGET_W = 1280
        private const val TARGET_H = 720
    }

    interface Listener {
        fun onJpeg(bytes: ByteArray)
        fun onInfo(text: String)
    }

    private val executor = Executors.newSingleThreadExecutor()
    private var provider: ProcessCameraProvider? = null
    private var imageAnalysis: ImageAnalysis? = null
    private val busy = AtomicBoolean(false)

    var pushing: Boolean = false
    var minIntervalMs: Long = 125L          // ~8fps

    var lensLabel: String = "未选择"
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
            if (best == null || eq < best!!.second) best = id to eq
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
                                    CameraCharacteristics::class.java
                                    info.getCameraIdCompat() == cameraId
                                }.getOrDefault(false)
                            }.ifEmpty { infos }
                        }
                        .build()
                } else {
                    CameraSelector.DEFAULT_BACK_CAMERA
                }
                lensLabel = cameraId ?: "默认后置"
                listener.onInfo("镜头：$lensLabel")

                val previewBuilder = Preview.Builder()
                    .setTargetResolution(Size(TARGET_W, TARGET_H))
                // AE/AWB 锁死：整段扫描曝光恒定，否则自动曝光会把纹理"洗"掉
                Camera2Interop.Extender(previewBuilder).apply {
                    setCaptureRequestOption(
                        android.hardware.camera2.CaptureRequest.CONTROL_AE_LOCK, true
                    )
                    setCaptureRequestOption(
                        android.hardware.camera2.CaptureRequest.CONTROL_AWB_LOCK, true
                    )
                }

                val analysisBuilder = ImageAnalysis.Builder()
                    .setTargetResolution(Size(TARGET_W, TARGET_H))
                    .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                    .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_RGBA_8888)

                val analysis = analysisBuilder.build()
                analysis.setAnalyzer(executor) { proxy ->
                    handleFrame(proxy, listener)
                }
                imageAnalysis = analysis

                p.bindToLifecycle(
                    owner, selector, previewBuilder.build(), analysis
                )
                runCatching {
                    previewView.previewStreamState.observe(owner) { }
                }
            } catch (e: Exception) {
                Log.e(TAG, "相机启动失败", e)
                listener.onInfo("相机启动失败：${e.message}")
            }
        }, ContextCompat.getMainExecutor(context))
    }

    // ---------------------------------------------------------------- 取帧
    private fun handleFrame(proxy: ImageProxy, listener: Listener) {
        try {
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

            val out = ByteArrayOutputStream(256 * 1024)
            scaled.compress(Bitmap.CompressFormat.JPEG, 86, out)
            lastSent = now
            listener.onJpeg(out.toByteArray())
        } catch (e: Exception) {
            Log.w(TAG, "取帧失败: ${e.message}")
        } finally {
            busy.set(false)
            proxy.close()
        }
    }

    private var lastSent = 0L

    fun stop() {
        pushing = false
        runCatching { provider?.unbindAll() }
        runCatching { imageAnalysis?.clearAnalyzer() }
    }
}

/** CameraX 1.4+ 的 CameraInfo 有 getCameraId()；用反射兜住老版本。 */
private fun androidx.camera.core.CameraInfo.getCameraIdCompat(): String? = runCatching {
    androidx.camera.core.CameraInfo::class.java.getMethod("getCameraId").invoke(this) as? String
}.getOrNull()
