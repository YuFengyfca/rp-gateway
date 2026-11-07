#!/usr/bin/env python3
"""Bounded real TURN/TCP authentication and peer-ACL checks. No media/calls.

The caller supplies an in-memory test credential secret. It is never logged.
CreatePermission checks authorization only; no datagram is sent to a peer.
"""
import hashlib
import hmac
import os
import socket
import struct
import time

from incoming_push import browser_ice

COOKIE = 0x2112A442


def attr(kind, data):
    return struct.pack('!HH', kind, len(data)) + data + bytes((-len(data)) % 4)


def attributes(raw):
    offset = 20
    result = {}
    while offset < len(raw):
        kind, length = struct.unpack_from('!HH', raw, offset)
        assert offset + 4 + length <= len(raw) and kind not in result
        result[kind] = (raw[offset+4:offset+4+length], offset)
        offset += 4 + length + (-length) % 4
    assert offset == len(raw)
    return result


class Client:
    def __init__(self):
        self.sock = socket.create_connection(('8.138.218.226', 19998), timeout=5)
        self.key = self.username = self.realm = self.nonce = None

    def close(self):
        self.sock.close()

    def read_exact(self, length):
        result = b''
        while len(result) < length:
            chunk = self.sock.recv(length-len(result))
            if not chunk: raise RuntimeError('TURN connection ended before its response')
            result += chunk
        return result

    def request(self, kind, body, authenticated=False):
        transaction = os.urandom(12)
        if authenticated:
            body += attr(6, self.username) + attr(0x14, self.realm) + attr(0x15, self.nonce)
        head = struct.pack('!HHI12s', kind, len(body) + (24 if authenticated else 0), COOKIE, transaction)
        if authenticated: body += attr(8, hmac.new(self.key, head + body, hashlib.sha1).digest())
        self.sock.sendall(head + body)
        header = self.read_exact(20)
        received_kind, length, cookie, ident = struct.unpack('!HHI12s', header)
        assert cookie == COOKIE and ident == transaction and length <= 4096
        raw = header + self.read_exact(length)
        values = attributes(raw)
        code = 200
        if 9 in values:
            error = values[9][0]; code = error[2] * 100 + error[3]
        elif authenticated:
            digest, offset = values[8]
            signed = raw[:2] + struct.pack('!H', offset-20+24) + raw[4:offset]
            assert hmac.compare_digest(digest, hmac.new(self.key, signed, hashlib.sha1).digest())
        return code, values, received_kind

    def challenge(self, credential):
        code, values, _ = self.request(3, attr(0x19, b'\x11\0\0\0'))
        assert code == 401 and 0x14 in values and 0x15 in values
        self.realm, self.nonce = values[0x14][0], values[0x15][0]
        self.username = credential['username'].encode()
        self.key = hashlib.md5(self.username + b':' + self.realm + b':' + credential['credential'].encode()).digest()
        return code

    def allocate(self):
        return self.request(3, attr(0x19, b'\x11\0\0\0'), True)

    def permission(self, ip):
        address = struct.unpack('!I', socket.inet_aton(ip))[0] ^ COOKIE
        peer = struct.pack('!BBHI', 0, 1, 10000 ^ (COOKIE >> 16), address)
        return self.request(8, attr(0x12, peer), True)[0]


def check(secret):
    credential = browser_ice(secret)['iceServers'][1]
    record = {'transport': 'TCP', 'listenerPort': 19998, 'callsPlaced': 0,
              'mediaSent': False, 'peerDatagramsSent': 0}
    for label, candidate in [('badCredential', dict(credential, credential='A' * 27 + '=')),
                              ('expiredCredential', browser_ice(secret, now=time.time()-86430)['iceServers'][1])]:
        client = Client()
        try:
            record[label+'UnauthenticatedChallenge'] = client.challenge(candidate)
            record[label+'Result'] = client.allocate()[0]
            assert record[label+'Result'] == 401
        finally: client.close()
    client = Client()
    try:
        record['anonymousAllocateResult'] = client.challenge(credential)
        code, values, kind = client.allocate()
        assert code == 200 and kind == 0x103 and 0x16 in values
        raw = values[0x16][0]
        _, family, port, address = struct.unpack('!BBHI', raw)
        assert family == 1
        port ^= COOKIE >> 16; address ^= COOKIE
        ip = socket.inet_ntoa(struct.pack('!I', address))
        assert ip == '8.138.218.226' and 20002 <= port <= 20065
        record['authenticatedAllocation'] = {'ip': ip, 'port': port, 'messageIntegrityVerified': True}
        record['pbxPermissionResult'] = client.permission('172.19.54.213')
        record['loopbackPermissionResult'] = client.permission('127.0.0.1')
        record['unrelatedPeerPermissionResult'] = client.permission('1.1.1.1')
        assert record['pbxPermissionResult'] == 200
        assert record['loopbackPermissionResult'] == record['unrelatedPeerPermissionResult'] == 403
        code, _, kind = client.request(4, attr(0x0D, struct.pack('!I', 0)), True)
        assert code == 200 and kind == 0x104
        record['allocationReleased'] = record['success'] = True
        return record
    finally: client.close()
