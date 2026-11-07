#!/usr/bin/env python3
"""Static checks for this public gateway; runtime loading must also be verified.

No configuration values, passwords or key contents are emitted. Repeated
auth/aor/endpoint section names are valid in Asterisk and remain separate here.
"""
import argparse
import ipaddress
import json
from pathlib import Path
import unittest


def validate(text):
    if not isinstance(text, str) or len(text) > 65536:
        raise ValueError('Invalid configuration size')
    sections = []
    current = None
    for raw in text.splitlines():
        line = raw.split(';', 1)[0].strip()
        if not line:
            continue
        if line.startswith('#'):
            raise ValueError('Includes require separate runtime validation')
        if line.startswith('[') and line.endswith(']'):
            current = {}
            sections.append(current)
        elif '=' in line and current is not None:
            key, value = line.split('=', 1)
            current.setdefault(key.strip(), []).append(value.strip())
        else:
            raise ValueError('Unsupported configuration syntax')
    tls = []
    for section in sections:
        kind = section.get('type', [])
        if len(kind) != 1:
            raise ValueError('Each section must declare one object type')
        if 'bind_rtp_to_media_address' in section and kind != ['endpoint']:
            raise ValueError('RTP binding belongs to an endpoint')
        if 'external_media_address' in section:
            if kind != ['transport']:
                raise ValueError('External media address belongs to a transport')
            values = section['external_media_address']
            if len(values) != 1 or not ipaddress.ip_address(values[0]).is_global:
                raise ValueError('Public gateway needs a public external media address')
        if kind == ['transport'] and section.get('protocol') == ['tls']:
            tls.append(section)
    if len(tls) != 1 or tls[0].get('bind') != ['0.0.0.0:5061']:
        raise ValueError('Expected one configured public TLS transport')
    return {'static_scope_check': True, 'runtime_loading_verified': False}


class ScopeChecks(unittest.TestCase):
    valid = '[tls]\ntype=transport\nprotocol=tls\nbind=0.0.0.0:5061\nexternal_media_address=8.138.218.226\n'

    def test_duplicate_names_keep_endpoint_binding_separate(self):
        text = self.valid + '[peer]\ntype=auth\npassword=PRIVATE\n[peer]\ntype=aor\n[peer]\ntype=endpoint\nmedia_address=172.19.54.213\nbind_rtp_to_media_address=yes\n'
        self.assertTrue(validate(text)['static_scope_check'])

    def test_transport_binding_is_refused_without_disclosing_configuration(self):
        with self.assertRaises(ValueError) as error:
            validate(self.valid + 'bind_rtp_to_media_address=yes\npassword=PRIVATE\n')
        self.assertNotIn('PRIVATE', str(error.exception))

    def test_private_external_address_is_refused(self):
        with self.assertRaises(ValueError):
            validate(self.valid.replace('8.138.218.226', '172.19.54.213'))

    def test_includes_missing_tls_and_oversized_inputs_require_review(self):
        for text in ['#include private.conf', '[peer]\ntype=endpoint\n', 'x' * 65537]:
            with self.assertRaises(ValueError):
                validate(text)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', nargs='?', type=Path)
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        unittest.main(argv=['pjsip_config_check'], exit=True)
    elif args.path:
        print(json.dumps(validate(args.path.read_text())))
    else:
        parser.error('Provide a configuration path or --self-test')
