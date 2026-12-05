#!/usr/bin/env bash
# Run sb-poll.sh every SB_POLL_INTERVAL seconds (default 300), forever. Meant for a tmux session:
#   tmux new -d -s poller '<checkout>/scripts/sb-poll-loop.sh'
# Before each check it fast-forwards the two `main` checkouts in $SB_MAIN, which provide the poller
# scripts, skills and headless settings. Output goes to the terminal and to $SB_STATE_DIR/poller.log.
set -u # no -e: a failed check must not end the loop

SB_SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/sb-common.sh
source "${SB_SCRIPTS}/sb-common.sh"
sb_load_conf
interval="${SB_POLL_INTERVAL:-300}"
log="${SB_STATE_DIR}/poller.log"
mkdir -p "${SB_STATE_DIR}" && chmod 700 "${SB_STATE_DIR}"

update_main() {
    local repo
    if ! sb_token 2>/dev/null; then
        sb_log "token failed, using the current main checkouts"
        return 0
    fi
    for repo in "${SB_MAIN_PUBLIC}" "${SB_MAIN_PRIVATE}"; do
        GH_TOKEN="${TOKEN}" sb_git -C "${repo}" pull -q --ff-only ||
            sb_log "pull failed in ${repo##*/}, using the current main"
    done
    TOKEN=""
}

while :; do
    {
        sb_log "check"
        update_main
        start="$(date +%s)"
        # The poller is read from disk for every check, so an update never changes a running script.
        "${SB_MAIN_PUBLIC}/scripts/sb-poll.sh"
        rc=$?
        sb_log "check done exit=${rc} in $(($(date +%s) - start)) s"
    } 2>&1 | tee -a "${log}"
    if [[ "$(stat -c %s "${log}" 2>/dev/null || echo 0)" -gt 5242880 ]]; then
        mv -f "${log}" "${log}.1" # keep one old log, at most ~10 MB in total
    fi
    sleep "${interval}"
done
