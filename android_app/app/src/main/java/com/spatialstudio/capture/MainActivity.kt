package com.spatialstudio.capture

import android.Manifest
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.camera.view.PreviewView
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat

private val Ink = Color(0xFF08090C)
private val Panel = Color(0xCC16181E)
private val Accent = Color(0xFF4D8DFF)
private val Ok = Color(0xFF34D399)
private val Warn = Color(0xFFFBBF24)

/**
 * 原生采集页。
 *
 * 与网页版 `<host>:8443/capture` 功能等价，但多了两件浏览器做不到的事：
 * ① 真正的 AE/AWB 硬件锁定（浏览器只能拿到连续自动模式）；
 * ② 超广角物理相机直连（浏览器的 facingMode 拿不到多摄切换）。
 *
 * 用法：电脑端工作台会显示 `192.168.x.x:8000`，把它填进来即可。
 * 走明文 8000（ws://），避开 8443 自签名证书被 Android 系统网络策略拦截的问题。
 */
class MainActivity : ComponentActivity() {

    private var engine: CameraEngine? = null
    private var client: StreamClient? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        engine = CameraEngine(this)

        setContent {
            MaterialTheme(colorScheme = darkColorScheme()) {
                ScannerScreen(
                    engine = engine!!,
                    onCreateClient = { onState, onFrame ->
                        StreamClient(onState, onFrame).also { client = it }
                    },
                )
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        engine?.stop()
        client?.close()
    }
}

@Composable
private fun ScannerScreen(
    engine: CameraEngine,
    onCreateClient: (onState: (Boolean, String) -> Unit,
                     onFrame: (Int, Int, String) -> Unit) -> StreamClient,
) {
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current

    var hasPermission by remember {
        mutableStateOf(
            ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) ==
                PackageManager.PERMISSION_GRANTED
        )
    }
    var host by remember { mutableStateOf("192.168.1.100:8000") }
    var connected by remember { mutableStateOf(false) }
    var stateText by remember { mutableStateOf("未连接") }
    var accepted by remember { mutableStateOf(0) }
    var target by remember { mutableStateOf(65) }
    var message by remember { mutableStateOf("把电脑上显示的地址填进来") }
    var pushing by remember { mutableStateOf(false) }
    var locked by remember { mutableStateOf(false) }

    val launcher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted -> hasPermission = granted }

    LaunchedEffect(Unit) {
        if (!hasPermission) launcher.launch(Manifest.permission.CAMERA)
    }

    val previewView = remember {
        PreviewView(context).apply { scaleType = PreviewView.ScaleType.FILL_CENTER }
    }

    var client by remember { mutableStateOf<StreamClient?>(null) }

    LaunchedEffect(hasPermission) {
        if (hasPermission) {
            // Listener 有两个回调，不能用尾随 lambda，必须写完整匿名对象
            engine.start(lifecycleOwner, previewView, object : CameraEngine.Listener {
                override fun onJpeg(bytes: ByteArray) {
                    client?.sendJpeg(bytes)
                }

                override fun onInfo(text: String) {
                    message = text
                }
            })
            engine.onLockChanged = { locked = it }
        }
    }

    Box(Modifier.fillMaxSize().background(Ink)) {
        if (hasPermission) {
            AndroidView(factory = { previewView }, modifier = Modifier.fillMaxSize())
        } else {
            Text(
                "需要相机权限才能扫描",
                color = Color.White,
                modifier = Modifier.align(Alignment.Center),
            )
        }

        // ---------------- 顶部状态 ----------------
        Column(
            Modifier
                .align(Alignment.TopCenter)
                .padding(12.dp)
                .fillMaxWidth()
                .clip(RoundedCornerShape(18.dp))
                .background(Panel)
                .padding(14.dp)
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Spatial Studio 3D", color = Color.White, fontWeight = FontWeight.SemiBold)
                Spacer(Modifier.width(10.dp))
                Box(
                    Modifier.size(8.dp).clip(CircleShape)
                        .background(if (connected) Ok else Color(0xFF8B95A4))
                )
                Spacer(Modifier.width(6.dp))
                Text(stateText, color = Color(0xFFA7B0BD), fontSize = 12.sp)
            }
            Spacer(Modifier.height(8.dp))
            Text(message, color = Color(0xFFA7B0BD), fontSize = 12.sp)
            Spacer(Modifier.height(4.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    if (locked) "曝光/对焦已锁定" else "曝光自动（点画面可锁定）",
                    color = if (locked) Warn else Color(0xFFA7B0BD),
                    fontSize = 11.sp,
                )
                Spacer(Modifier.weight(1f))
                TextButton(
                    onClick = { engine.toggleLock() },
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                ) {
                    Text(if (locked) "解锁" else "锁定", fontSize = 12.sp, color = Accent)
                }
            }
            Spacer(Modifier.height(4.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(
                    value = host,
                    onValueChange = { host = it },
                    singleLine = true,
                    label = { Text("电脑地址 IP:端口", fontSize = 11.sp) },
                    modifier = Modifier.weight(1f),
                )
                Spacer(Modifier.width(8.dp))
                Button(
                    onClick = {
                        if (!connected) {
                            val c = onCreateClient(
                                { ok, text -> connected = ok; stateText = text },
                                { acc, tgt, msg ->
                                    // acc < 0 表示后端这次只发了状态/提示，不动帧数
                                    if (acc >= 0) accepted = acc
                                    if (tgt > 0) target = tgt
                                    if (msg.isNotBlank()) message = msg
                                },
                            )
                            client = c
                            c.connect(host.trim(), secure = false, deviceLabel = "Android 原生")
                        } else {
                            client?.close()
                            connected = false
                            stateText = "已断开"
                        }
                    },
                    colors = ButtonDefaults.buttonColors(
                        containerColor = if (connected) Color(0xFF2A2F3A) else Accent
                    ),
                ) { Text(if (connected) "断开" else "连接") }
            }
        }

        // ---------------- 进度 ----------------
        Column(
            Modifier.align(Alignment.CenterEnd).padding(16.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text(
                "$accepted",
                color = Color.White,
                fontSize = 34.sp,
                fontWeight = FontWeight.Bold,
            )
            Text("/ $target 帧", color = Color(0xFFA7B0BD), fontSize = 11.sp)
            Spacer(Modifier.height(8.dp))
            LinearProgressIndicator(
                progress = { (accepted.toFloat() / target.coerceAtLeast(1)).coerceIn(0f, 1f) },
                modifier = Modifier.width(86.dp).height(5.dp).clip(RoundedCornerShape(3.dp)),
                color = if (accepted >= target) Ok else Accent,
            )
        }

        // ---------------- 底部按钮 ----------------
        Row(
            Modifier
                .align(Alignment.BottomCenter)
                .padding(12.dp)
                .fillMaxWidth()
                .clip(RoundedCornerShape(20.dp))
                .background(Panel)
                .padding(8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Button(
                onClick = {
                    pushing = !pushing
                    engine.pushing = pushing
                    if (pushing) client?.start() else client?.pause()
                    message = if (pushing) "扫描中，请慢慢走动" else "已暂停"
                },
                modifier = Modifier.weight(1f).height(48.dp),
                colors = ButtonDefaults.buttonColors(
                    containerColor = if (pushing) Color(0xFFEF4444) else Color(0xFF2A2F3A)
                ),
            ) { Text(if (pushing) "暂停" else "开始扫描", fontSize = 14.sp) }

            Button(
                onClick = {
                    pushing = false
                    engine.pushing = false
                    client?.finish()
                    message = "已提交，电脑开始训练"
                },
                enabled = accepted >= 8,
                modifier = Modifier.weight(1.3f).height(48.dp),
                colors = ButtonDefaults.buttonColors(containerColor = Accent),
            ) { Text("完成并建模", fontSize = 14.sp) }
        }

        if (!hasPermission) {
            LaunchedEffect(Unit) { message = "请授予相机权限" }
        }
    }
}
