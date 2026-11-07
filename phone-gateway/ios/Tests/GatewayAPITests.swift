import Foundation
import Security
import OriginalCardAPI

// Offline Foundation checks; no XCTest, SDK download, SIM access or real SMS.
private var failures: [String] = []
private func markFailure(_ message: String = "unexpected success") { failures.append(message) }
private func expectEqual<T: Equatable>(_ a: T, _ b: T) { if a != b { markFailure("equality failed") } }
private func expectTrue(_ value: Bool) { if !value { markFailure("expected true") } }
private func expectFalse(_ value: Bool) { if value { markFailure("expected false") } }
private func expectThrows<T>(_ value: @autoclosure () throws -> T) {
    do { _ = try value(); markFailure() } catch { }
}

private func requestBody(_ request: URLRequest) throws -> Data {
    if let body = request.httpBody { return body }
    guard let stream = request.httpBodyStream else { throw GatewayError.invalidResponse }
    stream.open(); defer { stream.close() }
    var body = Data(), bytes = [UInt8](repeating: 0, count: 1024)
    while true {
        let count = stream.read(&bytes, maxLength: bytes.count)
        if count == 0 { return body }
        guard count > 0, body.count + count <= 4096 else { throw GatewayError.invalidResponse }
        body.append(contentsOf: bytes.prefix(count))
    }
}

private final class Transport: URLProtocol {
    static var answer: (URLRequest) throws -> (Int, Data) = { _ in (500, Data()) }
    static var requests: [URLRequest] = []
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        Self.requests.append(request)
        do {
            let (status, data) = try Self.answer(request)
            let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1",
                                           headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}

// Synthetic certificate chains. Private keys were discarded; these anchors
// are used only on individual test SecTrust objects, never in a keychain.
private let tlsFixtures: [String: String] = [
    "root": "MIIBpjCCAU2gAwIBAgIBATAKBggqhkjOPQQDAjApMScwJQYDVQQDDB5PcmlnaW5hbENhcmQgT2ZmbGluZSBUZXN0IFJvb3QwHhcNMjYxMDI4MTk1NzUzWhcNMzIwNDE5MTk1NzUzWjApMScwJQYDVQQDDB5PcmlnaW5hbENhcmQgT2ZmbGluZSBUZXN0IFJvb3QwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAQ5HqwDkA50ai6VG2WBZDxfKnodAEXz4pxYwRCB90zBUG8LAxVhsliY8o5J78VSAMRvE3eItEkgDn3iLMmPdOhXo2YwZDASBgNVHRMBAf8ECDAGAQH/AgEBMA4GA1UdDwEB/wQEAwIBBjAdBgNVHQ4EFgQUg7XXgK4Yqp1B6cdhRnJzaCZbofMwHwYDVR0jBBgwFoAUg7XXgK4Yqp1B6cdhRnJzaCZbofMwCgYIKoZIzj0EAwIDRwAwRAIgIJ3h7esue+kupMy2TirLgSoaKrtUxpPJwiuG7MLvLAgCIEu4e1d73Eu0TKc9A/q7av9QFRX7Km8pFjks99nMl7oy",
    "otherRoot": "MIIBdDCCARqgAwIBAgIUUQk1ID3Jlp+r3q0urZRBtzk6EikwCgYIKoZIzj0EAwIwJjEkMCIGA1UEAwwbVW50cnVzdGVkIE9mZmxpbmUgVGVzdCBSb290MB4XDTI1MDEwMTAwMDAwMFoXDTMwMDEwMTAwMDAwMFowJjEkMCIGA1UEAwwbVW50cnVzdGVkIE9mZmxpbmUgVGVzdCBSb290MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERa49Qxk6GYwKdt6kxkrCBoEuGholvZcFukrlnXGZYSvehEtrrTiro75hery4q6MsniND6inganuDqhgZWr0MJKMmMCQwEgYDVR0TAQH/BAgwBgEB/wIBADAOBgNVHQ8BAf8EBAMCAQYwCgYIKoZIzj0EAwIDSAAwRQIgSEfUoWhfYUPwaf62JgMIKsndBcxyY0q3C1DcPVhiyeYCIQDc6/420N2kDARaK4R5WMR0wXNM+8snXqnW6lSSeeF2wQ==",
    "dns": "MIIBiDCCAS6gAwIBAgIJAIZp9AQUnQNOMAoGCCqGSM49BAMCMCkxJzAlBgNVBAMMHk9yaWdpbmFsQ2FyZCBPZmZsaW5lIFRlc3QgUm9vdDAeFw0yNjEwMjgxOTU4MjBaFw0yNzAxMjYxOTU4MjBaMB4xHDAaBgNVBAMME09mZmxpbmUgVExTIEZpeHR1cmUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAATqew/LTHrK8TONKaAjVj5dbk7KZ7DBGr3MH2VmHmwhAKteDXLYj65k0cjQnW4G8QqxNV2XbJZlJ+1U46kYsl+7o0owSDAMBgNVHRMBAf8EAjAAMA4GA1UdDwEB/wQEAwIFoDATBgNVHSUEDDAKBggrBgEFBQcDATATBgNVHREEDDAKgghjYXVmby5tZTAKBggqhkjOPQQDAgNIADBFAiAC0naNjMK1j+LDosdHTa+BQcSQFa+jCFWycbXuzeCB4gIhAPv0ZBKdEZ1upQZVKhyqAKvU1EycBNNjkFA8DKgoZVgL",
    "ip": "MIIBhTCCASqgAwIBAgIJAIZp9AQUnQNPMAoGCCqGSM49BAMCMCkxJzAlBgNVBAMMHk9yaWdpbmFsQ2FyZCBPZmZsaW5lIFRlc3QgUm9vdDAeFw0yNjEwMjgxOTU4MjBaFw0yNzAxMjYxOTU4MjBaMB4xHDAaBgNVBAMME09mZmxpbmUgVExTIEZpeHR1cmUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAQq363O0bErL1bKfBtW8FT5APRObYAS5Wfrm7lfiHDbKV/9YypZksR4oU1CyKHhL5epVipLs7rB8rl2/QdieqUXo0YwRDAMBgNVHRMBAf8EAjAAMA4GA1UdDwEB/wQEAwIFoDATBgNVHSUEDDAKBggrBgEFBQcDATAPBgNVHREECDAGhwQIitriMAoGCCqGSM49BAMCA0kAMEYCIQCSXhG+IIXjNHyGyFflfo5d71fZJEBebzjQkLI6wcOjAwIhAJTneKbMozMghbm+g5VhfJuaGyQv4G0T/dzHqi81t9jU",
    "wrongDNS": "MIIBjjCCATOgAwIBAgIJAIZp9AQUnQNQMAoGCCqGSM49BAMCMCkxJzAlBgNVBAMMHk9yaWdpbmFsQ2FyZCBPZmZsaW5lIFRlc3QgUm9vdDAeFw0yNjEwMjgxOTU4MjBaFw0yNzAxMjYxOTU4MjBaMB4xHDAaBgNVBAMME09mZmxpbmUgVExTIEZpeHR1cmUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAQMbAPYI5idVeHoE7lA038E4LUFZiddIULMLYmVCe/LJKiBH5rBHakOHIfZzKeYZG2c14po6UFB7o/kiyaJjKvqo08wTTAMBgNVHRMBAf8EAjAAMA4GA1UdDwEB/wQEAwIFoDATBgNVHSUEDDAKBggrBgEFBQcDATAYBgNVHREEETAPgg13cm9uZy5leGFtcGxlMAoGCCqGSM49BAMCA0kAMEYCIQC9A+aGmkb7+KfMUwUMt4Uaj8G7TMJIbExLqhblH/BaSwIhAK9qJYhhkg1QzPn17CHGlZZl3SEImOQf4tmGt6VFkLVO",
    "wrongIP": "MIIBgzCCASqgAwIBAgIJAIZp9AQUnQNRMAoGCCqGSM49BAMCMCkxJzAlBgNVBAMMHk9yaWdpbmFsQ2FyZCBPZmZsaW5lIFRlc3QgUm9vdDAeFw0yNjEwMjgxOTU4MjBaFw0yNzAxMjYxOTU4MjBaMB4xHDAaBgNVBAMME09mZmxpbmUgVExTIEZpeHR1cmUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAATjwByKSvcoH/WuraipciaCqQnl6hpo+YpkYKF5fGULpjeQbwxE37zfIj1AXN+KC0F+7QyAlKt/BI5Ti7QIsdWdo0YwRDAMBgNVHRMBAf8EAjAAMA4GA1UdDwEB/wQEAwIFoDATBgNVHSUEDDAKBggrBgEFBQcDATAPBgNVHREECDAGhwTLAHEKMAoGCCqGSM49BAMCA0cAMEQCIFfx1FzGrlijT6bE6Bi9a0JQ4EordWu+B8tAEIycqWB8AiBx+hz3YWH2L2JIOyMXtOSF9l0w89VrnmdaGzZyFEGbyw==",
    "expired": "MIIBhDCCASmgAwIBAgIUQsSFWOk5UbObaMNN+ou/EIuBgRQwCgYIKoZIzj0EAwIwKTEnMCUGA1UEAwweT3JpZ2luYWxDYXJkIE9mZmxpbmUgVGVzdCBSb290MB4XDTI1MDEwMTAwMDAwMFoXDTI1MDcwMTAwMDAwMFowHjEcMBoGA1UEAwwTT2ZmbGluZSBUTFMgRml4dHVyZTBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABMZW+pAHBBAulfEUhoP8mjVLloT58gGGZnL+gbg0LujYBhtVwecmJ9DSSW14clzHerAAnv1JVr+iwBi4c+E7k1qjOjA4MAwGA1UdEwEB/wQCMAAwEwYDVR0RBAwwCoIIY2F1Zm8ubWUwEwYDVR0lBAwwCgYIKwYBBQUHAwEwCgYIKoZIzj0EAwIDSQAwRgIhAJC4ui0jnDdTm3a+rvEXRAy0blAB6jcumihIUEqUGA6HAiEA1ccfGXdCZx8Ikuppk+sXn36WNLNgSnV5X1TMyCPHrSU=",
    "untrusted": "MIIBgDCCASagAwIBAgIUV/8T8ucRMCgSA1RARpskoyu1JTEwCgYIKoZIzj0EAwIwJjEkMCIGA1UEAwwbVW50cnVzdGVkIE9mZmxpbmUgVGVzdCBSb290MB4XDTI2MDkwMTAwMDAwMFoXDTI2MTEwMTAwMDAwMFowHjEcMBoGA1UEAwwTT2ZmbGluZSBUTFMgRml4dHVyZTBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABExJRRDptRFCmH5gHTJsNGQ6dZOu9iAOBCmh37+MdFXjnkzatggYZG/PhUcIfGo9dHpaOm/oNsBUNA1rcbD+5eKjOjA4MAwGA1UdEwEB/wQCMAAwEwYDVR0RBAwwCoIIY2F1Zm8ubWUwEwYDVR0lBAwwCgYIKwYBBQUHAwEwCgYIKoZIzj0EAwIDSAAwRQIhAPiS5YEuG/JMUwyiJTt2RSY3QiwCwIfSHWiPWNpKupjbAiB3S6nDZhzv9EALxKVLKaEn3aCy+RLjpTDcx2mCsSf6ng=="
]

final class GatewayAPITests {
    private let id = "00000000-0000-4000-8000-000000000001"
    private var session: URLSession!
    private var api: GatewayAPI!
    private let settings = GatewaySettings(endpoint: "http://127.0.0.1:18803/sms/", username: "owner", password: "fixture")

    func setUpWithError() throws {
        Transport.requests = []
        Transport.answer = { _ in (200, Data("{}".utf8)) }
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [Transport.self]
        session = URLSession(configuration: config)
        api = try GatewayAPI(settings: settings, session: session)
    }
    func tearDown() { api = nil; session.invalidateAndCancel() }

    func testNativeIncomingUsesIndependentContactAndExactAuthority() async throws {
        let contact = "remote-native-A1bA1bA1bA1bA1b"
        expectTrue(GatewayAPI.validNativeContact(contact))
        for invalid in ["remote-native", String(repeating: "a", count: 32), contact + "\n", contact + "@host"] {
            expectFalse(GatewayAPI.validNativeContact(invalid))
        }
        for endpoint in ["https://works.caufo.me/sms/", "https://8.138.218.226/sms/", "https://caufo.me/rp/sms/", "https://8.138.218.226/rp/sms/"] {
            let config = URLSessionConfiguration.ephemeral; config.protocolClasses = [Transport.self]
            let native = try GatewayAPI(settings: GatewaySettings(endpoint: endpoint, username: "owner", password: "fixture"), session: URLSession(configuration: config))
            Transport.answer = { request in
                expectEqual(request.value(forHTTPHeaderField: "Origin"), endpoint.contains("/rp/") ? "https://caufo.me" : "https://works.caufo.me")
                expectEqual(request.httpMethod, "POST")
                expectTrue(request.value(forHTTPHeaderField: "Authorization")?.hasPrefix("Basic ") == true)
                if request.url?.path.hasSuffix("/api/calls/native/listen") == true {
                    return (200, Data("{\"calls\":[{\"id\":\"\(self.id)\",\"caller\":\"10010\",\"simSlot\":2,\"device\":\"xiaomi\",\"expiresAt\":1999999999999}]}".utf8))
                }
                expectEqual(request.url?.path, endpoint.contains("/rp/") ? "/rp/sms/api/calls/native/ready" : "/sms/api/calls/native/ready")
                return (200, Data("{\"accepted\":true}".utf8))
            }
            let offers = try await native.listenNative(contact: contact)
            expectEqual(offers.count, 1); expectEqual(offers.first?.device, "xiaomi"); expectEqual(offers.first?.simSlot, 2)
            expectTrue(try await native.readyNative(id: id, contact: contact).accepted)
        }
        do { _ = try await api.listenNative(contact: contact); markFailure() } catch { }
    }

    func testNativeIncomingRejectsMalformedOrConflictingResults() async throws {
        let native = try GatewayAPI(settings: GatewaySettings(endpoint: "https://works.caufo.me/sms/", username: "owner", password: "fixture"), session: session)
        let contact = "remote-native-A1bA1bA1bA1bA1b"
        for row in ["{\"id\":\"bad\",\"caller\":\"10010\",\"expiresAt\":1999999999999}",
                    "{\"id\":\"\(id)\",\"caller\":\"10010\",\"simSlot\":3,\"expiresAt\":1999999999999}",
                    "{\"id\":\"\(id)\",\"caller\":\"10010\",\"device\":\"MI\",\"expiresAt\":1999999999999}"] {
            Transport.answer = { _ in (200, Data("{\"calls\":[\(row)]}".utf8)) }
            do { _ = try await native.listenNative(contact: contact); markFailure() } catch { }
        }
        Transport.answer = { _ in (200, Data("{\"accepted\":true,\"registered\":false}".utf8)) }
        do { _ = try await native.readyNative(id: id, contact: contact); markFailure() } catch { }
        Transport.answer = { _ in (200, Data("{\"accepted\":false,\"registered\":false}".utf8)) }
        expectFalse(try await native.readyNative(id: id, contact: contact).accepted)
    }

    func testEndpointRejectsEmbeddedCredentialsAndQuery() {
        for url in ["file:///sms/", "https://user:secret@example.test/sms/", "https://example.test/sms/?x=1", "https://example.test/", "https://example.test/sms/#fragment"] {
            expectThrows(try GatewayAPI(settings: GatewaySettings(endpoint: url, username: "owner", password: "fixture")))
        }
    }

    func testValidationCountsUTF16AndNormalizesOnlyMobileNumbers() throws {
        expectEqual("+8613800000000", SMSPayload.normalize(" 13800000000 "))
        expectEqual("10010", SMSPayload.normalize("10010"))
        _ = try SMSPayload(id: id, phone: "10010", text: String(repeating: "😀", count: 35), sim: 1)
        for text in [String(repeating: "😀", count: 36), " ", "bad\0text"] {
            expectThrows(try SMSPayload(id: id, phone: "10010", text: text, sim: 1))
        }
        expectThrows(try SMSPayload(id: id, phone: "10010", text: "TEST", sim: 0))
    }

    func testProjectTransportHasFixedAuthorityAndPreservesOtherServers() throws {
        for address in ["https://8.138.218.226/call/", "https://8.138.218.226:443/sms/", "wss://8.138.218.226/call/ws"] {
            expectEqual("works.caufo.me", try GatewayTransport.request(URL(string: address)!).value(forHTTPHeaderField: "Host"))
        }
        for address in ["http://8.138.218.226/sms/", "https://8.138.218.226:8443/sms/", "https://8.138.218.226.evil.example/sms/", "https://console.example/sms/"] {
            expectTrue(try GatewayTransport.request(URL(string: address)!).value(forHTTPHeaderField: "Host") == nil)
        }
        expectThrows(try GatewayTransport.request(URL(string: "https://owner:secret@8.138.218.226/sms/")!))
        expectThrows(try GatewayTransport.request(URL(string: "file:///sms/")!))
    }

    func testCertificateIdentityExpiryAndChainBoundaries() throws {
        func certificate(_ name: String) throws -> SecCertificate {
            guard let raw = tlsFixtures[name], let data = Data(base64Encoded: raw),
                  let cert = SecCertificateCreateWithData(nil, data as CFData) else {
                throw GatewayError.invalidResponse
            }
            return cert
        }
        let root = try certificate("root")
        let date = ISO8601DateFormatter().date(from: "2026-11-01T12:00:00Z")!
        for (name, accepted) in [("dns", true), ("ip", true), ("wrongDNS", false),
                                 ("wrongIP", false), ("expired", false), ("untrusted", false)] {
            let leaf = try certificate(name)
            let issuer = try certificate(name == "untrusted" ? "otherRoot" : "root")
            var trust: SecTrust?
            guard SecTrustCreateWithCertificates([leaf, issuer] as CFArray,
                    SecPolicyCreateSSL(true, "8.138.218.226" as CFString), &trust) == errSecSuccess,
                  let trust = trust,
                  SecTrustSetAnchorCertificates(trust, [root] as CFArray) == errSecSuccess,
                  SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess,
                  SecTrustSetNetworkFetchAllowed(trust, false) == errSecSuccess,
                  SecTrustSetVerifyDate(trust, date as CFDate) == errSecSuccess else {
                throw GatewayError.invalidResponse
            }
            let actual = GatewayTransport.verifyProjectTrust(trust)
            if actual != accepted {
                var error: CFError?
                _ = SecTrustEvaluateWithError(trust, &error)
                print("TLS fixture \(name): expected=\(accepted) actual=\(actual) error=\(error.map { CFErrorGetCode($0) } ?? 0)")
                print("TLS fixture details: \(SecTrustCopyResult(trust) ?? [:] as CFDictionary)")
            }
            expectEqual(accepted, actual)
        }
    }

    func testHTTPSProjectSendUsesTLSAddressAndExactOrigin() async throws {
        let secured = try GatewayAPI(settings: GatewaySettings(endpoint: "https://8.138.218.226/sms/", username: "owner", password: "fixture"), session: session)
        Transport.answer = { [id] request in
            expectEqual("https://8.138.218.226/sms/api/send", request.url?.absoluteString)
            expectEqual("works.caufo.me", request.value(forHTTPHeaderField: "Host"))
            expectEqual("https://8.138.218.226", request.value(forHTTPHeaderField: "Origin"))
            return (200, Data("{\"id\":\"\(id)\",\"phase\":\"unknown\",\"automatic_retry\":false}".utf8))
        }
        _ = try await secured.send(SMSPayload(id: id, phone: "10010", text: "TEST", sim: 1))
        expectEqual(1, Transport.requests.count)
    }

    func testSendUsesCurrentServerContractAndSingleID() async throws {
        Transport.answer = { [id] request in
            expectEqual("POST", request.httpMethod)
            expectEqual("/sms/api/send", request.url?.path)
            expectEqual("http://127.0.0.1:18803", request.value(forHTTPHeaderField: "Origin"))
            expectEqual("1", request.value(forHTTPHeaderField: "X-Phone-Gateway"))
            expectEqual("application/json", request.value(forHTTPHeaderField: "Content-Type"))
            expectEqual("Basic b3duZXI6Zml4dHVyZQ==", request.value(forHTTPHeaderField: "Authorization"))
            return (200, Data("{\"id\":\"\(id)\",\"phase\":\"unknown\",\"automatic_retry\":false}".utf8))
        }
        let result = try await api.send(SMSPayload(id: id, phone: "10010", text: "TEST", sim: 1))
        expectFalse(result.canStartNewRequest)
        expectEqual(1, Transport.requests.count)
    }

    func testTimeoutNeverAutomaticallyRepeatsPOST() async throws {
        Transport.answer = { _ in throw URLError(.timedOut) }
        do { _ = try await api.send(SMSPayload(id: id, phone: "10010", text: "TEST", sim: 1)); markFailure() }
        catch let error as GatewayError { expectFalse(error.definitelyNotSubmitted) }
        expectEqual(1, Transport.requests.count)
    }

    func testOnlyExplicitPreSubmissionFlagReleasesFailedAttempt() async throws {
        for flag in [true, false] {
            Transport.answer = { _ in (400, Data("{\"not_submitted\":\(flag)}".utf8)) }
            do { _ = try await api.send(SMSPayload(id: id, phone: "10010", text: "TEST", sim: 1)); markFailure() }
            catch let error as GatewayError { expectEqual(flag, error.definitelyNotSubmitted) }
        }
    }

    func testWrongResponseIDAndAutomaticRetryAreRejected() async throws {
        for json in ["{\"id\":\"other\",\"phase\":\"observed\",\"automatic_retry\":false}",
                     "{\"id\":\"\(id)\",\"phase\":\"observed\",\"automatic_retry\":true}"] {
            Transport.answer = { _ in (200, Data(json.utf8)) }
            do { _ = try await api.status(id: id); markFailure() }
            catch { expectTrue(error is GatewayError) }
        }
        expectTrue(Transport.requests.allSatisfy { $0.httpMethod == "GET" })
    }

    func testInboxSupportsIntegerAndStringSIMWithoutPersistingBody() async throws {
        Transport.answer = { _ in (200, Data("[{\"sender\":\"10010\",\"contentPreview\":\"TEST\",\"simNumber\":1},{\"simNumber\":\"2\"}]".utf8)) }
        let inbox = try await api.inbox()
        expectEqual([1, 2], inbox.map(\.simNumber))
        expectEqual("TEST", inbox[0].contentPreview)
        expectEqual("GET", Transport.requests[0].httpMethod)
    }

    func testMessageHistoryUsesCursorAndPreservesSourceMetadata() async throws {
        let messageID = String(repeating: "a", count: 64)
        let threadKey = String(repeating: "b", count: 64)
        let first = "{\"items\":[{\"id\":\"\(messageID)\",\"threadKey\":\"\(threadKey)\",\"sender\":\"10010\",\"contentPreview\":\"reply\",\"createdAt\":\"2026-10-30T00:00:00Z\",\"simNumber\":1,\"device\":\"original\",\"direction\":\"incoming\",\"contentAvailable\":true}],\"nextCursor\":\"older-token\"}"
        Transport.answer = { request in
            expectEqual("GET", request.httpMethod)
            expectEqual("/sms/api/messages", request.url?.path)
            expectTrue(request.url?.query == nil)
            return (200, Data(first.utf8))
        }
        let page = try await api.messageHistory()
        expectEqual("original", page.items[0].device)
        expectEqual("incoming", page.items[0].direction)
        expectEqual(1, page.items[0].simNumber)
        expectEqual("older-token", page.nextCursor)

        Transport.answer = { request in
            expectEqual("cursor=older-token", request.url?.query)
            return (200, Data("{\"items\":[],\"nextCursor\":null}".utf8))
        }
        let older = try await api.messageHistory(cursor: page.nextCursor)
        expectTrue(older.items.isEmpty)
    }

    func testMigratedSMSRouteBindsDeviceAndSlotWithoutDisplayingOwnNumbers() async throws {
        let config = URLSessionConfiguration.ephemeral; config.protocolClasses = [Transport.self]
        let client = try GatewayAPI(settings: GatewaySettings(endpoint: "https://caufo.me/rp/sms/", username: "owner", password: "fixture"), session: URLSession(configuration: config))
        for device in GatewaySMSDevice.allCases {
            for slot in [1, 2] {
                Transport.answer = { [id] request in
                    expectEqual(request.url?.absoluteString, "https://caufo.me/rp/sms/api/send")
                    expectEqual(request.value(forHTTPHeaderField: "Origin"), "https://caufo.me")
                    guard let body = try JSONSerialization.jsonObject(with: requestBody(request)) as? [String: Any] else { throw GatewayError.invalidResponse }
                    expectEqual(body["device"] as? String, device.rawValue)
                    expectEqual(body["sim"] as? Int, slot)
                    expectEqual(Set(body.keys), ["id", "phone", "text", "sim", "device"])
                    return (200, Data("{\"id\":\"\(id)\",\"phase\":\"accepted\",\"recipient_state\":\"Pending\",\"automatic_retry\":false}".utf8))
                }
                _ = try await client.send(SMSPayload(id: id, phone: "10010", text: "fixture", sim: slot, device: device))
            }
        }
        expectEqual(Transport.requests.count, 4)
        expectThrows(try JSONDecoder().decode(SMSPayload.self, from: Data("{\"id\":\"\(id)\",\"phone\":\"10010\",\"text\":\"fixture\",\"sim\":1,\"device\":\"other\"}".utf8)))
    }

    func testHistoryRejectsCorruptIdentitiesAndStalledPagination() async throws {
        let row: [String: Any] = ["id": String(repeating: "a", count: 64), "threadKey": String(repeating: "b", count: 64),
            "createdAt": "2026-10-30T00:00:00Z", "direction": "incoming", "sender": "10010", "contentPreview": "fixture", "device": "xiaomi", "simNumber": 2]
        Transport.answer = { _ in (200, try JSONSerialization.data(withJSONObject: ["items": [row], "nextCursor": NSNull()])) }
        let page = try await api.messageHistory()
        expectEqual(page.items.first?.sourceLabel, "MI · SIM 2")
        expectTrue(page.items.first?.displayDate.contains("10月30日") == true)
        let requests = Transport.requests.count
        for cursor in ["", "a&cursor=bad", "https://elsewhere/", String(repeating: "a", count: 2049)] {
            do { _ = try await api.messageHistory(cursor: cursor); markFailure() } catch { }
        }
        expectEqual(Transport.requests.count, requests)
        for patch in [["id": "not-a-hash"], ["threadKey": ""], ["device": "other"], ["direction": "draft"], ["createdAt": "invalid"]] {
            let corrupt = row.merging(patch) { _, new in new }
            Transport.answer = { _ in (200, try JSONSerialization.data(withJSONObject: ["items": [corrupt], "nextCursor": NSNull()])) }
            do { _ = try await api.messageHistory(); markFailure() } catch { }
        }
        for items in [[row, row], [row]] {
            Transport.answer = { _ in (200, try JSONSerialization.data(withJSONObject: ["items": items, "nextCursor": "same-cursor"])) }
            do { _ = try await api.messageHistory(cursor: "same-cursor"); markFailure() } catch { }
        }
        let unknown = row.filter { !["device", "simNumber"].contains($0.key) }
        Transport.answer = { _ in (200, try JSONSerialization.data(withJSONObject: ["items": [unknown], "nextCursor": NSNull()])) }
        let originalUnknown = try await api.messageHistory()
        expectEqual(originalUnknown.items[0].sourceLabel, "")
    }

    func testHealthDoesNotTurnPlatformHealthIntoPhoneOrVoiceSuccess() async throws {
        Transport.answer = { _ in (200, Data("{\"platform_health\":\"pass\",\"phone_online\":\"not_verified\",\"calls\":\"not_verified\"}".utf8)) }
        let health = try await api.health()
        expectEqual("not_verified", health.phone_online)
        expectEqual("not_verified", health.calls)
        Transport.answer = { _ in (200, Data("{}".utf8)) }
        do { _ = try await api.health(); markFailure() } catch { expectTrue(error is GatewayError) }
    }

    func testOnlyTerminalOrRejectedResultsResolveTheirRequest() throws {
        for state in ["Sent", "Delivered", "Failed", "Cancelled"] {
            let json = Data("{\"id\":\"\(id)\",\"phase\":\"observed\",\"recipient_state\":\"\(state)\",\"automatic_retry\":false}".utf8)
            expectTrue(try JSONDecoder().decode(SMSResult.self, from: json).isResolved)
        }
        let waiting = Data("{\"id\":\"\(id)\",\"phase\":\"observed\",\"recipient_state\":\"Pending\",\"automatic_retry\":false}".utf8)
        expectFalse(try JSONDecoder().decode(SMSResult.self, from: waiting).isResolved)
        let unknown = Data("{\"id\":\"\(id)\",\"phase\":\"unknown\",\"recipient_state\":\"Sent\",\"automatic_retry\":false}".utf8)
        expectFalse(try JSONDecoder().decode(SMSResult.self, from: unknown).isResolved)
    }

    func testVoiceBootstrapRefusesHTTPAndUnexpectedSIPIdentity() async throws {
        for endpoint in ["http://8.138.218.226/sms/", "https://other.example/sms/"] {
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [Transport.self]
            let client = try GatewayAPI(settings: GatewaySettings(endpoint: endpoint,
                username: "owner", password: "fixture"), session: URLSession(configuration: config))
            Transport.requests = []
            do { _ = try await client.voiceSession(); markFailure() } catch { }
            expectTrue(Transport.requests.isEmpty)
        }
        let client = try GatewayAPI(settings: GatewaySettings(endpoint: "https://8.138.218.226/sms/",
            username: "owner", password: "fixture"), session: session)
        for (username, domain, password, valid) in [
            ("remote", "works.caufo.me", "fixture_voice_password_1234567890", true),
            ("other", "works.caufo.me", "fixture_voice_password_1234567890", false),
            ("remote", "other.example", "fixture_voice_password_1234567890", false),
            ("remote", "works.caufo.me", "fixture_voice_password_1234567890\n", false),
            ("remote", "works.caufo.me", "short", false)] {
            Transport.answer = { request in
                expectEqual(request.url?.path, "/sms/api/voice-session")
                expectEqual(request.value(forHTTPHeaderField: "X-Phone-Gateway"), "1")
                return (200, try JSONSerialization.data(withJSONObject: ["username": username,
                    "sip_domain": domain, "password": password]))
            }
            do { _ = try await client.voiceSession(); expectTrue(valid) }
            catch { expectFalse(valid) }
        }
    }

    func testCurrentDNSVoiceBootstrapAndLegacyAuthorityRemainSeparate() async throws {
        for address in ["https://caufo.me/rp/sms/", "https://caufo.me:443/rp/sms/", "https://8.138.218.226/rp/sms/", "https://works.caufo.me/sms/", "https://works.caufo.me:443/sms/", "https://8.138.218.226/sms/"] {
            expectTrue(GatewayTransport.permitsVoiceService(URL(string: address)!))
        }
        for address in ["http://works.caufo.me/sms/", "https://works.caufo.me:444/sms/",
                        "https://works.caufo.me.evil.example/sms/", "https://other.example/sms/",
                        "https://owner:secret@works.caufo.me/sms/", "https://works.caufo.me/sms/?q=1", "https://caufo.me/sms/", "https://caufo.me/rp/other/", "https://caufo.me/rp/sms//", "https://caufo.me.evil.example/rp/sms/"] {
            expectFalse(GatewayTransport.permitsVoiceService(URL(string: address)!))
        }
        let client = try GatewayAPI(settings: GatewaySettings(endpoint: "https://works.caufo.me/sms/",
            username: "owner", password: "fixture"), session: session)
        Transport.answer = { request in
            expectEqual(request.url?.absoluteString, "https://works.caufo.me/sms/api/voice-session")
            expectTrue(request.value(forHTTPHeaderField: "Host") == nil)
            return (200, Data("{\"username\":\"remote\",\"sip_domain\":\"works.caufo.me\",\"password\":\"fixture_voice_password_1234567890\"}".utf8))
        }
        let identity = try await client.voiceSession()
        expectTrue(identity.isValid)
        expectEqual(GatewayTransport.voicePageURL.absoluteString, "https://caufo.me/rp/")
        expectEqual(GatewayTransport.voiceSocketURL.absoluteString, "wss://caufo.me/rp/call/ws")
    }

    func testNativeIdentityAndMediaProfileAreIndependent() async throws {
        do { _ = try await api.nativeVoiceSession(); markFailure() } catch { }
        expectTrue(Transport.requests.isEmpty)
        let client = try GatewayAPI(settings: GatewaySettings(endpoint: "https://works.caufo.me/sms/",
            username: "owner", password: "fixture"), session: session)
        let valid: [String: Any] = ["version": 1, "username": "remote-native", "password": String(repeating: "a", count: 43),
            "sip_domain": "works.caufo.me", "wss_host": "caufo.me", "wss_path": "/rp/call/ws", "media_encryption": "dtls", "ice": true, "rtcp_mux": true]
        for change: [String: Any] in [[:], ["username": "remote"], ["version": 2], ["sip_domain": "other.example"],
                ["wss_path": "/other"], ["wss_path": "/call/ws"], ["wss_host": "works.caufo.me"], ["wss_host": "caufo.me.evil.example"], ["media_encryption": "sdes"], ["ice": false], ["rtcp_mux": false], ["password": "short"]] {
            let value = valid.merging(change) { _, new in new }
            Transport.answer = { request in
                expectEqual(request.url?.path, "/sms/api/native-voice-session")
                expectEqual(request.value(forHTTPHeaderField: "X-Phone-Gateway"), "1")
                return (200, try JSONSerialization.data(withJSONObject: value))
            }
            do { _ = try await client.nativeVoiceSession(); expectTrue(change.isEmpty) }
            catch { expectFalse(change.isEmpty) }
        }
    }

    func testVoiceEntryRequiresAllServerGates() async throws {
        for values in [(true, true, false), (true, false, true), (false, true, true), (true, true, true)] {
            Transport.answer = { request in
                expectEqual("GET", request.httpMethod)
                expectEqual("/sms/api/voice", request.url?.path)
                return (200, try JSONSerialization.data(withJSONObject: ["available": values.0,
                    "registered": values.1, "live_gate": values.2]))
            }
            let status = try await api.voiceStatus()
            expectEqual(values.0 && values.1 && values.2, status.permitsConnection)
        }
        Transport.answer = { _ in (200, Data("{\"available\":true,\"registered\":true}".utf8)) }
        do { _ = try await api.voiceStatus(); markFailure() } catch { }
    }

    func testPendingSettingsSurviveSerializationWithoutSMSContent() throws {
        var reserved = settings; reserved.pendingID = id
        let saved = try JSONEncoder().encode(reserved)
        let recovered = try JSONDecoder().decode(GatewaySettings.self, from: saved)
        expectEqual(id, recovered.pendingID)
        expectFalse(String(decoding: saved, as: UTF8.self).contains("contentPreview"))
    }

    func testLegacyJournalKeepsOldAndNewUnresolvedRequests() throws {
        let legacy = Data("{\"endpoint\":\"http://127.0.0.1:18803/sms/\",\"username\":\"owner\",\"password\":\"fixture\",\"pendingID\":\"\(id)\"}".utf8)
        var journal = try JSONDecoder().decode(GatewaySettings.self, from: legacy)
        let second = "00000000-0000-4000-8000-000000000002"
        try journal.reserveRequest(second)
        let saved = try JSONEncoder().encode(journal)
        journal = try JSONDecoder().decode(GatewaySettings.self, from: saved)
        expectEqual([id, second], journal.pendingRequests)
        expectEqual(second, journal.pendingID)
        journal.resolveRequest(id)
        expectEqual([second], journal.pendingRequests)
        journal.resolveRequest(second)
        expectTrue(journal.pendingRequests.isEmpty)
        expectTrue(journal.pendingID == nil)
        let keys = Set((try JSONSerialization.jsonObject(with: saved) as! [String: Any]).keys)
        expectTrue(keys.isSubset(of: ["endpoint", "username", "password", "pendingID", "pendingHistory"]))
    }

    func testJournalRefusesDuplicatesCorruptionAndOverflowWithoutDroppingIDs() throws {
        var journal = settings
        for _ in 0..<40 { try journal.reserveRequest(UUID().uuidString.lowercased()) }
        let before = journal
        expectThrows(try journal.reserveRequest(UUID().uuidString.lowercased()))
        expectEqual(before, journal)
        expectThrows(try journal.reserveRequest(journal.pendingRequests[0]))
        expectEqual(before, journal)
        var corrupt = settings; corrupt.pendingHistory = [id, id]
        expectThrows(try corrupt.validatePendingRequests())
        corrupt.pendingHistory = ["invalid"]
        expectThrows(try GatewayAPI(settings: corrupt, session: session))
    }

    func testOnlyMissingStatusWithExplicitFlagResolvesUnsubmittedRequest() async throws {
        Transport.answer = { _ in (404, Data("{\"not_submitted\":true}".utf8)) }
        do { _ = try await api.status(id: id); markFailure() }
        catch let error as GatewayError { expectTrue(error.definitelyNotSubmitted) }
        do { _ = try await api.inbox(); markFailure() }
        catch let error as GatewayError { expectFalse(error.definitelyNotSubmitted) }
        Transport.answer = { _ in (404, Data("{}".utf8)) }
        do { _ = try await api.status(id: id); markFailure() }
        catch let error as GatewayError { expectFalse(error.definitelyNotSubmitted) }
    }

    func testHistoryIsBoundedMetadataAndNeverSubmitsMessages() async throws {
        Transport.answer = { [id] request in
            expectEqual("GET", request.httpMethod)
            expectEqual("/sms/api/requests", request.url?.path)
            return (200, Data("[{\"id\":\"\(id)\",\"phase\":\"unknown\",\"created\":\"2026-10-13T11:00:00.123456+00:00\"}]".utf8))
        }
        let records = try await api.recentRequests()
        expectEqual(1, records.count); expectTrue(records[0].createdDate != nil)
        for value in ["[{\"id\":\"invalid\",\"phase\":\"unknown\",\"created\":\"date\"}]",
                      "[{\"id\":\"\(id)\",\"phase\":\"invented\",\"created\":\"date\"}]",
                      "[{\"id\":\"\(id)\",\"phase\":\"unknown\",\"created\":\"date\"},{\"id\":\"\(id)\",\"phase\":\"unknown\",\"created\":\"date\"}]"] {
            Transport.answer = { _ in (200, Data(value.utf8)) }
            do { _ = try await api.recentRequests(); markFailure() } catch { expectTrue(error is GatewayError) }
        }
        expectTrue(Transport.requests.allSatisfy { $0.httpMethod == "GET" })
    }
}

@main struct GatewayAPIChecks {
    static func main() async {
        if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--project-api-check" {
            do {
                let path = CommandLine.arguments[2]
                let attrs = try FileManager.default.attributesOfItem(atPath: path)
                guard attrs[.type] as? FileAttributeType == .typeRegular,
                      let mode = attrs[.posixPermissions] as? NSNumber, mode.intValue & 0o077 == 0,
                      let owner = attrs[.ownerAccountID] as? NSNumber, owner.uint32Value == getuid() else {
                    throw GatewayError.invalidSettings
                }
                var values: [String: String] = [:]
                for line in try String(contentsOfFile: path).components(separatedBy: "\n") {
                    if let separator = line.range(of: ": ") {
                        let key = String(line[..<separator.lowerBound])
                        guard values[key] == nil else { throw GatewayError.invalidSettings }
                        values[key] = String(line[separator.upperBound...])
                    }
                }
                guard values["Username"] == "owner", let password = values["Password"], !password.isEmpty else {
                    throw GatewayError.invalidSettings
                }
                let api = try GatewayAPI(settings: GatewaySettings(endpoint: "https://8.138.218.226/sms/", username: "owner", password: password))
                _ = try await api.health()
                print("PASS authenticated public HTTPS health through production client")
                _ = try await api.recentRequests()
                print("PASS authenticated public request-history contract, private IDs withheld")
                let session = GatewayTransport.session()
                defer { session.invalidateAndCancel() }
                // Deliberately invalid UUID, number and text: this cannot pass
                // send_payload validation or be submitted to the phone.
                let body = try JSONSerialization.data(withJSONObject: ["id": "invalid", "phone": "invalid", "text": "", "sim": 1])
                for (origin, status) in [("https://8.138.218.226", 400), ("https://evil.example", 403)] {
                    var request = try GatewayTransport.request(URL(string: "https://8.138.218.226/sms/api/send")!)
                    request.httpMethod = "POST"; request.httpBody = body
                    request.setValue("Basic " + Data(("owner:" + password).utf8).base64EncodedString(), forHTTPHeaderField: "Authorization")
                    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                    request.setValue(origin, forHTTPHeaderField: "Origin")
                    request.setValue("1", forHTTPHeaderField: "X-Phone-Gateway")
                    let (data, response) = try await session.data(for: request)
                    guard (response as? HTTPURLResponse)?.statusCode == status else { throw GatewayError.invalidResponse }
                    if status == 400 {
                        let result = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                        guard result?["not_submitted"] as? Bool == true else { throw GatewayError.invalidResponse }
                    }
                }
                print("PASS HTTPS POST rejected before submission, wrong origin rejected; real_sms_sent=false")
            } catch { print("FAIL public HTTPS API check; private response withheld"); exit(1) }
            return
        }
        if CommandLine.arguments.count == 2 && CommandLine.arguments[1] == "--native-transport-check" {
            let session = GatewayTransport.session()
            defer { session.invalidateAndCancel() }
            do {
                let (_, response) = try await session.data(for: GatewayTransport.request(URL(string: "https://8.138.218.226/call/")!))
                guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw GatewayError.invalidResponse }
                print("PASS public TLS page, fixed DNS identity with system trust")
                var request = try GatewayTransport.request(URL(string: "wss://8.138.218.226/call/ws")!)
                request.setValue("sip", forHTTPHeaderField: "Sec-WebSocket-Protocol")
                request.setValue("https://works.caufo.me", forHTTPHeaderField: "Origin")
                let socket = session.webSocketTask(with: request)
                defer { socket.cancel(with: .normalClosure, reason: nil) }
                let watchdog = Task {
                    try? await Task.sleep(nanoseconds: 10_000_000_000)
                    if !Task.isCancelled { socket.cancel(with: .goingAway, reason: nil) }
                }
                defer { watchdog.cancel() }
                socket.resume()
                let id = UUID().uuidString.lowercased()
                try await socket.send(.string("OPTIONS sip:works.caufo.me SIP/2.0\r\nVia: SIP/2.0/WSS invalid.invalid;branch=z9hG4bK\(id)\r\nFrom: <sip:connectivity-check@works.caufo.me>;tag=\(id)\r\nTo: <sip:works.caufo.me>\r\nCall-ID: \(id)\r\nCSeq: 1 OPTIONS\r\nMax-Forwards: 70\r\nContent-Length: 0\r\n\r\n"))
                let reply = try await socket.receive()
                guard case .string(let text) = reply, text.hasPrefix("SIP/2.0 401 ") else { throw GatewayError.invalidResponse }
                print("PASS public WSS SIP challenge; no credentials, registration, INVITE or audio")
            } catch { print("FAIL public native transport"); exit(1) }
            return
        }
        if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--redirect-check" {
            let address = CommandLine.arguments[2]
            guard URLComponents(string: address)?.host == "127.0.0.1" else { exit(1) }
            do {
                let api = try GatewayAPI(settings: GatewaySettings(endpoint: address, username: "owner", password: "fixture"))
                _ = try await api.health(); print("FAIL followed redirect"); exit(1)
            } catch let error as GatewayError {
                if case .http(302, _) = error { print("PASS redirect rejected"); return }
                print("FAIL unexpected redirect result"); exit(1)
            } catch { print("FAIL redirect check"); exit(1) }
        }
        let checks: [(String, (GatewayAPITests) async throws -> Void)] = [
            ("native incoming independent contact and authority", { try await $0.testNativeIncomingUsesIndependentContactAndExactAuthority() }),
            ("native incoming response boundaries", { try await $0.testNativeIncomingRejectsMalformedOrConflictingResults() }),
            ("endpoint boundaries", { $0.testEndpointRejectsEmbeddedCredentialsAndQuery() }),
            ("UTF16 and input validation", { try $0.testValidationCountsUTF16AndNormalizesOnlyMobileNumbers() }),
            ("fixed TLS authority boundaries", { try $0.testProjectTransportHasFixedAuthorityAndPreservesOtherServers() }),
            ("certificate name, expiry and issuer boundaries", { try $0.testCertificateIdentityExpiryAndChainBoundaries() }),
            ("HTTPS sender origin contract", { try await $0.testHTTPSProjectSendUsesTLSAddressAndExactOrigin() }),
            ("send contract and request ID", { try await $0.testSendUsesCurrentServerContractAndSingleID() }),
            ("timeout does not retry", { try await $0.testTimeoutNeverAutomaticallyRepeatsPOST() }),
            ("pre-submission rejection", { try await $0.testOnlyExplicitPreSubmissionFlagReleasesFailedAttempt() }),
            ("wrong ID and retry boundary", { try await $0.testWrongResponseIDAndAutomaticRetryAreRejected() }),
            ("inbox types", { try await $0.testInboxSupportsIntegerAndStringSIMWithoutPersistingBody() }),
            ("message history cursor and source metadata", { try await $0.testMessageHistoryUsesCursorAndPreservesSourceMetadata() }),
            ("migrated SMS route, device and slot binding", { try await $0.testMigratedSMSRouteBindsDeviceAndSlotWithoutDisplayingOwnNumbers() }),
            ("history identity and cursor integrity", { try await $0.testHistoryRejectsCorruptIdentitiesAndStalledPagination() }),
            ("health evidence boundary", { try await $0.testHealthDoesNotTurnPlatformHealthIntoPhoneOrVoiceSuccess() }),
            ("native identity and WebRTC profile", { try await $0.testNativeIdentityAndMediaProfileAreIndependent() }),
            ("voice entry gates", { try await $0.testVoiceEntryRequiresAllServerGates() }),
            ("voice bootstrap transport and identity", { try await $0.testVoiceBootstrapRefusesHTTPAndUnexpectedSIPIdentity() }),
            ("current DNS voice route and legacy separation", { try await $0.testCurrentDNSVoiceBootstrapAndLegacyAuthorityRemainSeparate() }),
            ("terminal result boundary", { try $0.testOnlyTerminalOrRejectedResultsResolveTheirRequest() }),
            ("pending request serialization", { try $0.testPendingSettingsSurviveSerializationWithoutSMSContent() }),
            ("legacy multi-request recovery", { try $0.testLegacyJournalKeepsOldAndNewUnresolvedRequests() }),
            ("journal no-loss bounds", { try $0.testJournalRefusesDuplicatesCorruptionAndOverflowWithoutDroppingIDs() }),
            ("authoritative missing-request boundary", { try await $0.testOnlyMissingStatusWithExplicitFlagResolvesUnsubmittedRequest() }),
            ("bounded request history", { try await $0.testHistoryIsBoundedMetadataAndNeverSubmitsMessages() })
        ]
        for (name, body) in checks {
            let before = failures.count
            let test = GatewayAPITests()
            do { try test.setUpWithError(); try await body(test) }
            catch { markFailure("unexpected error") }
            test.tearDown()
            print("\(failures.count == before ? "PASS" : "FAIL") \(name)")
        }
        print("checks=\(checks.count) failures=\(failures.count) real_sms_sent=false")
        if !failures.isEmpty { exit(1) }
    }
}
