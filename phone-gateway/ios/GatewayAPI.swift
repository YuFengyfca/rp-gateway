import Foundation
import Security

// Public HTTP/TLS identity is distinct from the PBX's SIP account domain.
// Reverse proxy migration must never rename the existing SIP accounts.
public enum GatewayTransport {
    public static let serviceHost = "caufo.me"
    public static let sipDomain = "works.caufo.me"
    public static let voiceSocketPath = "/rp/call/ws"
    public static let voicePageURL = URL(string: "https://caufo.me/rp/")!
    public static let voiceSocketURL = URL(string: "wss://caufo.me/rp/call/ws")!

    // Only the owned HTTPS service can supply a voice identity. Keep the
    // explicitly supported legacy address without admitting arbitrary SMS hosts.
    public static func permitsVoiceService(_ url: URL) -> Bool {
        let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath
        let current = [serviceHost, "8.138.218.226"].contains(url.host ?? "") && ["/rp/sms", "/rp/sms/"].contains(path)
        let legacy = [sipDomain, "8.138.218.226"].contains(url.host ?? "") && ["/sms", "/sms/"].contains(path)
        return url.scheme == "https" && (current || legacy) &&
            (url.port == nil || url.port == 443) && url.user == nil && url.password == nil &&
            url.query == nil && url.fragment == nil
    }

    private static func isProjectRoute(_ url: URL) -> Bool {
        ["https", "wss"].contains(url.scheme ?? "") && url.host == "8.138.218.226" &&
            (url.port == nil || url.port == 443) && url.user == nil && url.password == nil
    }

    public static func request(_ url: URL) throws -> URLRequest {
        guard ["http", "https", "ws", "wss"].contains(url.scheme ?? ""),
              url.user == nil, url.password == nil else { throw GatewayError.invalidSettings }
        var request = URLRequest(url: url)
        if isProjectRoute(url) {
            request.setValue(url.path.hasPrefix("/rp/") ? serviceHost : sipDomain, forHTTPHeaderField: "Host")
        }
        return request
    }

    public static func session() -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        config.timeoutIntervalForRequest = 15
        config.timeoutIntervalForResource = 20
        config.tlsMinimumSupportedProtocolVersion = .TLSv12
        return URLSession(configuration: config, delegate: NoRedirect(), delegateQueue: nil)
    }

    // The network callback supplies system trust. This helper never installs
    // anchors, disables expiry checks, or accepts a caller-selected identity.
    public static func verifyProjectTrust(_ trust: SecTrust) -> Bool {
        for identity in ["8.138.218.226", "caufo.me"] {
            if SecTrustSetPolicies(trust, SecPolicyCreateSSL(true, identity as CFString)) == errSecSuccess,
               SecTrustEvaluateWithError(trust, nil) { return true }
        }
        return false
    }
}

public struct GatewaySettings: Codable, Equatable, Sendable {
    public var endpoint: String
    public var username: String
    public var password: String
    // Reserve durably before POST. A timeout or restart never clears this ID.
    public var pendingID: String?
    // Optional for backward-compatible decoding of the original single-ID
    // keychain record. Only identifiers are persisted, never message bodies.
    public var pendingHistory: [String]?

    public init(endpoint: String, username: String, password: String, pendingID: String? = nil,
                pendingHistory: [String]? = nil) {
        self.endpoint = endpoint
        self.username = username
        self.password = password
        self.pendingID = pendingID
        self.pendingHistory = pendingHistory
    }

    public var pendingRequests: [String] {
        var ids = pendingHistory ?? []
        if let id = pendingID, !ids.contains(id) { ids.append(id) }
        return ids
    }

    public func validatePendingRequests() throws {
        let ids = pendingRequests
        guard ids.count <= 40, Set(ids).count == ids.count,
              ids.allSatisfy({ UUID(uuidString: $0)?.uuidString.lowercased() == $0 }) else {
            throw GatewayError.invalidSettings
        }
    }

    public mutating func reserveRequest(_ id: String) throws {
        try validatePendingRequests()
        guard UUID(uuidString: id)?.uuidString.lowercased() == id, !pendingRequests.contains(id) else {
            throw GatewayError.invalidMessage
        }
        guard pendingRequests.count < 40 else { throw GatewayError.pendingLimit }
        pendingHistory = pendingRequests + [id]
        pendingID = id
    }

    public mutating func resolveRequest(_ id: String) {
        let remaining = pendingRequests.filter { $0 != id }
        pendingHistory = remaining.isEmpty ? nil : remaining
        if pendingID == id { pendingID = remaining.last }
    }
}

public enum GatewayError: Error, LocalizedError {
    case invalidSettings, invalidMessage, invalidResponse, unavailable, pendingLimit, http(Int, notSubmitted: Bool)

    public var errorDescription: String? {
        switch self {
        case .invalidSettings: return "检查服务器地址、用户名和密码。"
        case .invalidMessage: return "请输入国际号码或 10010，正文限 70 个 UTF-16 单元，选择 SIM 1 或 2。"
        case .invalidResponse: return "服务器返回格式异常；保留原请求，查询结果。"
        case .unavailable: return "连接未完成；若已提交短信，保留原请求，查询结果。"
        case .pendingLimit: return "已有 40 条短信待查询，请先查询发送记录。"
        case .http(let code, _): return code == 401 ? "账号认证失败。" : "服务器返回 HTTP \(code)。"
        }
    }

    public var definitelyNotSubmitted: Bool {
        if case .http(_, let value) = self { return value }
        return false
    }
}

public struct GatewayHealth: Decodable, Sendable {
    public let gateway_mode: String?
    public let platform_health: String?
    public let phone_health: String?
    public let phone_online: String?
    public let calls: String?
    public let sms_delivery: String?

    public var description: String {
        let state = platform_health ?? phone_health ?? "unknown"
        switch state {
        case "pass": return "服务已连接"
        case "warn": return "服务状态异常"
        case "fail": return "服务不可用"
        default: return "连接状态待确认"
        }
    }
}

public struct GatewayVoiceSession: Decodable, Sendable {
    public let username: String
    public let password: String
    public let sip_domain: String
    public var isValid: Bool {
        username == "remote" && sip_domain == "works.caufo.me" &&
        password.range(of: "^[A-Za-z0-9_-]{24,128}$", options: .regularExpression) ==
            (password.startIndex..<password.endIndex)
    }
}

public struct GatewayNativeVoiceSession: Decodable, Sendable {
    public let version: Int
    public let username: String
    public let password: String
    public let sip_domain: String
    public let wss_host: String
    public let wss_path: String
    public let media_encryption: String
    public let ice: Bool
    public let rtcp_mux: Bool
    public var isValid: Bool {
        version == 1 && username == "remote-native" && sip_domain == GatewayTransport.sipDomain &&
        wss_host == GatewayTransport.serviceHost && wss_path == GatewayTransport.voiceSocketPath &&
        media_encryption == "dtls" && ice && rtcp_mux &&
        password.range(of: "^[A-Za-z0-9_-]{32,128}$", options: .regularExpression) ==
            (password.startIndex..<password.endIndex)
    }
}

public struct GatewayIncomingCall: Decodable, Sendable {
    public let id: String
    public let caller: String
    public let simSlot: Int?
    public let device: String?
    public let expiresAt: Int64
    public var isValid: Bool {
        UUID(uuidString: id)?.uuidString.lowercased() == id &&
        (caller == "未显示号码" || caller.range(of: "^\\+?[0-9]{3,15}$", options: .regularExpression) ==
            (caller.startIndex..<caller.endIndex)) &&
        (simSlot == nil || simSlot == 1 || simSlot == 2) &&
        (device == nil || device == "original" || device == "xiaomi") && expiresAt > 0
    }
}

public struct GatewayIncomingReady: Decodable, Sendable {
    public let accepted: Bool
    public let registered: Bool?
}

public struct InboxMessage: Decodable, Identifiable, Sendable {
    public let messageID: String?
    public let threadKey: String?
    public let sender: String?
    public let contentPreview: String?
    public let createdAt: String?
    public let simNumber: Int?
    public let device: String?
    public let direction: String?
    public let contentAvailable: Bool?
    private enum CodingKeys: String, CodingKey {
        case messageID = "id", threadKey, sender, contentPreview, createdAt, simNumber
        case device, direction, contentAvailable
    }
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        messageID = try values.decodeIfPresent(String.self, forKey: .messageID)
        threadKey = try values.decodeIfPresent(String.self, forKey: .threadKey)
        sender = try values.decodeIfPresent(String.self, forKey: .sender)
        contentPreview = try values.decodeIfPresent(String.self, forKey: .contentPreview)
        createdAt = try values.decodeIfPresent(String.self, forKey: .createdAt)
        device = try values.decodeIfPresent(String.self, forKey: .device)
        direction = try values.decodeIfPresent(String.self, forKey: .direction)
        contentAvailable = try values.decodeIfPresent(Bool.self, forKey: .contentAvailable)
        let integer = try? values.decode(Int.self, forKey: .simNumber)
        let string = try? values.decode(String.self, forKey: .simNumber)
        simNumber = integer ?? string.flatMap(Int.init)
    }
    public var id: String {
        messageID ?? "\(sender ?? "")\u{1f}\(createdAt ?? "")\u{1f}\(simNumber ?? 0)\u{1f}\(contentPreview ?? "")"
    }
    public var createdDate: Date? {
        guard let createdAt else { return nil }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = parser.date(from: createdAt) { return date }
        parser.formatOptions = [.withInternetDateTime]
        return parser.date(from: createdAt)
    }
    public var displayDate: String {
        guard let date = createdDate else { return "" }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "zh_CN")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.dateFormat = "M月d日 HH:mm"
        return formatter.string(from: date)
    }
    public var sourceLabel: String {
        [device.flatMap(GatewaySMSDevice.init(rawValue:))?.displayName,
         simNumber.flatMap { [1, 2].contains($0) ? "SIM \($0)" : nil }]
            .compactMap { $0 }.joined(separator: " · ")
    }
    public var isReadable: Bool {
        contentAvailable != false && sender?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false &&
        sender != "未知号码" && contentPreview?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
    }
    fileprivate var validHistoryIdentity: Bool {
        let hash: (String?) -> Bool = { value in
            guard let value else { return false }
            return value.utf8.count == 64 && value.allSatisfy { "0123456789abcdef".contains($0) }
        }
        return hash(messageID) && hash(threadKey) && ["incoming", "outgoing"].contains(direction ?? "") &&
            (device == nil || device.flatMap(GatewaySMSDevice.init(rawValue:)) != nil) &&
            (simNumber == nil || simNumber == 1 || simNumber == 2) && createdDate != nil &&
            (sender?.utf8.count ?? 0) <= 1024 && (contentPreview?.utf8.count ?? 0) <= 65536
    }
}

public struct MessageHistoryPage: Decodable, Sendable {
    public let items: [InboxMessage]
    public let nextCursor: String?
}

public struct SMSResult: Codable, Equatable, Sendable {
    public let id: String
    public let phase: String
    public let recipient_state: String?
    public let automatic_retry: Bool

    public var isResolved: Bool {
        phase == "rejected" || (["accepted", "observed"].contains(phase) &&
            ["Sent", "Delivered", "Failed", "Cancelled"].contains(recipient_state ?? ""))
    }
    // Compatibility with the original API. A new draft does not depend on
    // this value; it describes whether this particular request can be retired.
    public var canStartNewRequest: Bool { isResolved }
    public var description: String {
        if phase == "rejected" { return "未发送" }
        if phase == "unknown" || phase == "submitting" { return "发送结果待查询" }
        let names = ["Pending": "发送中", "Sent": "已发送", "Delivered": "已送达",
                     "Failed": "发送失败", "Cancelled": "已取消"]
        return names[recipient_state ?? ""] ?? "发送结果待查询"
    }
}

public struct SMSRequestSummary: Decodable, Identifiable, Sendable {
    public let id: String
    public let phase: String
    public let created: String

    public var createdDate: Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = formatter.date(from: created) { return date }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: created)
    }
}

public enum GatewaySMSDevice: String, Codable, CaseIterable, Sendable {
    case original, xiaomi
    public var displayName: String { self == .original ? "TYYH" : "MI" }
}

public struct SMSPayload: Codable, Sendable {
    public let id: String
    public let phone: String
    public let text: String
    public let sim: Int
    public let device: GatewaySMSDevice

    public init(id: String, phone: String, text: String, sim: Int, device: GatewaySMSDevice = .original) throws {
        guard let uuid = UUID(uuidString: id), uuid.uuidString.lowercased() == id,
              (phone == "10010" || phone.range(of: "^\\+[1-9][0-9]{6,14}$", options: .regularExpression) != nil),
              (1...70).contains(text.utf16.count), !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              !text.contains("\0"), [1, 2].contains(sim) else { throw GatewayError.invalidMessage }
        self.id = id; self.phone = phone; self.text = text; self.sim = sim; self.device = device
    }

    public static func normalize(_ value: String) -> String {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.range(of: "^1[3-9][0-9]{9}$", options: .regularExpression) != nil ? "+86" + trimmed : trimmed
    }
}

// An authenticated request must never follow a redirect to another server.
private final class NoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust else {
            completionHandler(.performDefaultHandling, nil); return
        }
        // Other servers retain their normal system hostname/chain validation.
        guard challenge.protectionSpace.host == "8.138.218.226", challenge.protectionSpace.port == 443 else {
            completionHandler(.performDefaultHandling, nil); return
        }
        guard ["https", "wss"].contains(challenge.protectionSpace.protocol ?? ""),
              challenge.previousFailureCount == 0, let trust = challenge.protectionSpace.serverTrust else {
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        // Preserve normal validation if a trusted IP certificate is installed
        // later. The alternate DNS identity is restricted to this fixed route.
        guard GatewayTransport.verifyProjectTrust(trust) else {
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}

public struct GatewayVoiceStatus: Decodable, Sendable {
    public let available: Bool
    public let registered: Bool
    public let live_gate: Bool
    public var permitsConnection: Bool { available && registered && live_gate }
}

public final class GatewayAPI: Sendable {
    private struct Failure: Decodable { let not_submitted: Bool? }
    private let settings: GatewaySettings
    private let base: URL
    private let origin: String
    private let session: URLSession

    public init(settings: GatewaySettings) throws {
        self.settings = settings
        (base, origin) = try Self.address(settings)
        session = GatewayTransport.session()
    }

    // Transport injection for offline verification. Production always uses NoRedirect.
    public init(settings: GatewaySettings, session: URLSession) throws {
        self.settings = settings
        (base, origin) = try Self.address(settings)
        self.session = session
    }

    deinit { session.invalidateAndCancel() }

    private static func address(_ settings: GatewaySettings) throws -> (URL, String) {
        try settings.validatePendingRequests()
        guard var components = URLComponents(string: settings.endpoint),
              ["http", "https"].contains(components.scheme ?? ""),
              let host = components.host, !host.isEmpty,
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil,
              !settings.username.isEmpty, !settings.username.contains(":"),
              !settings.username.contains("\n"), !settings.password.isEmpty,
              components.path == "/sms" || components.path == "/sms/" ||
              components.path == "/rp/sms" || components.path == "/rp/sms/" else { throw GatewayError.invalidSettings }
        components.path = components.path.hasPrefix("/rp/") ? "/rp/sms/" : "/sms/"
        guard let url = components.url else { throw GatewayError.invalidSettings }
        components.path = ""
        guard let origin = components.url?.absoluteString else { throw GatewayError.invalidSettings }
        return (url, origin)
    }

    private func request<T: Decodable>(_ path: String, query: [URLQueryItem] = [], body: Data? = nil) async throws -> T {
        var url = base.appendingPathComponent("api/" + path)
        if !query.isEmpty {
            guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { throw GatewayError.invalidSettings }
            components.queryItems = query
            guard let updated = components.url else { throw GatewayError.invalidSettings }
            url = updated
        }
        var request = try GatewayTransport.request(url)
        request.httpMethod = body == nil ? "GET" : "POST"
        request.httpBody = body
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue("Basic " + Data((settings.username + ":" + settings.password).utf8).base64EncodedString(), forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("1", forHTTPHeaderField: "X-Phone-Gateway")
        if let body = body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.setValue(String(body.count), forHTTPHeaderField: "Content-Length")
            // Native readiness uses the public HTTP authority, never the SIP
            // account realm. Retain the old authority only on legacy paths.
            let nativeOrigin = "https://" + (base.path.hasPrefix("/rp/") ? GatewayTransport.serviceHost : GatewayTransport.sipDomain)
            request.setValue(path.hasPrefix("calls/native/") ? nativeOrigin : origin,
                             forHTTPHeaderField: "Origin")
            request.setValue("1", forHTTPHeaderField: "X-Phone-Gateway")
        }
        let data: Data
        let response: URLResponse
        do { (data, response) = try await session.data(for: request) }
        catch { throw GatewayError.unavailable }
        guard let http = response as? HTTPURLResponse, data.count <= 1024 * 1024,
              http.mimeType == "application/json" else { throw GatewayError.invalidResponse }
        guard http.statusCode == 200 else {
            // Only the server's explicit pre-submission flag can clear an uncertain POST.
            let failure = try? JSONDecoder().decode(Failure.self, from: data)
            let missingRequest = body == nil && path.hasPrefix("status/") && http.statusCode == 404
            throw GatewayError.http(http.statusCode, notSubmitted: (body != nil || missingRequest) && failure?.not_submitted == true)
        }
        do { return try JSONDecoder().decode(T.self, from: data) }
        catch { throw GatewayError.invalidResponse }
    }

    public func health() async throws -> GatewayHealth {
        let health: GatewayHealth = try await request("health")
        guard ["pass", "warn", "fail"].contains(health.platform_health ?? health.phone_health ?? "") else {
            throw GatewayError.invalidResponse
        }
        return health
    }
    public func voiceStatus() async throws -> GatewayVoiceStatus { try await request("voice") }
    public func voiceSession() async throws -> GatewayVoiceSession {
        guard GatewayTransport.permitsVoiceService(base) else { throw GatewayError.invalidSettings }
        let value: GatewayVoiceSession = try await request("voice-session")
        guard value.isValid else { throw GatewayError.invalidResponse }
        return value
    }
    public func nativeVoiceSession() async throws -> GatewayNativeVoiceSession {
        guard GatewayTransport.permitsVoiceService(base) else { throw GatewayError.invalidSettings }
        let value: GatewayNativeVoiceSession = try await request("native-voice-session")
        guard value.isValid else { throw GatewayError.invalidResponse }
        return value
    }
    public static func validNativeContact(_ contact: String) -> Bool {
        contact.range(of: "^remote-native-[A-Za-z0-9]{15}$", options: .regularExpression) ==
            (contact.startIndex..<contact.endIndex)
    }
    public func listenNative(contact: String) async throws -> [GatewayIncomingCall] {
        guard GatewayTransport.permitsVoiceService(base), Self.validNativeContact(contact) else {
            throw GatewayError.invalidSettings
        }
        struct Response: Decodable { let calls: [GatewayIncomingCall] }
        let value: Response = try await request("calls/native/listen", body: JSONEncoder().encode(["contact": contact]))
        guard value.calls.count <= 4, Set(value.calls.map(\.id)).count == value.calls.count,
              value.calls.allSatisfy(\.isValid) else { throw GatewayError.invalidResponse }
        return value.calls
    }
    public func readyNative(id: String, contact: String) async throws -> GatewayIncomingReady {
        guard GatewayTransport.permitsVoiceService(base), Self.validNativeContact(contact),
              UUID(uuidString: id)?.uuidString.lowercased() == id else { throw GatewayError.invalidSettings }
        let value: GatewayIncomingReady = try await request("calls/native/ready",
            body: JSONEncoder().encode(["id": id, "contact": contact]))
        guard !(value.accepted && value.registered == false) else { throw GatewayError.invalidResponse }
        return value
    }
    public func inbox() async throws -> [InboxMessage] {
        let messages: [InboxMessage] = try await request("inbox")
        guard messages.count <= 20 else { throw GatewayError.invalidResponse }
        return messages
    }
    public func messageHistory(cursor: String? = nil) async throws -> MessageHistoryPage {
        func validCursor(_ value: String) -> Bool {
            (1...2048).contains(value.utf8.count) && value.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-") }
        }
        if let cursor, !validCursor(cursor) { throw GatewayError.invalidMessage }
        let query = cursor.map { [URLQueryItem(name: "cursor", value: $0)] } ?? []
        let page: MessageHistoryPage = try await request("messages", query: query)
        guard page.items.count <= 100, Set(page.items.map(\.id)).count == page.items.count,
              page.items.allSatisfy(\.validHistoryIdentity),
              page.nextCursor.map(validCursor) ?? true,
              page.nextCursor == nil || page.nextCursor != cursor else { throw GatewayError.invalidResponse }
        return page
    }
    public func status(id: String) async throws -> SMSResult {
        guard let uuid = UUID(uuidString: id), uuid.uuidString.lowercased() == id else { throw GatewayError.invalidMessage }
        let result: SMSResult = try await request("status/" + id)
        return try checked(result, id: id)
    }
    public func recentRequests() async throws -> [SMSRequestSummary] {
        let rows: [SMSRequestSummary] = try await request("requests")
        guard rows.count <= 20, Set(rows.map(\.id)).count == rows.count,
              rows.allSatisfy({ UUID(uuidString: $0.id)?.uuidString.lowercased() == $0.id &&
                  ["submitting", "accepted", "observed", "unknown", "rejected"].contains($0.phase) &&
                  $0.created.utf8.count <= 128 }) else { throw GatewayError.invalidResponse }
        return rows
    }
    public func send(_ payload: SMSPayload) async throws -> SMSResult {
        _ = try SMSPayload(id: payload.id, phone: payload.phone, text: payload.text, sim: payload.sim, device: payload.device)
        let result: SMSResult = try await request("send", body: JSONEncoder().encode(payload))
        return try checked(result, id: payload.id)
    }
    private func checked(_ result: SMSResult, id: String) throws -> SMSResult {
        guard result.id == id, !result.automatic_retry,
              ["accepted", "observed", "unknown", "rejected"].contains(result.phase) else { throw GatewayError.invalidResponse }
        return result
    }
}
