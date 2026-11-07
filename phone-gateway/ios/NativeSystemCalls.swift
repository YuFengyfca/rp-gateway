import Foundation

public enum NativeSystemCallEnd: Sendable { case remoteEnded, failed, unanswered }

/// The system UI is a separate boundary from SIP and hardware audio. A report
/// must complete (or fail) even when its call ends while the report is pending.
@MainActor public protocol NativeSystemCallProvider: AnyObject {
    func incoming(id: UUID, state: NativeCallSnapshot) async throws
    func update(id: UUID, state: NativeCallSnapshot)
    func connecting(id: UUID)
    func connected(id: UUID)
    func ended(id: UUID, reason: NativeSystemCallEnd)
}

/// Command boundary permits controlled delivery of late results in lifecycle
/// checks. Production always uses the actual registered native connection.
@MainActor protocol NativeSystemCallTransport: AnyObject {
    var registered: Bool { get }
    var events: AsyncStream<NativeCallSnapshot> { get }
    func dial(_ destination: NativeGatewayDestination) async throws -> NativeCallSnapshot
    func dial(uri: String) async throws -> NativeCallSnapshot
    func answer(token: UInt64) async throws -> NativeCallSnapshot
    func hangup(token: UInt64) async throws -> NativeCallSnapshot
    func mute(token: UInt64, muted: Bool) async throws -> NativeCallSnapshot
    func digit(token: UInt64, digit: Character) async throws -> NativeCallSnapshot
    func snapshot() async throws -> NativeCallSnapshot
    func close() async throws
}
@MainActor private final class NativeConnectionCallTransport: NativeSystemCallTransport {
    let connection: NativeGatewayConnection
    init(_ connection: NativeGatewayConnection) { self.connection = connection }
    var registered: Bool { connection.status.phase == .registered }
    var events: AsyncStream<NativeCallSnapshot> { connection.calls.events }
    func dial(_ destination: NativeGatewayDestination) async throws -> NativeCallSnapshot { try await connection.calls.dial(destination) }
    func dial(uri: String) async throws -> NativeCallSnapshot { try await connection.calls.dial(uri: uri) }
    func answer(token: UInt64) async throws -> NativeCallSnapshot { try await connection.calls.answer(token: token) }
    func hangup(token: UInt64) async throws -> NativeCallSnapshot { try await connection.calls.hangup(token: token) }
    func mute(token: UInt64, muted: Bool) async throws -> NativeCallSnapshot { try await connection.calls.mute(token: token, muted: muted) }
    func digit(token: UInt64, digit: Character) async throws -> NativeCallSnapshot { try await connection.calls.digit(token: token, digit: digit) }
    func snapshot() async throws -> NativeCallSnapshot { try await connection.calls.snapshot() }
    func close() async throws { try await connection.close() }
}

/// Only a numeric SIP user becomes a phone handle. Display names, routing
/// prefixes and malformed/ambiguous URIs must not become inferred identities.
enum NativeCallerIdentity {
    static func phoneNumber(from peer: String) -> String? {
        let value = peer.trimmingCharacters(in: .whitespacesAndNewlines)
        let uri: String
        if let opening = value.firstIndex(of: "<"), let closing = value.lastIndex(of: ">"), opening < closing,
           value[value.index(after: closing)...].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            uri = String(value[value.index(after: opening)..<closing])
        } else { uri = value }
        guard uri.hasPrefix("sip:") || uri.hasPrefix("sips:"),
              let colon = uri.firstIndex(of: ":"), let at = uri.firstIndex(of: "@"), colon < at,
              uri[uri.index(after: at)...].contains("@") == false else { return nil }
        let number = String(uri[uri.index(after: colon)..<at])
        guard number.range(of: "^\\+?[0-9]{1,20}$", options: .regularExpression) == number.startIndex..<number.endIndex else { return nil }
        return number
    }
}

/// One cellular bridge at a time. All CallKit actions use this UUID, whereas
/// commands to the native queue use the token from that same SIP call.
@MainActor public final class NativeSystemCalls {
    private final class Call {
        let id: UUID
        let dial: (@MainActor () async throws -> NativeCallSnapshot)?
        var token: UInt64?
        var state: NativeCallSnapshot?
        var audioLease: UUID?
        var reportPending = false, reported = false, connected = false
        var finishing = false, nativeEnded = false, endReported = false
        var operationInFlight = false, pendingOperations = 0
        var hangupRequested = false
        var reason: NativeSystemCallEnd = .remoteEnded
        init(id: UUID = UUID(), dial: (@MainActor () async throws -> NativeCallSnapshot)? = nil) {
            self.id = id; self.dial = dial
        }
    }
    private let transport: any NativeSystemCallTransport
    private let audio: NativeAudioSession
    private let provider: any NativeSystemCallProvider
    private var call: Call?
    private var observation: Task<Void, Never>?
    private var retiredTokens: [UInt64] = []
    private var deferredIncoming: NativeCallSnapshot?
    private var stopped = false
    public private(set) var failure: (any Error)?
    public var currentID: UUID? { call?.id }
    public var snapshot: NativeCallSnapshot? { call?.state }
    public var isEnding: Bool { call?.finishing ?? false }
    public var isOutgoing: Bool { call?.dial != nil }
    public var requestedOutput: NativeAudioOutput { audio.requestedOutput }
    public var observedOutput: NativeAudioOutput { audio.observedOutput }
    public var outputConfirmed: Bool { audio.outputConfirmed }
    public var onChange: (@MainActor () -> Void)?

    public convenience init(connection: NativeGatewayConnection, audio: NativeAudioSession,
                            provider: any NativeSystemCallProvider) {
        self.init(transport: NativeConnectionCallTransport(connection), audio: audio, provider: provider)
    }
    init(transport: any NativeSystemCallTransport, audio: NativeAudioSession,
         provider: any NativeSystemCallProvider) {
        self.transport = transport; self.audio = audio; self.provider = provider
        let events = transport.events
        observation = Task { [weak self] in
            for await state in events {
                guard !Task.isCancelled else { break }
                self?.receive(state)
            }
            self?.streamEnded()
        }
    }
    deinit { observation?.cancel() }

    public func reserveOutgoing(_ destination: NativeGatewayDestination) throws -> UUID {
        let client = transport
        return try reserve { try await client.dial(destination) }
    }
    // Internal loopback entry; the app uses the validated gateway destination.
    func reserveOutgoing(uri: String) throws -> UUID {
        let client = transport
        return try reserve { try await client.dial(uri: uri) }
    }
    private func reserve(_ dial: @escaping @MainActor () async throws -> NativeCallSnapshot) throws -> UUID {
        guard !stopped, call == nil, failure == nil, transport.registered else {
            throw NativeCallFailure(code: EBUSY)
        }
        let next = Call(dial: dial); call = next; onChange?(); return next.id
    }
    private func owned(_ id: UUID, allowEnding: Bool = false) throws -> Call {
        guard !stopped, let call, call.id == id, allowEnding || !call.finishing else {
            throw NativeCallFailure(code: ECANCELED)
        }
        return call
    }
    private func prepareAudio(_ call: Call) throws {
        if call.audioLease == nil { call.audioLease = try audio.prepare(owner: .systemCall) }
    }

    /// Invoked by a system start action, never just by a dial-button animation.
    public func start(_ id: UUID) async throws {
        let current = try owned(id)
        guard let dial = current.dial, current.token == nil, !current.operationInFlight else {
            throw NativeCallFailure(code: EALREADY)
        }
        current.operationInFlight = true; current.pendingOperations += 1
        defer { current.operationInFlight = false; current.pendingOperations -= 1; releaseIfFinished(current) }
        do {
            try prepareAudio(current)
            current.reported = true; provider.connecting(id: id)
            let state = try await dial()
            if current.token == nil { current.token = state.token }
            guard current.token == state.token else { throw NativeCallFailure(code: EPROTO) }
            if current.finishing || stopped {
                try await requestNativeEnd(current)
                throw NativeCallFailure(code: ECANCELED)
            }
            // An event can precede the command result. Never regress ACTIVE.
            if current.state == nil { receive(state) }
        } catch {
            let original = error
            if current.token == nil { current.nativeEnded = true }
            finish(current, reason: .failed)
            do { try await requestNativeEnd(current) } catch { failure = error }
            throw original
        }
    }

    public func answer(_ id: UUID) async throws {
        let current = try owned(id)
        guard current.dial == nil, current.reported, let token = current.token,
              current.state?.phase == .incoming, !current.operationInFlight else {
            throw NativeCallFailure(code: EALREADY)
        }
        current.operationInFlight = true; current.pendingOperations += 1
        defer { current.operationInFlight = false; current.pendingOperations -= 1; releaseIfFinished(current) }
        do {
            try prepareAudio(current)
            _ = try await transport.answer(token: token)
            guard !current.finishing, !stopped, call === current else { throw NativeCallFailure(code: ECANCELED) }
        } catch {
            let original = error
            finish(current, reason: .failed)
            do { try await requestNativeEnd(current) } catch { failure = error }
            throw original
        }
    }

    private func requestNativeEnd(_ current: Call) async throws {
        guard let token = current.token, !current.nativeEnded, !current.hangupRequested else { return }
        current.hangupRequested = true; current.pendingOperations += 1
        defer { current.pendingOperations -= 1; releaseIfFinished(current) }
        do {
            let state = try await transport.hangup(token: token)
            if state.phase == .ended { receive(state) }
        } catch {
            current.hangupRequested = false; failure = error; throw error
        }
    }
    public func end(_ id: UUID) async throws {
        let current = try owned(id, allowEnding: true)
        finish(current, reason: .remoteEnded)
        if current.token != nil {
            try await requestNativeEnd(current)
        } else if !current.operationInFlight {
            current.nativeEnded = true; releaseIfFinished(current)
        }
    }

    public func mute(_ muted: Bool, id: UUID) async throws {
        let current = try owned(id)
        guard let token = current.token, current.state?.phase == .active else { throw NativeCallFailure(code: EINVAL) }
        _ = try await transport.mute(token: token, muted: muted)
        guard call === current, !current.finishing else { throw NativeCallFailure(code: ECANCELED) }
    }
    public func digit(_ digit: Character, id: UUID) async throws {
        let current = try owned(id)
        guard let token = current.token, current.state?.phase == .active else { throw NativeCallFailure(code: EINVAL) }
        _ = try await transport.digit(token: token, digit: digit)
        guard call === current, !current.finishing else { throw NativeCallFailure(code: ECANCELED) }
    }
    public func setSpeaker(_ speaker: Bool, id: UUID) throws {
        let current = try owned(id)
        guard let lease = current.audioLease else { throw NativeCallFailure(code: EINVAL) }
        try audio.setSpeaker(speaker, lease: lease); onChange?()
    }
    public func didActivate(_ id: UUID) throws {
        let current = try owned(id)
        guard let lease = current.audioLease else { throw NativeCallFailure(code: EINVAL) }
        try audio.systemDidActivate(lease); onChange?()
    }
    public func didDeactivate(_ id: UUID) throws {
        let current = try owned(id, allowEnding: true)
        if let lease = current.audioLease { try audio.interrupted(lease) }
        onChange?()
    }
    public func routeChanged(_ id: UUID) throws {
        let current = try owned(id)
        if let lease = current.audioLease { try audio.routeChanged(lease) }
        onChange?()
    }

    /// Resynchronize after foreground restoration without replacing this call
    /// or creating another event-stream consumer. A replaced leg stays intact.
    public func refresh() async throws {
        guard !stopped else { throw NativeCallFailure(code: ECANCELED) }
        let id = currentID
        let state = try await transport.snapshot()
        guard !stopped, currentID == id else { return }
        receive(state)
    }

    private func receive(_ state: NativeCallSnapshot) {
        guard !stopped, state.token != 0, !retiredTokens.contains(state.token) else { return }
        if deferredIncoming?.token == state.token {
            deferredIncoming = state.phase == .ended ? nil : state
        }
        if let pending = call, pending.dial != nil, pending.token == nil, state.phase == .incoming {
            deferredIncoming = state
            if !pending.operationInFlight {
                pending.nativeEnded = true; finish(pending, reason: .unanswered)
            }
            return
        }
        if call == nil, state.phase == .incoming {
            let next = Call(); next.token = state.token; next.reportPending = true; call = next
            Task { [weak self, next] in await self?.reportIncoming(next, state: state) }
        }
        guard let current = call else { return }
        if current.token == nil, current.operationInFlight, current.dial != nil, state.phase == .outgoing {
            current.token = state.token
        }
        guard current.token == state.token else { return }
        current.state = state
        if state.phase == .ended {
            current.nativeEnded = true; finish(current, reason: current.reason)
        } else if !current.finishing, current.reported {
            provider.update(id: current.id, state: state)
            if state.phase == .active, !current.connected {
                current.connected = true
                if current.dial != nil { provider.connected(id: current.id) }
            }
        }
        onChange?()
    }
    private func reportIncoming(_ current: Call, state: NativeCallSnapshot) async {
        do {
            try await provider.incoming(id: current.id, state: state)
            current.reported = true; current.reportPending = false
            if current.finishing { reportEnd(current) }
            else if let latest = current.state { provider.update(id: current.id, state: latest) }
        } catch {
            current.reportPending = false
            finish(current, reason: .failed)
            // Rejected system UI must not leave an invisible ringing leg.
            do { try await requestNativeEnd(current) } catch { failure = error }
        }
        releaseIfFinished(current); onChange?()
    }
    private func reportEnd(_ current: Call) {
        if current.reported, !current.endReported {
            current.endReported = true; provider.ended(id: current.id, reason: current.reason)
        }
    }
    private func finish(_ current: Call, reason: NativeSystemCallEnd) {
        if !current.finishing { current.reason = reason }
        current.finishing = true
        if let lease = current.audioLease {
            do { try audio.end(lease); current.audioLease = nil }
            catch { failure = error }
        }
        reportEnd(current); releaseIfFinished(current); onChange?()
    }
    private func releaseIfFinished(_ current: Call) {
        guard current.finishing, current.nativeEnded, !current.reportPending,
              current.pendingOperations == 0, current.audioLease == nil, call === current else { return }
        if let token = current.token { retiredTokens.append(token); retiredTokens = Array(retiredTokens.suffix(64)) }
        call = nil; onChange?()
        if let incoming = deferredIncoming {
            deferredIncoming = nil
            if incoming.phase == .incoming { receive(incoming) }
        }
    }
    private func streamEnded() {
        guard !stopped else { return }
        stopped = true
        if let current = call { current.nativeEnded = true; finish(current, reason: .failed) }
    }
    /// Provider reset tears down the owning connection, not another account.
    public func reset() async throws {
        if let current = call { finish(current, reason: .failed) }
        stopped = true; observation?.cancel(); observation = nil
        do { try await transport.close() }
        catch { failure = error; throw error }
        if let current = call { current.nativeEnded = true; releaseIfFinished(current) }
        if let failure { throw failure }
    }
}
