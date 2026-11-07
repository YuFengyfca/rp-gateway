import java.security.MessageDigest

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val originalSimNativeVoipTrial = providers.gradleProperty("originalSimNativeVoipTrial").orNull ?: "false"
require(originalSimNativeVoipTrial == "true" || originalSimNativeVoipTrial == "false")
val originalSimDownlinkCaptureTrial = providers.gradleProperty("originalSimDownlinkCaptureTrial").orNull ?: "false"
require(originalSimDownlinkCaptureTrial == "true" || originalSimDownlinkCaptureTrial == "false")
val originalSimNativePcmTrial = providers.gradleProperty("originalSimNativePcmTrial").orNull ?: "false"
require(originalSimNativePcmTrial == "true" || originalSimNativePcmTrial == "false")
val originalSimRecognitionCaptureTrial = providers.gradleProperty("originalSimRecognitionCaptureTrial").orNull ?: "false"
require(originalSimRecognitionCaptureTrial == "true" || originalSimRecognitionCaptureTrial == "false")
val originalSimNativeDumpTrial = providers.gradleProperty("originalSimNativeDumpTrial").orNull ?: "false"
require(originalSimNativeDumpTrial == "true" || originalSimNativeDumpTrial == "false")
val originalSimNativeDuplexTrial = providers.gradleProperty("originalSimNativeDuplexTrial").orNull ?: "false"
require(originalSimNativeDuplexTrial == "true" || originalSimNativeDuplexTrial == "false")
val originalSimNativeSession = providers.gradleProperty("originalSimNativeSession").orNull ?: "false"
require(originalSimNativeSession == "true" || originalSimNativeSession == "false")
val originalSimNativeDialRoutes = providers.gradleProperty("originalSimNativeDialRoutes").orNull ?: "false"
require(originalSimNativeDialRoutes == "true" || originalSimNativeDialRoutes == "false")
require(originalSimNativeDialRoutes != "true" || originalSimNativeSession == "true")
val originalSimStartupBuffer = providers.gradleProperty("originalSimStartupBuffer").orNull
    ?: if (originalSimNativeSession == "true") "true" else "false"
require(originalSimStartupBuffer == "true" || originalSimStartupBuffer == "false")
require(originalSimStartupBuffer != "true" || originalSimNativeSession == "true")
// Native production capture waits for this App's owned media-release marker.
// A mismatched App must fail at build time rather than time out on a call.
require(originalSimNativeSession != "true" || originalSimStartupBuffer == "true")
val nativeCaptureOverride = providers.gradleProperty("originalSimCaptureBinary").orNull
val nativeProbeOverride = providers.gradleProperty("originalSimProbeJar").orNull
require(nativeProbeOverride == null || nativeCaptureOverride != null)
val nativeControllerOverride = providers.gradleProperty("originalSimControllerScript").orNull
require((nativeCaptureOverride == null) == (nativeControllerOverride == null))
require(nativeCaptureOverride == null || originalSimNativeSession == "true")
require(originalSimNativeSession != "true" || originalSimNativeDuplexTrial == "true")
require(originalSimNativeDuplexTrial != "true" || (originalSimNativePcmTrial == "true" && originalSimNativeDumpTrial == "false" && originalSimNativeVoipTrial == "false" && originalSimDownlinkCaptureTrial == "false" && originalSimRecognitionCaptureTrial == "false"))
require(originalSimNativeDumpTrial != "true" || (originalSimRecognitionCaptureTrial == "false" && originalSimNativeVoipTrial == "false" && originalSimDownlinkCaptureTrial == "false" && originalSimNativePcmTrial == "false"))
require(originalSimNativePcmTrial != "true" || (originalSimNativeVoipTrial == "false" && originalSimDownlinkCaptureTrial == "false"))
require(originalSimRecognitionCaptureTrial != "true" || (originalSimNativeVoipTrial == "false" && originalSimDownlinkCaptureTrial == "false" && originalSimNativePcmTrial == "false"))

// Only the sustained-call candidate carries native assets. Derive a manifest
// from the exact packaged files; default/legacy diagnostic APKs stay unchanged.
val nativeCallAssets = layout.buildDirectory.dir("generated/nativeCallAssets")
val prepareNativeCallAssets = tasks.register("prepareNativeCallAssets") {
    val voice = rootProject.projectDir.resolve("../../../outputs/phone-gateway/voice").canonicalFile
    val files = linkedMapOf(
        "native_call_audio.sh" to (nativeControllerOverride?.let { file(it).canonicalFile } ?: voice.resolve("native_call_audio.sh")),
        "original_sim_call.ko" to voice.resolve("original_sim_call.ko"),
        "voice_call_play" to voice.resolve("voice_call_play"),
        "voice_call_capture" to (nativeCaptureOverride?.let { file(it).canonicalFile } ?: voice.resolve("voice_call_capture")),
        "voice_route_control" to voice.resolve("voice_route_control"),
        "vendor-voip-probe.jar" to (nativeProbeOverride?.let { file(it).canonicalFile } ?: voice.resolve("call-state-probe.jar")),
        "preparing-call-probe.jar" to voice.resolve("preparing-call-probe.jar"),
    )
    inputs.files(files.values)
    outputs.dir(nativeCallAssets)
    doLast {
        val destination = nativeCallAssets.get().dir("native-call").asFile
        destination.mkdirs()
        // This directory is generated. Remove obsolete asset files so a
        // changed manifest cannot leave a previous candidate in the next APK.
        destination.listFiles()?.filter { it.name !in files.keys && it.name != "sha256.txt" }
            ?.forEach { require(it.isFile && it.delete()) { "Cannot remove obsolete native asset: ${it.name}" } }
        val manifest = files.map { (name, source) ->
            require(source.isFile) { "Missing native call asset: $name" }
            source.copyTo(destination.resolve(name), overwrite = true)
            val digest = MessageDigest.getInstance("SHA-256").digest(source.readBytes())
                .joinToString("") { "%02x".format(it.toInt() and 255) }
            "$digest  $name"
        }.joinToString("\n", postfix = "\n")
        destination.resolve("sha256.txt").writeText(manifest)
    }
}

android {
    namespace = "com.callagent.gateway"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.callagent.gateway"
        minSdk = 26
        targetSdk = 34
        versionCode = 450
        versionName = "1.2.0"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_VOIP_TRIAL", originalSimNativeVoipTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_DOWNLINK_CAPTURE_TRIAL", originalSimDownlinkCaptureTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_PCM_TRIAL", originalSimNativePcmTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_RECOGNITION_CAPTURE_TRIAL", originalSimRecognitionCaptureTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_DUMP_TRIAL", originalSimNativeDumpTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_DUPLEX_TRIAL", originalSimNativeDuplexTrial)
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_SESSION", originalSimNativeSession)
        buildConfigField("boolean", "ORIGINAL_SIM_NATIVE_DIAL_ROUTES", originalSimNativeDialRoutes)
        buildConfigField("boolean", "ORIGINAL_SIM_STARTUP_BUFFER", originalSimStartupBuffer)
    }

    // A release build is signed with the same debug key the debug build uses.
    // That is deliberate: it keeps the signature identical, so a release APK can
    // replace a debug one inside the Magisk module without PackageManager
    // rejecting it for a signature mismatch.  The point of building release here
    // is not secrecy, it is `debuggable=false` — ART compiles a debuggable app in
    // a deoptimizable mode with much weaker inlining, which costs real CPU in the
    // per-frame audio loops.
    signingConfigs {
        create("shared") {
            storeFile = file(System.getProperty("user.home") + "/.android/debug.keystore")
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            signingConfig = signingConfigs.getByName("shared")
        }
    }

    buildFeatures {
        buildConfig = true
    }
    if (originalSimNativeSession == "true") {
        sourceSets.getByName("main").assets.srcDir(nativeCallAssets)
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

if (originalSimNativeSession == "true") {
    tasks.matching { it.name.endsWith("Assets") && it.name.startsWith("merge") }.configureEach {
        dependsOn(prepareNativeCallAssets)
    }
}

dependencies {
    implementation(fileTree("../../../remote-sim-tools/shizuku") { include("*-13.1.5.aar") })
    implementation("androidx.core:core-ktx:1.12.0")
    implementation("androidx.appcompat:appcompat:1.6.1")
    implementation("com.google.android.material:material:1.11.0")
    implementation("androidx.constraintlayout:constraintlayout:2.1.4")
    testImplementation("junit:junit:4.13.2")
    androidTestImplementation("androidx.test:runner:1.7.0")
    androidTestImplementation("junit:junit:4.13.2")
}
