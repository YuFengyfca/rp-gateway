import Foundation
import COriginalCardNative
import CNativeAppleAudioFixture

@MainActor private func state(_ token: UInt64, _ phase: NativeCallSnapshot.Phase,
                              muted: Bool = false) -> NativeCallSnapshot {
    var value = oc_call_snapshot()
    value.token = token; value.phase = oc_call_phase(rawValue: phase.rawValue)
    value.muted = muted; value.media_secure = phase == .active
    value.incoming_device = OC_DEVICE_XIAOMI; value.incoming_sim_slot = 2
    return NativeCallSnapshot(value)
}
private struct SystemFixtureError: Error {}

@MainActor private final class SystemTransport: NativeSystemCallTransport {
    let events: AsyncStream<NativeCallSnapshot>
    let publish: AsyncStream<NativeCallSnapshot>.Continuation
    var registered = true, holdDial = false, holdHangup = false, failHangup = false, failAnswer = false
    var nextToken: UInt64 = 1
    var dials = 0, answers = 0, closes = 0
    var hangups: [UInt64] = [], mutes: [Bool] = [], digits: [Character] = []
    var delayedDial: CheckedContinuation<NativeCallSnapshot, Error>?
    var delayedHangup: CheckedContinuation<NativeCallSnapshot, Error>?
    init() { let pair = AsyncStream<NativeCallSnapshot>.makeStream(); events = pair.stream; publish = pair.continuation }
    func dial(_ destination: NativeGatewayDestination) async throws -> NativeCallSnapshot { try await dial(uri: destination.uri) }
    func dial(uri: String) async throws -> NativeCallSnapshot {
        dials += 1
        if holdDial { return try await withCheckedThrowingContinuation { delayedDial = $0 } }
        let value = state(nextToken, .outgoing); nextToken += 1; publish.yield(value); return value
    }
    func answer(token: UInt64) async throws -> NativeCallSnapshot {
        answers += 1
        if failAnswer { throw SystemFixtureError() }
        let value = state(token, .active); publish.yield(value); return value
    }
    func hangup(token: UInt64) async throws -> NativeCallSnapshot {
        hangups.append(token)
        if failHangup { throw SystemFixtureError() }
        if holdHangup { return try await withCheckedThrowingContinuation { delayedHangup = $0 } }
        let value = state(token, .ended); publish.yield(value); return value
    }
    func mute(token: UInt64, muted: Bool) async throws -> NativeCallSnapshot {
        mutes.append(muted); let value = state(token, .active, muted: muted); publish.yield(value); return value
    }
    func digit(token: UInt64, digit: Character) async throws -> NativeCallSnapshot {
        digits.append(digit); return state(token, .active)
    }
    func snapshot() async throws -> NativeCallSnapshot { state(nextToken - 1, .active) }
    func close() async throws { closes += 1; registered = false; publish.finish() }
}
@MainActor private final class SystemProvider: NativeSystemCallProvider {
    var holdIncoming = false, rejectIncoming = false
    var reports: [(UUID, NativeCallSnapshot)] = [], updates: [NativeCallSnapshot] = []
    var connectedCalls: [UUID] = [], connectingCalls: [UUID] = [], ends: [(UUID, NativeSystemCallEnd)] = []
    var delayedReport: CheckedContinuation<Void, Error>?
    func incoming(id: UUID, state: NativeCallSnapshot) async throws {
        reports.append((id, state))
        if rejectIncoming { throw SystemFixtureError() }
        if holdIncoming { try await withCheckedThrowingContinuation { delayedReport = $0 } }
    }
    func update(id: UUID, state: NativeCallSnapshot) { updates.append(state) }
    func connecting(id: UUID) { connectingCalls.append(id) }
    func connected(id: UUID) { connectedCalls.append(id) }
    func ended(id: UUID, reason: NativeSystemCallEnd) { ends.append((id, reason)) }
}
@MainActor private final class SystemPlatform: NativeAudioSessionPlatform {
    var microphoneAuthorized = true, output: NativeAudioOutput = .unknown
    func configureVoice() throws {}
    func activate() throws { preconditionFailure("System-owned audio activated by application") }
    func deactivate() throws { preconditionFailure("System-owned audio deactivated by application") }
    func setSpeaker(_ enabled: Bool) throws { output = enabled ? .speaker : .receiver }
}
@MainActor private final class SystemHarness {
    let driver = NativeAppleAudioDriver(), platform = SystemPlatform(), transport = SystemTransport(), provider = SystemProvider()
    let audio: NativeAudioSession, calls: NativeSystemCalls
    init() {
        precondition(driver.install() == 0); oc_apple_fixture_bind()
        audio = NativeAudioSession(driver: driver, platform: platform)
        calls = NativeSystemCalls(transport: transport, audio: audio, provider: provider)
    }
    func close() async throws {
        try await calls.reset(); driver.close(); oc_apple_fixture_release()
        precondition(driver.cleanupError == 0 && !driver.status.running && audio.lease == nil)
    }
}

@MainActor enum NativeSystemCallsChecks {
    private static func until(_ condition: @MainActor () -> Bool) async throws {
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while !condition() {
            if ContinuousClock.now >= deadline { throw NativeCallFailure(code: ETIMEDOUT) }
            try await Task.sleep(for: .milliseconds(2))
        }
    }
    static func run() async throws {
        precondition(NativeCallerIdentity.phoneNumber(from: "sip:+8619057485769@voice.example") == "+8619057485769")
        precondition(NativeCallerIdentity.phoneNumber(from: "\"Example\" <sips:10010@voice.example>") == "10010")
        for invalid in ["sip:anonymous@voice.example", "sip:123@evil@voice.example", "10010", "<sip:10010@voice.example> extra", "sip:%31%30%30%31%30@voice.example"] {
            precondition(NativeCallerIdentity.phoneNumber(from: invalid) == nil)
        }
        // Positive path: registration and SIP ACTIVE cannot activate hardware.
        do {
            let h = SystemHarness(), uri = "sip:media-check@works.caufo.me"
            let id = try h.calls.reserveOutgoing(uri: uri)
            precondition(!h.driver.status.running)
            try await h.calls.start(id)
            h.transport.publish.yield(state(1, .active))
            try await until { h.calls.snapshot?.phase == .active }
            precondition(h.provider.connectedCalls == [id] && !h.driver.status.running)
            try h.calls.didActivate(id)
            precondition(h.driver.status.running && h.calls.outputConfirmed && h.calls.observedOutput == .receiver)
            try h.calls.setSpeaker(true, id: id); precondition(h.calls.observedOutput == .speaker)
            try await h.calls.mute(true, id: id); try await h.calls.digit("2", id: id)
            precondition(h.transport.mutes == [true] && h.transport.digits == ["2"])
            try h.calls.didDeactivate(id); precondition(!h.driver.status.running)
            try h.calls.didActivate(id); precondition(h.calls.observedOutput == .speaker)
            h.transport.holdHangup = true
            let ending = Task { try await h.calls.end(id) }
            try await until { h.transport.delayedHangup != nil }
            try await h.calls.end(id)
            precondition(h.transport.hangups == [1] && !h.driver.status.running)
            h.transport.delayedHangup!.resume(returning: state(1, .ended)); h.transport.delayedHangup = nil
            try await ending.value
            try await until { h.calls.currentID == nil }
            precondition(h.provider.ends.count == 1)
            let next = try h.calls.reserveOutgoing(uri: uri); try await h.calls.start(next)
            try h.calls.didActivate(next); precondition(h.calls.observedOutput == .receiver)
            do { try h.calls.didActivate(id); preconditionFailure("Retired activation accepted") }
            catch let error as NativeCallFailure { precondition(error.code == ECANCELED) }
            h.transport.publish.yield(state(1, .ended))
            try await Task.sleep(for: .milliseconds(5)); precondition(h.calls.currentID == next && h.driver.status.running)
            h.transport.holdHangup = false; try await h.calls.end(next); try await h.close()
        }
        // Cancellation while the OS is still reporting the incoming UI must
        // eventually remove that UI once, without answering or starting audio.
        do {
            let h = SystemHarness(); h.provider.holdIncoming = true
            h.transport.publish.yield(state(10, .incoming))
            try await until { h.provider.delayedReport != nil }
            let id = h.calls.currentID!
            h.transport.publish.yield(state(10, .ended))
            try await until { h.calls.isEnding }
            precondition(h.provider.ends.isEmpty && h.calls.currentID == id)
            h.provider.delayedReport!.resume(); h.provider.delayedReport = nil
            try await until { h.calls.currentID == nil }
            precondition(h.provider.ends.count == 1 && h.transport.answers == 0 && !h.driver.status.running)
            try await h.close()
        }
        // System rejection is a real failure; don't leave the SIP leg ringing.
        do {
            let h = SystemHarness(); h.provider.rejectIncoming = true
            h.transport.publish.yield(state(20, .incoming))
            try await until { h.transport.hangups == [20] && h.calls.currentID == nil }
            precondition(h.provider.ends.isEmpty && h.transport.answers == 0)
            try await h.close()
        }
        // A late successful dial after local cancellation is ended using its
        // own token, before a later call can reserve this bridge.
        do {
            let h = SystemHarness(); h.transport.holdDial = true
            let id = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me")
            let starting = Task { try await h.calls.start(id) }
            try await until { h.transport.delayedDial != nil }
            try await h.calls.end(id)
            precondition(h.calls.currentID == id && !h.driver.status.running)
            h.transport.delayedDial!.resume(returning: state(30, .outgoing)); h.transport.delayedDial = nil
            do { try await starting.value; preconditionFailure("Cancelled dial succeeded") }
            catch let error as NativeCallFailure { precondition(error.code == ECANCELED) }
            precondition(h.transport.hangups == [30] && h.calls.currentID == nil && h.provider.ends.count == 1)
            try await h.close()
        }
        // Permission/configuration failure before dial must release the slot.
        do {
            let h = SystemHarness(); h.platform.microphoneAuthorized = false
            let id = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me")
            do { try await h.calls.start(id); preconditionFailure("Missing permission ignored") }
            catch NativeAudioSessionFailure.microphoneDenied {}
            precondition(h.calls.currentID == nil && h.transport.dials == 0 && h.audio.lease == nil)
            h.platform.microphoneAuthorized = true
            let next = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me")
            try await h.calls.start(next); try await h.calls.end(next); try await h.close()
        }
        // A real incoming event supersedes an outgoing reservation which the
        // OS has not started; neither route may steal the other's call token.
        do {
            let h = SystemHarness()
            let id = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me")
            h.transport.publish.yield(state(40, .incoming))
            try await until { !h.provider.reports.isEmpty && h.calls.currentID != id }
            let incoming = h.calls.currentID!
            precondition(h.provider.reports[0].1.incomingDevice == .xiaomi && h.provider.reports[0].1.incomingSIMSlot == .two)
            do { try await h.calls.start(id); preconditionFailure("Old reservation started") }
            catch let error as NativeCallFailure { precondition(error.code == ECANCELED) }
            try await h.calls.answer(incoming)
            try await until { h.calls.snapshot?.phase == .active }
            try h.calls.didActivate(incoming)
            precondition(h.driver.status.running && h.transport.dials == 0 && h.transport.answers == 1)
            try await h.calls.end(incoming); try await h.close()
        }
        // A failed answer also disposes its prepared audio lease and SIP leg.
        do {
            let h = SystemHarness(); h.transport.failAnswer = true
            h.transport.publish.yield(state(50, .incoming)); try await until { !h.provider.updates.isEmpty }
            do { try await h.calls.answer(h.calls.currentID!); preconditionFailure("Failed answer succeeded") }
            catch is SystemFixtureError {}
            precondition(h.transport.hangups == [50] && h.calls.currentID == nil && h.audio.lease == nil)
            try await h.close()
        }
        // A failed hangup must not report complete release or admit a new call.
        do {
            let h = SystemHarness(); h.transport.failHangup = true
            let id = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me"); try await h.calls.start(id)
            do { try await h.calls.end(id); preconditionFailure("Hangup failure ignored") }
            catch is SystemFixtureError {}
            precondition(h.calls.currentID == id && h.calls.failure != nil)
            do { _ = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me"); preconditionFailure("Failed cleanup reused") }
            catch let error as NativeCallFailure { precondition(error.code == EBUSY) }
            do { try await h.calls.reset(); preconditionFailure("Reset hid preceding cleanup error") }
            catch is SystemFixtureError {}
            precondition(h.transport.closes == 1 && h.calls.currentID == nil)
            h.driver.close(); oc_apple_fixture_release()
        }
        // Native runtime teardown may close the driver before ending the stream.
        do {
            let h = SystemHarness()
            let id = try h.calls.reserveOutgoing(uri: "sip:media-check@works.caufo.me"); try await h.calls.start(id)
            try h.calls.didActivate(id); h.driver.close(); oc_apple_fixture_release()
            h.transport.publish.finish()
            try await until { h.calls.currentID == nil }
            precondition(h.calls.failure == nil && h.audio.lease == nil && !h.driver.status.running)
        }
        print("{\"passed\":true,\"case\":\"swift-system-call-lifecycle\",\"scenarios\":9,\"systemProviderSubstituted\":true,\"commandTransportSubstituted\":true,\"physicalAudioOpened\":false}")
    }
}
