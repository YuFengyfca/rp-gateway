#!/usr/bin/env python3
import socket
import threading
import argparse

parser = argparse.ArgumentParser(description='Loopback diagnostic tunnel; TLS stays end to end.')
parser.add_argument('--listen-port', type=int, default=5061)
parser.add_argument('--target-port', type=int, default=5061)
parser.add_argument('--acme-connect', action='store_true', help='Allow CONNECT only to the two official ACME hosts')
args = parser.parse_args()

LISTEN = ("127.0.0.1", args.listen_port)
TARGET = ("8.138.218.226", args.target_port)
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(LISTEN)
server.listen(10)
print("proxy listening", flush=True)

def pipe(source, destination):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    finally:
        for sock, how in ((source, socket.SHUT_RD), (destination, socket.SHUT_WR)):
            try:
                sock.shutdown(how)
            except OSError:
                pass

while True:
    client, _ = server.accept()
    try:
        target = TARGET
        if args.acme_connect:
            client.settimeout(5)
            header = bytearray()
            while not header.endswith(b'\r\n\r\n') and len(header) < 4096:
                chunk = client.recv(1)
                if not chunk:
                    raise OSError('Incomplete CONNECT')
                header.extend(chunk)
            line = bytes(header).split(b'\r\n', 1)[0].decode('ascii').split()
            allowed = {'acme-v02.api.letsencrypt.org:443', 'acme-staging-v02.api.letsencrypt.org:443'}
            if len(line) != 3 or line[0] != 'CONNECT' or line[1] not in allowed:
                raise OSError('Target refused')
            target = (line[1].rsplit(':', 1)[0], 443)
        upstream = socket.create_connection(target, 5)
        if args.acme_connect:
            client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            client.settimeout(None)
    except OSError:
        client.close()
        continue
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
