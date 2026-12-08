#!/bin/bash
# Healthy when the API answers a WebSocket upgrade with 101 (a bare TCP connect would only prove
# that the socat forwarder listens).
set -eu
exec 3<>/dev/tcp/127.0.0.1/5225
printf 'GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n' >&3
timeout 3 head -n 1 <&3 | grep -q ' 101 '
