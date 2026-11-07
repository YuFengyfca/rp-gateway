import Foundation
import Combine

/// One application-owned connection. View visibility is deliberately absent
/// from this interface: navigating to messages must not destroy a phone call.
@MainActor protocol NativePhoneSession: AnyObject {
    var registered: Bool { get }
    var currentID: UUID? { get }
    var snapshot: NativeCallSnapshot? { get }
    var isOutgoing: Bool { get }
    var isEnding: Bool { get }
    var output: NativeAudioOutput { get }
    var outputConfirmed: Bool { get }
    var onChange: (@MainActor () -> Void)? { get set }
    var onFailure: (@MainActor (any Error) -> Void)? { get set }
    func start(_ destination: NativeGatewayDestination) async throws -> UUID
    func answer(_ id: UUID) async throws
    func end(_ id: UUID) async throws
    func mute(_ value: Bool, id: UUID) async throws
    func digit(_ value: Character, id: UUID) async throws
    func speaker(_ value: Bool, id: UUID) throws
    func refresh() async throws
    func close() async throws
}

@MainActor final class NativePhoneModel: ObservableObject {
    enum Phase { case disconnected, connecting, connected, closing, failed }
    enum Action { case answer, end, mute, digit(Character) }
    typealias Factory = @MainActor (GatewaySettings) async throws -> any NativePhoneSession
    @Published private(set) var phase: Phase = .disconnected
    @Published private(set) var registered = false
    @Published private(set) var callID: UUID?
    @Published private(set) var snapshot: NativeCallSnapshot?
    @Published private(set) var isOutgoing = false
    @Published private(set) var ending = false
    @Published private(set) var output: NativeAudioOutput = .unknown
    @Published private(set) var outputConfirmed = false
    @Published private(set) var commandPending = false
    @Published private(set) var cleanupFailed = false
    @Published var errorMessage: String?
    @Published var device: NativeGatewayDestination.Device = .original
    @Published var simSlot: NativeGatewayDestination.SIMSlot = .one
    @Published var number = ""
    @Published private(set) var outgoingDestination: NativeGatewayDestination?
    private let factory: Factory
    private var session: (any NativePhoneSession)?
    private var connectTask: Task<Void, Never>?
    private var generation = UUID()
    private var actionID: UUID?
    private var endID: UUID?
    private var elapsedAnchor: (token: UInt64, milliseconds: UInt64, instant: ContinuousClock.Instant)?

    init(factory: @escaping Factory) { self.factory = factory }
    deinit { connectTask?.cancel() }

    var connected: Bool { session != nil && phase == .connected }
    var settingsLocked: Bool { session != nil || phase == .connecting || phase == .closing }
    var canDial: Bool { registered && callID == nil && !commandPending && !cleanupFailed }
    var source: String {
        if isOutgoing, let destination = outgoingDestination {
            return "\(destination.device.displayName) · SIM \(destination.simSlot.rawValue)"
        }
        return [snapshot?.incomingDevice?.displayName,
                snapshot?.incomingSIMSlot.map { "SIM \($0.rawValue)" }].compactMap { $0 }.joined(separator: " · ")
    }
    var caller: String {
        if isOutgoing { return outgoingDestination?.number ?? "正在呼叫" }
        return snapshot.flatMap { NativeCallerIdentity.phoneNumber(from: $0.peer) } ?? "未显示号码"
    }
    var elapsedSeconds: Int {
        guard let anchor = elapsedAnchor else { return 0 }
        let duration = anchor.instant.duration(to: .now).components
        return Int(anchor.milliseconds / 1000) + max(0, Int(duration.seconds))
    }
    var callStatus: String {
        if ending { return "正在结束" }
        switch snapshot?.phase {
        case .incoming: return "来电"
        case .answering: return "正在接听"
        case .active: return String(format: "%02d:%02d", elapsedSeconds / 60, elapsedSeconds % 60)
        case .ringing: return "正在响铃"
        case .ended: return "通话结束"
        default: return "正在呼叫"
        }
    }

    func connect(settings: GatewaySettings) {
        guard connectTask == nil, session == nil, phase != .closing, !cleanupFailed else { return }
        let attempt = UUID(); generation = attempt; phase = .connecting; errorMessage = nil
        let factory = factory
        connectTask = Task { [weak self] in
            guard let self else { return }
            defer { if self.generation == attempt { self.connectTask = nil } }
            do {
                let candidate = try await factory(settings)
                guard !Task.isCancelled, self.generation == attempt, self.phase == .connecting else {
                    do { try await candidate.close() }
                    catch { self.cleanupFailed = true; self.errorMessage = "电话未能完整关闭，请重新启动 App。" }
                    return
                }
                self.session = candidate
                candidate.onChange = { [weak self, weak candidate] in
                    guard let self, let candidate, self.session === candidate else { return }
                    self.synchronize(candidate)
                }
                candidate.onFailure = { [weak self, weak candidate] error in
                    guard let self, let candidate, self.session === candidate else { return }
                    self.report(error); self.synchronize(candidate)
                }
                self.phase = .connected; self.synchronize(candidate)
            } catch {
                guard self.generation == attempt, !Task.isCancelled else { return }
                self.phase = .failed; self.report(error)
            }
        }
    }

    /// User disconnect/account replacement is explicit; a view disappearing
    /// or scene going inactive must never call this method.
    func disconnect() async {
        guard callID == nil else { errorMessage = "请先结束当前通话。"; return }
        guard phase != .closing else { return }
        phase = .closing
        let pending = connectTask
        pending?.cancel()
        // Serialize cancellation/drain before any new connection can start.
        // The factory owns and closes any partially created native runtime.
        await pending?.value
        connectTask = nil; generation = UUID()
        if let owned = session {
            owned.onChange = nil; owned.onFailure = nil
            do { try await owned.close(); session = nil }
            catch { cleanupFailed = true; report(error) }
        }
        registered = false; clearCall()
        phase = cleanupFailed ? .failed : .disconnected
    }

    func refresh() async {
        guard let owned = session else { return }
        do {
            try await owned.refresh()
            guard session === owned else { return }
            synchronize(owned)
        } catch { if session === owned { report(error) } }
    }

    func dial() async {
        guard canDial, let owned = session else { return }
        let operation = UUID(); actionID = operation; commandPending = true
        defer { releaseAction(operation) }
        do {
            let destination = try NativeGatewayDestination(number: number, device: device, simSlot: simSlot)
            outgoingDestination = destination
            _ = try await owned.start(destination)
            guard session === owned else { return }
            synchronize(owned)
        } catch {
            guard session === owned else { return }
            if owned.currentID == nil { outgoingDestination = nil }
            report(error)
        }
    }

    func perform(_ action: Action) async {
        guard let owned = session, let id = callID, owned.currentID == id else { return }
        let isEnd: Bool
        if case .end = action { isEnd = true } else { isEnd = false }
        guard isEnd ? endID == nil : actionID == nil else { return }
        let operation = UUID()
        if isEnd { endID = operation }
        else { actionID = operation; commandPending = true }
        defer { if isEnd { if endID == operation { endID = nil } } else { releaseAction(operation) } }
        do {
            switch action {
            case .answer: try await owned.answer(id)
            case .end: try await owned.end(id)
            case .mute: try await owned.mute(!(snapshot?.muted ?? false), id: id)
            case .digit(let digit): try await owned.digit(digit, id: id)
            }
            guard session === owned, owned.currentID == id || owned.currentID == nil else { return }
            synchronize(owned)
        } catch {
            guard session === owned, owned.currentID == id else { return }
            report(error)
        }
    }

    func toggleSpeaker() {
        guard let owned = session, let id = callID, !ending else { return }
        do { try owned.speaker(output != .speaker, id: id); synchronize(owned) }
        catch { report(error) }
    }

    private func releaseAction(_ id: UUID) {
        if actionID == id { actionID = nil; commandPending = false }
    }
    private func clearCall() {
        callID = nil; snapshot = nil; isOutgoing = false; ending = false
        output = .unknown; outputConfirmed = false; outgoingDestination = nil
        actionID = nil; endID = nil; commandPending = false; elapsedAnchor = nil
    }
    private func synchronize(_ owned: any NativePhoneSession) {
        registered = owned.registered
        guard let id = owned.currentID else { clearCall(); return }
        if let current = callID, current != id {
            clearCall()
        }
        callID = id; snapshot = owned.snapshot; isOutgoing = owned.isOutgoing; ending = owned.isEnding
        output = owned.output; outputConfirmed = owned.outputConfirmed
        if let state = snapshot, state.phase == .active, !ending {
            if elapsedAnchor?.token != state.token || elapsedAnchor?.milliseconds != state.activeMilliseconds {
                elapsedAnchor = (state.token, state.activeMilliseconds, .now)
            }
        } else if snapshot?.phase != .active { elapsedAnchor = nil }
    }
    private func report(_ error: any Error) {
        if cleanupFailed { errorMessage = "电话未能完整关闭，请重新启动 App。" }
        else if case NativeAudioSessionFailure.microphoneDenied = error {
            errorMessage = "请在系统设置中允许使用麦克风。"
        } else if let failure = error as? NativeCallFailure, failure.code == EINVAL {
            errorMessage = "检查电话号码。"
        } else { errorMessage = callID == nil ? "暂时无法连接电话，请重试。" : "操作未完成，请重试。" }
    }
}

@MainActor protocol NativeIncomingAPI: AnyObject {
    func listen(contact: String) async throws -> [GatewayIncomingCall]
    func ready(id: String, contact: String) async throws -> GatewayIncomingReady
}

@MainActor final class NativeIncomingWatch {
    private let api: any NativeIncomingAPI
    private var tasks: [UUID: Task<Void, Never>] = [:]
    private var generation = UUID()
    private var contact: String?
    private var stopped = false
    private let delay: @MainActor (Duration) async throws -> Void
    var onFailure: (@MainActor (any Error) -> Void)?

    init(api: any NativeIncomingAPI,
         delay: @escaping @MainActor (Duration) async throws -> Void = { try await Task.sleep(for: $0) }) {
        self.api = api; self.delay = delay
    }
    deinit { for task in tasks.values { task.cancel() } }

    /// Registration and the absence of a call are independent gates. The
    /// listener never fabricates a call: only the actual SIP INVITE may ring.
    func update(contact next: String?, idle: Bool) {
        guard !stopped else { return }
        let next = idle ? next : nil
        guard next != contact else { return }
        generation = UUID(); for task in tasks.values { task.cancel() }; contact = next
        guard let next, GatewayAPI.validNativeContact(next) else { return }
        let attempt = generation, api = api, delay = delay
        tasks[attempt] = Task { [weak self] in
            defer { self?.tasks.removeValue(forKey: attempt) }
            var failures = 0
            while self?.owns(attempt, next) == true && !Task.isCancelled {
                do {
                    let offers = try await api.listen(contact: next)
                    guard self?.owns(attempt, next) == true, !Task.isCancelled else { return }
                    for offer in offers {
                        guard self?.owns(attempt, next) == true, !Task.isCancelled else { return }
                        guard offer.expiresAt > Int64(Date().timeIntervalSince1970 * 1000) else { continue }
                        let ready = try await api.ready(id: offer.id, contact: next)
                        guard self?.owns(attempt, next) == true, !Task.isCancelled else { return }
                        if ready.registered == false {
                            self?.onFailure?(GatewayError.unavailable)
                            return // This connection no longer owns the registrar contact.
                        }
                    }
                    failures = 0
                    try await delay(.milliseconds(250))
                } catch {
                    guard self?.owns(attempt, next) == true, !Task.isCancelled else { return }
                    if case GatewayError.http(let code, _) = error, code == 401 || code == 403 || code == 404 {
                        self?.onFailure?(error); return
                    }
                    failures = min(failures + 1, 4)
                    // A failed long poll must not become a tight request loop.
                    do { try await delay(.seconds(failures)) } catch { return }
                }
            }
        }
    }
    private func owns(_ attempt: UUID, _ expected: String) -> Bool {
        !stopped && generation == attempt && contact == expected
    }
    func close() async {
        stopped = true; generation = UUID(); contact = nil
        let pending = Array(tasks.values)
        for task in pending { task.cancel() }
        for task in pending { await task.value }
    }
}

@MainActor final class GatewayIncomingAPIAdapter: NativeIncomingAPI {
    let api: GatewayAPI
    init(_ settings: GatewaySettings) throws { api = try GatewayAPI(settings: settings) }
    init(api: GatewayAPI) { self.api = api }
    func listen(contact: String) async throws -> [GatewayIncomingCall] { try await api.listenNative(contact: contact) }
    func ready(id: String, contact: String) async throws -> GatewayIncomingReady {
        try await api.readyNative(id: id, contact: contact)
    }
}

#if os(iOS)
/// The production session holds the real CallKit provider, native runtime and
/// audio driver together until shutdown has completed. Only this adapter
/// translates system actions to the same NativeSystemCalls instance.
@MainActor private final class ApplePhoneSession: NativePhoneSession {
    let connection: NativeGatewayConnection
    let provider: NativeCallKitProvider
    let calls: NativeSystemCalls
    var onChange: (@MainActor () -> Void)?
    var onFailure: (@MainActor (any Error) -> Void)?
    private var observation: Task<Void, Never>?
    private let incoming: NativeIncomingWatch
    var registered: Bool { connection.status.phase == .registered }
    var currentID: UUID? { calls.currentID }
    var snapshot: NativeCallSnapshot? { calls.snapshot }
    var isOutgoing: Bool { calls.isOutgoing }
    var isEnding: Bool { calls.isEnding }
    var output: NativeAudioOutput { calls.observedOutput }
    var outputConfirmed: Bool { calls.outputConfirmed }
    init(connection: NativeGatewayConnection, provider: NativeCallKitProvider, calls: NativeSystemCalls,
         incomingAPI: any NativeIncomingAPI) {
        self.connection = connection; self.provider = provider; self.calls = calls
        incoming = NativeIncomingWatch(api: incomingAPI)
        calls.onChange = { [weak self] in self?.changed() }
        provider.onFailure = { [weak self] in self?.onFailure?($0) }
        incoming.onFailure = { [weak self] in self?.onFailure?($0) }
        let events = connection.events
        observation = Task { [weak self] in
            for await _ in events {
                guard !Task.isCancelled else { return }
                self?.changed()
            }
        }
        changed()
    }
    private func changed() {
        incoming.update(contact: registered ? connection.status.registeredContact : nil, idle: calls.currentID == nil)
        onChange?()
    }
    deinit { observation?.cancel() }
    func start(_ destination: NativeGatewayDestination) async throws -> UUID { try await provider.start(destination) }
    func answer(_ id: UUID) async throws { try await provider.answer(id) }
    func end(_ id: UUID) async throws { try await provider.end(id) }
    func mute(_ value: Bool, id: UUID) async throws { try await provider.mute(value, id: id) }
    func digit(_ value: Character, id: UUID) async throws { try await provider.digit(value, id: id) }
    func speaker(_ value: Bool, id: UUID) throws { try provider.setSpeaker(value, id: id) }
    func refresh() async throws { try await calls.refresh() }
    func close() async throws {
        observation?.cancel(); observation = nil
        await incoming.close()
        try await provider.invalidate()
    }
    private nonisolated static func credentials(_ settings: GatewaySettings) async throws -> GatewayNativeVoiceSession {
        let api = try GatewayAPI(settings: settings)
        let status = try await api.voiceStatus()
        // The legacy status reports the PBX default phone, not both devices.
        // Its offline state must not prevent registering to call the other one.
        guard status.available && status.live_gate else { throw GatewayError.unavailable }
        return try await api.nativeVoiceSession()
    }
    static func open(_ settings: GatewaySettings) async throws -> ApplePhoneSession {
        let platform = AppleAudioSessionPlatform()
        if !platform.microphoneAuthorized {
            guard await platform.requestMicrophonePermission() else {
                throw NativeAudioSessionFailure.microphoneDenied
            }
        }
        try Task.checkCancellation()
        let session = try await credentials(settings)
        let incomingAPI = try GatewayIncomingAPIAdapter(settings)
        try Task.checkCancellation()
        let driver = NativeAppleAudioDriver()
        let connection = try await NativeGatewayConnection.connect(session: session, driver: driver)
        do {
            try Task.checkCancellation()
            let (provider, calls) = try NativeCallKitProvider.attach(to: connection, driver: driver, platform: platform)
            return ApplePhoneSession(connection: connection, provider: provider, calls: calls, incomingAPI: incomingAPI)
        } catch {
            try await connection.close()
            throw error
        }
    }
}

extension NativePhoneModel {
    static func live() -> NativePhoneModel { NativePhoneModel { try await ApplePhoneSession.open($0) } }
}
#endif
