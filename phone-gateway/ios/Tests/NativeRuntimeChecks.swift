import Foundation
import Network
import CNativeRuntimeFixture

private struct Failure: Error { let code: Int32 }
@MainActor private final class RuntimeReadinessOwner {
#if APPLE_AUDIO_RUNTIME
    var watch: NativeIncomingWatch?
#endif
    func close() async {
#if APPLE_AUDIO_RUNTIME
        await watch?.close(); watch = nil
#endif
    }
}
private final class RuntimeNoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}
private func report(_ value: [String: Any]) {
    if let bytes = try? JSONSerialization.data(withJSONObject: value) {
        FileHandle.standardOutput.write(bytes); FileHandle.standardOutput.write(Data([10]))
    }
}
private final class FixtureAudioDriver: NativeAudioDriver, @unchecked Sendable {
#if APPLE_AUDIO_RUNTIME
    let apple = NativeAppleAudioDriver()
    var configuration: NativeAudioConfiguration { apple.configuration }
    var cleanupError: Int32 { apple.cleanupError != 0 ? apple.cleanupError : injectedCleanupError }
#else
    let configuration = NativeAudioConfiguration(source: "ausine", sourceDevice: "440", player: "statistics-only", playerDevice: "statistics")
    var cleanupError: Int32 { injectedCleanupError }
#endif
    let injectedCleanupError: Int32
    init(cleanupError: Int32 = 0) { injectedCleanupError = cleanupError }
    func install() -> Int32 {
        let error = oc_runtime_fixture_driver_install()
#if APPLE_AUDIO_RUNTIME
        return error != 0 ? error : apple.install()
#else
        return error
#endif
    }
    func close() {
#if APPLE_AUDIO_RUNTIME
        apple.close()
#endif
        oc_runtime_fixture_driver_close()
    }
}
#if APPLE_AUDIO_RUNTIME
@MainActor private final class RuntimeSystemCallProvider: NativeSystemCallProvider {
    var incomingCalls: [UUID] = [], connectedCalls: [UUID] = [], endedCalls: [UUID] = []
    func incoming(id: UUID, state: NativeCallSnapshot) async throws { incomingCalls.append(id) }
    func update(id: UUID, state: NativeCallSnapshot) {}
    func connecting(id: UUID) {}
    func connected(id: UUID) { connectedCalls.append(id) }
    func ended(id: UUID, reason: NativeSystemCallEnd) { endedCalls.append(id) }
}
@MainActor private final class RuntimeAudioSessionPlatform: NativeAudioSessionPlatform {
    let microphoneAuthorized = true
    var output: NativeAudioOutput = .unknown
    func configureVoice() throws {}
    func activate() throws { throw Failure(code: EPROTO) } // This check uses system ownership.
    func deactivate() throws { throw Failure(code: EPROTO) }
    func setSpeaker(_ enabled: Bool) throws { output = enabled ? .speaker : .receiver }
}
#endif
private final class StartupDriver: NativeAudioDriver, @unchecked Sendable {
    let configuration = NativeAudioConfiguration(source: "startup-check", sourceDevice: "none", player: "startup-check", playerDevice: "none")
    private let lock = NSLock()
    private let gate = DispatchSemaphore(value: 0)
    private var installations = 0, closures = 0
    let blocked: Bool
    init(blocked: Bool = false) { self.blocked = blocked }
    func install() -> Int32 {
        lock.lock(); installations += 1; lock.unlock()
        if blocked { _ = gate.wait(timeout: .now() + 10) }
        return EACCES
    }
    func close() { lock.lock(); closures += 1; lock.unlock() }
    func counts() -> (Int, Int) { lock.lock(); defer { lock.unlock() }; return (installations, closures) }
    func release() { gate.signal() }
}
@main private struct NativeRuntimeChecks {
    static func expectCleanupFailure(_ connection: NativeGatewayConnection) async throws {
        do { try await connection.close(); throw Failure(code: EPROTO) }
        catch let error as NativeCallFailure { guard error.code == EIO else { throw error } }
    }
    static func waitFor(_ client: NativeCallClient, _ predicate: (NativeCallSnapshot) -> Bool) async throws -> NativeCallSnapshot {
        let deadline = ContinuousClock().now.advanced(by: .seconds(10))
        while true {
            let snapshot = try await client.snapshot()
            if predicate(snapshot) { return snapshot }
            if ContinuousClock().now >= deadline {
                report(["phase": "state-timeout", "callPhase": String(describing: snapshot.phase),
                        "mediaSecure": snapshot.mediaSecure])
                throw Failure(code: ETIMEDOUT)
            }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
    }
    static func samples(_ client: NativeCallClient, until predicate: (oc_runtime_stats) -> Bool) async throws {
        let deadline = ContinuousClock().now.advanced(by: .seconds(6))
        while !predicate(oc_runtime_fixture_observe()) {
            let state = try await client.snapshot()
            guard state.phase == .active && state.mediaSecure else { throw Failure(code: EPROTO) }
            if ContinuousClock().now >= deadline { throw Failure(code: ETIMEDOUT) }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
    }
#if APPLE_AUDIO_RUNTIME
    @MainActor static func systemState(_ calls: NativeSystemCalls, _ phase: NativeCallSnapshot.Phase?) async throws {
        let deadline = ContinuousClock.now.advanced(by: .seconds(3))
        while phase == nil ? calls.currentID != nil : calls.snapshot?.phase != phase {
            if ContinuousClock.now >= deadline { throw Failure(code: ETIMEDOUT) }
            try await Task.sleep(for: .milliseconds(5))
        }
    }
#endif
    static func check(_ connection: NativeGatewayConnection, driver: FixtureAudioDriver,
                      readiness: RuntimeReadinessOwner) async throws -> String {
        let client = connection.calls
#if APPLE_AUDIO_RUNTIME
        let (systemCalls, provider) = await MainActor.run {
            let audio = NativeAudioSession(driver: driver.apple, platform: RuntimeAudioSessionPlatform())
            let provider = RuntimeSystemCallProvider()
            return (NativeSystemCalls(connection: connection, audio: audio, provider: provider), provider)
        }
        let systemID: UUID
#endif
        guard let contact = connection.status.registeredContact,
              contact.range(of: "^remote-native-[A-Za-z0-9]{15}$", options: .regularExpression) == contact.startIndex..<contact.endIndex else {
            throw Failure(code: EPROTO)
        }
        report(["phase": "registered", "swiftRuntimeAttached": true, "registeredContact": contact])
        let token: UInt64
        var exercise = "outgoing-echo"
        let instruction = readLine()
        switch instruction {
        case "CALL":
#if APPLE_AUDIO_RUNTIME
            systemID = try await systemCalls.reserveOutgoing(uri: "sip:media-check@works.caufo.me:443;transport=wss")
            try await systemCalls.start(systemID)
            guard let outgoing = await systemCalls.snapshot else { throw Failure(code: EPROTO) }
            token = outgoing.token
#else
            token = try await client.dial(uri: "sip:media-check@works.caufo.me:443;transport=wss").token
#endif
        case "INCOMING", "INCOMING_READY":
            exercise = "incoming-answer"
            if instruction == "INCOMING_READY" {
#if APPLE_AUDIO_RUNTIME
                struct Setup: Decodable { let password: String; let proxyPort: UInt16 }
                guard let line = readLine() else { throw Failure(code: EINVAL) }
                let setup = try JSONDecoder().decode(Setup.self, from: Data(line.utf8))
                guard setup.password.range(of: "^[0-9a-f]{48}$", options: .regularExpression) == setup.password.startIndex..<setup.password.endIndex,
                      setup.proxyPort > 1024, let port = NWEndpoint.Port(rawValue: setup.proxyPort) else { throw Failure(code: EINVAL) }
                let config = URLSessionConfiguration.ephemeral
                config.urlCache = nil; config.urlCredentialStorage = nil; config.httpCookieStorage = nil
                config.httpShouldSetCookies = false; config.timeoutIntervalForRequest = 8; config.timeoutIntervalForResource = 12
                var proxy = ProxyConfiguration(httpCONNECTProxy: .hostPort(host: "127.0.0.1", port: port), tlsOptions: nil)
                proxy.allowFailover = false
                config.proxyConfigurations = [proxy]
                let api = try GatewayAPI(settings: GatewaySettings(endpoint: "https://works.caufo.me/sms/", username: "owner", password: setup.password),
                                         session: URLSession(configuration: config, delegate: RuntimeNoRedirect(), delegateQueue: nil))
                await MainActor.run {
                    let watch = NativeIncomingWatch(api: GatewayIncomingAPIAdapter(api: api))
                    readiness.watch = watch
                    watch.onFailure = { _ in report(["phase": "native-readiness-failed"]) }
                    systemCalls.onChange = { [weak watch, weak systemCalls, weak connection] in
                        guard let watch, let systemCalls, let connection else { return }
                        watch.update(contact: connection.status.phase == .registered ? connection.status.registeredContact : nil,
                                     idle: systemCalls.currentID == nil)
                    }
                    watch.update(contact: contact, idle: true)
                }
                report(["phase": "native-readiness-started", "actualAPI": true, "actualContact": true])
#else
                throw Failure(code: EINVAL)
#endif
            }
            report(["phase": "waiting-incoming"])
            let incoming = try await waitFor(client) { $0.phase == .incoming }
            if instruction == "INCOMING_READY" {
                // The producer is an owned internal Local channel, not a SIM.
                guard incoming.incomingDevice == nil && incoming.incomingSIMSlot == nil else { throw Failure(code: EPROTO) }
            } else {
                guard incoming.incomingDevice == .xiaomi && incoming.incomingSIMSlot == .two else { throw Failure(code: EPROTO) }
            }
#if APPLE_AUDIO_RUNTIME
            try await systemState(systemCalls, .incoming)
            guard let reportedID = await systemCalls.currentID else { throw Failure(code: EPROTO) }
            systemID = reportedID
            guard await provider.incomingCalls == [systemID] else { throw Failure(code: EPROTO) }
#endif
            report(["phase": "incoming", "device": incoming.incomingDevice?.displayName ?? "unknown",
                    "simSlot": incoming.incomingSIMSlot?.rawValue ?? 0])
            let action = readLine()
            let pending = try await client.snapshot()
            guard pending.token == incoming.token && pending.phase == .incoming else { throw Failure(code: EPROTO) }
            if action == "DECLINE" {
#if APPLE_AUDIO_RUNTIME
                try await systemCalls.end(systemID)
                try await systemState(systemCalls, nil)
#else
                _ = try await client.hangup(token: incoming.token)
#endif
                _ = try await waitFor(client) { $0.phase == .ended }
                guard oc_runtime_fixture_observe().last_invite_response == 486 else { throw Failure(code: EPROTO) }
                return "incoming-decline"
            }
            if action == "WAIT_CANCEL" {
                report(["phase": "waiting-cancel"])
                _ = try await waitFor(client) { $0.phase == .ended }
#if APPLE_AUDIO_RUNTIME
                try await systemState(systemCalls, nil)
                guard await provider.endedCalls == [systemID], !driver.apple.status.running else { throw Failure(code: EPROTO) }
#endif
                guard oc_runtime_fixture_observe().last_invite_response == 487 else { throw Failure(code: EPROTO) }
                return "incoming-cancel"
            }
            guard action == "ANSWER" else { throw Failure(code: EINVAL) }
#if APPLE_AUDIO_RUNTIME
            try await systemCalls.answer(systemID)
#else
            _ = try await client.answer(token: incoming.token)
#endif
            token = incoming.token
        default: throw Failure(code: EINVAL)
        }
        let active = try await waitFor(client) { $0.token == token && $0.phase == .active && $0.mediaSecure }
        report(["phase": "established", "secure": active.mediaSecure])
#if APPLE_AUDIO_RUNTIME
        // A registered/answered SIP call cannot open physical audio before
        // its platform session grants activation. Here only hardware is fake.
        guard !driver.apple.status.running, oc_runtime_fixture_hardware_observe().created == 0 else { throw Failure(code: EPROTO) }
        try await systemState(systemCalls, .active)
        try await systemCalls.didActivate(systemID)
        guard driver.apple.status.running else { throw Failure(code: EPROTO) }
#endif
        let before = oc_runtime_fixture_observe()
        try await samples(client) { $0.markers >= before.markers + 30 }
#if APPLE_AUDIO_RUNTIME
        try await systemCalls.mute(true, id: systemID)
#else
        _ = try await client.mute(token: active.token, muted: true)
#endif
        let muted = oc_runtime_fixture_observe()
        try await samples(client) { $0.quiet >= muted.quiet + 15 && $0.frames >= muted.frames + 25 }
#if APPLE_AUDIO_RUNTIME
        try await systemCalls.mute(false, id: systemID)
#else
        _ = try await client.mute(token: active.token, muted: false)
#endif
        let unmuted = oc_runtime_fixture_observe()
        try await samples(client) { $0.markers >= unmuted.markers + 30 }
#if APPLE_AUDIO_RUNTIME
        try await systemCalls.didDeactivate(systemID)
        let paused = driver.apple.status
        guard !paused.running else { throw Failure(code: EPROTO) }
        try await Task.sleep(nanoseconds: 120_000_000)
        guard driver.apple.status.inputFrames == paused.inputFrames,
              driver.apple.status.outputFrames == paused.outputFrames else { throw Failure(code: EPROTO) }
        try await systemCalls.didActivate(systemID)
        let resumed = oc_runtime_fixture_observe()
        try await samples(client) { $0.markers >= resumed.markers + 15 }
        let media = driver.apple.status
        guard media.inputFrames > paused.inputFrames, media.outputFrames > paused.outputFrames,
              media.lastAudioUnitStatus == 0 else { throw Failure(code: EPROTO) }
        report(["phase": "apple-driver-media", "inputFrames": media.inputFrames,
                "outputFrames": media.outputFrames, "activationGate": true, "pauseResume": true, "platformSessionCoordinator": true, "platformSessionSubstituted": true,
                "systemCallCoordinator": true, "systemProviderSubstituted": true,
                "physicalAudioOpened": false])
#endif
#if APPLE_AUDIO_RUNTIME
        try await systemCalls.end(systemID)
        try await systemState(systemCalls, nil)
        guard await provider.endedCalls == [systemID], !driver.apple.status.running else { throw Failure(code: EPROTO) }
        if exercise == "outgoing-echo" {
            guard await provider.connectedCalls == [systemID] else { throw Failure(code: EPROTO) }
        }
#else
        _ = try await client.hangup(token: active.token)
#endif
        _ = try await waitFor(client) { $0.phase == .ended }
        return exercise
    }
    static func startupContracts(_ session: GatewayNativeVoiceSession) async throws {
        let failed = StartupDriver()
        do {
            _ = try await NativeGatewayConnection.connect(session: session, driver: failed)
            throw Failure(code: EPROTO)
        } catch let error as NativeCallFailure { guard error.code == EACCES else { throw error } }
        guard failed.counts() == (1, 1) else { throw Failure(code: EPROTO) }
        let cancelled = StartupDriver(blocked: true)
        let task = Task { try await NativeGatewayConnection.connect(session: session, driver: cancelled) }
        let deadline = ContinuousClock().now.advanced(by: .seconds(5))
        while cancelled.counts().0 == 0 && ContinuousClock().now < deadline {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        task.cancel(); cancelled.release()
        do {
            let late = try await task.value
            try await late.close(); throw Failure(code: EPROTO)
        } catch is CancellationError {} // connect awaited native cleanup before cancellation.
        guard cancelled.counts() == (1, 1) else { throw Failure(code: EPROTO) }
        report(["phase": "connection-startup-checks", "partialDriverClosed": true, "cancelledStartupClosed": true, "registered": false])
    }
    static func main() async {
        do {
            guard let secret = readLine(), secret.range(of: "^[A-Za-z0-9_-]{32,128}$", options: .regularExpression) == secret.startIndex..<secret.endIndex else { throw Failure(code: EINVAL) }
            let session = GatewayNativeVoiceSession(version: 1, username: "remote-native", password: secret, sip_domain: "works.caufo.me", wss_host: "caufo.me", wss_path: "/rp/call/ws", media_encryption: "dtls", ice: true, rtcp_mux: true)
            if ProcessInfo.processInfo.environment["OC_RUNTIME_FRESH_ONLY"] == "1" {
                report(["phase":"startup-isolation", "startupContractsSkipped":true])
            } else {
                try await startupContracts(session)
            }
            let driver = FixtureAudioDriver()
            let connection = try await NativeGatewayConnection.connect(session: session, driver: driver)
            let statuses = connection.events
            let statusTask = Task { () -> [NativeGatewayStatus] in
                var values: [NativeGatewayStatus] = []
                for await value in statuses { values.append(value) }
                return values
            }
            let client = connection.calls
            let initialContact = connection.status.registeredContact
            let duplicate = StartupDriver()
            do {
                _ = try await NativeGatewayConnection.connect(session: session, driver: duplicate)
                throw Failure(code: EPROTO)
            } catch let error as NativeCallFailure { guard error.code == EBUSY else { throw error } }
            guard duplicate.counts() == (0, 0), connection.status.phase == .registered else { throw Failure(code: EPROTO) }
            let exercise: String
            let readiness = await MainActor.run { RuntimeReadinessOwner() }
            do { exercise = try await check(connection, driver: driver, readiness: readiness) }
            catch {
                await readiness.close()
                try await connection.close(); throw error
            }
            await readiness.close()
            try await connection.close()
            let finalStatuses = await statusTask.value
            guard finalStatuses.filter({ $0.phase == .stopped }).count == 1,
                  finalStatuses.last?.phase == .stopped, finalStatuses.last?.error == 0 else { throw Failure(code: EPROTO) }
            let stats = oc_runtime_fixture_observe()
            guard stats.installed == 1, stats.closed == 1, connection.status.phase == .stopped,
                  connection.status.error == 0, connection.status.registeredContact == nil else { throw Failure(code: EPROTO) }
            do { _ = try await client.snapshot(); throw Failure(code: EPROTO) }
            catch let error as NativeCallFailure { guard error.code == ECANCELED else { throw error } }
#if APPLE_AUDIO_RUNTIME
            let hardware = oc_runtime_fixture_hardware_observe()
            guard hardware.created == hardware.disposed,
                  !driver.apple.status.running, driver.apple.status.cleanupError == 0 else { throw Failure(code: EPROTO) }
            if exercise == "outgoing-echo" || exercise == "incoming-answer" {
                guard hardware.created > 0, hardware.starts > hardware.created,
                      hardware.variable_sizes == 7, hardware.input_callbacks > 0,
                      hardware.off_owner_callbacks == hardware.input_callbacks + hardware.output_callbacks else { throw Failure(code: EPROTO) }
            } else { guard hardware.created == 0 else { throw Failure(code: EPROTO) } }
            report(["phase": "apple-driver-cleaned", "created": hardware.created, "disposed": hardware.disposed,
                    "callbackThreadIndependent": hardware.off_owner_callbacks > 0,
                    "variableCallbackSizes": hardware.variable_sizes,
                    "inputFrames": hardware.input_frames, "outputFrames": hardware.output_frames,
                    "productionAppleDriver": true, "hardwareAPIsSubstituted": true])
#endif
            // Inject a reported driver cleanup failure after real runtime
            // teardown. Both close waiters must receive it, never success.
            let reopened = try await NativeGatewayConnection.connect(session: session, driver: FixtureAudioDriver(cleanupError: EIO))
            let fresh = try await reopened.calls.snapshot()
            guard reopened.status.phase == .registered, fresh.phase == .idle,
                  let reopenedContact = reopened.status.registeredContact, reopenedContact != initialContact,
                  fresh.incomingDevice == nil, fresh.incomingSIMSlot == nil else { throw Failure(code: EPROTO) }
            try await connection.close() // Late old-owner cleanup must not stop the new runtime.
            do { _ = try await client.snapshot(); throw Failure(code: EPROTO) }
            catch let error as NativeCallFailure { guard error.code == ECANCELED else { throw error } }
            report(["phase": "connection-reopened", "oldHandleRejected": true, "registeredContact": reopenedContact])
            guard readLine() == "CLOSE_REOPENED" else { throw Failure(code: EINVAL) }
            async let closeA: Void = expectCleanupFailure(reopened)
            async let closeB: Void = expectCleanupFailure(reopened)
            _ = try await (closeA, closeB)
            let lifecycle = oc_runtime_fixture_observe()
            guard lifecycle.installed == 2, lifecycle.closed == 2, lifecycle.frames == 0,
                  reopened.status.phase == .stopped, reopened.status.error == EIO,
                  reopened.status.registeredContact == nil else { throw Failure(code: EPROTO) }
            report(["phase": "finished", "passed": true, "swiftRuntimeAttached": true,
                    "exercise": exercise,
                    "knownEchoFrames": stats.markers, "quietFrames": stats.quiet,
                    "queueRevoked": true, "audioClosed": true, "runtimeDestroyed": true,
                    "publicConnectionHost": true, "duplicateConnectRejected": true, "cancelledStartupClosed": true,
                    "reopenSameProcess": true, "concurrentCloseCompleted": true, "newSessionStatisticsReset": true,
                    "singleFinalStoppedEvent": true,
                    "contactChangedOnReopen": true, "contactClearedOnClose": true,
                    "driverCleanupFailurePropagated": true,
                    "receivedInvites": stats.received_invites, "lastInviteResponse": stats.last_invite_response,
                    "muteAndUnmute": exercise == "incoming-answer" || exercise == "outgoing-echo",
                    "cellularCalls": 0, "physicalMicrophone": false])
        } catch {
            let stats = oc_runtime_fixture_observe()
            report(["phase": "finished", "passed": false, "error": String(describing: error),
                    "receivedInvites": stats.received_invites, "lastInviteResponse": stats.last_invite_response]); exit(1)
        }
    }
}
