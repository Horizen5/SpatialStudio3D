package com.spatialstudio.capture

import android.net.Uri

/**
 * 配对信息：从深链 / 二维码里解析出来的三要素。
 *
 * 两种来源都支持，格式不同但语义一致：
 *
 * * 网页引导页的深链：`spatialcapture://pair?ip=192.168.1.5&port=8000&token=7KQ2MX`
 * * 电脑端二维码里的网址：`http://192.168.1.5:8000/pair?t=7KQ2MX`
 * * 兼容旧版网页二维码：`https://192.168.1.5:8443/capture?token=7KQ2MX`
 */
data class PairInfo(val ip: String, val port: Int, val token: String) {
    val host: String get() = "$ip:$port"
    val secure: Boolean get() = port == 8443
}

object Pairing {

    fun parse(raw: String?): PairInfo? {
        if (raw.isNullOrBlank()) return null
        val text = raw.trim()
        return runCatching {
            val uri = Uri.parse(text)
            when {
                uri.scheme?.startsWith("spatialcapture") == true -> {
                    val ip = uri.getQueryParameter("ip") ?: return@runCatching null
                    val port = uri.getQueryParameter("port")?.toIntOrNull() ?: 8000
                    val token = uri.getQueryParameter("token") ?: return@runCatching null
                    PairInfo(ip, port, token.uppercase())
                }

                uri.scheme == "http" || uri.scheme == "https" -> {
                    val ip = uri.host ?: return@runCatching null
                    val port = if (uri.port > 0) uri.port else if (uri.scheme == "https") 8443 else 8000
                    val token = uri.getQueryParameter("t")
                        ?: uri.getQueryParameter("token")
                        ?: ""
                    if (token.isBlank()) null else PairInfo(ip, port, token.uppercase())
                }

                else -> null
            }
        }.getOrNull()
    }

    /** 从「电脑端地址」输入框那种 `192.168.1.5:8000` 里抠出 ip / port。 */
    fun parseHostPort(raw: String, fallbackToken: String = ""): PairInfo? {
        val cleaned = raw.trim().removePrefix("http://").removePrefix("https://").trimEnd('/')
        if (cleaned.isBlank()) return null
        val parts = cleaned.split(":")
        val ip = parts.getOrNull(0)?.trim().orEmpty()
        if (ip.isBlank()) return null
        val port = parts.getOrNull(1)?.toIntOrNull() ?: 8000
        return PairInfo(ip, port, fallbackToken.uppercase())
    }
}
