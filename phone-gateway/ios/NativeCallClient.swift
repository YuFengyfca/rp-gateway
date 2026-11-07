import Foundation
import COriginalCardNative

public struct NativeCallFailure: Error, Equatable, Sendable {
    public let code: Int32
}

public struct NativeGatewayDestination: Equatable, Sendable {
    public enum Device: String, Sendable {
        case original, xiaomi
        public var displayName: String { self == .original ? "TYYH" : "MI" }
    }
    public enum SIMSlot: UInt32, Sendable { case one = 1, two = 2 }
    public let number: String
    public let device: Device
    public let simSlot: SIMSlot
    public var uri: String {
        "sip:\(device == .original ? "9901" : "9902")\(number)@works.caufo.me"
    }

    public init(number: String, device: Device, simSlot: SIMSlot) throws {
        let normalized = number.components(separatedBy: .whitespacesAndNewlines).joined()
            .replacingOccurrences(of: "(", with: "").replacingOccurrences(of: ")", with: "")
            .replacingOccurrences(of: "-", with: "")
        guard normalized.range(of: "^(?:\\+?[1-9][0-9]{6,14}|10010)$", options: .regularExpression)
            == normalized.startIndex..<normalized.endIndex else { throw NativeCallFailure(code: EINVAL) }
        self.number = normalized; self.device = device; self.simSlot = simSlot
    }
}

public struct NativeCallSnapshot: Equatable, Sendable {
    public enum Phase: UInt32, Sendable {
        case idle, incoming, outgoing, ringing, answering, active, ending, ended
        case unknown = 255
    }
    public let token: UInt64
    public let phase: Phase
    public let muted: Bool
    public let mediaSecure: Bool
    public let activeMilliseconds: UInt64
    public let peer: String
    public let incomingDevice: NativeGatewayDestination.Device?
    public let incomingSIMSlot: NativeGatewayDestination.SIMSlot?
    public let incomingCallID: UUID?

    init(_ state: oc_call_snapshot) {
        token = state.token
        phase = Phase(rawValue: state.phase.rawValue) ?? .unknown
        muted = state.muted
        mediaSecure = state.media_secure
        activeMilliseconds = state.active_milliseconds
        var peerBytes = state.peer
        peer = withUnsafeBytes(of: &peerBytes) {
            String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self)
        }
        switch state.incoming_device {
        case OC_DEVICE_ORIGINAL: incomingDevice = .original
        case OC_DEVICE_XIAOMI: incomingDevice = .xiaomi
        default: incomingDevice = nil
        }
        incomingSIMSlot = NativeGatewayDestination.SIMSlot(rawValue: state.incoming_sim_slot)
        var identityBytes = state.incoming_call_id
        let identity = withUnsafeBytes(of: &identityBytes) {
            String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self)
        }
        incomingCallID = UUID(uuidString: identity)
    }
}

private final class NativePending {
    let continuation: CheckedContinuation<NativeCallSnapshot, Error>
    init(_ continuation: CheckedContinuation<NativeCallSnapshot, Error>) {
        self.continuation = continuation
    }
}

private func nativeResult(_ error: Int32, _ state: UnsafePointer<oc_call_snapshot>?,
                          _ arg: UnsafeMutableRawPointer?) {
    guard let arg else { return }
    let pending = Unmanaged<NativePending>.fromOpaque(arg).takeRetainedValue()
    if error != 0 {
        pending.continuation.resume(throwing: NativeCallFailure(code: error))
    } else if let state {
        pending.continuation.resume(returning: NativeCallSnapshot(state.pointee))
    } else {
        pending.continuation.resume(throwing: NativeCallFailure(code: EPROTO))
    }
}

private func nativeEvent(_ state: UnsafePointer<oc_call_snapshot>?,
                         _ arg: UnsafeMutableRawPointer?) {
    guard let state, let arg else { return }
    let box = Unmanaged<NativeQueueBox>.fromOpaque(arg).takeUnretainedValue()
    box.events.yield(NativeCallSnapshot(state.pointee))
}

private func nativeClosed(_ arg: UnsafeMutableRawPointer?) {
    guard let arg else { return }
    let box = Unmanaged<NativeQueueBox>.fromOpaque(arg).takeRetainedValue()
    box.didClose()
}

/* The lock also pins the opaque C queue's lifetime during submit/close. The C
 * closed callback revokes it under this lock before native code frees it. */
private final class NativeQueueBox: @unchecked Sendable {
    let lock = NSLock()
    var queue: OpaquePointer?
    let events: AsyncStream<NativeCallSnapshot>.Continuation
    var onClosed: (@Sendable () -> Void)?
    var closeWaiters: [CheckedContinuation<Void, Error>] = []

    init(events: AsyncStream<NativeCallSnapshot>.Continuation,
         onClosed: @escaping @Sendable () -> Void) {
        self.events = events
        self.onClosed = onClosed
    }

    func didClose() {
        lock.lock()
        queue = nil
        let waiters = closeWaiters
        closeWaiters.removeAll()
        let onClosed = onClosed
        self.onClosed = nil
        lock.unlock()
        events.finish()
        for waiter in waiters { waiter.resume() }
        onClosed?()
    }

    func submit(_ command: oc_call_command,
                continuation: CheckedContinuation<NativeCallSnapshot, Error>) {
        let pending = Unmanaged.passRetained(NativePending(continuation))
        var command = command
        lock.lock()
        let error = queue.map { oc_call_queue_submit($0, &command, nativeResult, pending.toOpaque()) } ?? ECANCELED
        lock.unlock()
        if error != 0 {
            pending.release()
            continuation.resume(throwing: NativeCallFailure(code: error))
        }
    }

    func requestClose() -> Int32 {
        lock.lock()
        defer { lock.unlock() }
        return queue.map { oc_call_queue_close($0) } ?? 0
    }

    func close(_ continuation: CheckedContinuation<Void, Error>) {
        lock.lock()
        guard let queue else { lock.unlock(); continuation.resume(); return }
        let error = oc_call_queue_close(queue)
        if error == 0 { closeWaiters.append(continuation) }
        lock.unlock()
        if error != 0 { continuation.resume(throwing: NativeCallFailure(code: error)) }
    }
}

/// Create on the initialized Baresip worker with an idle authenticated account.
/// Thereafter commands may be awaited from any Swift executor. Host setup,
/// transport authorization, platform audio and event-loop ownership stay with
/// the embedding service. onClosed may request event-loop stop; shut down
/// global libraries only after that callback and the worker loop have returned.
/// Task cancellation does not undo or retry an accepted native command.
public final class NativeCallClient: @unchecked Sendable {
    private let box: NativeQueueBox
    public let events: AsyncStream<NativeCallSnapshot>

    public convenience init(account: OpaquePointer, onClosed: @escaping @Sendable () -> Void) throws {
        try self.init(account: account, runtime: nil, onClosed: onClosed)
    }

    /// Call only in this runtime's REGISTERED callback, on its owner worker.
    /// The host pins the runtime until run has returned, then destroys it.
    /// Shutdown revokes the Swift queue before the runtime closes its account
    /// and audio driver; onClosed must not destroy the running runtime.
    public convenience init(runtime: OpaquePointer, onClosed: @escaping @Sendable () -> Void = {}) throws {
        try self.init(account: nil, runtime: runtime, onClosed: onClosed)
    }

    private init(account: OpaquePointer?, runtime: OpaquePointer?, onClosed: @escaping @Sendable () -> Void) throws {
        var continuation: AsyncStream<NativeCallSnapshot>.Continuation!
        events = AsyncStream(bufferingPolicy: .bufferingNewest(16)) { continuation = $0 }
        box = NativeQueueBox(events: continuation, onClosed: onClosed)
        let context = Unmanaged.passRetained(box)
        var queue: OpaquePointer?
        let error: Int32
        if let runtime {
            error = oc_gateway_runtime_attach_client(runtime, &queue, nativeEvent, nativeClosed, context.toOpaque())
        } else {
            error = oc_call_queue_create(&queue, account, nativeEvent, nativeClosed, context.toOpaque())
        }
        guard error == 0 else {
            context.release()
            continuation.finish()
            throw NativeCallFailure(code: error)
        }
        box.queue = queue
    }

    deinit { _ = box.requestClose() }

    private func perform(_ command: oc_call_command) async throws -> NativeCallSnapshot {
        try await withCheckedThrowingContinuation { box.submit(command, continuation: $0) }
    }

    /// Device and physical SIM slot are independent, fixed gateway choices.
    public func dial(_ destination: NativeGatewayDestination) async throws -> NativeCallSnapshot {
        try await dial(uri: destination.uri, simSlot: destination.simSlot.rawValue)
    }

    /// Internal generic SIP entry for the embedding host and loopback checks.
    /// Application callers use the validated gateway destination above.
    func dial(uri: String, simSlot: UInt32 = 0) async throws -> NativeCallSnapshot {
        let bytes = Array(uri.utf8)
        guard !bytes.isEmpty, bytes.count <= 512,
              bytes.allSatisfy({ $0 > 32 && $0 < 127 }) else {
            throw NativeCallFailure(code: EINVAL)
        }
        var command = oc_call_command()
        command.operation = OC_DIAL; command.sim_slot = simSlot
        withUnsafeMutableBytes(of: &command.uri) { $0.copyBytes(from: bytes + [0]) }
        return try await perform(command)
    }

    public func answer(token: UInt64) async throws -> NativeCallSnapshot {
        var command = oc_call_command(); command.operation = OC_ANSWER; command.token = token
        return try await perform(command)
    }
    public func hangup(token: UInt64) async throws -> NativeCallSnapshot {
        var command = oc_call_command(); command.operation = OC_HANGUP; command.token = token
        return try await perform(command)
    }
    public func mute(token: UInt64, muted: Bool) async throws -> NativeCallSnapshot {
        var command = oc_call_command(); command.operation = OC_MUTE; command.token = token; command.muted = muted
        return try await perform(command)
    }
    public func digit(token: UInt64, digit: Character) async throws -> NativeCallSnapshot {
        guard let value = digit.asciiValue, "0123456789*#ABCD".utf8.contains(value) else {
            throw NativeCallFailure(code: EINVAL)
        }
        var command = oc_call_command(); command.operation = OC_DIGIT; command.token = token; command.digit = CChar(value)
        return try await perform(command)
    }
    public func snapshot() async throws -> NativeCallSnapshot {
        var command = oc_call_command(); command.operation = OC_SNAPSHOT
        return try await perform(command)
    }
    public func shutdown() async throws {
        try await withCheckedThrowingContinuation { box.close($0) }
    }
}
