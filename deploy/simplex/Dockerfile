# syntax=docker/dockerfile:1
# SimpleX CLI (bot runtime). Pinned by release tag + SHA-256 and by base image digest.
# A checksum or digest failure on the first build means the pinned value must be refreshed;
# never remove the check.
ARG SIMPLEX_VERSION=v7.0.3
ARG SIMPLEX_SHA256=895fb14cfaa662d1c0947f2f871141fc89680fe3e70bff64c366cbe9e59aa4f0

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS fetch
ARG SIMPLEX_VERSION
ARG SIMPLEX_SHA256
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /simplex-chat \
      "https://github.com/simplex-chat/simplex-chat/releases/download/${SIMPLEX_VERSION}/simplex-chat-ubuntu-24_04-x86_64" \
    && echo "${SIMPLEX_SHA256}  /simplex-chat" | sha256sum -c - \
    && chmod 0755 /simplex-chat

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates libgmp10 socat \
    && rm -rf /var/lib/apt/lists/*

# Fixed non-root uid/gid, different from the backend (10001): the backend must not read the bot keys.
RUN groupadd -g 10002 simplex && useradd -u 10002 -g 10002 -M -s /usr/sbin/nologin simplex \
    && mkdir /data && chown 10002:10002 /data

COPY --from=fetch /simplex-chat /usr/local/bin/simplex-chat
COPY entrypoint.sh healthcheck.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh

USER 10002:10002
WORKDIR /data
ENV SIMPLEX_BOT_NAME="Second Brain"
# 5225 is the socat forwarder, reachable on the private "chat" network only (never published).
EXPOSE 5225
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
