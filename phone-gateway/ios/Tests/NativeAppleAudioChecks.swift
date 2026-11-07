import Foundation
import CNativeAppleAudioFixture

@main
struct NativeAppleAudioChecks {
    @MainActor static func main() async throws {
        oc_apple_fixture_initialize()
        if CommandLine.arguments.dropFirst().first == "session" {
            try sessionLifecycle(); oc_apple_fixture_finish()
            print("{\"passed\":true,\"case\":\"swift-platform-session\",\"platformSessionSubstituted\":true,\"physicalAudioOpened\":false}")
            return
        }
        if CommandLine.arguments.dropFirst().first == "systemcalls" {
            try await NativeSystemCallsChecks.run(); oc_apple_fixture_finish(); return
        }
        if CommandLine.arguments.dropFirst().first == "incomingwatch" {
            try await NativeIncomingChecks.run(); oc_apple_fixture_finish(); return
        }
        if CommandLine.arguments.dropFirst().first == "appmodel" {
            try await NativePhoneModelChecks.run(); oc_apple_fixture_finish(); return
        }
        let driver = NativeAppleAudioDriver()
        precondition(driver.install() == 0 && driver.status.installed && !driver.status.running)
        oc_apple_fixture_bind()
        precondition(!driver.status.running)
        try driver.setSessionActive(true)
        precondition(driver.status.running)
        oc_apple_fixture_tick(true)
        precondition(driver.status.inputFrames == 160 && driver.status.outputFrames == 160)
        try driver.setSessionActive(false)
        oc_apple_fixture_tick(false)
        precondition(!driver.status.running && driver.status.inputFrames == 160 && driver.status.outputFrames == 160)
        try driver.setSessionActive(true)
        oc_apple_fixture_tick(true)
        precondition(driver.status.inputFrames == 320 && driver.status.outputFrames == 320)
        let failDispose = CommandLine.arguments.dropFirst().first == "dispose"
        if failDispose { oc_apple_fixture_fail_dispose() }
        driver.close()
        precondition(!driver.status.installed && !driver.status.running && !driver.status.sessionActive)
        precondition(driver.cleanupError == (failDispose ? EIO : 0))
        driver.close()
        oc_apple_fixture_release()
        do { try driver.setSessionActive(true); preconditionFailure("Closed driver reactivated") }
        catch let error as NativeCallFailure { precondition(error.code == ECANCELED) }
        precondition(driver.install() == ECANCELED)
        if failDispose {
            do { try driver.setSessionActive(false); preconditionFailure("Failed disposal hidden") }
            catch let error as NativeCallFailure { precondition(error.code == EIO) }
        } else { try driver.setSessionActive(false) }
        let next = NativeAppleAudioDriver()
        if failDispose { precondition(next.install() == EIO); next.close() }
        else {
            // Session activation before worker installation must be retained;
            // installation itself still opens no unit without call bindings.
            try next.setSessionActive(true)
            precondition(next.install() == 0 && !next.status.running)
            oc_apple_fixture_bind()
            precondition(next.status.running && next.status.inputFrames == 0)
            oc_apple_fixture_tick(true)
            next.close(); oc_apple_fixture_release()
            precondition(next.cleanupError == 0)
        }
        oc_apple_fixture_finish()
        print("{\"passed\":true,\"case\":\"swift-\(failDispose ? "dispose-failure" : "lifecycle")\",\"physicalAudioOpened\":false}")
    }

    @MainActor static func sessionLifecycle() throws {
        let driver = NativeAppleAudioDriver(), platform = SessionPlatformFixture()
        precondition(driver.install() == 0); oc_apple_fixture_bind()
        platform.driver = driver
        let session = NativeAudioSession(driver: driver, platform: platform)
        platform.microphoneAuthorized = false
        do { _ = try session.prepare(owner: .application); preconditionFailure("Permission bypassed") }
        catch NativeAudioSessionFailure.microphoneDenied {}
        precondition(platform.configurations == 0 && session.lease == nil)
        platform.microphoneAuthorized = true; platform.failConfigure = true
        do { _ = try session.prepare(owner: .application); preconditionFailure("Configure failure ignored") }
        catch is SessionFixtureFailure {}
        precondition(session.phase == .idle && session.lease == nil)
        platform.failConfigure = false
        let first = try session.prepare(owner: .systemCall)
        precondition(!driver.status.running && platform.activations == 0)
        do { try session.activate(first); preconditionFailure("System-owned session self-activated") }
        catch NativeAudioSessionFailure.invalidState {}
        try session.systemDidActivate(first)
        precondition(driver.status.running && session.outputConfirmed && session.observedOutput == .receiver)
        oc_apple_fixture_tick(true)
        try session.setSpeaker(true, lease: first)
        precondition(session.outputConfirmed && session.observedOutput == .speaker)
        platform.failRoute = true
        do { try session.setSpeaker(false, lease: first); preconditionFailure("Route error ignored") }
        catch is SessionFixtureFailure {}
        precondition(session.requestedOutput == .speaker && driver.status.running)
        platform.failRoute = false; platform.output = .accessory
        try session.routeChanged(first)
        precondition(!session.outputConfirmed && session.observedOutput == .accessory)
        try session.interrupted(first)
        let paused = driver.status
        oc_apple_fixture_tick(false)
        precondition(!paused.running && driver.status.inputFrames == paused.inputFrames && driver.status.outputFrames == paused.outputFrames)
        try session.interruptionEnded(first, shouldResume: true)
        precondition(!driver.status.running && platform.activations == 0)
        try session.systemDidActivate(first)
        precondition(driver.status.running && session.observedOutput == .speaker)
        try session.end(first)
        precondition(!driver.status.running && platform.deactivations == 0 && session.lease == nil)

        let second = try session.prepare(owner: .application)
        precondition(first != second && session.requestedOutput == .receiver)
        do { try session.systemDidActivate(first); preconditionFailure("Old activation accepted") }
        catch NativeAudioSessionFailure.staleCall {}
        platform.failActivate = true
        do { try session.activate(second); preconditionFailure("Activation error ignored") }
        catch is SessionFixtureFailure {}
        precondition(!driver.status.running && session.phase == .prepared && platform.deactivations == 0)
        platform.failActivate = false; platform.failRoute = true
        do { try session.activate(second); preconditionFailure("Post-activation route error ignored") }
        catch is SessionFixtureFailure {}
        precondition(!driver.status.running && platform.deactivations == 1 && session.phase == .prepared)
        platform.failRoute = false
        try session.activate(second)
        precondition(driver.status.running && session.outputConfirmed && session.observedOutput == .receiver)
        try session.interrupted(second)
        try session.interruptionEnded(second, shouldResume: false)
        precondition(!driver.status.running)
        try session.interruptionEnded(second, shouldResume: true)
        precondition(driver.status.running)
        platform.failDeactivate = true
        do { try session.end(second); preconditionFailure("Cleanup failure ignored") }
        catch is SessionFixtureFailure {}
        precondition(!driver.status.running && session.phase == .failed && session.lease == second && session.cleanupFailure != nil)
        do { _ = try session.prepare(owner: .application); preconditionFailure("Unconfirmed cleanup reused") }
        catch NativeAudioSessionFailure.busy {}
        platform.failDeactivate = false; try session.end(second)
        precondition(session.phase == .idle && session.lease == nil && session.cleanupFailure == nil)
        driver.close(); oc_apple_fixture_release(); precondition(driver.cleanupError == 0)
    }
}

private struct SessionFixtureFailure: Error {}
@MainActor private final class SessionPlatformFixture: NativeAudioSessionPlatform {
    var microphoneAuthorized = true, output: NativeAudioOutput = .unknown
    var failConfigure = false, failActivate = false, failDeactivate = false, failRoute = false
    var configurations = 0, activations = 0, deactivations = 0
    var driver: NativeAppleAudioDriver?
    func configureVoice() throws { if failConfigure { throw SessionFixtureFailure() }; configurations += 1 }
    func activate() throws { if failActivate { throw SessionFixtureFailure() }; activations += 1 }
    func deactivate() throws {
        precondition(driver?.status.running == false, "Platform released while driver running")
        if failDeactivate { throw SessionFixtureFailure() }; deactivations += 1
    }
    func setSpeaker(_ enabled: Bool) throws {
        if failRoute { throw SessionFixtureFailure() }; output = enabled ? .speaker : .receiver
    }
}
