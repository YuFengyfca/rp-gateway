import Foundation
import CNativeFixture

private struct FixtureFailure: Error { let code: Int32 }

private final class FixtureRunner: @unchecked Sendable {
    let lock = NSLock()
    var a: NativeCallClient!
    var b: NativeCallClient!
    var uri = ""
    var ready: CheckedContinuation<FixtureRunner, Error>?
    var finished: Int32?
    var closedCallbacks = 0
    var waiters: [CheckedContinuation<Void, Error>] = []

    static func launch(paused: Bool, routed: Bool = false, metadata: Bool = false) async throws -> FixtureRunner {
        let runner = FixtureRunner()
        return try await withCheckedThrowingContinuation { continuation in
            runner.ready = continuation
            Thread.detachNewThread {
                let pointer = Unmanaged.passUnretained(runner).toOpaque()
                let error = oc_fixture_run(paused, routed, metadata, fixtureReady, pointer)
                runner.finish(error)
            }
        }
    }

    func didReady(a: OpaquePointer, b: OpaquePointer, uri: String) {
        do {
            self.a = try NativeCallClient(account: a) { [self] in didClose() }
            self.b = try NativeCallClient(account: b) { [self] in didClose() }
            self.uri = uri
            lock.lock(); let continuation = ready; ready = nil; lock.unlock()
            continuation?.resume(returning: self)
        } catch {
            lock.lock(); let continuation = ready; ready = nil; lock.unlock()
            continuation?.resume(throwing: error)
        }
    }

    func didClose() {
        lock.lock(); closedCallbacks += 1; lock.unlock()
        oc_fixture_client_closed()
    }

    func closedCount() -> Int { lock.lock(); defer { lock.unlock() }; return closedCallbacks }

    func finish(_ error: Int32) {
        lock.lock()
        finished = error
        let ready = ready; self.ready = nil
        let waiters = waiters; self.waiters.removeAll()
        lock.unlock()
        ready?.resume(throwing: FixtureFailure(code: error == 0 ? EPROTO : error))
        for continuation in waiters {
            if error == 0 { continuation.resume() }
            else { continuation.resume(throwing: FixtureFailure(code: error)) }
        }
    }

    func wait() async throws {
        try await withCheckedThrowingContinuation { continuation in
            lock.lock()
            if let finished {
                lock.unlock()
                if finished == 0 { continuation.resume() }
                else { continuation.resume(throwing: FixtureFailure(code: finished)) }
            } else { waiters.append(continuation); lock.unlock() }
        }
    }
}

private func fixtureReady(_ a: OpaquePointer?, _ b: OpaquePointer?,
                          _ uri: UnsafePointer<CChar>?, _ arg: UnsafeMutableRawPointer?) {
    guard let a, let b, let uri, let arg else { return }
    Unmanaged<FixtureRunner>.fromOpaque(arg).takeUnretainedValue().didReady(a: a, b: b, uri: String(cString: uri))
}

private final class Rejections: @unchecked Sendable {
    let lock = NSLock()
    var count = 0
    func add() { lock.lock(); count += 1; lock.unlock() }
    func value() -> Int { lock.lock(); defer { lock.unlock() }; return count }
}

private final class WeakRunner { weak var value: FixtureRunner?; init(_ value: FixtureRunner) { self.value = value } }

private func require(_ condition: Bool, _ name: String) throws {
    if !condition { print("FAIL " + name); throw FixtureFailure(code: EPROTO) }
}

private func eventually(_ predicate: () -> Bool) async throws {
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: .seconds(8))
    while !predicate() {
        if clock.now >= deadline { throw FixtureFailure(code: ETIMEDOUT) }
        try await Task.sleep(nanoseconds: 10_000_000)
    }
}

@main private struct NativeCallClientChecks {
    static func waitBoth(_ a: NativeCallClient, _ b: NativeCallClient,
                         phase: NativeCallSnapshot.Phase) async throws -> (NativeCallSnapshot, NativeCallSnapshot) {
        let deadline = ContinuousClock().now.advanced(by: .seconds(8))
        while true {
            let local = try await a.snapshot(), remote = try await b.snapshot()
            if local.phase == phase && remote.phase == phase { return (local, remote) }
            if ContinuousClock().now >= deadline { throw FixtureFailure(code: ETIMEDOUT) }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }
    static func incomingOrigin() async throws {
        let runner = try await FixtureRunner.launch(paused: false, metadata: true)
        let a = runner.a!, b = runner.b!
        let answers = Task {
            for await state in b.events where state.phase == .incoming { _ = try await b.answer(token: state.token) }
        }
        let cases: [(NativeGatewayDestination.Device?, NativeGatewayDestination.SIMSlot?)] = [
            (.original,.one),(.xiaomi,.two),(nil,nil),(nil,nil),(nil,nil),(.original,.two),(.xiaomi,nil),(nil,.one),(nil,.two),(.xiaomi,nil)]
        let firstID = UUID(uuidString: "69a5f621-53ba-44f0-9e73-395cbb51cd11")!
        let secondID = UUID(uuidString: "02beb842-899b-40d4-ab4c-1682efa1ce22")!
        let identities: [UUID?] = [firstID, secondID, nil, nil, nil, secondID, nil, nil, nil, nil]
        for (index, (device, slot)) in cases.enumerated() {
            let dial = try await a.dial(uri: runner.uri)
            let (local, incoming) = try await waitBoth(a, b, phase: .active)
            try require(local.incomingDevice == nil && local.incomingSIMSlot == nil && local.incomingCallID == nil, "outgoing choice cannot create incoming origin")
            try require(incoming.incomingDevice == device && incoming.incomingSIMSlot == slot,
                        "wire origin case \(index): received \(String(describing: incoming.incomingDevice)) / \(String(describing: incoming.incomingSIMSlot))")
            try require(incoming.incomingCallID == identities[index], "wire incoming UUID case \(index)")
            if let device { try require(device.displayName == (device == .original ? "TYYH" : "MI"), "current display names") }
            _ = try await a.hangup(token: dial.token)
            let (_, ended) = try await waitBoth(a, b, phase: .ended)
            try require(ended.incomingDevice == device && ended.incomingSIMSlot == slot, "ended snapshot retains this call source")
            try require(ended.incomingCallID == identities[index], "ended snapshot retains its own UUID")
        }
        try await a.shutdown(); try await b.shutdown(); try await runner.wait(); try await answers.value
        print("{\"case\":\"swift-incoming-origin\",\"wireCases\":10,\"duplicateInvalidMissingUnknown\":true,\"deviceAndSlotIndependent\":true,\"newCallDoesNotInheritOrigin\":true,\"displayNames\":[\"TYYH\",\"MI\"],\"cellularCalls\":0}")
    }
    static func closedOwner() async throws -> WeakRunner {
        let runner = try await FixtureRunner.launch(paused: false)
        let reference = WeakRunner(runner)
        try await runner.a.shutdown(); try await runner.b.shutdown(); try await runner.wait()
        try require(runner.closedCount() == 2, "both retaining callbacks completed")
        return reference
    }
    static func callbackLifetime() async throws {
        let reference = try await closedOwner()
        try await eventually { reference.value == nil }
        print("{\"case\":\"swift-close-releases-owner\",\"retainingCallbacksReleased\":true,\"realCalls\":0}")
    }
    static func routingControls() async throws {
        for device in [NativeGatewayDestination.Device.original, .xiaomi] {
            for slot in [NativeGatewayDestination.SIMSlot.one, .two] {
                let target = try NativeGatewayDestination(number: "(10010)", device: device, simSlot: slot)
                try require(target.uri == "sip:\(device == .original ? "9901" : "9902")10010@works.caufo.me" && target.simSlot == slot,
                            "independent gateway and slot mapping")
            }
        }
        let international = try NativeGatewayDestination(number: "+86 (199) 0000-0000", device: .xiaomi, simSlot: .two)
        try require(international.number == "+8619900000000", "formatted number normalized without changing destination")
        for value in ["", "01", "0012345678", "10010@other.invalid", "10010?X-GSM-SIM=2", "1;transport=udp", "１２３４５６７", "1234567890123456"] {
            do {
                _ = try NativeGatewayDestination(number: value, device: .original, simSlot: .one)
                throw FixtureFailure(code: EPROTO)
            } catch let error as NativeCallFailure { try require(error.code == EINVAL, "invalid destination rejected") }
        }
        let runner = try await FixtureRunner.launch(paused: false, routed: true)
        let a = runner.a!, b = runner.b!
        let answers = Task {
            for await state in b.events where state.phase == .incoming { _ = try await b.answer(token: state.token) }
        }
        do {
            _ = try await a.dial(uri: runner.uri, simSlot: 3)
            throw FixtureFailure(code: EPROTO)
        } catch let error as NativeCallFailure { try require(error.code == EINVAL, "invalid raw slot rejected before SIP") }
        var calls: UInt32 = 0
        let combinations: [(NativeGatewayDestination.Device, NativeGatewayDestination.SIMSlot)?] = [(.original, .one), (.original, .two), (.xiaomi, .one), (.xiaomi, .two), nil]
        for combination in combinations {
            let slot = combination?.1.rawValue ?? 0
            let call: NativeCallSnapshot
            if let (device, simSlot) = combination {
                call = try await a.dial(NativeGatewayDestination(number: "10010", device: device, simSlot: simSlot))
            } else { call = try await a.dial(uri: runner.uri) }
            calls += 1
            try await eventually { oc_fixture_observe().incoming_calls == calls }
            let seen = oc_fixture_observe()
            try require(seen.incoming_slot == slot && seen.incoming_slot_headers == (slot == 0 ? 0 : 1), "wire header matches selected slot")
            try require(seen.sticky_headers == 1 && seen.account_slot_headers == 0, "unrelated header retained and temporary account slot removed")
            try require(seen.incoming_device == (combination.map { $0.0 == .original ? 1 : 2 } ?? 0),
                        "actual incoming destination carries chosen device prefix")
            _ = try await waitBoth(a, b, phase: .active)
            _ = try await a.hangup(token: call.token)
            _ = try await waitBoth(a, b, phase: .ended)
        }
        try await a.shutdown(); try await b.shutdown(); try await runner.wait(); try await answers.value
        try require(oc_fixture_observe().calls_created == 5, "only five loopback calls created")
        print("{\"case\":\"swift-gateway-routing\",\"deviceSlotMappings\":4,\"wireSlots\":[1,2,1,2,0],\"wireDevicePrefixes\":true,\"slotHeaderLeak\":false,\"unrelatedHeaderPreserved\":true,\"invalidSlotRejected\":true,\"cellularCalls\":0}")
    }
    static func closeDuringTraffic() async throws {
        for _ in 0..<3 {
            let runner = try await FixtureRunner.launch(paused: false)
            let a = runner.a!
            var requests: [Task<Int, Error>] = []
            for _ in 0..<8 {
                requests.append(Task {
                    var completed = 0
                    while true {
                        do { _ = try await a.snapshot(); completed += 1 }
                        catch let error as NativeCallFailure {
                            try require(error.code == ECANCELED, "close during query traffic")
                            return completed
                        }
                    }
                })
            }
            try await Task.sleep(nanoseconds: 20_000_000)
            let closeA = Task { try await a.shutdown() }, closeB = Task { try await runner.b.shutdown() }
            try await closeA.value; try await closeB.value; try await runner.wait()
            for request in requests { _ = try await request.value }
            try require(oc_fixture_observe().closed_clients == 2, "traffic close released both queues")
        }
        print("{\"case\":\"swift-close-during-traffic\",\"rounds\":3,\"producersPerRound\":8,\"allRequestsTerminated\":true,\"realCalls\":0}")
    }

    static func pressureAndClose() async throws {
        let runner = try await FixtureRunner.launch(paused: true)
        let client = runner.a!
        let rejections = Rejections()
        var requests: [Task<Int32, Never>] = []
        for _ in 0..<65 {
            requests.append(Task {
                do { _ = try await client.snapshot(); return 0 }
                catch let error as NativeCallFailure {
                    if error.code == EAGAIN { rejections.add() }
                    return error.code
                } catch { return EPROTO }
            })
        }
        try await eventually { rejections.value() == 1 }
        let closeA = Task { try await client.shutdown() }
        let closeB = Task { try await runner.b.shutdown() }
        var lateError: Int32 = 0
        for _ in 0..<100 {
            do { _ = try await client.snapshot() }
            catch let error as NativeCallFailure { lateError = error.code }
            if lateError == ECANCELED { break }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        try require(lateError == ECANCELED, "new command rejected after close")
        oc_fixture_release_worker()
        try await closeA.value; try await closeB.value; try await runner.wait()
        var cancelled = 0, overflow = 0
        for request in requests {
            let error = await request.value
            if error == ECANCELED { cancelled += 1 }
            if error == EAGAIN { overflow += 1 }
        }
        try require(cancelled == 64 && overflow == 1, "64 cancellations and one capacity rejection")
        try require(oc_fixture_observe().calls_created == 0, "no queued snapshot created a call")
        try await client.shutdown() // closed handle is safely idempotent
        do {
            _ = try await client.snapshot()
            throw FixtureFailure(code: EPROTO)
        } catch let error as NativeCallFailure {
            try require(error.code == ECANCELED, "no use after native queue free")
        }
        print("{\"case\":\"swift-queue-close\",\"cancelled\":64,\"capacityRejected\":1,\"closedClients\":2,\"calls\":0}")
    }

    static func duplexControls() async throws {
        let runner = try await FixtureRunner.launch(paused: false)
        let a = runner.a!, b = runner.b!
        let aEvents = Task { () -> [NativeCallSnapshot] in
            var values: [NativeCallSnapshot] = []
            for await state in a.events { values.append(state) }
            return values
        }
        let bEvents = Task { () throws -> [NativeCallSnapshot] in
            var values: [NativeCallSnapshot] = [], answered: Set<UInt64> = []
            for await state in b.events {
                values.append(state)
                if state.phase == .incoming && answered.insert(state.token).inserted {
                    _ = try await b.answer(token: state.token)
                }
            }
            return values
        }
        let dialled = try await a.dial(uri: runner.uri)
        try require(dialled.token != 0, "Swift dial returned native token")
        try await eventually { let s = oc_fixture_observe(); return s.a_markers >= 20 && s.b_markers >= 20 }
        let active = try await a.snapshot()
        try require(active.phase == .active && active.mediaSecure, "native state copied into Swift")
        let loadBefore = oc_fixture_observe()
        let loadDeadline = ContinuousClock().now.advanced(by: .milliseconds(600))
        let queries = try await withThrowingTaskGroup(of: Int.self) { group in
            for _ in 0..<8 {
                group.addTask {
                    var count = 0
                    while ContinuousClock().now < loadDeadline {
                        _ = try await a.snapshot(); count += 1
                    }
                    return count
                }
            }
            var count = 0
            for try await value in group { count += value }
            return count
        }
        let loadAfter = oc_fixture_observe()
        try require(queries > 8 && loadAfter.a_markers >= loadBefore.a_markers + 10 &&
                    loadAfter.b_markers >= loadBefore.b_markers + 10, "query traffic does not starve media")
        let before = oc_fixture_observe()
        let muted = try await a.mute(token: active.token, muted: true)
        try require(muted.muted, "mute result")
        try await eventually {
            let s = oc_fixture_observe()
            return s.b_quiet >= before.b_quiet + 10 && s.b_packets >= before.b_packets + 10 && s.a_markers >= before.a_markers + 10
        }
        let quiet = oc_fixture_observe()
        _ = try await a.mute(token: active.token, muted: false)
        try await eventually { oc_fixture_observe().b_markers >= quiet.b_markers + 20 }
        _ = try await a.digit(token: active.token, digit: "5")
        try await eventually { let s = oc_fixture_observe(); return s.digits == 1 && s.digit_ends == 1 }
        do {
            _ = try await a.hangup(token: active.token + 1000)
            throw FixtureFailure(code: EPROTO)
        } catch let error as NativeCallFailure { try require(error.code == ESTALE, "stale Swift action") }
        let later = try await a.snapshot()
        try require(later.activeMilliseconds > active.activeMilliseconds && later.phase == .active, "monotonic snapshot duration")
        let closeA = Task { try await a.shutdown() }, closeB = Task { try await b.shutdown() }
        try await closeA.value; try await closeB.value; try await runner.wait()
        let statesA = await aEvents.value, statesB = try await bEvents.value
        try require(statesA.contains { $0.phase == .outgoing } && statesA.last?.phase == .ended, "outgoing stream completed")
        try require(statesB.contains { $0.phase == .incoming } && statesB.last?.phase == .ended, "incoming stream completed")
        print("{\"case\":\"swift-native-duplex\",\"srtp\":true,\"mutePeerSilent\":true,\"unmuteMarkerRecovered\":true,\"rtpDigitReceivedAndReleased\":true,\"staleActionRejected\":true,\"eventStreamsEnded\":true,\"queryTrafficMediaProgress\":true,\"completedQueries\":\(queries),\"closedClients\":2,\"realCalls\":0,\"physicalMicrophone\":false,\"audioSaved\":false}")
    }

    static func main() async {
        do { try await incomingOrigin(); try await callbackLifetime(); try await routingControls(); try await pressureAndClose(); try await closeDuringTraffic(); try await duplexControls() }
        catch { print("FAIL native Swift client: \(error)"); exit(1) }
    }
}
