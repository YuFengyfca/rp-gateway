#!/usr/bin/env python3
"""Mac WebKit proof for the exact native foreground voice component.

--online loads only the project call page and sends unauthenticated OPTIONS.
Never REGISTER/INVITE, opens no media, saves no response, uses no credentials.
--authenticated additionally uses the private owner login to bootstrap SIP
registration, only while the real-SIM gate is closed. No calls or media.
This verifies Mac WebKit, not the unavailable iOS SDK or a real phone call.
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SWIFT = r'''
import AppKit
import Foundation
import WebKit
@main struct Checks {
    static func main() throws {
        for url in ["https://works.caufo.me/call/", "https://works.caufo.me:443/call/index.html"] {
            precondition(VoicePage.permits(URL(string: url)))
        }
        for url in ["http://works.caufo.me/call/", "https://8.138.218.226/call/", "https://works.caufo.me.evil.example/call/", "https://elsewhere/call/", "https://works.caufo.me:444/call/",
                    "https://owner:secret@works.caufo.me/call/", "https://works.caufo.me/sms/", "https://works.caufo.me/call",
                    "https://works.caufo.me/call/../sms/", "https://works.caufo.me/call/%2e%2e/sms/"] {
            precondition(!VoicePage.permits(URL(string: url)))
        }
        print("PASS navigation allowlist")
        if CommandLine.arguments.contains("--authenticated") {
            try authenticated()
            return
        }
        guard CommandLine.arguments.contains("--online") else { return }
        NSApplication.shared.setActivationPolicy(.prohibited)
        let source = try String(contentsOfFile: CommandLine.arguments[1], encoding: .utf8)
        let page = VoicePage(script: source) // microphone explicitly denied
        var loaded = false, finished = false, failure = false, evaluating = false
        var probeStatus = 0
        page.onFailure = { failure = true }
        page.onLoad = {
            loaded = true
            page.webView.evaluateJavaScript(#"""
              window.voiceProbe = {status: 0};
              (async () => {
                try {
                  const module = await import('./sip/platform/web/index.js');
                  if (!isSecureContext || typeof module.SimpleUser !== 'function' ||
                      typeof RTCPeerConnection !== 'function' ||
                      window.__originalCardVoice?.sipDomain !== 'works.caufo.me') throw Error();
                  const socket = new WebSocket('wss://works.caufo.me/call/ws', 'sip');
                  socket.onopen = () => {
                    const id = crypto.randomUUID();
                    socket.send('OPTIONS sip:probe@works.caufo.me SIP/2.0\r\n' +
                      'Via: SIP/2.0/WSS probe.invalid;branch=z9hG4bK' + id + '\r\n' +
                      'Max-Forwards: 70\r\nFrom: <sip:probe@works.caufo.me>;tag=probe\r\n' +
                      'To: <sip:probe@works.caufo.me>\r\nCall-ID: ' + id + '\r\n' +
                      'CSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n');
                  };
                  socket.onmessage = event => {
                    const status = event.data.match(/^SIP\/2\.0 (\d{3}) /);
                    if (status) { window.voiceProbe.status = Number(status[1]); socket.close(); }
                  };
                  socket.onerror = () => { window.voiceProbe.status = -1; };
                  socket.onclose = () => { window.voiceProbe.closed = true; };
                } catch (_) { window.voiceProbe.status = -2; }
              })();
              true;
            """#, completionHandler: { _, error in if error != nil { failure = true } })
        }
        try page.load()
        let deadline = Date().addingTimeInterval(30)
        var nextPoll = Date()
        while !finished && !failure && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.025))
            if loaded && !evaluating && Date() >= nextPoll {
                evaluating = true; nextPoll = Date().addingTimeInterval(0.1)
                page.webView.evaluateJavaScript("({status: window.voiceProbe?.status || 0, closed: window.voiceProbe?.closed || false})") { value, error in
                    evaluating = false
                    if let result = value as? [String: Any] {
                        probeStatus = result["status"] as? Int ?? 0
                        if probeStatus < 0 { failure = true }
                        finished = probeStatus == 401 && result["closed"] as? Bool == true
                    } else if error != nil { failure = true }
                }
            }
        }
        page.stop()
        precondition(finished && !failure, "Native page/OPTIONS proof failed (status \(probeStatus), loaded \(loaded))")
        print("PASS secure page, SIP.js imports, native WSS OPTIONS 401 and close")
        print("NO registration, phone call, microphone, camera or stored audio")
    }

    static func authenticated() throws {
        NSApplication.shared.setActivationPolicy(.prohibited)
        let source = try String(contentsOfFile: CommandLine.arguments[1], encoding: .utf8)
        let file = try String(contentsOfFile: CommandLine.arguments[3], encoding: .utf8)
        let fields = Dictionary(uniqueKeysWithValues: file.split(separator: "\n").compactMap { line -> (String,String)? in
            guard let range = line.range(of: ": ") else { return nil }
            return (String(line[..<range.lowerBound]), String(line[range.upperBound...]))
        })
        guard let username = fields["Username"], let password = fields["Password"] else { throw GatewayError.invalidSettings }
        var page: VoicePage?, finished = false, failed = false, loaded = false, evaluating = false
        var stage = 0
        let task = Task { @MainActor in
            do {
                let api = try GatewayAPI(settings: GatewaySettings(endpoint: "https://works.caufo.me/sms/", username: username, password: password))
                stage = 1
                let status = try await api.voiceStatus()
                stage = 2
                guard status.available && status.registered && !status.live_gate else { throw GatewayError.unavailable }
                let credentials = try await api.voiceSession()
                stage = 3
                let view = VoicePage(script: source, credentials: credentials)
                view.onFailure = {
                    failed = true; stage = 5
                    view.webView.evaluateJavaScript("({functionReady: typeof window.originalCardConnect === 'function', bridgeReady: !!window.__originalCardVoice, login: document.getElementById('loginStatus')?.textContent || '', connection: document.getElementById('connectionStatus')?.textContent || ''})") { value, _ in
                        // Only fixed UI messages/booleans; no JS exceptions,
                        // credentials, frames or untrusted serialized values.
                        if let values = value as? [String: Any] {
                            let login = values["login"] as? String ?? ""
                            let known = ["", "连接失败", "连接超时，请重试", "账号或密码不正确", "已连接，正在注册…"]
                            print("bootstrap_diagnostic functionReady=\(values["functionReady"] as? Bool == true), bridgeReady=\(values["bridgeReady"] as? Bool == true), knownLogin=\(known.firstIndex(of: login) ?? -1)")
                        }
                    }
                }
                view.onLoad = { loaded = true; stage = 6 }
                page = view
                try view.load()
                stage = 4
            } catch { failed = true }
        }
        let deadline = Date().addingTimeInterval(35)
        while !finished && !failed && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.05))
            if loaded && !evaluating, let page {
                evaluating = true
                page.webView.evaluateJavaScript("({connected: document.getElementById('connectionStatus')?.textContent === '已连接', passwordEmpty: document.getElementById('password')?.value === '', nativeConnect: typeof window.originalCardConnect === 'function'})") { value, error in
                    evaluating = false
                    if let result = value as? [String: Bool] {
                        finished = result["connected"] == true && result["passwordEmpty"] == true && result["nativeConnect"] == true
                    } else if error != nil { failed = true }
                }
            }
        }
        if failed { RunLoop.main.run(until: Date().addingTimeInterval(0.3)) }
        task.cancel(); page?.stop(); page = nil
        guard finished && !failed else {
            print("FAIL authenticated proof stage=\(stage), loaded=\(loaded), failure=\(failed)")
            exit(1)
        }
        print("PASS owner HTTPS login, bounded bootstrap, native SIP registration and page cleanup")
        print("NO INVITE, phone call, microphone, camera or stored audio")
    }
}
'''

valid = not sys.argv[1:] or sys.argv[1:] == ['--online'] or (len(sys.argv) == 3 and sys.argv[1] == '--authenticated')
if not valid:
    raise SystemExit('Use --online, --authenticated private-access-file, or no arguments')
with tempfile.TemporaryDirectory(prefix='original-card-webkit-') as temp:
    source = Path(temp) / 'Checks.swift'
    binary = Path(temp) / 'checks'
    source.write_text(SWIFT)
    subprocess.run(['swiftc', '-parse-as-library', str(ROOT / 'GatewayAPI.swift'),
                    str(ROOT / 'VoiceWebView.swift'), str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary), str(ROOT / 'native-websocket.js'), *sys.argv[1:]],
                   check=True, timeout=40, env=dict(os.environ, OS_ACTIVITY_MODE='disable'))
