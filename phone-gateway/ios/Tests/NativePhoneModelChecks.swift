import Foundation
import COriginalCardNative

private struct PhoneFixtureError: Error {}
@MainActor private final class PhoneSessionFixture: NativePhoneSession {
    var registered = true
    var currentID: UUID?
    var snapshot: NativeCallSnapshot?
    var isOutgoing = false, isEnding = false
    var output: NativeAudioOutput = .receiver
    var outputConfirmed = true
    var onChange: (@MainActor () -> Void)?
    var onFailure: (@MainActor (any Error) -> Void)?
    var destination: NativeGatewayDestination?
    var closes = 0, refreshes = 0, endRequests = 0
    var failClose = false, failSpeaker = false, holdMute = false
    var pendingMute: CheckedContinuation<Void, Error>?
    func update(_ phase: NativeCallSnapshot.Phase, token: UInt64 = 1,
                milliseconds: UInt64 = 0, device: oc_incoming_device = OC_DEVICE_UNKNOWN,
                slot: UInt32 = 0, muted: Bool = false) {
        var state = oc_call_snapshot(); state.token = token
        state.phase = oc_call_phase(rawValue: phase.rawValue); state.active_milliseconds = milliseconds
        state.incoming_device = device; state.incoming_sim_slot = slot; state.muted = muted
        let peer = Array("sip:10010@works.caufo.me".utf8)
        withUnsafeMutableBytes(of: &state.peer) { $0.copyBytes(from: peer + [0]) }
        snapshot = NativeCallSnapshot(state)
        if phase == .ended { currentID = nil }
        else if currentID == nil { currentID = UUID() }
        onChange?()
    }
    func start(_ destination: NativeGatewayDestination) async throws -> UUID {
        self.destination = destination; isOutgoing = true; update(.outgoing)
        return currentID!
    }
    func answer(_ id: UUID) async throws { precondition(currentID == id); update(.active) }
    func end(_ id: UUID) async throws { precondition(currentID == id); endRequests += 1; update(.ended) }
    func mute(_ value: Bool, id: UUID) async throws {
        precondition(currentID == id)
        if holdMute { try await withCheckedThrowingContinuation { pendingMute = $0 } }
        else { update(.active, muted: value) }
    }
    func digit(_ value: Character, id: UUID) async throws { precondition(currentID == id && value == "1") }
    func speaker(_ value: Bool, id: UUID) throws {
        precondition(currentID == id)
        if failSpeaker { throw PhoneFixtureError() }
        output = value ? .speaker : .receiver; onChange?()
    }
    func refresh() async throws { refreshes += 1 }
    func close() async throws { closes += 1; if failClose { throw PhoneFixtureError() } }
}

@MainActor enum NativePhoneModelChecks {
    static let settings = GatewaySettings(endpoint: "https://works.caufo.me/sms/", username: "fixture", password: "fixture")
    static func until(_ condition: @MainActor () -> Bool) async throws {
        let limit = ContinuousClock.now.advanced(by: .seconds(2))
        while !condition() {
            if .now >= limit { throw NativeCallFailure(code: ETIMEDOUT) }
            try await Task.sleep(for: .milliseconds(2))
        }
    }
    static func run() async throws {
        // Actual app model, with system/network boundaries substituted.
        do {
            let session = PhoneSessionFixture()
            let model = NativePhoneModel { _ in session }
            model.connect(settings: settings); try await until { model.connected }
            precondition(model.registered && model.callID == nil)
            model.device = .xiaomi; model.simSlot = .two; model.number = "10010"
            await model.dial()
            precondition(session.destination?.device == .xiaomi && session.destination?.simSlot == .two)
            precondition(model.caller == "10010" && model.source == "MI · SIM 2" && model.elapsedSeconds == 0)
            session.update(.active, milliseconds: 8500)
            precondition(model.elapsedSeconds == 8 && model.output == .receiver && model.outputConfirmed)
            model.toggleSpeaker(); precondition(model.output == .speaker)
            session.failSpeaker = true; model.toggleSpeaker()
            precondition(model.output == .speaker && model.errorMessage != nil)
            model.errorMessage = nil; await model.perform(.mute)
            precondition(model.snapshot?.muted == true)
            await model.perform(.digit("1"))
            await model.disconnect()
            precondition(model.connected && session.closes == 0 && model.callID != nil)
            await model.refresh(); precondition(session.refreshes == 1)
            await model.perform(.end); precondition(model.callID == nil && model.outgoingDestination == nil)
            session.isOutgoing = false; session.update(.incoming, token: 2, device: OC_DEVICE_ORIGINAL, slot: 1)
            precondition(model.device == .xiaomi && model.source == "TYYH · SIM 1" && !model.isOutgoing)
            session.update(.ended, token: 2)
            session.update(.incoming, token: 3)
            precondition(model.source.isEmpty && model.caller == "10010")
            await model.perform(.answer); precondition(model.snapshot?.phase == .active)
            await model.perform(.end); await model.disconnect()
            precondition(model.phase == .disconnected && session.closes == 1)
        }
        // Cancellation cannot publish a late connection or permit an overlap.
        do {
            var pending: CheckedContinuation<any NativePhoneSession, Error>?
            var factories = 0
            let model = NativePhoneModel { _ in
                factories += 1
                return try await withCheckedThrowingContinuation { pending = $0 }
            }
            model.connect(settings: settings); try await until { pending != nil }
            let stopping = Task { await model.disconnect() }
            try await until { model.phase == .closing }
            model.connect(settings: settings); precondition(factories == 1)
            let late = PhoneSessionFixture(); pending!.resume(returning: late)
            await stopping.value
            precondition(!model.connected && !model.registered && model.phase == .disconnected && late.closes == 1)
        }
        // Hanging up remains possible while another system action is pending;
        // its eventual failure cannot change the next incoming leg.
        do {
            let session = PhoneSessionFixture(), model = NativePhoneModel { _ in session }
            model.connect(settings: settings); try await until { model.connected }
            session.update(.incoming); await model.perform(.answer)
            session.holdMute = true
            let muting = Task { await model.perform(.mute) }
            try await until { session.pendingMute != nil }
            precondition(model.commandPending)
            await model.perform(.end); precondition(session.endRequests == 1 && model.callID == nil)
            session.update(.incoming, token: 2)
            let next = model.callID
            session.pendingMute!.resume(throwing: PhoneFixtureError())
            await muting.value
            precondition(model.callID == next && model.snapshot?.phase == .incoming)
            precondition(!model.commandPending && model.errorMessage == nil)
            await model.perform(.end); await model.disconnect()
        }
        do {
            let session = PhoneSessionFixture(); session.failClose = true
            var factories = 0
            let model = NativePhoneModel { _ in factories += 1; return session }
            model.connect(settings: settings); try await until { model.connected }
            await model.disconnect(); model.connect(settings: settings)
            precondition(model.cleanupFailed && model.phase == .failed && factories == 1 && session.closes == 1)
        }
        do {
            let model = NativePhoneModel { _ in throw NativeAudioSessionFailure.microphoneDenied }
            model.connect(settings: settings); try await until { model.phase == .failed }
            precondition(!model.connected && model.errorMessage == "请在系统设置中允许使用麦克风。")
        }
        print("{\"passed\":true,\"case\":\"swift-application-phone-model\",\"scenarios\":5,\"systemAndNetworkSubstituted\":true,\"physicalAudioOpened\":false}")
    }
}

@MainActor private final class IncomingFixture: NativeIncomingAPI {
    struct Pending {
        let contact: String
        let continuation: CheckedContinuation<[GatewayIncomingCall], Error>
    }
    var pending: [Pending] = []
    var listens: [String] = []
    var readies: [(String, String)] = []
    var readiness = GatewayIncomingReady(accepted: true, registered: nil)
    var holdReady = false
    var readyContinuation: CheckedContinuation<GatewayIncomingReady, Error>?
    func listen(contact: String) async throws -> [GatewayIncomingCall] {
        listens.append(contact)
        return try await withCheckedThrowingContinuation { pending.append(Pending(contact: contact, continuation: $0)) }
    }
    func ready(id: String, contact: String) async throws -> GatewayIncomingReady {
        readies.append((id, contact))
        if holdReady { return try await withCheckedThrowingContinuation { readyContinuation = $0 } }
        return readiness
    }
    func respond(_ contact: String, _ calls: [GatewayIncomingCall]) {
        let index = pending.firstIndex { $0.contact == contact }!
        pending.remove(at: index).continuation.resume(returning: calls)
    }
    func drain() {
        let waiting = pending; pending = []
        for item in waiting { item.continuation.resume(throwing: CancellationError()) }
        readyContinuation?.resume(returning: readiness); readyContinuation = nil
    }
}

@MainActor enum NativeIncomingChecks {
    static let a = "remote-native-A1bA1bA1bA1bA1b", b = "remote-native-C2dC2dC2dC2dC2d"
    static func offer(expired: Bool = false) -> GatewayIncomingCall {
        GatewayIncomingCall(id: UUID().uuidString.lowercased(), caller: "10010", simSlot: 2, device: "xiaomi",
                            expiresAt: Int64((Date().timeIntervalSince1970 + (expired ? -10 : 40)) * 1000))
    }
    private static func close(_ watch: NativeIncomingWatch, _ api: IncomingFixture) async {
        let closing = Task { await watch.close() }
        await Task.yield(); api.drain(); await closing.value
    }
    static func run() async throws {
        // No listener before actual registration, or during an existing call.
        do {
            let api = IncomingFixture()
            let owned = NativeIncomingWatch(api: api)
            owned.update(contact: nil, idle: true); owned.update(contact: a, idle: false)
            await Task.yield(); precondition(api.listens.isEmpty)
            owned.update(contact: a, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 1 }
            owned.update(contact: a, idle: false)
            api.respond(a, [offer()])
            await Task.yield(); precondition(api.readies.isEmpty)
            await close(owned, api)
        }
        // A late HTTP response from the old registrar identity cannot claim a call.
        do {
            let api = IncomingFixture()
            let owned = NativeIncomingWatch(api: api)
            owned.update(contact: a, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 1 }
            owned.update(contact: b, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 2 }
            api.respond(a, [offer()]); api.respond(b, [offer(expired: true), offer()])
            try await NativePhoneModelChecks.until { api.readies.count == 1 }
            precondition(api.readies[0].1 == b)
            await close(owned, api)
        }
        // Disconnect cancels and drains all requests, even a late readiness reply.
        do {
            let api = IncomingFixture(); api.holdReady = true
            let owned = NativeIncomingWatch(api: api)
            var errors = 0; owned.onFailure = { _ in errors += 1 }
            owned.update(contact: a, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 1 }
            api.respond(a, [offer(), offer()])
            try await NativePhoneModelChecks.until { api.readyContinuation != nil }
            api.readiness = GatewayIncomingReady(accepted: false, registered: false)
            await close(owned, api)
            precondition(api.readies.count == 1 && errors == 0)
            owned.update(contact: b, idle: true); await Task.yield()
            precondition(api.listens.count == 1)
        }
        // An actually superseded registrar contact stops; ordinary empty polls continue.
        do {
            let api = IncomingFixture(); api.readiness = GatewayIncomingReady(accepted: false, registered: false)
            let owned = NativeIncomingWatch(api: api)
            var errors = 0; owned.onFailure = { _ in errors += 1 }
            owned.update(contact: a, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 1 }
            api.respond(a, [])
            try await NativePhoneModelChecks.until { api.listens.count == 2 }
            api.respond(a, [offer()])
            try await NativePhoneModelChecks.until { errors == 1 }
            owned.update(contact: a, idle: true)
            try await Task.sleep(for: .milliseconds(300))
            precondition(api.listens.count == 2 && api.readies.count == 1)
            await close(owned, api)
        }
        // Transient failures back off; invalid authentication stops this lease.
        do {
            let api = IncomingFixture()
            var delays: [Duration] = [], errors = 0
            let owned = NativeIncomingWatch(api: api, delay: { duration in
                delays.append(duration); try await Task.sleep(for: .milliseconds(2))
            })
            owned.onFailure = { _ in errors += 1 }
            owned.update(contact: a, idle: true)
            try await NativePhoneModelChecks.until { api.pending.count == 1 }
            api.pending.removeFirst().continuation.resume(throwing: GatewayError.http(503, notSubmitted: false))
            try await NativePhoneModelChecks.until { api.listens.count == 2 }
            precondition(delays == [.seconds(1)] && errors == 0)
            api.pending.removeFirst().continuation.resume(throwing: GatewayError.http(401, notSubmitted: false))
            try await NativePhoneModelChecks.until { errors == 1 }
            try await Task.sleep(for: .milliseconds(30))
            precondition(api.listens.count == 2 && delays.count == 1)
            await close(owned, api)
        }
        print("{\"passed\":true,\"case\":\"swift-incoming-readiness\",\"scenarios\":5,\"networkSubstituted\":true,\"automaticAnswer\":false}")
    }
}
