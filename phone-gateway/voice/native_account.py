#!/usr/bin/env python3
"""Provision the owned native SIP identity without replacing the browser AOR.

Pure configuration transform; this module never connects, reloads, or dials.
Deployment must separately preserve live contacts and verify runtime loading.
"""
import re
import ipaddress
import unittest

IDENTITY = 'remote-native'


def native_media_binding(text, local_address='172.19.54.213'):
    """Bind RTP to the real interface; rtp.conf separately supplies NAT candidates."""
    address = ipaddress.ip_address(local_address)
    if address.version != 4 or not address.is_private or address.is_loopback:
        raise ValueError('Private nonloopback IPv4 interface required')
    blocks = [b for b in sections(text, IDENTITY) if re.search(r'^type=endpoint$', b, re.M)]
    if len(blocks) != 1:
        raise ValueError('One native endpoint required')
    old = blocks[0]
    if len(re.findall(r'^media_address=.*$', old, re.M)) != 1 or \
            re.findall(r'^bind_rtp_to_media_address=(.*)$', old, re.M) not in (['yes'], ['no']):
        raise ValueError('Explicit native media binding required')
    new = re.sub(r'^media_address=.*$', 'media_address=' + str(address), old, flags=re.M)
    new = re.sub(r'^bind_rtp_to_media_address=.*$', 'bind_rtp_to_media_address=yes', new, flags=re.M)
    result = text.replace(old, new, 1)
    if result.replace(new, old, 1) != text:
        raise ValueError('Only the native endpoint may change')
    return result


def sections(text, name):
    return re.findall(r'^\[' + re.escape(name) + r'\]\n.*?(?=^\[|\Z)', text, re.M | re.S)


def provision(text, password):
    if not isinstance(text, str) or len(text) > 65536 or '\r' in text:
        raise ValueError('Unexpected SIP configuration format')
    if not isinstance(password, str) or not re.fullmatch('[A-Za-z0-9_-]{32,128}', password):
        raise ValueError('Invalid generated native credential')
    if sections(text, IDENTITY):
        raise ValueError('Native identity already exists; inspect its owned deployment')
    original = sections(text, 'remote')
    if len(original) != 3:
        raise ValueError('Expected exactly three browser identity objects')
    changed = {}
    for block in original:
        kinds = re.findall(r'^type=([a-z]+)$', block, re.M)
        if len(kinds) != 1 or kinds[0] in changed:
            raise ValueError('Unexpected browser identity object')
        kind = kinds[0]
        output = block.replace('[remote]\n', '[' + IDENTITY + ']\n', 1).rstrip() + '\n'
        required = {'auth': {'auth_type':'userpass', 'username':'remote'},
                    'aor': {'max_contacts':'1', 'remove_existing':'yes'},
                    'endpoint': {'auth':'remote', 'aors':'remote', 'context':'remote-in',
                                 'message_context':'message-in', 'webrtc':'yes',
                                 'allow_transfer':'no', 'transport':'transport-ws'}}.get(kind)
        if required is None:
            raise ValueError('Unsupported browser object type')
        for key, value in required.items():
            if re.findall(r'^' + key + r'=(.*)$', block, re.M) != [value]:
                raise ValueError('Browser object differs from reviewed policy')
        if kind == 'auth':
            if len(re.findall(r'^password=', block, re.M)) != 1:
                raise ValueError('Expected one browser credential')
            output = re.sub(r'^password=.*$', 'password=' + password, output, flags=re.M)
            output = output.replace('username=remote\n', 'username=' + IDENTITY + '\n')
        elif kind == 'endpoint':
            output = output.replace('auth=remote\n', 'auth=' + IDENTITY + '\n')
            output = output.replace('aors=remote\n', 'aors=' + IDENTITY + '\n')
        changed[kind] = output
    if set(changed) != {'auth', 'aor', 'endpoint'}:
        raise ValueError('Incomplete browser identity')
    result = text + ('' if text.endswith('\n') else '\n') + '\n' + '\n'.join(changed[k] for k in ('auth','aor','endpoint'))
    if not result.startswith(text) or [b.rstrip() for b in sections(result, 'remote')] != [b.rstrip() for b in original]:
        raise ValueError('Browser configuration must remain byte-identical')
    return native_media_binding(result)


class NativeAccountChecks(unittest.TestCase):
    fixture = '[remote]\ntype=auth\nauth_type=userpass\nusername=remote\npassword=PRIVATE_BROWSER\n\n[remote]\ntype=aor\nmax_contacts=1\nremove_existing=yes\n\n[remote]\ntype=endpoint\naors=remote\nauth=remote\ncontext=remote-in\nmessage_context=message-in\nwebrtc=yes\nallow_transfer=no\ntransport=transport-ws\nmedia_address=172.19.54.213\nbind_rtp_to_media_address=yes\n'

    def test_independent_identity_keeps_browser_bytes(self):
        result = provision(self.fixture, 'N'*43)
        self.assertTrue(result.startswith(self.fixture))
        self.assertEqual([b.rstrip() for b in sections(result, 'remote')], [b.rstrip() for b in sections(self.fixture, 'remote')])
        self.assertEqual(len(sections(result, IDENTITY)), 3)
        self.assertIn('auth=remote-native\n', result)
        self.assertIn('password=' + 'N'*43, result)
        endpoint = next(b for b in sections(result, IDENTITY) if 'type=endpoint\n' in b)
        self.assertIn('media_address=172.19.54.213\n', endpoint)
        self.assertIn('bind_rtp_to_media_address=yes\n', endpoint)

    def test_media_binding_is_native_only_idempotent_and_rejects_nonlocal(self):
        original = provision(self.fixture, 'N'*43)
        self.assertEqual(native_media_binding(original), original)
        for address in ['127.0.0.1', '8.138.218.226', '::1', '172.19.54.213\nINJECT']:
            with self.assertRaises(ValueError): native_media_binding(original, address)
        with self.assertRaises(ValueError): native_media_binding(self.fixture)

    def test_changed_policy_duplicate_and_invalid_secret_rejected(self):
        for text, password in [(self.fixture.replace('webrtc=yes','webrtc=no'),'N'*43),
                               (self.fixture+'\n[remote-native]\ntype=aor\n','N'*43),
                               (self.fixture,'PRIVATE\nINJECT')]:
            with self.assertRaises(ValueError) as error: provision(text, password)
            self.assertNotIn(password, str(error.exception))


if __name__ == '__main__':
    unittest.main()
