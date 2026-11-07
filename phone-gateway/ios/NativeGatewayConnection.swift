import Foundation
import COriginalCardNative

public struct NativeAudioConfiguration: Sendable {
    public let source: String
    public let sourceDevice: String
    public let player: String
    public let playerDevice: String
    public init(source: String, sourceDevice: String, player: String, playerDevice: String) {
        self.source = source; self.sourceDevice = sourceDevice
        self.player = player; self.playerDevice = playerDevice
    }
}

/// install/close run on the native owner worker. close must tolerate a partial
/// install. Implementations own their registered audio objects until close.
/// This interface does not provide an iPhone audio driver or select a route.
public protocol NativeAudioDriver: AnyObject, Sendable {
    var configuration: NativeAudioConfiguration { get }
    func install() -> Int32
    func close()
    var cleanupError: Int32 { get }
}
public extension NativeAudioDriver { var cleanupError: Int32 { 0 } }

public struct NativeGatewayStatus: Equatable, Sendable {
    public enum Phase: UInt32, Sendable {
        case starting, registered, disconnected, stopping, stopped
        case unknown = 255
    }
    public let phase: Phase
    public let error: Int32
    public let registeredContact: String?
    public init(phase: Phase, error: Int32, registeredContact: String? = nil) {
        self.phase = phase; self.error = error
        self.registeredContact = phase == .registered ? registeredContact : nil
    }
}

private func connectionInstall(_ arg: UnsafeMutableRawPointer?) -> Int32 {
    guard let arg else { return EINVAL }
    return Unmanaged<ConnectionLifetime>.fromOpaque(arg).takeUnretainedValue().install()
}
private func connectionAudioClose(_ arg: UnsafeMutableRawPointer?) {
    guard let arg else { return }
    Unmanaged<ConnectionLifetime>.fromOpaque(arg).takeUnretainedValue().closeAudio()
}
private func connectionEvent(_ runtime: OpaquePointer?, _ phase: oc_gateway_phase,
                             _ error: Int32, _ arg: UnsafeMutableRawPointer?) {
    guard let runtime, let arg else { return }
    Unmanaged<ConnectionLifetime>.fromOpaque(arg).takeUnretainedValue().event(runtime, phase, error)
}

private final class ConnectionLifetime: @unchecked Sendable {
    private let lock = NSLock()
    private var runtime: OpaquePointer?
    private var context: UnsafeMutableRawPointer?
    private var driver: (any NativeAudioDriver)?
    private var client: NativeCallClient?
    private var stopping = false
    private var result: Int32?
    private var attachFailure: Int32?
    private var audioCleanupError: Int32 = 0
    private var ready: CheckedContinuation<NativeCallClient, Error>?
    private var finished: [CheckedContinuation<Void, Error>] = []
    private var current = NativeGatewayStatus(phase: .starting, error: 0)
    let events: AsyncStream<NativeGatewayStatus>
    private let publish: AsyncStream<NativeGatewayStatus>.Continuation

    init(driver: any NativeAudioDriver) {
        self.driver = driver
        let pair = AsyncStream<NativeGatewayStatus>.makeStream(bufferingPolicy: .bufferingNewest(16))
        events = pair.stream; publish = pair.continuation
    }
    func status() -> NativeGatewayStatus { lock.lock(); defer { lock.unlock() }; return current }
    func install() -> Int32 { driver?.install() ?? ECANCELED }
    func closeAudio() {
        driver?.close()
        let error = driver?.cleanupError ?? 0
        lock.lock(); audioCleanupError = error; lock.unlock()
    }

    func start(_ session: GatewayNativeVoiceSession, configuration: NativeAudioConfiguration) throws {
        let retained = Unmanaged.passRetained(self)
        var pointer: OpaquePointer?
        let error = session.password.withCString { secret in
            configuration.source.withCString { source in
                configuration.sourceDevice.withCString { sourceDevice in
                    configuration.player.withCString { player in
                        configuration.playerDevice.withCString { playerDevice in
                            var audio = oc_gateway_audio(source: source, source_device: sourceDevice,
                                player: player, player_device: playerDevice,
                                install: connectionInstall, close: connectionAudioClose, arg: retained.toOpaque())
                            return oc_gateway_runtime_create(&pointer, secret, &audio, connectionEvent, retained.toOpaque())
                        }
                    }
                }
            }
        }
        guard error == 0, let pointer else {
            retained.release(); publish.finish()
            throw NativeCallFailure(code: error == 0 ? EPROTO : error)
        }
        lock.lock(); runtime = pointer; context = retained.toOpaque(); lock.unlock()
        Thread.detachNewThread { [self] in run() }
    }

    private func run() {
        lock.lock(); let pointer = runtime!; lock.unlock()
        let runError = oc_gateway_runtime_run(pointer)
        // Revoke under the same lock that pins request_stop. No producer can
        // use the pointer while its owning worker is destroying it.
        lock.lock(); runtime = nil; let retained = context!; context = nil; lock.unlock()
        let destroyError = oc_gateway_runtime_destroy(pointer)
        finish(runError == 0 ? destroyError : runError)
        Unmanaged<ConnectionLifetime>.fromOpaque(retained).release()
    }
    func requestStop() {
        lock.lock(); stopping = true
        if let runtime { oc_gateway_runtime_request_stop(runtime) }
        lock.unlock()
    }
    func event(_ pointer: OpaquePointer, _ phase: oc_gateway_phase, _ error: Int32) {
        // C emits STOPPED before run returns. Publish our terminal event only
        // after the worker has revoked and destroyed its runtime in finish.
        if phase == OC_GATEWAY_STOPPED {
            lock.lock(); stopping = true; lock.unlock()
            return
        }
        var contact: String?
        if phase == OC_GATEWAY_REGISTERED {
            var buffer = [CChar](repeating: 0, count: 65)
            let result = oc_gateway_runtime_registered_contact(pointer, &buffer, buffer.count)
            guard result == 0 else {
                lock.lock(); attachFailure = result; lock.unlock()
                requestStop(); return
            }
            contact = buffer.withUnsafeBufferPointer { String(cString: $0.baseAddress!) }
        }
        let status = NativeGatewayStatus(phase: .init(rawValue: phase.rawValue) ?? .unknown, error: error,
                                         registeredContact: contact)
        lock.lock(); current = status
        if phase == OC_GATEWAY_STOPPING || phase == OC_GATEWAY_STOPPED { stopping = true }
        let attach = phase == OC_GATEWAY_REGISTERED && !stopping && client == nil
        lock.unlock(); publish.yield(status)
        guard attach else { return }
        do {
            let calls = try NativeCallClient(runtime: pointer)
            lock.lock(); client = calls
            let continuation = stopping ? nil : ready
            if continuation != nil { ready = nil }
            lock.unlock()
            continuation?.resume(returning: calls)
        } catch {
            lock.lock(); attachFailure = (error as? NativeCallFailure)?.code ?? EPROTO; lock.unlock()
            requestStop()
        }
    }
    func waitReady() async throws -> NativeCallClient {
        try await withCheckedThrowingContinuation { continuation in
            lock.lock()
            if let result {
                lock.unlock(); continuation.resume(throwing: NativeCallFailure(code: result == 0 ? ECANCELED : result))
            } else if let client, !stopping {
                lock.unlock(); continuation.resume(returning: client)
            } else {
                ready = continuation; lock.unlock()
            }
        }
    }
    func waitFinished() async throws {
        try await withCheckedThrowingContinuation { continuation in
            lock.lock()
            if let result {
                lock.unlock()
                if result == 0 { continuation.resume() }
                else { continuation.resume(throwing: NativeCallFailure(code: result)) }
            } else { finished.append(continuation); lock.unlock() }
        }
    }
    private func finish(_ runError: Int32) {
        lock.lock()
        let error = runError == 0 ? (attachFailure ?? audioCleanupError) : runError
        let releasedClient = client, releasedDriver = driver
        result = error; client = nil; driver = nil
        current = NativeGatewayStatus(phase: .stopped, error: error)
        let ready = ready; self.ready = nil
        let waiters = finished; finished.removeAll()
        lock.unlock()
        // Driver/client destruction may execute arbitrary cleanup. Never let
        // it run under the lifetime lock or on a caller's executor.
        withExtendedLifetime((releasedClient, releasedDriver)) {}
        publish.yield(current); publish.finish()
        ready?.resume(throwing: NativeCallFailure(code: error == 0 ? ECANCELED : error))
        for waiter in waiters {
            if error == 0 { waiter.resume() }
            else { waiter.resume(throwing: NativeCallFailure(code: error)) }
        }
    }
}

/// Owns the worker and audio-driver lifetime. connect returns after the first
/// actual registration; later connection state is reported separately. close
/// awaits native queue closure, run returning and runtime destruction. Releasing
/// the facade requests the same shutdown; retained calls then become unusable.
public final class NativeGatewayConnection: @unchecked Sendable {
    private let lifetime: ConnectionLifetime
    public let calls: NativeCallClient
    public var events: AsyncStream<NativeGatewayStatus> { lifetime.events }
    public var status: NativeGatewayStatus { lifetime.status() }
    private init(lifetime: ConnectionLifetime, calls: NativeCallClient) {
        self.lifetime = lifetime; self.calls = calls
    }
    public static func connect(session: GatewayNativeVoiceSession, driver: any NativeAudioDriver) async throws -> NativeGatewayConnection {
        try Task.checkCancellation()
        guard session.isValid else { throw NativeCallFailure(code: EINVAL) }
        let lifetime = ConnectionLifetime(driver: driver)
        try lifetime.start(session, configuration: driver.configuration)
        return try await withTaskCancellationHandler {
            do {
                let calls = try await lifetime.waitReady()
                try Task.checkCancellation()
                return NativeGatewayConnection(lifetime: lifetime, calls: calls)
            } catch {
                lifetime.requestStop(); try? await lifetime.waitFinished()
                if Task.isCancelled { throw CancellationError() }
                throw error
            }
        } onCancel: { lifetime.requestStop() }
    }
    public func close() async throws { lifetime.requestStop(); try await lifetime.waitFinished() }
    deinit { lifetime.requestStop() }
}
