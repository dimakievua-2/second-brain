#!/bin/bash
# The CLI's WebSocket server binds to localhost only and has no authentication. It listens on
# loopback 5226; socat forwards 5225 (the private "chat" network) to it.
set -eu

simplex-chat --version || echo "simplex: could not read version"

socat TCP-LISTEN:5225,fork,reuseaddr TCP:127.0.0.1:5226 &

# Received files land in the shared inbox (/inbox, group 10010): group-readable via umask 0007.
# The backend turns the files preference on for an existing profile at every connect.
umask 0007

# First start creates the bot profile with files allowed (--create-bot-allow-files).
# stdin is kept open by a never-ending sleep because the CLI may exit on stdin EOF.
exec simplex-chat \
  -p 5226 \
  -d /data/bot \
  --files-folder /inbox \
  --create-bot-display-name "${SIMPLEX_BOT_NAME:-Second Brain}" \
  --create-bot-allow-files \
  < <(exec sleep infinity)
