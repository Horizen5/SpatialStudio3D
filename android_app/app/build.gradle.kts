plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// 版本号唯一来源：只改这两行，APK 内版本、桌面图标长按信息、导出文件名一起变。
val appVersionName = "1.1.3"
val appVersionCode = 5

android {
    namespace = "com.spatialstudio.capture"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.spatialstudio.capture"
        minSdk = 26
        targetSdk = 34
        versionCode = appVersionCode
        versionName = appVersionName
        vectorDrawables { useSupportLibrary = true }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
        debug {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions { jvmTarget = "17" }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    composeOptions { kotlinCompilerExtensionVersion = "1.5.8" }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
            excludes += "/META-INF/DEPENDENCIES"
        }
    }

    lint { abortOnError = false }
}

dependencies {
    implementation("androidx.core:core-ktx:1.12.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.7.0")
    implementation("androidx.activity:activity-compose:1.8.2")

    implementation(platform("androidx.compose:compose-bom:2024.02.00"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")

    // CameraX 1.4.1：camera2 interop 用于 AE/AWB/AF 锁定
    implementation("androidx.camera:camera-core:1.4.1")
    implementation("androidx.camera:camera-camera2:1.4.1")
    implementation("androidx.camera:camera-lifecycle:1.4.1")
    implementation("androidx.camera:camera-view:1.4.1")

    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.7.3")

    // 扫电脑端二维码校准（17.x 是打包内置模型，不依赖 Google Play 服务，国产 ROM 可离线用）
    implementation("com.google.mlkit:barcode-scanning:17.2.0")
}

/**
 * 打包完自动把 APK 按版本号导出到工程根目录的 release/：
 *   ./gradlew exportApk  →  release/SpatialCapture-v1.1.0.apk
 * 这样文件名永远带版本，不会再出现一堆 "debug" 分不清是哪一版。
 */
tasks.register<Copy>("exportApk") {
    group = "build"
    description = "编译并把 APK 以版本号命名导出到 ../release/"
    dependsOn("assembleDebug")
    from(layout.buildDirectory.file("outputs/apk/debug/app-debug.apk"))
    into(rootProject.file("../release"))
    rename { "SpatialCapture-v$appVersionName.apk" }
}
