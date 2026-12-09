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
    SB_WORK="${SB_WORK:-$HOME/sb/work}"   # per-task work dirs (wrapper mode: the wrapper's root-owned work root)
    SB_MIRROR="${SB_MIRROR:-$HOME/sb/mirror}" # the poller's bare mirrors (never inside SB_WORK)
    SB_STATE_DIR="${SB_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/sb-poller}"
    SB_TOKEN_CMD="${SB_TOKEN_CMD:-${SB_SCRIPTS}/sb-gh-token.sh}"
    PRIVATE_URL="${PRIVATE_URL:-https://github.com/${PRIVATE_REPO:-}.git}"
    PUBLIC_URL="${PUBLIC_URL:-https://github.com/${PUBLIC_REPO:-}.git}"
    CLAUDE_RUNNER="${CLAUDE_RUNNER:-wrapper}" # wrapper = sandbox user via the root wrapper; direct = legacy
    CLAUDE_WRAPPER="${CLAUDE_WRAPPER:-/usr/local/sbin/sb-claude-run}"
    CLAUDE_BIN="${CLAUDE_BIN:-claude}"
    PLAN_TIMEOUT="${PLAN_TIMEOUT:-20m}"
    EXECUTE_TIMEOUT="${EXECUTE_TIMEOUT:-60m}"
    EXECUTE_DOCS_ONLY="${EXECUTE_DOCS_ONLY:-0}"
    MIN_FREE_GB="${MIN_FREE_GB:-5}"
    PUBLIC_DENYLIST="${PUBLIC_DENYLIST:-${XDG_CONFIG_HOME:-$HOME/.config}/sb-poller/public-denylist}"
    SB_DEPLOY="${SB_DEPLOY:-/usr/local/sbin/sb-deploy}" # root deploy script (one sudoers rule), T-007
    DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-40m}"
    DEPLOY_ENABLED="${DEPLOY_ENABLED:-0}" # 1 only after the first manual sb-deploy run worked (runbook O19)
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

sb_gh_api() { GH_TOKEN="${TOKEN}" gh api "$@"; }

# Publish one commit that was built and checked locally, through the GitHub Git data API, so that GitHub
# creates (and signs) it as the App. Only the transport changes: the API gets exactly the local tree on
# top of exactly the local parent. Order: branch absent or at the parent -> blobs (sha must equal the local
# blob) -> tree from the parent's tree plus the changed entries with their local modes (deletions: null
# sha) -> must equal the local tree -> commit without author/committer -> read back: tree and parent must
# match -> only then the ref moves (create, or update without force: a concurrent push makes it fail).
# Sets API_SHA (the new remote commit), API_VERIFIED, API_REASON; API_ERR says why on failure.
# Returns 0 ok, 1 transient (API error, branch moved), 3 policy (mode not allowed, mismatch).
# shellcheck disable=SC2034  # API_* are results for the caller
sb_api_commit() { # repo mirror parent local-commit branch
    local repo=$1 m=$2 parent=$3 new=$4 branch=$5 ltree ptree cur meta path omode nmode nsha st blob rtree c j msg
    local entries=()
    API_SHA="" API_VERIFIED="" API_REASON="" API_ERR=""
    ltree="$(sb_git --git-dir="$m" rev-parse "${new}^{tree}")" || return 1
    ptree="$(sb_git --git-dir="$m" rev-parse "${parent}^{tree}")" || return 1
    if [[ "$(sb_git --git-dir="$m" rev-parse "${new}^@")" != "${parent}" ]]; then
        API_ERR="the local commit does not sit on the expected parent"
        return 3
    fi
    cur="$(sb_gh_api "repos/${repo}/git/matching-refs/heads/${branch}" |
        jq -r --arg r "refs/heads/${branch}" '[.[] | select(.ref == $r)][0].object.sha // empty')" || {
        API_ERR="could not read the branch"
        return 1
    }
    if [[ -n $cur && $cur != "${parent}" ]]; then
        API_ERR="branch ${branch} moved during the run"
        return 1
    fi
    while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
        read -r omode nmode _ nsha st <<<"${meta#:}"
        case ${st} in
        D)
            entries+=("$(jq -cn --arg p "${path}" --arg m "${omode}" '{path: $p, mode: $m, type: "blob", sha: null}')")
            ;;
        A | M | T)
            if [[ ${nmode} != 100644 && ${nmode} != 100755 ]]; then
                API_ERR="file mode ${nmode} is not allowed"
                return 3
            fi
            blob="$(sb_git --git-dir="$m" cat-file blob "${nsha}" | base64 -w0 |
                jq -Rs '{content: ., encoding: "base64"}' |
                sb_gh_api -X POST "repos/${repo}/git/blobs" --input - --jq .sha)" || {
                API_ERR="blob upload failed"
                return 1
            }
            if [[ ${blob} != "${nsha}" ]]; then
                API_ERR="uploaded blob differs from the checked file"
                return 3
            fi
            entries+=("$(jq -cn --arg p "${path}" --arg m "${nmode}" --arg s "${nsha}" '{path: $p, mode: $m, type: "blob", sha: $s}')")
            ;;
        *)
            API_ERR="unexpected change type ${st}"
            return 3
            ;;
        esac
    done < <(sb_git --git-dir="$m" diff-tree -r -z --no-renames --raw "${parent}" "${new}")
    if [[ ${#entries[@]} -eq 0 ]]; then
        API_ERR="nothing to commit"
        return 3
    fi
    rtree="$(printf '%s\n' "${entries[@]}" | jq -s --arg b "${ptree}" '{base_tree: $b, tree: .}' |
        sb_gh_api -X POST "repos/${repo}/git/trees" --input - --jq .sha)" || {
        API_ERR="tree upload failed"
        return 1
    }
    if [[ ${rtree} != "${ltree}" ]]; then
        API_ERR="the remote tree differs from the checked tree"
        return 3
    fi
    msg="$(sb_git --git-dir="$m" log -1 --format=%B "${new}")" || return 1
    c="$(jq -n --arg m "${msg}" --arg t "${rtree}" --arg p "${parent}" '{message: $m, tree: $t, parents: [$p]}' |
        sb_gh_api -X POST "repos/${repo}/git/commits" --input - --jq .sha)" || {
        API_ERR="commit creation failed"
        return 1
    }
    [[ $c =~ ^[0-9a-f]{40}$ ]] || {
        API_ERR="commit creation returned no sha"
        return 1
    }
    j="$(sb_gh_api "repos/${repo}/git/commits/${c}")" || {
        API_ERR="could not read the new commit back"
        return 1
    }
    if [[ "$(jq -r '"\(.tree.sha) \(.parents | length) \(.parents[0].sha)"' <<<"$j")" != "${ltree} 1 ${parent}" ]]; then
        API_ERR="the remote commit tree or parent differs from the checked one"
        return 3
    fi
    API_VERIFIED="$(jq -r '.verification.verified // false' <<<"$j")"
    API_REASON="$(jq -r '.verification.reason // "unknown"' <<<"$j" | tr -cd 'a-z_-')"
    if [[ -z $cur ]]; then
        jq -n --arg r "refs/heads/${branch}" --arg s "$c" '{ref: $r, sha: $s}' |
            sb_gh_api -X POST "repos/${repo}/git/refs" --input - >/dev/null 2>&1 || {
            API_ERR="branch ${branch} could not be created (exists already?)"
            return 1
        }
    else
        jq -n --arg s "$c" '{sha: $s, force: false}' |
            sb_gh_api -X PATCH "repos/${repo}/git/refs/heads/${branch}" --input - >/dev/null 2>&1 || {
            API_ERR="branch ${branch} could not be moved (concurrent push?)"
            return 1
        }
    fi
    API_SHA="$c"
}
