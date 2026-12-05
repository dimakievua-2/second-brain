#!/usr/bin/env bash
# Print a GitHub App installation token (valid 1 h) on stdout.
# Config: APP_ID, APP_INSTALLATION_ID, APP_KEY_FILE, optional APP_REPOS (space-separated repo names)
# from the sb-poll config file. `--jwt` prints only the app JWT (used by the tests).
# The JWT and the token never appear in a command line (other users can read argv).
set -euo pipefail

SB_SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/sb-common.sh
source "${SB_SCRIPTS}/sb-common.sh"
sb_load_conf
sb_require_vars APP_ID APP_KEY_FILE
[[ -r ${APP_KEY_FILE} ]] || sb_die "App key not readable: ${APP_KEY_FILE}"

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

now="$(date +%s)"
header="$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)"
payload="$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' $((now - 60)) $((now + 540)) "${APP_ID}" | b64url)"
sig="$(printf '%s.%s' "${header}" "${payload}" | openssl dgst -sha256 -sign "${APP_KEY_FILE}" -binary | b64url)"
jwt="${header}.${payload}.${sig}"

if [[ ${1:-} == --jwt ]]; then
    printf '%s\n' "${jwt}"
    exit 0
fi

sb_require_vars APP_INSTALLATION_ID
# Ask only for what the poller needs, and only for the listed repos.
body="$(jq -cn --arg repos "${APP_REPOS:-}" '
    {permissions: {contents: "write", pull_requests: "write", issues: "write", metadata: "read"}}
    + (if $repos == "" then {} else {repositories: ($repos | split(" ") | map(select(. != "")))} end)')"

resp="$(curl -fsS -X POST \
    -H @<(printf 'Authorization: Bearer %s\n' "${jwt}") \
    -H 'Accept: application/vnd.github+json' \
    -H 'X-GitHub-Api-Version: 2022-11-28' \
    --data-binary @- \
    "https://api.github.com/app/installations/${APP_INSTALLATION_ID}/access_tokens" <<<"${body}")" ||
    sb_die "token request failed (check APP_ID, APP_INSTALLATION_ID, key, App permissions)"

token="$(jq -r '.token // empty' <<<"${resp}")"
[[ -n ${token} ]] || sb_die "no token in the response"
printf '%s\n' "${token}"
