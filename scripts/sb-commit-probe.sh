#!/usr/bin/env bash
# One-off probe of the poller's commit transport (sb_api_commit) on a throw-away branch of PRIVATE_REPO.
# Run once as the agent user after setup: it answers "are App commits made through the API signed?" and
# checks file modes, an empty file, deletions (also of the last file in a directory), new vs. existing
# branch, GitHub's own refusal of a non-fast-forward ref update, the local guard and the local mode check.
# Deletes its branch at the end. Usage: sb-commit-probe.sh [branch]   (default probe/sb-commit-probe)
set -euo pipefail
umask 077

SB_SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/sb-common.sh
source "${SB_SCRIPTS}/sb-common.sh"
sb_load_conf
sb_require_vars PRIVATE_REPO

BRANCH="${1:-probe/sb-commit-probe}"
[[ ${BRANCH} =~ ^probe/[a-z0-9-]+$ ]] || sb_die "branch must look like probe/<name>"
M="${SB_MIRROR}/private.git"
FAILS=0
TOKEN=""

gitm() { sb_git "$@"; }
gitr() { GH_TOKEN="${TOKEN}" sb_git "$@"; }
result() { # ok|FAIL text
    printf '%-4s %s\n' "$1" "$2"
    [[ $1 == ok ]] || FAILS=$((FAILS + 1))
}

# A local commit on top of $1: entries "mode path content" (mode 0 = delete; no content = empty file).
local_commit() { # parent message entries...
    local parent=$1 msg=$2 idx sha
    shift 2
    idx="$(mktemp)"
    GIT_INDEX_FILE="${idx}" gitm --git-dir="$M" read-tree "${parent}"
    while (($#)); do
        read -r mode path content <<<"$1"
        if [[ ${mode} == 0 ]]; then
            printf '0 %040d\t%s\n' 0 "${path}"
        else
            if [[ -z ${content} ]]; then
                sha="$(gitm --git-dir="$M" hash-object -w --stdin </dev/null)"
            else
                sha="$(printf '%s\n' "${content}" | gitm --git-dir="$M" hash-object -w --stdin)"
            fi
            printf '%s %s\t%s\n' "${mode}" "${sha}" "${path}"
        fi | GIT_INDEX_FILE="${idx}" gitm --git-dir="$M" update-index --index-info
        shift
    done
    GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid GIT_COMMITTER_NAME=probe \
        GIT_COMMITTER_EMAIL=probe@example.invalid \
        gitm --git-dir="$M" commit-tree "$(GIT_INDEX_FILE="${idx}" gitm --git-dir="$M" write-tree)" -p "${parent}" -m "${msg}"
    rm -f "${idx}"
}

sb_token || sb_die "could not get a GitHub token"
[[ -d $M ]] || {
    gitm init -q --bare "$M"
    gitm -C "$M" remote add origin "${PRIVATE_URL}"
}
gitr -C "$M" fetch -q origin "+refs/heads/main:refs/heads/main"
if [[ -n "$(sb_gh_api "repos/${PRIVATE_REPO}/git/matching-refs/heads/${BRANCH}" |
    jq -r --arg r "refs/heads/${BRANCH}" '.[] | select(.ref == $r) | .ref')" ]]; then
    sb_die "${BRANCH} exists already; delete it first"
fi
base="$(gitm --git-dir="$M" rev-parse refs/heads/main)"

# 1. new branch, executable file
c1="$(local_commit "${base}" "probe: new branch" "100755 probe/run.sh #!/bin/sh" "100644 probe/note.txt note" \
    "100644 probe/sub/only.txt only")"
if sb_api_commit "${PRIVATE_REPO}" "$M" "${base}" "${c1}" "${BRANCH}"; then
    r1="${API_SHA}"
    result ok "new branch created at ${r1:0:12}"
    printf 'verified=%s reason=%s\n' "${API_VERIFIED}" "${API_REASON}"
    gitr -C "$M" fetch -q origin "+refs/heads/${BRANCH}:refs/heads/${BRANCH}"
    if [[ "$(gitm --git-dir="$M" ls-tree "${r1}" probe/run.sh | cut -d' ' -f1)" == 100755 ]]; then
        result ok "mode 100755 kept"
    else
        result FAIL "mode 100755 lost"
    fi
else
    result FAIL "new branch: ${API_ERR}"
    exit 1
fi

# 2. existing branch: deletions (one of them empties probe/sub/) and an empty file
c2="$(local_commit "${r1}" "probe: delete" "0 probe/note.txt" "0 probe/sub/only.txt" "100644 probe/empty.py")"
if sb_api_commit "${PRIVATE_REPO}" "$M" "${r1}" "${c2}" "${BRANCH}"; then
    r2="${API_SHA}"
    gitr -C "$M" fetch -q origin "+refs/heads/${BRANCH}:refs/heads/${BRANCH}"
    if gitm --git-dir="$M" cat-file -e "${r2}:probe/note.txt" 2>/dev/null ||
        gitm --git-dir="$M" cat-file -e "${r2}:probe/sub" 2>/dev/null; then
        result FAIL "deletion not transported"
    elif [[ "$(gitm --git-dir="$M" cat-file -s "${r2}:probe/empty.py" 2>/dev/null)" != 0 ]]; then
        result FAIL "empty file not transported"
    else
        result ok "existing branch moved, deletions and empty file transported (verified=${API_VERIFIED})"
    fi
else
    result FAIL "existing branch: ${API_ERR}"
fi

# 3a. stale parent, GitHub's side: a commit on the old head, ref update without force -> must fail
stale="$(jq -n --arg t "$(gitm --git-dir="$M" rev-parse "${r1}^{tree}")" --arg p "${r1}" \
    '{message: "probe: stale", tree: $t, parents: [$p]}' |
    sb_gh_api -X POST "repos/${PRIVATE_REPO}/git/commits" --input - --jq .sha)" || stale=""
if [[ -z ${stale} ]]; then
    result FAIL "stale parent: could not create the test commit"
elif jq -n --arg s "${stale}" '{sha: $s, force: false}' |
    sb_gh_api -X PATCH "repos/${PRIVATE_REPO}/git/refs/heads/${BRANCH}" --input - >/dev/null 2>&1; then
    result FAIL "stale parent: GitHub accepted a non-fast-forward update"
else
    result ok "stale parent refused by GitHub (non-fast-forward)"
fi

# 3b. stale parent, our side: refused before any upload
c3="$(local_commit "${r1}" "probe: stale" "100644 probe/stale.txt x")"
rc=0
sb_api_commit "${PRIVATE_REPO}" "$M" "${r1}" "${c3}" "${BRANCH}" || rc=$?
if [[ ${rc} -eq 1 ]]; then result ok "stale parent refused locally (${API_ERR})"; else result FAIL "stale parent: rc ${rc}"; fi

# 4. symlink: refused locally, before any API call
c4="$(local_commit "${r2:-${r1}}" "probe: symlink" "120000 probe/link /etc/passwd")"
rc=0
sb_api_commit "${PRIVATE_REPO}" "$M" "${r2:-${r1}}" "${c4}" "${BRANCH}" || rc=$?
if [[ ${rc} -eq 3 ]]; then result ok "symlink refused (${API_ERR})"; else result FAIL "symlink: rc ${rc}"; fi

# Clean up the throw-away branch.
if sb_gh_api -X DELETE "repos/${PRIVATE_REPO}/git/refs/heads/${BRANCH}" >/dev/null 2>&1; then
    result ok "${BRANCH} deleted"
else
    result FAIL "could not delete ${BRANCH}; delete it on GitHub"
fi
[[ ${FAILS} -eq 0 ]]
