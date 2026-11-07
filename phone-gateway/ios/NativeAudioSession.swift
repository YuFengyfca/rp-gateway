import Foundation

public enum NativeAudioOutput: Sendable { case receiver, speaker, accessory, unknown }
public enum NativeAudioActivationOwner: Sendable { case application, systemCall }

/// Platform operations are serialized with call ownership on the main actor.
/// configureVoice must not activate audio or request microphone permission.
@MainActor public protocol NativeAudioSessionPlatform: AnyObject {
    var microphoneAuthorized: Bool { get }
    var output: NativeAudioOutput { get }
    func configureVoice() throws
    func activate() throws
    func deactivate() throws
    func setSpeaker(_ enabled: Bool) throws
}

public enum NativeAudioSessionFailure: Error { case microphoneDenied, busy, staleCall, invalidState }

/// Owns activation and route preference for one call. SIP registration alone
/// never starts recording. A fresh UUID also isolates reused native call tokens.
@MainActor public final class NativeAudioSession {
    public enum Phase: Sendable { case idle, prepared, active, interrupted, failed }
    public private(set) var phase: Phase = .idle
    public private(set) var lease: UUID?
    public private(set) var requestedOutput: NativeAudioOutput = .receiver
    public private(set) var observedOutput: NativeAudioOutput = .unknown
    public private(set) var cleanupFailure: (any Error)?
    public var outputConfirmed: Bool { phase == .active && requestedOutput == observedOutput }
    private let driver: NativeAppleAudioDriver
    private let platform: any NativeAudioSessionPlatform
    private var owner: NativeAudioActivationOwner = .application
    private var activatedByApplication = false

    public init(driver: NativeAppleAudioDriver, platform: any NativeAudioSessionPlatform) {
        self.driver = driver; self.platform = platform
    }

    @discardableResult public func prepare(owner: NativeAudioActivationOwner) throws -> UUID {
        guard phase == .idle, lease == nil else { throw NativeAudioSessionFailure.busy }
        guard platform.microphoneAuthorized else { throw NativeAudioSessionFailure.microphoneDenied }
        try platform.configureVoice()
        let next = UUID(); lease = next; self.owner = owner
        requestedOutput = .receiver; observedOutput = .unknown; cleanupFailure = nil
        phase = .prepared
        return next
    }

    private func require(_ expected: UUID) throws {
        guard lease == expected else { throw NativeAudioSessionFailure.staleCall }
    }

    public func activate(_ expected: UUID) throws {
        try require(expected)
        guard owner == .application else { throw NativeAudioSessionFailure.invalidState }
        try start(expected, activatePlatform: true)
    }

    /// Call only from the owning CallKit didActivate callback, with its lease.
    public func systemDidActivate(_ expected: UUID) throws {
        try require(expected)
        guard owner == .systemCall else { throw NativeAudioSessionFailure.invalidState }
        try start(expected, activatePlatform: false)
    }

    private func start(_ expected: UUID, activatePlatform: Bool) throws {
        try require(expected)
        if phase == .active { return }
        guard phase == .prepared || phase == .interrupted else { throw NativeAudioSessionFailure.invalidState }
        do {
            if activatePlatform { try platform.activate(); activatedByApplication = true }
            try platform.setSpeaker(requestedOutput == .speaker)
            observedOutput = platform.output
            try driver.setSessionActive(true)
            phase = .active
        } catch {
            let failure = error
            do { try driver.setSessionActive(false) } catch { cleanupFailure = error }
            if activatedByApplication {
                do { try platform.deactivate(); activatedByApplication = false }
                catch { cleanupFailure = error }
            }
            observedOutput = .unknown
            phase = cleanupFailure == nil ? .prepared : .failed
            throw failure
        }
    }

    public func setSpeaker(_ enabled: Bool, lease expected: UUID) throws {
        try require(expected)
        guard phase == .active else { throw NativeAudioSessionFailure.invalidState }
        // An API error preserves the old requested state. Even API success
        // is not output confirmation until the observed route agrees.
        defer { observedOutput = platform.output }
        try platform.setSpeaker(enabled)
        requestedOutput = enabled ? .speaker : .receiver
    }

    public func routeChanged(_ expected: UUID) throws {
        try require(expected)
        guard phase == .active else { return }
        observedOutput = platform.output
    }

    public func interrupted(_ expected: UUID) throws {
        try require(expected)
        guard phase == .active else { return }
        do { try driver.setSessionActive(false) }
        catch { cleanupFailure = error; phase = .failed; throw error }
        // The OS has deactivated the session. Don't issue a competing deactivate.
        activatedByApplication = false; observedOutput = .unknown; phase = .interrupted
    }

    public func interruptionEnded(_ expected: UUID, shouldResume: Bool) throws {
        try require(expected)
        guard phase == .interrupted, shouldResume, owner == .application else { return }
        try start(expected, activatePlatform: true)
    }

    public func end(_ expected: UUID) throws {
        try require(expected)
        // Stop both capture and playback before releasing the platform session.
        do { try driver.setSessionActive(false) }
        catch { cleanupFailure = error; phase = .failed; throw error }
        if activatedByApplication {
            do { try platform.deactivate(); activatedByApplication = false }
            catch { cleanupFailure = error; phase = .failed; throw error }
        }
        lease = nil; requestedOutput = .receiver; observedOutput = .unknown
        cleanupFailure = nil; phase = .idle
    }
}

#if os(iOS)
import AVFAudio

/// iPhone adapter; only the AVAudioSession callbacks, not SIP events, should
/// invoke systemDidActivate/interrupted on a systemCall-owned session.
@MainActor public final class AppleAudioSessionPlatform: NativeAudioSessionPlatform {
    private let session = AVAudioSession.sharedInstance()
    public init() {}
    public var microphoneAuthorized: Bool {
        if #available(iOS 17, *) { return AVAudioApplication.shared.recordPermission == .granted }
        return session.recordPermission == .granted
    }
    public func requestMicrophonePermission() async -> Bool {
        await withCheckedContinuation { continuation in
            if #available(iOS 17, *) {
                AVAudioApplication.requestRecordPermission { continuation.resume(returning: $0) }
            } else { session.requestRecordPermission { continuation.resume(returning: $0) } }
        }
    }
    public var output: NativeAudioOutput {
        let outputs = session.currentRoute.outputs
        guard outputs.count == 1, let output = outputs.first else { return .unknown }
        switch output.portType {
        case .builtInReceiver: return .receiver
        case .builtInSpeaker: return .speaker
        case .headphones, .bluetoothHFP, .bluetoothA2DP, .bluetoothLE, .usbAudio, .carAudio: return .accessory
        default: return .unknown
        }
    }
    public func configureVoice() throws {
        // voiceChat, unlike videoChat/defaultToSpeaker, keeps the receiver as
        // the normal built-in route. Connected headsets are not mislabeled.
        try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
    }
    public func activate() throws { try session.setActive(true) }
    public func deactivate() throws { try session.setActive(false, options: [.notifyOthersOnDeactivation]) }
    public func setSpeaker(_ enabled: Bool) throws { try session.overrideOutputAudioPort(enabled ? .speaker : .none) }
}
#endif
