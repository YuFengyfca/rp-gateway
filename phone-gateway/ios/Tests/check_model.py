#!/usr/bin/env python3
"""Run the exact iOS CardModel with Combine on Mac and a loopback-only fixture.

Uses an in-memory SettingsStore instead of touching a keychain. Does not build
SwiftUI, request credentials, send real SMS, or use a phone/microphone.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit, parse_qs

ROOT = Path(__file__).resolve().parents[1]
POSTS = []
INBOX_ENTERED = threading.Event()
INBOX_RELEASE = threading.Event()
REJECT_ENTERED = threading.Event()
REJECT_RELEASE = threading.Event()
OLDER_ENTERED = threading.Event()
OLDER_RELEASE = threading.Event()
HISTORY_ROUNDS = 0
HOLD_OLDER = False


def history_row(number, device='xiaomi', direction='incoming', readable=True):
    return {'id': format(number, '064x'), 'threadKey': format(number, '064x'), 'device': device,
            'direction': direction, 'sender': '10010', 'contentPreview': 'PRIVATE_FIXTURE' if readable else '',
            'simNumber': 2 if device == 'xiaomi' else 1, 'contentAvailable': readable,
            'createdAt': '2026-10-30T00:%02d:00Z' % number}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if self.path != '/rp/sms/api/send':
            self.reply(404, {}); return
        value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        POSTS.append(value)
        if value['text'] == 'reject_after_hide':
            REJECT_ENTERED.set()
            if not REJECT_RELEASE.wait(5):
                self.reply(500, {}); return
            self.reply(400, {'not_submitted': True}); return
        self.reply(200, {'id': value['id'], 'phase': 'unknown' if len(POSTS) == 1 else 'accepted',
                         'recipient_state': 'Pending', 'automatic_retry': False})

    def do_GET(self):
        global HISTORY_ROUNDS, HOLD_OLDER
        parsed = urlsplit(self.path)
        route = parsed.path.replace('/rp/sms/api/', '/sms/api/')
        if route.startswith('/sms/api/status/'):
            self.reply(200, {'id': self.path.rsplit('/', 1)[1], 'phase': 'observed',
                             'recipient_state': 'Delivered', 'automatic_retry': False})
        elif route == '/sms/api/messages':
            if parse_qs(parsed.query).get('cursor') == ['older-page']:
                if HOLD_OLDER:
                    OLDER_ENTERED.set()
                    if not OLDER_RELEASE.wait(5):
                        self.reply(500, {}); return
                self.reply(200, {'items': [history_row(2, 'original'), history_row(5)], 'nextCursor': None})
            else:
                HISTORY_ROUNDS += 1
                if HISTORY_ROUNDS == 1:
                    INBOX_ENTERED.set()
                    if not INBOX_RELEASE.wait(5):
                        self.reply(500, {}); return
                rows = [history_row(1), history_row(2, 'original'), history_row(3, direction='outgoing'), history_row(4, readable=False)]
                if HISTORY_ROUNDS >= 3: rows = [history_row(6), history_row(1)]
                self.reply(200, {'items': rows, 'nextCursor': 'older-page'})
        elif route == '/sms/api/requests':
            self.reply(200, [])
        elif route == '/sms/api/metrics':
            self.reply(200, {'posts': len(POSTS), 'ids': [row['id'] for row in POSTS],
                             'targets': [[row['device'], row['sim']] for row in POSTS],
                             'inbox_waiting': INBOX_ENTERED.is_set(), 'reject_waiting': REJECT_ENTERED.is_set(),
                             'older_waiting': OLDER_ENTERED.is_set()})
        elif route == '/sms/api/release-inbox':
            INBOX_RELEASE.set(); self.reply(200, {})
        elif route == '/sms/api/release-rejection':
            REJECT_RELEASE.set(); self.reply(200, {})
        elif route == '/sms/api/hold-older':
            HOLD_OLDER = True; self.reply(200, {})
        elif route == '/sms/api/release-older':
            OLDER_RELEASE.set(); self.reply(200, {})
        else:
            self.reply(404, {})


PREAMBLE = r'''
import Foundation
import Combine
import OriginalCardAPI
@MainActor private enum SettingsStore {
    static var value: GatewaySettings?
    static var failNextSave = false
    static func load() throws -> GatewaySettings? { value }
    static func save(_ settings: GatewaySettings) throws {
        if failNextSave { failNextSave = false; throw StoreError.failed }
        value = settings
    }
    enum StoreError: Error { case failed }
}
'''

CHECKS = r'''
@main private struct ModelChecks {
    @MainActor static func main() async throws {
        let port = CommandLine.arguments[1]
        let address = "http://127.0.0.1:\(port)/rp/sms/"
        func waitFor(_ field: String) async throws {
            let deadline = Date().addingTimeInterval(3)
            while Date() < deadline {
                let (data, _) = try await URLSession.shared.data(from: URL(string: address + "api/metrics")!)
                let metrics = try JSONSerialization.jsonObject(with: data) as! [String: Any]
                if metrics[field] as? Bool == true { return }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            throw GatewayError.unavailable
        }
        SettingsStore.value = nil
        let fresh = CardModel()
        precondition(fresh.tab == 2 && fresh.settings.endpoint == "https://caufo.me/rp/sms/" && !fresh.isConfigured)
        SettingsStore.value = GatewaySettings(endpoint: address, username: "owner", password: "fixture")
        let model = CardModel()
        precondition(model.settings.endpoint == address && model.isConfigured)
        model.phone = "10010"; model.text = "first_draft"
        await model.send()
        precondition(model.settings.pendingRequests.count == 1 && model.text.isEmpty && !model.busy)
        let first = model.settings.pendingRequests[0]
        let unknown = try JSONDecoder().decode(InboxMessage.self, from: Data("{\"sender\":\"10010\",\"simNumber\":1}".utf8))
        model.phone = "unchanged"; model.reply(unknown)
        precondition(model.phone == "unchanged" && !model.replyDeviceBound)
        let inbox = try JSONDecoder().decode(InboxMessage.self, from: Data("{\"sender\":\"10010\",\"device\":\"xiaomi\",\"simNumber\":2}".utf8))
        model.phone = ""; model.reply(inbox)
        precondition(model.phone == "10010" && model.tab == 1 && model.device == .xiaomi && model.sim == 2 && model.replyDeviceBound)
        model.text = "second_draft"; await model.send()
        precondition(model.settings.pendingRequests.count == 2 && model.text.isEmpty)
        let second = model.settings.pendingRequests.last!
        precondition(first != second && SettingsStore.value?.pendingRequests == model.settings.pendingRequests)
        let encoded = try JSONEncoder().encode(SettingsStore.value!)
        precondition(!String(decoding: encoded, as: UTF8.self).contains("first_draft"))
        print("PASS unknown first request does not block reply/new send; two distinct durable IDs")
        await model.check(first)
        precondition(model.settings.pendingRequests == [second])
        model.newMessage()
        precondition(model.settings.pendingRequests == [second])
        print("PASS resolve/new draft preserve other unresolved requests")
        model.phone = "10010"; model.text = "must_not_post"; SettingsStore.failNextSave = true
        await model.send()
        precondition(model.settings.pendingRequests == [second] && model.text == "must_not_post")
        let (data, _) = try await URLSession.shared.data(from: URL(string: address + "api/metrics")!)
        let metrics = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        precondition(metrics["posts"] as? Int == 2)
        precondition(metrics["targets"] as? [[AnyHashable]] == [["original", 1], ["xiaomi", 2]])
        print("PASS persistence failure prevents POST")
        let reading = Task { await model.refresh() }
        try await waitFor("inbox_waiting")
        model.hidePrivateContent()
        _ = try await URLSession.shared.data(from: URL(string: address + "api/release-inbox")!)
        await reading.value
        precondition(model.messages.isEmpty && model.text.isEmpty && model.phone.isEmpty)
        precondition(model.historyCursor == nil)
        print("PASS late inbox response does not restore hidden content")
        await model.refresh()
        precondition(model.messages.count == 2 && model.historyCursor == "older-page")
        model.phone = "10010"; model.text = "draft-kept"
        await model.loadOlder()
        precondition(model.messages.count == 3 && model.historyCursor == nil && model.text == "draft-kept")
        await model.refresh()
        precondition(model.messages.count == 4 && Set(model.messages.map(\.id)).count == 4 && model.historyCursor == nil && model.text == "draft-kept")
        print("PASS pagination overlaps deduplicate; newest refresh preserves older pages and draft")
        model.hidePrivateContent()
        await model.refresh()
        _ = try await URLSession.shared.data(from: URL(string: address + "api/hold-older")!)
        let readingOlder = Task { await model.loadOlder() }
        try await waitFor("older_waiting")
        model.hidePrivateContent()
        _ = try await URLSession.shared.data(from: URL(string: address + "api/release-older")!)
        await readingOlder.value
        precondition(model.messages.isEmpty && model.historyCursor == nil && !model.loadingOlder)
        print("PASS late older page cannot restore hidden history or cursor")
        model.phone = "10010"; model.text = "reject_after_hide"
        let sending = Task { await model.send() }
        try await waitFor("reject_waiting")
        model.hidePrivateContent()
        _ = try await URLSession.shared.data(from: URL(string: address + "api/release-rejection")!)
        await sending.value
        precondition(model.text.isEmpty && model.settings.pendingRequests == [second])
        print("PASS rejection after background clear does not restore private draft")
        print("model_checks=8 real_sms_sent=false keychain_modified=false")
    }
}
'''


def main():
    subprocess.run(['swift', 'build', '--product', 'GatewayAPIChecks'], cwd=ROOT, check=True)
    binary = Path(subprocess.check_output(['swift', 'build', '--show-bin-path'], cwd=ROOT, text=True).strip())
    module = binary / 'Modules'
    objects = list(module.parent.glob('OriginalCardAPI.build/*.o'))
    source = (ROOT / 'OriginalCardApp.swift').read_text()
    start = source.index('@MainActor\nprivate final class CardModel')
    end = source.index('\nprivate struct ConnectionView', start)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory(prefix='original-card-model-') as folder:
            path = Path(folder)
            (path / 'model.swift').write_text(PREAMBLE + source[start:end] + CHECKS)
            subprocess.run(['swiftc', '-swift-version', '6', '-strict-concurrency=complete', '-warnings-as-errors', '-parse-as-library', '-I', str(module),
                            str(path / 'model.swift'), *map(str, objects), '-o', str(path / 'checks')], check=True)
            subprocess.run([str(path / 'checks'), str(server.server_address[1])], check=True, timeout=30)
    finally:
        server.shutdown(); server.server_close(); worker.join(3)


if __name__ == '__main__':
    main()
