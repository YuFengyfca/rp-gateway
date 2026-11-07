#if os(iOS)
import SwiftUI
import Security

@MainActor private enum SettingsStore {
    private static let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "selfhost.originalcard",
        kSecAttrAccount as String: "gateway"
    ]

    static func load() throws -> GatewaySettings? {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        var value: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &value)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = value as? Data else { throw StoreError.failed }
        return try JSONDecoder().decode(GatewaySettings.self, from: data)
    }

    static func save(_ settings: GatewaySettings) throws {
        let data = try JSONEncoder().encode(settings)
        let values: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        ]
        let status = SecItemUpdate(query as CFDictionary, values as CFDictionary)
        if status == errSecItemNotFound {
            var item = query
            values.forEach { item[$0.key] = $0.value }
            guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else { throw StoreError.failed }
        } else if status != errSecSuccess { throw StoreError.failed }
    }

    enum StoreError: Error, LocalizedError {
        case failed
        var errorDescription: String? { "无法保存或读取钥匙串。短信不会在保存失败后提交。" }
    }
}

@MainActor
private final class CardModel: ObservableObject {
    @Published var settings = GatewaySettings(endpoint: "https://caufo.me/rp/sms/", username: "owner", password: "")
    @Published var messages: [InboxMessage] = []
    @Published var phone = ""
    @Published var text = ""
    @Published var sim = 1
    @Published var device: GatewaySMSDevice = .original
    @Published private(set) var replyDeviceBound = false
    @Published var tab = 2
    @Published var busy = false
    @Published var notice = ""
    @Published var result: SMSResult?
    @Published var outcomes: [String: SMSResult] = [:]
    @Published var requestDates: [String: Date] = [:]
    @Published var historyCursor: String?
    @Published var loadingOlder = false
    private var configured = false
    private var visibilityGeneration = 0
    private var historyLoaded = false
    private var historyCursors: Set<String> = []
    var isConfigured: Bool { configured }

    init() {
        do {
            if let stored = try SettingsStore.load() {
                try stored.validatePendingRequests()
                settings = stored; configured = true
            }
        } catch { notice = error.localizedDescription }
    }

    func save(endpoint: String, username: String, password: String) {
        guard !busy, !loadingOlder else { return }
        do {
            if !settings.pendingRequests.isEmpty && (endpoint != settings.endpoint || username != settings.username) {
                notice = "先查询发送记录，再切换服务器或账号。"; return
            }
            var candidate = settings
            candidate.endpoint = endpoint; candidate.username = username; candidate.password = password
            _ = try GatewayAPI(settings: candidate)
            try SettingsStore.save(candidate)
            settings = candidate; configured = true
            visibilityGeneration += 1
            messages = []; historyCursor = nil; historyLoaded = false; historyCursors = []
            phone = ""; text = ""; replyDeviceBound = false; notice = "已保存"
        } catch { notice = error.localizedDescription }
    }

    func refresh(health: Bool = false) async {
        guard !busy, !loadingOlder else { return }
        busy = true; defer { busy = false }
        let generation = visibilityGeneration
        do {
            guard configured else { throw GatewayError.invalidSettings }
            let api = try GatewayAPI(settings: settings)
            if health {
                let status = try await api.health()
                if generation == visibilityGeneration { notice = status.description }
            } else {
                let page = try await api.messageHistory()
                guard generation == visibilityGeneration else { return }
                let incoming = page.items.filter { $0.direction == "incoming" && $0.isReadable }
                var merged = Dictionary(uniqueKeysWithValues: messages.map { ($0.id, $0) })
                for message in incoming { merged[message.id] = message }
                messages = merged.values.sorted {
                    if $0.createdDate == $1.createdDate { return $0.id > $1.id }
                    return ($0.createdDate ?? .distantPast) > ($1.createdDate ?? .distantPast)
                }
                if !historyLoaded { historyCursor = page.nextCursor; historyLoaded = true }
                notice = ""
                let recent = try await api.recentRequests()
                guard generation == visibilityGeneration else { return }
                requestDates = Dictionary(uniqueKeysWithValues: recent.compactMap { row in
                    row.createdDate.map { (row.id, $0) }
                })
            }
        } catch { if generation == visibilityGeneration { notice = error.localizedDescription } }
    }

    func loadOlder() async {
        guard configured, !busy, !loadingOlder, let cursor = historyCursor else { return }
        loadingOlder = true; defer { loadingOlder = false }
        let generation = visibilityGeneration
        do {
            let page = try await GatewayAPI(settings: settings).messageHistory(cursor: cursor)
            guard generation == visibilityGeneration else { return }
            if let next = page.nextCursor, next == cursor || historyCursors.contains(next) {
                throw GatewayError.invalidResponse
            }
            var known = Set(messages.map(\.id))
            messages.append(contentsOf: page.items.filter { $0.direction == "incoming" && $0.isReadable && known.insert($0.id).inserted })
            historyCursors.insert(cursor)
            historyCursor = page.nextCursor
        } catch { if generation == visibilityGeneration { notice = error.localizedDescription } }
    }

    func reply(_ message: InboxMessage) {
        guard !busy else { return }
        guard let source = message.device.flatMap(GatewaySMSDevice.init(rawValue:)),
              let slot = message.simNumber, [1, 2].contains(slot) else {
            notice = "这条信息缺少来源。请在新信息中选择设备和卡槽。"; return
        }
        phone = SMSPayload.normalize(message.sender ?? "")
        device = source; sim = slot; replyDeviceBound = true
        text = ""; tab = 1; notice = ""
    }

    private func resolve(_ id: String) throws {
        var updated = settings; updated.resolveRequest(id)
        try SettingsStore.save(updated); settings = updated
    }

    func send() async {
        guard !busy else { return }
        busy = true; defer { busy = false }
        let generation = visibilityGeneration
        let draft = text
        var reservedID: String?
        do {
            guard configured else { throw GatewayError.invalidSettings }
            let api = try GatewayAPI(settings: settings)
            let payload = try SMSPayload(id: UUID().uuidString.lowercased(),
                                         phone: SMSPayload.normalize(phone), text: draft, sim: sim, device: device)
            var reserved = settings; try reserved.reserveRequest(payload.id)
            try SettingsStore.save(reserved)
            settings = reserved; reservedID = payload.id; result = nil
            requestDates[payload.id] = Date()
            // Remove the submitted draft so a later tap cannot silently repeat
            // it as a fresh request after a timeout. No automatic POST retry.
            text = ""
            let received = try await api.send(payload)
            if generation == visibilityGeneration {
                outcomes[received.id] = received; result = received; notice = received.description
            }
            if received.isResolved {
                do { try resolve(payload.id) }
                catch { notice = error.localizedDescription; return }
            }
            if received.phase == "rejected", generation == visibilityGeneration { text = draft }
        } catch {
            if let id = reservedID, let failure = error as? GatewayError, failure.definitelyNotSubmitted {
                do { try resolve(id) }
                catch { notice = error.localizedDescription; return }
                if generation == visibilityGeneration { text = draft }
            }
            notice = reservedID != nil && (error as? GatewayError)?.definitelyNotSubmitted != true
                ? "发送结果待查询" : error.localizedDescription
        }
    }

    func check(_ id: String) async {
        guard !busy, settings.pendingRequests.contains(id) else { return }
        busy = true; defer { busy = false }
        do {
            let received = try await GatewayAPI(settings: settings).status(id: id)
            outcomes[id] = received; result = received; notice = received.description
            if received.isResolved { try resolve(id) }
        } catch {
            if let failure = error as? GatewayError, failure.definitelyNotSubmitted {
                do { try resolve(id); notice = "未找到发送记录" }
                catch { notice = error.localizedDescription }
            } else { notice = error.localizedDescription }
        }
    }

    func newMessage() {
        guard !busy else { return }
        phone = ""; text = ""; result = nil; replyDeviceBound = false; notice = ""
    }

    func hidePrivateContent() {
        visibilityGeneration += 1
        messages = []; historyCursor = nil; historyLoaded = false; historyCursors = []
        phone = ""; text = ""; replyDeviceBound = false; outcomes = [:]; requestDates = [:]
    }
}

private struct ConnectionView: View {
    @ObservedObject var model: CardModel
    @ObservedObject var phone: NativePhoneModel
    @State private var endpoint = ""
    @State private var username = ""
    @State private var password = ""

    var body: some View {
        Form {
            Section("自建服务器") {
                TextField("地址，包含 /rp/sms/", text: $endpoint).keyboardType(.URL)
                TextField("用户名", text: $username)
                SecureField("控制台密码", text: $password)
                Button("保存连接") { model.save(endpoint: endpoint, username: username, password: password) }
                Button("检查连接") { Task { await model.refresh(health: true) } }
            }.disabled(model.busy || phone.settingsLocked)
            if phone.connected {
                Section {
                    Button("断开电话连接") { Task { await phone.disconnect() } }
                        .disabled(phone.callID != nil)
                }
            }
            Section("连接方式") {
                Text(endpoint.hasPrefix("http://") ? "当前为 HTTP：账号和短信内容不受传输加密保护。" : "HTTPS 连接使用系统证书校验。")
            }
            if !model.notice.isEmpty { Section { Text(model.notice).textSelection(.enabled) } }
        }
        .textInputAutocapitalization(.never).autocorrectionDisabled()
        .navigationTitle("原卡")
        .onAppear { endpoint = model.settings.endpoint; username = model.settings.username; password = model.settings.password }
    }
}

private struct MessagesView: View {
    @ObservedObject var model: CardModel
    var body: some View {
        Form {
            Section("收到的短信") {
                Button("刷新短信") { Task { await model.refresh() } }.disabled(model.busy || model.loadingOlder)
                ForEach(model.messages) { message in
                    VStack(alignment: .leading, spacing: 8) {
                        Text(message.sender ?? "未知号码").font(.headline)
                        Text(message.contentPreview ?? "").textSelection(.enabled)
                        Text([message.displayDate, message.sourceLabel].filter { !$0.isEmpty }.joined(separator: " · "))
                            .font(.caption).foregroundStyle(.secondary)
                        Button("回复") { model.reply(message) }.disabled(model.busy)
                    }
                }
                if model.historyCursor != nil {
                    Button(model.loadingOlder ? "正在读取…" : "加载更早短信") { Task { await model.loadOlder() } }
                        .disabled(model.busy || model.loadingOlder)
                }
            }
            Section("发送短信") {
                TextField("", text: $model.phone).keyboardType(.phonePad).accessibilityLabel("收件人")
                Picker("设备", selection: $model.device) {
                    ForEach(GatewaySMSDevice.allCases, id: \.self) { item in
                        Text(item.displayName).tag(item)
                    }
                }.disabled(model.replyDeviceBound)
                Picker("SIM", selection: $model.sim) { Text("SIM 1").tag(1); Text("SIM 2").tag(2) }
                TextEditor(text: $model.text).frame(minHeight: 100)
                Text("\(model.text.utf16.count) / 70").font(.caption)
                Button("发送") { Task { await model.send() } }
                Button("写新短信") { model.newMessage() }
            }.disabled(model.busy)
            if !model.settings.pendingRequests.isEmpty {
                Section("发送记录") {
                    ForEach(model.settings.pendingRequests.reversed(), id: \.self) { id in
                        VStack(alignment: .leading, spacing: 6) {
                            if let date = model.requestDates[id] {
                                Text(date, style: .time).font(.caption).foregroundStyle(.secondary)
                            }
                            Text(model.outcomes[id]?.description ?? "发送结果待查询")
                            Button("查询结果") { Task { await model.check(id) } }.disabled(model.busy)
                        }
                    }
                }
            }
            if !model.notice.isEmpty { Section { Text(model.notice).textSelection(.enabled) } }
        }
        .navigationTitle("信息")
        .task { if model.isConfigured { await model.refresh() } }
        .refreshable { await model.refresh() }
    }
}


@main
@MainActor
struct OriginalCardApp: App {
    @StateObject private var model = CardModel()
    @StateObject private var phone = NativePhoneModel.live()
    @State private var voiceIdentity: [String] = []
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            TabView(selection: $model.tab) {
                NavigationStack { NativePhoneView(phone: phone, settings: model.settings, configured: model.isConfigured, showSettings: { model.tab = 0 }) }
                    .tabItem { Label("电话", systemImage: "phone") }.tag(2)
                NavigationStack { MessagesView(model: model) }
                    .tabItem { Label("信息", systemImage: "message") }.tag(1)
                NavigationStack { ConnectionView(model: model, phone: phone) }
                    .tabItem { Label("设置", systemImage: "gearshape") }.tag(0)
            }
            .fullScreenCover(isPresented: Binding(get: { phone.callID != nil }, set: { _ in })) {
                NativeCallScreen(phone: phone)
            }
            .alert("电话", isPresented: Binding(get: { phone.callID == nil && phone.errorMessage != nil },
                                                set: { if !$0 { phone.errorMessage = nil } })) {
                Button("好") { phone.errorMessage = nil }
            } message: { Text(phone.errorMessage ?? "") }
            .onChange(of: model.settings) { updated in
                // SMS request bookkeeping must not disconnect voice. Only a
                // changed server/login scope invalidates this connection.
                let identity = [updated.endpoint, updated.username, updated.password]
                if voiceIdentity != identity {
                    voiceIdentity = identity
                    Task { await phone.disconnect() }
                }
            }
            .onAppear { voiceIdentity = [model.settings.endpoint, model.settings.username, model.settings.password] }
            .overlay {
                if scenePhase != .active {
                    Color(.systemBackground).ignoresSafeArea().overlay(Text("原卡"))
                }
            }
            .onChange(of: scenePhase) { phase in
                if phase == .background { model.hidePrivateContent() }
                if phase == .active { Task { await phone.refresh(); if model.isConfigured { await model.refresh() } } }
            }
            .privacySensitive()
        }
    }
}
#endif
