import Foundation
import Security
import WebKit

// Foreground-only component. Closing the view destroys its nonpersistent page
// and every native socket; it supplies no background/CallKit capability.
final class VoicePage: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler,
                       URLSessionWebSocketDelegate {
    static let pageURL = GatewayTransport.voicePageURL
    static let socketURL = GatewayTransport.voiceSocketURL
    private(set) var webView: WKWebView!
    private var session: URLSession!
    private var socket: URLSessionWebSocketTask?
    private var socketID: String?
    private var queue: [String] = []
    private var queuedBytes = 0
    private var sending = false
    private var socketOpened = false
    private var stopped = false
    private let allowMicrophone: Bool
    private let scriptAvailable: Bool
    private var bootstrap: GatewayVoiceSession?
    var onLoad: (() -> Void)?
    var onFailure: (() -> Void)?

    init(script: String, allowMicrophone: Bool = false, credentials: GatewayVoiceSession? = nil) {
        self.allowMicrophone = allowMicrophone
        self.scriptAvailable = !script.isEmpty
        self.bootstrap = credentials
        super.init()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.add(self, name: "originalCardSocket")
        config.userContentController.addUserScript(WKUserScript(source: script,
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        #if os(iOS)
        config.allowsInlineMediaPlayback = true
        #endif
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        let network = URLSessionConfiguration.ephemeral
        network.urlCache = nil; network.urlCredentialStorage = nil
        network.httpCookieStorage = nil; network.httpShouldSetCookies = false
        network.timeoutIntervalForRequest = 15
        network.tlsMinimumSupportedProtocolVersion = .TLSv12
        session = URLSession(configuration: network, delegate: self, delegateQueue: .main)
    }

    static func permits(_ url: URL?) -> Bool {
        guard let url, let path = URLComponents(url: url, resolvingAgainstBaseURL: true)?.percentEncodedPath,
              !path.contains("%"), !path.split(separator: "/").contains(where: { $0 == "." || $0 == ".." }) else { return false }
        return url.scheme == "https" && url.host == GatewayTransport.serviceHost &&
            (url.port == nil || url.port == 443) && url.user == nil && url.password == nil &&
            path.hasPrefix("/call/")
    }

    private func trusted(_ frame: WKFrameInfo) -> Bool {
        let origin = frame.securityOrigin
        return !stopped && frame.isMainFrame && origin.protocol == "https" &&
            origin.host == GatewayTransport.serviceHost && (origin.port == 0 || origin.port == 443) &&
            Self.permits(frame.request.url) && Self.permits(webView.url)
    }

    func load() throws {
        guard !stopped, scriptAvailable else { throw GatewayError.unavailable }
        webView.load(try GatewayTransport.request(Self.pageURL))
    }

    func stop() {
        guard !stopped else { return }
        stopped = true
        bootstrap = nil
        closeSocket(code: 1001, clean: false)
        session.invalidateAndCancel()
        webView.stopLoading()
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "originalCardSocket")
        webView.configuration.userContentController.removeAllUserScripts()
        webView.navigationDelegate = nil; webView.uiDelegate = nil
        webView.loadHTMLString("", baseURL: nil)
        onLoad = nil; onFailure = nil
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "originalCardSocket", trusted(message.frameInfo),
              let body = message.body as? [String: Any], let id = body["id"] as? String,
              UUID(uuidString: id) != nil, let action = body["action"] as? String else { return }
        if action == "open" {
            guard socket == nil, body["url"] as? String == Self.socketURL.absoluteString,
                  body["protocol"] as? String == "sip" else { return }
            do {
                var request = try GatewayTransport.request(Self.socketURL)
                request.setValue("sip", forHTTPHeaderField: "Sec-WebSocket-Protocol")
                request.setValue("https://" + GatewayTransport.serviceHost, forHTTPHeaderField: "Origin")
                let task = session.webSocketTask(with: request)
                task.maximumMessageSize = 65536
                socketID = id; socket = task; socketOpened = false; task.resume()
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self, weak task] in
                    guard let self, let task, task === self.socket, !self.socketOpened else { return }
                    self.fail(task)
                }
            } catch { event(["id": id, "type": "error"]); event(["id": id, "type": "close", "code": 1006, "clean": false]) }
        } else if socketID == id, let task = socket {
            if action == "close" { closeSocket(code: 1000, clean: false) }
            else if action == "send", let text = body["text"] as? String {
                let count = text.utf8.count
                guard count <= 65536, queuedBytes + count <= 65536 else { fail(task); return }
                queue.append(text); queuedBytes += count; sendNext(task)
            }
        }
    }

    private func event(_ value: [String: Any]) {
        guard !stopped, Self.permits(webView.url),
              let data = try? JSONSerialization.data(withJSONObject: value),
              let json = String(data: data, encoding: .utf8) else { return }
        webView.evaluateJavaScript("window.__originalCardSocketEvent(\(json))", completionHandler: nil)
    }

    private func closeSocket(code: Int, clean: Bool) {
        let id = socketID
        socket?.cancel(with: .normalClosure, reason: nil)
        socket = nil; socketID = nil; queue.removeAll(); queuedBytes = 0; sending = false; socketOpened = false
        if let id { event(["id": id, "type": "close", "code": code, "clean": clean]) }
    }

    private func fail(_ task: URLSessionWebSocketTask) {
        guard task === socket, let id = socketID else { return }
        event(["id": id, "type": "error"]); closeSocket(code: 1006, clean: false)
    }

    private func sendNext(_ task: URLSessionWebSocketTask) {
        guard task === socket, !sending, let text = queue.first else { return }
        sending = true
        task.send(.string(text)) { [weak self, weak task] error in
            DispatchQueue.main.async {
                guard let self, let task, task === self.socket, let id = self.socketID else { return }
                if error != nil { self.fail(task); return }
                self.queue.removeFirst(); self.queuedBytes -= text.utf8.count; self.sending = false
                self.event(["id": id, "type": "sent", "bytes": text.utf8.count]); self.sendNext(task)
            }
        }
    }

    private func receive(_ task: URLSessionWebSocketTask) {
        task.receive { [weak self, weak task] result in
            DispatchQueue.main.async {
                guard let self, let task, task === self.socket, let id = self.socketID else { return }
                switch result {
                case .success(let message):
                    let text: String?
                    switch message {
                    case .string(let value): text = value
                    case .data(let data): text = String(data: data, encoding: .utf8)
                    @unknown default: text = nil
                    }
                    guard let text, text.utf8.count <= 65536 else { self.fail(task); return }
                    self.event(["id": id, "type": "message", "text": text]); self.receive(task)
                case .failure: self.fail(task)
                }
            }
        }
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        guard webSocketTask === socket, let id = socketID else { return }
        guard `protocol` == "sip" else { fail(webSocketTask); return }
        socketOpened = true
        event(["id": id, "type": "open"]); receive(webSocketTask)
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        guard webSocketTask === socket else { return }
        closeSocket(code: closeCode.rawValue, clean: closeCode == .normalClosure)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if error != nil, let socketTask = task as? URLSessionWebSocketTask { fail(socketTask) }
    }

    private func authenticate(_ challenge: URLAuthenticationChallenge,
                              _ completion: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              challenge.protectionSpace.host == GatewayTransport.serviceHost, challenge.protectionSpace.port == 443,
              ["https", "wss"].contains(challenge.protectionSpace.protocol ?? ""),
              challenge.previousFailureCount == 0 else {
            completion(.cancelAuthenticationChallenge, nil); return
        }
        // The current DNS route uses normal system hostname/chain validation.
        // The legacy IP-only alternate identity is not a WebView trust policy.
        completion(.performDefaultHandling, nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        authenticate(challenge, completionHandler)
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
    func webView(_ webView: WKWebView, didReceive challenge: URLAuthenticationChallenge,
                 completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        authenticate(challenge, completionHandler)
    }
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard navigationAction.targetFrame?.isMainFrame == true, Self.permits(navigationAction.request.url) else {
            decisionHandler(.cancel); return
        }
        closeSocket(code: 1001, clean: false); decisionHandler(.allow)
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !stopped, Self.permits(webView.url) else { return }
        if let credentials = bootstrap {
            bootstrap = nil
            guard credentials.isValid else { onFailure?(); return }
            // didFinish can precede completion of the page's module imports.
            // Wait for the owned entry point with a fixed bound; no reload,
            // credential interpolation or registration retry on failure.
            webView.callAsyncJavaScript("""
                const deadline = Date.now() + 10000;
                while (typeof window.originalCardConnect !== 'function' && Date.now() < deadline) {
                    await new Promise(resolve => setTimeout(resolve, 50));
                }
                if (typeof window.originalCardConnect !== 'function') return false;
                return await window.originalCardConnect(credentials);
                """,
                arguments: ["credentials": ["username": credentials.username, "password": credentials.password]],
                in: nil, in: .page) { [weak self] result in
                guard let self, !self.stopped else { return }
                if case .success(let value) = result, value as? Bool == true { self.onLoad?() }
                else { self.onFailure?() }
            }
        } else { onLoad?() }
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { onFailure?() }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { onFailure?() }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        closeSocket(code: 1006, clean: false); onFailure?()
    }
    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(allowMicrophone && trusted(frame) && type == .microphone ? .prompt : .deny)
    }
}

#if os(iOS)
import SwiftUI
struct VoiceWebView: UIViewRepresentable {
    let credentials: GatewayVoiceSession
    var onFailure: () -> Void = {}
    func makeCoordinator() -> VoicePage {
        let script = Bundle.main.url(forResource: "native-websocket", withExtension: "js")
            .flatMap { try? String(contentsOf: $0, encoding: .utf8) } ?? ""
        let page = VoicePage(script: script, allowMicrophone: true, credentials: credentials)
        page.onFailure = onFailure
        return page
    }
    func makeUIView(context: Context) -> WKWebView {
        do { try context.coordinator.load() } catch { DispatchQueue.main.async(execute: onFailure) }
        return context.coordinator.webView
    }
    func updateUIView(_ view: WKWebView, context: Context) {}
    static func dismantleUIView(_ view: WKWebView, coordinator: VoicePage) { coordinator.stop() }
}
#endif
