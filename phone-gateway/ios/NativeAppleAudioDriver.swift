import Foundation
import COriginalCardNative

public struct NativeAppleAudioStatus: Sendable {
    public let installed: Bool
    public let sessionActive: Bool
    public let running: Bool
    public let inputFrames: UInt64
    public let outputFrames: UInt64
    public let inputSkipped: UInt64
    public let outputSkipped: UInt64
    public let lastAudioUnitStatus: Int32
    public let operationError: Int32
    public let cleanupError: Int32
}

/// Shared VoiceProcessingIO driver. The application, not SIP registration,
/// owns microphone permission and the platform audio session. Call setSessionActive
/// only after session activation; call false for interruption/didDeactivate.
/// This class does not itself implement AVAudioSession routing or CallKit.
public final class NativeAppleAudioDriver: NativeAudioDriver, @unchecked Sendable {
    public let configuration = NativeAudioConfiguration(source: "oc-voice", sourceDevice: "default",
                                                        player: "oc-voice", playerDevice: "default")
    private let lock = NSLock()
    private var pointer: OpaquePointer?
    private var active = false
    private var closed = false
    private var operation: Int32 = 0
    private var cleanup: Int32 = 0
    private var last = oc_apple_audio_stats()
    public init() {}

    public func install() -> Int32 {
        lock.lock(); defer { lock.unlock() }
        guard !closed else { return ECANCELED }
        guard pointer == nil else { return EBUSY }
        operation = oc_apple_audio_create(&pointer)
        if operation == 0, let pointer, active { operation = oc_apple_audio_set_active(pointer, true) }
        return operation
    }
    public func setSessionActive(_ active: Bool) throws {
        lock.lock()
        if closed {
            // Runtime teardown may precede the coordinator's terminal event.
            // Releasing an already cleanly stopped driver is idempotent;
            // activation or an uncertain disposal must still fail.
            let error = active ? ECANCELED : cleanup
            lock.unlock()
            if error != 0 { throw NativeCallFailure(code: error) }
            return
        }
        self.active = active
        operation = pointer.map { oc_apple_audio_set_active($0, active) } ?? 0
        let error = operation
        lock.unlock()
        if error != 0 { throw NativeCallFailure(code: error) }
    }
    public var status: NativeAppleAudioStatus {
        lock.lock(); defer { lock.unlock() }
        if let pointer { _ = oc_apple_audio_observe(pointer, &last) }
        return NativeAppleAudioStatus(installed: pointer != nil, sessionActive: active,
            running: pointer != nil && last.running, inputFrames: last.input_frames,
            outputFrames: last.output_frames, inputSkipped: last.input_skipped,
            outputSkipped: last.output_skipped, lastAudioUnitStatus: last.last_os_status,
            operationError: operation, cleanupError: cleanup)
    }
    public var cleanupError: Int32 { lock.lock(); defer { lock.unlock() }; return cleanup }
    public func close() {
        lock.lock(); defer { lock.unlock() }
        guard !closed else { return }
        closed = true; active = false
        if let pointer {
            _ = oc_apple_audio_observe(pointer, &last)
            cleanup = oc_apple_audio_close(pointer)
            self.pointer = nil
        }
    }
}
