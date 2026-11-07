#if os(iOS)
import Foundation
@preconcurrency import CallKit
@preconcurrency import AVFAudio

/// CallKit owns the phone UI and activation priority. This adapter never
/// activates AVAudioSession itself, and an accepted transaction alone never
/// places or answers a SIP call: only perform-action callbacks do that.
@MainActor public final class NativeCallKitProvider: NSObject, NativeSystemCallProvider {
    private final class PendingAction {
        let action: CXCallAction
        var task: Task<Void, Never>?
        init(_ action: CXCallAction) { self.action = action }
    }
    private final class RouteObservation: @unchecked Sendable {
        let token: NSObjectProtocol
        init(_ token: NSObjectProtocol) { self.token = token }
        deinit { NotificationCenter.default.removeObserver(token) }
    }
    private let provider: CXProvider
    private let controller = CXCallController()
    private weak var calls: NativeSystemCalls?
    private var actions: [UUID: PendingAction] = [:]
    private var outgoingNumbers: [UUID: String] = [:]
    private var routeObservation: RouteObservation?
    private var invalidated = false, bound = false
    public private(set) var failure: (any Error)?
    public var onFailure: (@MainActor (any Error) -> Void)?

    public override init() {
        let configuration = CXProviderConfiguration()
        configuration.supportsVideo = false
        configuration.maximumCallsPerCallGroup = 1
        configuration.maximumCallGroups = 1
        configuration.supportedHandleTypes = [.phoneNumber, .generic]
        configuration.includesCallsInRecents = true
        provider = CXProvider(configuration: configuration)
        super.init()
        // The @preconcurrency delegate conformance is safe only on this queue.
        provider.setDelegate(self, queue: .main)
        routeObservation = RouteObservation(NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, !self.invalidated, let calls = self.calls,
                      let id = calls.currentID, !calls.isEnding else { return }
                do { try calls.routeChanged(id) } catch { self.record(error) }
            }
        })
    }

    /// Bind exactly once. The coordinator retains the provider; the reverse
    /// reference is weak so closing the native host can release both objects.
    /// A single construction path prevents registration, system actions and
    /// route controls from accidentally using different call coordinators.
    public static func attach(to connection: NativeGatewayConnection,
                              driver: NativeAppleAudioDriver,
                              platform: AppleAudioSessionPlatform) throws -> (NativeCallKitProvider, NativeSystemCalls) {
        let provider = NativeCallKitProvider()
        let audio = NativeAudioSession(driver: driver, platform: platform)
        let calls = NativeSystemCalls(connection: connection, audio: audio, provider: provider)
        try provider.bind(calls)
        return (provider, calls)
    }

    public func bind(_ calls: NativeSystemCalls) throws {
        guard !bound, !invalidated else { throw NativeCallFailure(code: EBUSY) }
        self.calls = calls; bound = true
    }
    private func currentCalls() throws -> NativeSystemCalls {
        guard !invalidated, let calls else { throw NativeCallFailure(code: ECANCELED) }
        return calls
    }
    private func record(_ error: any Error) { failure = error; onFailure?(error) }
    private func request(_ action: CXAction) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            controller.request(CXTransaction(action: action)) { error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume() }
            }
        }
    }
    @discardableResult public func start(_ destination: NativeGatewayDestination) async throws -> UUID {
        let calls = try currentCalls(), id = try calls.reserveOutgoing(destination)
        outgoingNumbers[id] = destination.number
        let action = CXStartCallAction(call: id, handle: CXHandle(type: .phoneNumber, value: destination.number))
        action.isVideo = false
        do {
            try await request(action)
            return id
        } catch {
            outgoingNumbers[id] = nil
            // A transaction can fail before any perform callback or native leg.
            // Do not leave the reservation preventing the next outgoing call.
            if calls.currentID == id { do { try await calls.end(id) } catch { record(error) } }
            throw error
        }
    }
    public func answer(_ id: UUID) async throws {
        _ = try currentCalls(); try await request(CXAnswerCallAction(call: id))
    }
    public func end(_ id: UUID) async throws {
        _ = try currentCalls(); try await request(CXEndCallAction(call: id))
    }
    public func mute(_ muted: Bool, id: UUID) async throws {
        _ = try currentCalls(); try await request(CXSetMutedCallAction(call: id, muted: muted))
    }
    public func digit(_ digit: Character, id: UUID) async throws {
        guard "0123456789*#ABCD".contains(digit) else { throw NativeCallFailure(code: EINVAL) }
        _ = try currentCalls()
        try await request(CXPlayDTMFCallAction(call: id, digits: String(digit), type: .singleTone))
    }
    public func setSpeaker(_ enabled: Bool, id: UUID) throws {
        try currentCalls().setSpeaker(enabled, id: id)
    }

    private func update(_ state: NativeCallSnapshot, id: UUID) -> CXCallUpdate {
        let update = CXCallUpdate()
        update.hasVideo = false; update.supportsDTMF = true
        update.supportsHolding = false; update.supportsGrouping = false; update.supportsUngrouping = false
        // Device and slot are independent fields from this incoming SIP leg.
        // Never substitute the outgoing selection or the preceding call.
        let source = [state.incomingDevice?.displayName,
                      state.incomingSIMSlot.map { "SIM \($0.rawValue)" }].compactMap { $0 }.joined(separator: " · ")
        let number = outgoingNumbers[id] ?? NativeCallerIdentity.phoneNumber(from: state.peer)
        if let number { update.remoteHandle = CXHandle(type: .phoneNumber, value: number) }
        else { update.remoteHandle = CXHandle(type: .generic, value: "未显示号码") }
        if !source.isEmpty { update.localizedCallerName = [number ?? "来电", source].joined(separator: " · ") }
        return update
    }
    public func incoming(id: UUID, state: NativeCallSnapshot) async throws {
        _ = try currentCalls()
        let details = update(state, id: id)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            provider.reportNewIncomingCall(with: id, update: details) { error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume() }
            }
        }
    }
    public func update(id: UUID, state: NativeCallSnapshot) {
        provider.reportCall(with: id, updated: update(state, id: id))
    }
    public func connecting(id: UUID) { provider.reportOutgoingCall(with: id, startedConnectingAt: Date()) }
    public func connected(id: UUID) { provider.reportOutgoingCall(with: id, connectedAt: Date()) }
    public func ended(id: UUID, reason: NativeSystemCallEnd) {
        outgoingNumbers[id] = nil
        let end: CXCallEndedReason
        switch reason { case .remoteEnded: end = .remoteEnded; case .failed: end = .failed; case .unanswered: end = .unanswered }
        provider.reportCall(with: id, endedAt: Date(), reason: end)
    }

    private func perform(_ action: CXCallAction,
                         operation: @escaping @MainActor (NativeSystemCalls) async throws -> Void) {
        guard !invalidated, let calls, actions[action.uuid] == nil else { action.fail(); return }
        let pending = PendingAction(action); actions[action.uuid] = pending
        pending.task = Task { [weak self, weak pending] in
            guard let self, let pending else { return }
            do {
                try await operation(calls)
                guard self.actions[action.uuid] === pending else { return }
                self.actions[action.uuid] = nil
                if !action.isComplete { action.fulfill() }
            } catch {
                guard self.actions[action.uuid] === pending else { return }
                self.actions[action.uuid] = nil
                if calls.currentID != action.callUUID { self.outgoingNumbers[action.callUUID] = nil }
                self.record(error)
                if !action.isComplete { action.fail() }
            }
        }
    }
    private func endAfterFailure(_ id: UUID) {
        guard let calls, calls.currentID == id else { return }
        Task { [weak self] in
            do { try await calls.end(id) } catch { self?.record(error) }
        }
    }
    private func beginInvalidation() -> Bool {
        guard !invalidated else { return false }
        invalidated = true; routeObservation = nil
        for pending in actions.values { pending.task?.cancel() }
        actions.removeAll(); outgoingNumbers.removeAll()
        return true
    }
    public func invalidate() async throws {
        guard beginInvalidation() else { return }
        defer { provider.invalidate() }
        if let calls { try await calls.reset() }
    }
}

extension NativeCallKitProvider: @preconcurrency CXProviderDelegate {
    public func providerDidReset(_ provider: CXProvider) {
        // Reject new actions before yielding to asynchronous native shutdown.
        guard beginInvalidation() else { return }
        let current = calls
        Task { [weak self] in
            do { try await current?.reset() } catch { self?.record(error) }
        }
    }
    public func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
        perform(action) { try await $0.start(action.callUUID) }
    }
    public func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        perform(action) { try await $0.answer(action.callUUID) }
    }
    public func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        perform(action) { try await $0.end(action.callUUID) }
    }
    public func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
        perform(action) { try await $0.mute(action.isMuted, id: action.callUUID) }
    }
    public func provider(_ provider: CXProvider, perform action: CXPlayDTMFCallAction) {
        guard action.type == .singleTone, action.digits.count == 1, let digit = action.digits.first,
              "0123456789*#ABCD".contains(digit) else { action.fail(); return }
        perform(action) { try await $0.digit(digit, id: action.callUUID) }
    }
    public func provider(_ provider: CXProvider, perform action: CXSetHeldCallAction) { action.fail() }
    public func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
        // Apple explicitly forbids fulfilling or failing an already timed-out
        // action. Native completion can arrive later and must not do either.
        if let pending = actions.removeValue(forKey: action.uuid) {
            pending.task?.cancel(); endAfterFailure(pending.action.callUUID)
        }
    }
    public func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        // This callback is provider/session-wide, not associated with a UUID.
        // Resolve the currently prepared call synchronously on the main queue.
        guard !invalidated, let calls, let id = calls.currentID, !calls.isEnding else { return }
        do { try calls.didActivate(id) } catch { record(error); endAfterFailure(id) }
    }
    public func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        guard !invalidated, let calls, let id = calls.currentID else { return }
        do { try calls.didDeactivate(id) } catch { record(error); endAfterFailure(id) }
    }
}
#endif
