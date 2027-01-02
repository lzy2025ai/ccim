import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

// 默认服务器地址写在 local.properties 的 ccim.server（不进仓库），登录页可以改
val local = Properties().apply {
    rootProject.file("local.properties").takeIf { it.exists() }?.inputStream()?.use { load(it) }
}

android {
    namespace = "im.ccim.app"
    compileSdk = 36

    defaultConfig {
        applicationId = "im.ccim.app"
        minSdk = 26
        targetSdk = 36
        // 发版脚本（publish.sh）用 -Pccim.versionCode / -Pccim.versionName 传进来；平时直接编的按编译时间（2026 年起的分钟数），
        // 这样插线装的和服务器上发的谁新谁旧按时间比，后编的总能覆盖先编的
        versionCode = (findProperty("ccim.versionCode") as String?)?.toInt() ?: (System.currentTimeMillis() / 60000 - 29_453_760).toInt()
        versionName = (findProperty("ccim.versionName") as String?) ?: "0.1.0"
        buildConfigField("String", "DEFAULT_SERVER", "\"${local.getProperty("ccim.server", "")}\"")
    }

    buildTypes {
        release {
            // 精简代码和资源：安装包从 9 MB 左右降下来，下载、升级都快
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            // 自己用：release 也用调试签名，装到手机上不用另配证书
            signingConfig = signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
}

kotlin {
    jvmToolchain(17)
}

dependencies {
    val bom = platform("androidx.compose:compose-bom:2025.10.01")
    implementation(bom)
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.foundation:foundation")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-core")
    implementation("androidx.activity:activity-compose:1.11.0")
    implementation("androidx.core:core-ktx:1.17.0")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.9.4")
    implementation("androidx.lifecycle:lifecycle-process:2.9.4")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.squareup.okhttp3:okhttp-sse:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.9.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")
    implementation("io.coil-kt.coil3:coil-compose:3.3.0")
    implementation("io.coil-kt.coil3:coil-network-okhttp:3.3.0")
    implementation("com.mikepenz:multiplatform-markdown-renderer-m3:0.37.0")
    implementation("com.mikepenz:multiplatform-markdown-renderer-coil3:0.37.0")
    debugImplementation("androidx.compose.ui:ui-tooling")
    implementation("androidx.compose.ui:ui-tooling-preview")
}
