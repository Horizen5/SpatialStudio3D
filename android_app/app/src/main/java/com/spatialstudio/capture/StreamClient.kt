package com.spatialstudio.capture

import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import java.util.concurrent.locks.ReentrantLock
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * 局域网推流客户端（/ws/phone）。
 *
 * 三个关键设计：
 *
 * 1. **配对令牌**：连的是 `ws://<ip>:<port>/ws/phone?token=XXXXXX`，
 *    令牌 30 秒一换，由扫码 / 深链带进来，不写死在代码里。
 * 2. **纯二进制**：JPEG 字节直接 `send(ByteString)`，绝不 Base64、不套 JSON 壳。
 *    服务端拿到就原样转发给 PC 前端，中间一次解码都不做。
 * 3. **单槽位丢帧**：`sendJpeg` 只把最新帧塞进一个 AtomicReference 槽位，
 *    由独立发送线程消费；网络还忙就覆盖掉旧帧（宁掉帧不涨延迟）。
 *    OkHttp 自己的发送队列会堆积，所以额外用 `queueSize()` 做背压。
 *
 * 电脑端默认走明文 ws + 8000：8443 是启动时自签的证书，Android 7+ 的系统网络策略
 * 会直接掐断非受信 CA 的 TLS 握手（onFailure 抛 SSLHandshakeException）。
 */
class StreamClient(
    private val onState: (connected: Boolean, text: String) -> Unit,
    private val onFrameResult: (accepted: Int, target: Int, message: String) -> Unit,
) {
    companion object {
        private const val TAG = "StreamClient"

        /** 发送队列上限：超过就先丢帧，别让延迟滚雪球。 */
        private const val MAX_QUEUE_BYTES = 512L * 1024L
    }

    private var ws: WebSocket? = null
    private val client: OkHttpClient = insecureClient()
    @Volatile
    var connected: Boolean = false
        private set

    /** 待发送槽位：只有一格，新帧直接覆盖旧帧。 */
    private val slot = AtomicReference<ByteArray?>(null)
    private val slotLock = ReentrantLock()
    private val slotCond = slotLock.newCondition()
    @Volatile
    private var running = true

    /** 已发出的帧计数（UI 可以拿去算真实发送 FPS）。 */
    val sentFrames = AtomicLong(0)

    private val senderThread = Thread({ senderLoop() }, "ss3d-sender").apply { isDaemon = true }

    init {
        senderThread.start()
    }

    private fun insecureClient(): OkHttpClient {
        val trustAll = arrayOf<TrustManager>(object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        })
        val ctx = SSLContext.getInstance("TLS").apply { init(null, trustAll, SecureRandom()) }
        return OkHttpClient.Builder()
            .sslSocketFactory(ctx.socketFactory, trustAll[0] as X509TrustManager)
            .hostnameVerifier { _, _ -> true }
            .pingInterval(20, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .connectTimeout(8, TimeUnit.SECONDS)
            .build()
    }

    /**
     * 唯一的发送循环：槽位有帧就发，没有就睡；网络堵着就丢掉这一帧。
     */
    private fun senderLoop() {
        while (running) {
            var frame: ByteArray? = null
            slotLock.lock()
            try {
                while (running && slot.get() == null) {
                    slotCond.await(500, TimeUnit.MILLISECONDS)
                }
                frame = slot.getAndSet(null)
            } catch (e: InterruptedException) {
                return
            } finally {
                slotLock.unlock()
            }

            val data = frame ?: continue
            val socket = ws ?: continue
            try {
                if (socket.queueSize() > MAX_QUEUE_BYTES) continue   // 背压：直接丢帧
                if (socket.send(data.toByteString())) sentFrames.incrementAndGet()
            } catch (e: Exception) {
                Log.w(TAG, "发送失败: ${e.message}")
            }
        }
    }

    /**
     * @param host  "192.168.1.5:8000"
     * @param token 六位配对令牌（为空时服务端会 4401 拒掉）
     */
    fun connect(host: String, token: String?, secure: Boolean = false, deviceLabel: String = "Android") {
        close()
        running = true
        val scheme = if (secure) "wss" else "ws"
        val query = if (token.isNullOrBlank()) "" else "?token=${token.trim().uppercase()}"
        val url = "$scheme://$host/ws/phone$query"
        onState(false, "正在配对 $host …")
        val req = Request.Builder().url(url).build()
        ws = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                connected = true
                onState(true, "已配对")
                val hello = JSONObject().apply {
                    put("type", "hello")
                    put("device", deviceLabel)
                    put("label", deviceLabel)
                    put("width", 1440)
                    put("height", 1080)
                    put("torch", false)
                    put("target", 65)
                }
                webSocket.send(hello.toString())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching {
                    val o = JSONObject(text)
                    when (o.optString("type")) {
                        // 服务端 4FPS 抽帧线程回的状态：captured / target / blur_ok
                        "status", "frame_result" -> onFrameResult(
                            o.optInt("captured", o.optInt("accepted_total", -1)),
                            o.optInt("target", 65),
                            when {
                                o.has("blur_ok") && !o.optBoolean("blur_ok", true) ->
                                    "画面偏糊或位移太小（${o.optString("reason", "")}）"
                                o.has("captured") -> ""
                                else -> o.optString("message", "")
                            },
                        )

                        "paired", "ack" -> onFrameResult(-1, 65, "已配对，可以开始扫描")
                        "started" -> onFrameResult(-1, 65, "电脑端已开始采集")
                        "paused" -> onFrameResult(-1, 65, "已暂停")
                        "finishing" -> onFrameResult(
                            o.optInt("frames", -1), 65, "已提交，电脑端开始训练…",
                        )
                        "error" -> onFrameResult(-1, 65, o.optString("message", "电脑端报错"))
                    }
                }.onFailure { Log.w(TAG, "解析消息失败: $text") }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                connected = false
                val code = response?.code
                onState(false, if (code == 4401) "配对令牌已失效，请重新扫码" else "连接失败：${t.message}")
                Log.w(TAG, "ws failure code=$code", t)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                connected = false
                onState(false, "连接已关闭")
            }
        })
    }

    fun start(target: Int = 65) = sendJson(JSONObject().put("cmd", "start").put("target", target))
    fun pause() = sendJson(JSONObject().put("cmd", "pause"))
    fun finish(steps: Int = 20000) = sendJson(JSONObject().put("cmd", "stop_build").put("steps", steps))

    /** 一帧 JPEG：只写槽位、唤醒发送线程，立刻返回，绝不阻塞相机线程。 */
    fun sendJpeg(data: ByteArray): Boolean {
        if (ws == null) return false
        slot.set(data)              // ★ 覆盖式写入：旧帧没发出去就直接被丢弃
        slotLock.lock()
        try {
            slotCond.signalAll()
        } finally {
            slotLock.unlock()
        }
        return true
    }

    private fun sendJson(o: JSONObject) {
        ws?.send(o.toString())
    }

    fun close() {
        running = false
        slot.set(null)
        slotLock.lock()
        try {
            slotCond.signalAll()
        } finally {
            slotLock.unlock()
        }
        runCatching { ws?.close(1000, "bye") }
        ws = null
        connected = false
    }
}
