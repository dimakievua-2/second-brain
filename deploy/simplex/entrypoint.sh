#!/bin/bash
# The CLI's WebSocket server binds to localhost only and has no authentication. It listens on
# loopback 5226; socat forwards 5225 (the private "chat" network) to it.
set -eu

simplex-chat --version || echo "simplex: could not read version"

socat TCP-LISTEN:5225,fork,reuseaddr TCP:127.0.0.1:5226 &

# Received files land in the shared inbox (/inbox, group 10010): group-readable via umask 0007.
# The backend turns the files preference on for an existing profile at every connect.
umask 0007

# Downloads are written to a temp folder and then renamed into the files folder. rename(2) fails
# with EXDEV across mounts, so the temp folder must live inside /inbox (same mount). It is private
# to the CLI user (0700, explicit chmod because umask 0007 would give 0770). set -e stops the
# container if it cannot be created.
mkdir -p /inbox/.tmp
chmod 0700 /inbox/.tmp

# First start creates the bot profile with files allowed (--create-bot-allow-files).
# stdin is kept open by a never-ending sleep because the CLI may exit on stdin EOF.
exec simplex-chat \
  -p 5226 \
  -d /data/bot \
  --files-folder /inbox \
  --temp-folder /inbox/.tmp \
  --create-bot-display-name "${SIMPLEX_BOT_NAME:-Second Brain}" \
  --create-bot-allow-files \
  < <(exec sleep infinity)
