#!/usr/bin/env python3
"""SSH ProxyCommand for this installation's existing loopback HTTP proxy."""
import os
import select
import socket
import sys
host, port = sys.argv[1:]
if host != 'ssh.github.com' or port != '443':
    raise SystemExit('Only ssh.github.com:443 is permitted')
sock = socket.create_connection(('127.0.0.1', 17894), timeout=15)
sock.sendall(f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n'.encode())
header = bytearray()
while not header.endswith(b'\r\n\r\n'):
    byte = sock.recv(1)
    if not byte or len(header) > 16384: raise SystemExit('Proxy returned an invalid response')
    header.extend(byte)
if header.split(b'\r\n', 1)[0].split()[1] != b'200':
    raise SystemExit('Proxy CONNECT failed')
sock.settimeout(None)
inputs = [sock, sys.stdin.buffer]
while inputs:
    ready, _, _ = select.select(inputs, [], [])
    for source in ready:
        data = source.recv(65536) if source is sock else os.read(0, 65536)
        if not data:
            if source is sock: sys.exit(0)
            inputs.remove(source)
            sock.shutdown(socket.SHUT_WR)
        elif source is sock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        else: sock.sendall(data)
