// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "OriginalCardAPI",
    platforms: [.macOS(.v12), .iOS(.v16)],
    products: [.library(name: "OriginalCardAPI", targets: ["OriginalCardAPI"])],
    targets: [
        .target(name: "OriginalCardAPI", path: ".",
                exclude: ["OriginalCardApp.swift", "VoiceWebView.swift", "NativeCallControl.c", "NativeCallControl.h", "NativeGatewayRuntime.c", "NativeGatewayRuntime.h", "NativeCallQueue.c", "NativeCallQueue.h", "NativeCall.modulemap", "NativeCallClient.swift", "NativeGatewayConnection.swift", "NativeAppleAudioDriver.swift", "NativeAudioSession.swift", "NativeSystemCalls.swift", "NativeCallKitProvider.swift", "NativePhoneModel.swift", "NativePhoneView.swift", "NativeAppleAudio.c", "NativeAppleAudio.h", "NativeAppleTrust.c", "NativeAppleTrust.h", "NativeSipTransport.patch", "NativeIceMedia.patch", "NativeSipMetadata.patch", "native-websocket.js", "Info.plist", "OriginalCard.xcodeproj", "Tests", "NATIVE_CORE_NOTICES.txt", "native_core_build.json"],
                sources: ["GatewayAPI.swift"]),
        .executableTarget(name: "GatewayAPIChecks", dependencies: ["OriginalCardAPI"], path: "Tests",
                          exclude: ["check_model.py", "check_voice_bridge.mjs", "check_voice_page.py", "native_media_probe.c", "check_native_sip.py", "build_native_sip.py", "build_native_ios.py", "check_native_swift.py", "native_swift_fixture.c", "native_swift_fixture.h", "NativeCallClientChecks.swift", "native_runtime_fixture.c", "native_runtime_fixture.h", "NativeRuntimeChecks.swift", "NativeAppleAudioChecks.swift", "NativeSystemCallsChecks.swift", "NativePhoneModelChecks.swift", "native_apple_audio_checks.c", "native_apple_media_fixture.c", "native_apple_audio_checks.h", "check_native_apple_audio.py", "check_native_runtime.py", "native_readiness_lab.py", "native_transport_probe.c", "check_native_transport.py", "native_registration_probe.c", "check_native_registration.py", "check_native_gateway_media.py", "native_gateway_media_probe.c", "native_browser_media_probe.mjs", "test_native_gateway_media.py", "__pycache__"],
                          sources: ["GatewayAPITests.swift"])
    ]
)
