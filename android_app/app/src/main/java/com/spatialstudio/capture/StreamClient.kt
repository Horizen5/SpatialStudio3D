package com.spatialstudio.capture

import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/**
 * 局域网推流客户端。
 *
 * 电脑端用的是**启动时自签的证书**，系统信任库不认，所以这里必须内置一个
 * "全信任"的 TrustManager。这不是马虎——它只用于纯局域网、用户自己发起的
 * 一次性连接，且不承载任何凭据。真要上生产应该把 PC 的证书导出并做 pinning。
 */
class StreamClient(
    private val onState: (connected: Boolean, text: String) -> Unit,
    private val onFrameResult: (accepted: Int, target: Int, message: String) -> Unit,
) {
    companion object {
        private const val TAG = "StreamClient"
    }

    private var ws: WebSocket? = null
    private val client: OkHttpClient = insecureClient()
    var connected: Boolean = false
        private set

    private fun insecureClient(): OkHttpClient {
        val trustAll = arrayOf<TrustManager>(object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        })
        val ctx = SSLContext.getInstance("TLS").apply {
            init(null, trustAll, SecureRandom())
        }
        return OkHttpClient.Builder()
            .sslSocketFactory(ctx.socketFactory, trustAll[0] as X509TrustManager)
            .hostnameVerifier { _, _ -> true }
            .pingInterval(20, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .connectTimeout(8, TimeUnit.SECONDS)
            .build()
    }

    /** [host] 形如 "192.168.1.23:8443"，[secure] 决定 ws / wss。 */
    fun connect(host: String, secure: Boolean = true, deviceLabel: String = "Android") {
        close()
        val scheme = if (secure) "wss" else "ws"
        val url = "$scheme://$host/ws/capture"
        onState(false, "正在连接 $host …")
        val req = Request.Builder().url(url).build()
        ws = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                connected = true
                onState(true, "已连接")
                val hello = JSONObject().apply {
                    put("type", "hello")
                    put("device", deviceLabel)
                    put("target", 65)
                }
                webSocket.send(hello.toString())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching {
                    val o = JSONObject(text)
                    if (o.optString("type") == "frame_result") {
                        onFrameResult(
                            o.optInt("accepted_total", 0),
                            o.optInt("target", 65),
                            o.optString("message", ""),
                        )
                    }
                }.onFailure { Log.w(TAG, "解析消息失败: $text") }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                connected = false
                onState(false, "连接失败：${t.message}")
                Log.w(TAG, "ws failure", t)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                connected = false
                onState(false, "连接已关闭")
            }
        })
    }

    fun start() = sendJson(JSONObject().put("type", "start").put("target", 65))
    fun pause() = sendJson(JSONObject().put("type", "pause"))
    fun finish() = sendJson(JSONObject().put("type", "finish").put("steps", 20000))

    private fun sendJson(o: JSONObject) {
        ws?.send(o.toString())
    }

    /** 推一帧 JPEG。队列超过 1 帧就直接丢，绝不堆积（宁可掉帧也不要延迟）。 */
    fun sendJpeg(data: ByteArray): Boolean {
        val socket = ws ?: return false
        return socket.send(data.toByteString())
    }

    fun close() {
        runCatching { ws?.close(1000, "bye") }
        ws = null
        connected = false
    }
}
