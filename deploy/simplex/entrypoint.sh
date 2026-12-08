#!/bin/bash
# The CLI's WebSocket server binds to localhost only and has no authentication. It listens on
# loopback 5226; socat forwards 5225 (the private "chat" network) to it.
set -eu

simplex-chat --version || echo "simplex: could not read version"

socat TCP-LISTEN:5225,fork,reuseaddr TCP:127.0.0.1:5226 &

# First start creates the bot profile (files stay off: no --create-bot-allow-files).
# stdin is kept open by a never-ending sleep because the CLI may exit on stdin EOF.
exec simplex-chat \
  -p 5226 \
  -d /data/bot \
  --create-bot-display-name "${SIMPLEX_BOT_NAME:-Second Brain}" \
  < <(exec sleep infinity)
