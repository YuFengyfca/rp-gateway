#!/usr/bin/env python3
"""Restrict Asterisk ICE discovery to the owned public-facing interface.

Pure transform only. Deployment must separately verify the interface, preserve
the preimage, wait for idle calls, reload RTP and inspect the resulting SDP.
"""
import ipaddress
import re
import unittest


def public_interface_only(text, local='172.19.54.213', public='8.138.218.226'):
    local_ip, public_ip = ipaddress.ip_address(local), ipaddress.ip_address(public)
    if local_ip.version != 4 or not local_ip.is_private or local_ip.is_loopback \
            or public_ip.version != 4 or not public_ip.is_global:
        raise ValueError('Expected private interface and public IPv4 mapping')
    if not isinstance(text, str) or len(text) > 65536 or '\r' in text:
        raise ValueError('Unexpected RTP configuration format')
    sections = re.findall(r'^\[([^\]\n]+)\]\n(.*?)(?=^\[|\Z)', text, re.M | re.S)
    if [name for name, _ in sections].count('general') != 1 \
            or [name for name, _ in sections].count('ice_host_candidates') != 1:
        raise ValueError('One general section and one host mapping required')
    general = next(body for name, body in sections if name == 'general')
    mappings = next(body for name, body in sections if name == 'ice_host_candidates')
    active_mappings = [line.strip() for line in mappings.splitlines()
                       if line.strip() and not line.lstrip().startswith(';')]
    original_mapping = f'{local_ip} => {public_ip}'
    desired_mapping = original_mapping + ',include_local_address'
    if active_mappings not in ([original_mapping], [desired_mapping]):
        raise ValueError('Public host mapping differs from the reviewed interface')
    acl = f'ice_deny=0.0.0.0/0\nice_permit={local_ip}/32\nice_permit={public_ip}/32\n'
    existing = re.findall(r'^\s*ice_(?:acl|deny|permit|blacklist)\s*=.*$', general, re.M)
    if existing:
        if existing != acl.rstrip().splitlines():
            raise ValueError('Existing ICE policy requires separate review')
        result = text
    else:
        # Never append after the next section: that would silently configure the
        # wrong category. Preserve port, strict RTP and unrelated settings.
        marker = '[general]\n'
        start = text.index(marker) + len(marker)
        result = text[:start] + acl + text[start:]
    # The native ICE implementation requires the SDP default address to appear
    # among candidates. Keep the real bound interface as well as its NAT mapping;
    # setting media_address to the nonlocal public IP would not bind this socket.
    if active_mappings == [original_mapping]:
        result = result.replace(original_mapping + '\n', desired_mapping + '\n', 1)
    return result


class IceCandidateChecks(unittest.TestCase):
    fixture = ('[general]\nrtpstart=10000\nrtpend=20000\nicesupport=yes\n'
               'strictrtp=yes\n[ice_host_candidates]\n172.19.54.213 => 8.138.218.226\n')

    def test_owned_interface_mapping_and_unrelated_settings_preserved(self):
        output = public_interface_only(self.fixture)
        self.assertEqual(output.count('ice_deny='), 1)
        self.assertEqual(output.count('ice_permit='), 2)
        self.assertEqual(public_interface_only(output), output)
        stripped = re.sub(r'^ice_(?:deny|permit)=.*\n', '', output, flags=re.M)
        self.assertEqual(stripped.replace(',include_local_address', ''), self.fixture)

    def test_foreign_policy_mapping_and_duplicate_sections_rejected(self):
        for value in [self.fixture.replace('rtpstart=', 'ice_acl=foreign\nrtpstart='),
                      self.fixture.replace('172.19.54.213 =>', '172.19.54.214 =>'),
                      self.fixture + '[general]\n',
                      self.fixture.replace('[general]', '[else]'),
                      self.fixture.replace('8.138.218.226\n', '8.138.218.226,unsupported\n')]:
            with self.assertRaises(ValueError):
                public_interface_only(value)

    def test_invalid_addresses_rejected(self):
        for local, public in [('127.0.0.1', '8.138.218.226'),
                              ('172.19.54.213', '192.168.3.1'),
                              ('::1', '8.138.218.226'),
                              ('172.19.54.213\nice_permit=0/0', '8.138.218.226')]:
            with self.assertRaises(ValueError):
                public_interface_only(self.fixture, local, public)


if __name__ == '__main__':
    unittest.main()
