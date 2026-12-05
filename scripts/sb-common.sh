# shellcheck shell=bash
# Shared helpers for the task poller scripts (sb-poll.sh, sb-poll-loop.sh, sb-gh-token.sh).
# Sourced, not executed. All settings come from the config file, see sb-poll.conf.example.

sb_log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
sb_die() {
    sb_log "ERROR: $*" >&2
    exit 1
}

# Load the config file and fill in defaults. Path: $SB_POLL_CONF or ~/.config/sb-poller/sb-poll.conf.
sb_load_conf() {
    SB_CONF="${SB_POLL_CONF:-${XDG_CONFIG_HOME:-$HOME/.config}/sb-poller/sb-poll.conf}"
    [[ -r ${SB_CONF} ]] || sb_die "config not readable: ${SB_CONF}"
    # shellcheck source=/dev/null
    source "${SB_CONF}"
    SB_SCRIPTS="${SB_SCRIPTS:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
    SB_MAIN="${SB_MAIN:-$HOME/sb/main}"
    SB_MAIN_PUBLIC="${SB_MAIN_PUBLIC:-${SB_MAIN}/public}"   # main checkout of the public (code) repo
    SB_MAIN_PRIVATE="${SB_MAIN_PRIVATE:-${SB_MAIN}/private}" # main checkout of the private repo
    SB_WORK="${SB_WORK:-$HOME/sb/work}"
    SB_STATE_DIR="${SB_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/sb-poller}"
    SB_TOKEN_CMD="${SB_TOKEN_CMD:-${SB_SCRIPTS}/sb-gh-token.sh}"
    PRIVATE_URL="${PRIVATE_URL:-https://github.com/${PRIVATE_REPO:-}.git}"
    PUBLIC_URL="${PUBLIC_URL:-https://github.com/${PUBLIC_REPO:-}.git}"
    CLAUDE_BIN="${CLAUDE_BIN:-claude}"
    PLAN_TIMEOUT="${PLAN_TIMEOUT:-20m}"
    EXECUTE_TIMEOUT="${EXECUTE_TIMEOUT:-60m}"
    EXECUTE_DOCS_ONLY="${EXECUTE_DOCS_ONLY:-1}"
    PUBLIC_DENYLIST="${PUBLIC_DENYLIST:-${XDG_CONFIG_HOME:-$HOME/.config}/sb-poller/public-denylist}"
}

sb_require_vars() {
    local v
    for v in "$@"; do
        [[ -n ${!v:-} ]] || sb_die "config value missing: $v"
    done
}

# Mint a fresh GitHub App installation token into TOKEN. Not exported: callers hand it to single commands
# (`GH_TOKEN="${TOKEN}" gh …`), so it never reaches other processes, argv or disk. Returns 1 on failure.
sb_token() {
    TOKEN="$("${SB_TOKEN_CMD}")" || return 1
    [[ -n ${TOKEN} ]]
}

# git without global/system config, hooks or fsmonitor. With GH_TOKEN in its environment it is used as the
# HTTPS credential (expanded by the helper at run time, never on the command line).
sb_git() {
    # shellcheck disable=SC2016  # $1 and $GH_TOKEN are expanded by the helper shell, not here
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git \
        -c core.hooksPath=/dev/null -c core.fsmonitor=false \
        -c credential.helper= \
        -c 'credential.helper=!f(){ test "$1" = get || exit 0; echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f' \
        "$@"
}
