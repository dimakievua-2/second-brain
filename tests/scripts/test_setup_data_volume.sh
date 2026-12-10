#!/usr/bin/env bash
# Offline tests for the directory layout of scripts/setup_data_volume.sh (create_layout) and its agreement with
# scripts/root/deploy.conf.example. Runs as a normal user: the script is sourced (nothing runs), install/chown/chmod
# are fakes that log the owner and mode and create plain dirs in a temp root.
# Run: bash tests/scripts/test_setup_data_volume.sh   (no root, no LUKS, no Docker)
set -uo pipefail
# The real script does LUKS and mounts as root; never source it as root (if its sourcing guard ever broke).
[[ ${EUID} -ne 0 ]] || { echo "run as a normal user" >&2; exit 1; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SETUP="${ROOT}/scripts/setup_data_volume.sh"
CONF="${ROOT}/scripts/root/deploy.conf.example"
PASS=0
FAIL=0

check() {
    local name=$1
    shift
    if "$@"; then
        PASS=$((PASS + 1))
        printf 'ok   %s\n' "$name"
    else
        FAIL=$((FAIL + 1))
        printf 'FAIL %s\n' "$name"
    fi
}

T="$(mktemp -d)"
trap 'rm -rf -- "$T"' EXIT

# Final owner:group mode per path, as the fakes leave it (last call wins).
OUT="$(
    T="$T" SETUP="${SETUP}" bash -c '
        set -euo pipefail
        declare -A OWN MODE
        install() { # install -d -o u -g g -m mode path...
            local o="" g="" m="" p
            [[ $1 == -d ]] || return 1
            shift
            while [[ $1 == -* ]]; do
                case $1 in -o) o=$2 ;; -g) g=$2 ;; -m) m=$2 ;; *) return 1 ;; esac
                shift 2
            done
            for p in "$@"; do
                mkdir -p -- "$p"
                OWN[$p]="$o:$g"
                MODE[$p]=$((8#$m))
            done
        }
        chown() { echo "unexpected chown $*" >&2; return 1; }
        chmod() { MODE[$2]=$((8#$1)); }
        source "$SETUP"
        create_layout "$T/sb" owner
        for p in "${!OWN[@]}"; do printf "%s %s %o\n" "${p#"$T"/sb}" "${OWN[$p]}" "${MODE[$p]}"; done | sort
    '
)"
rc=$?
check "layout: sourcing runs nothing, create_layout succeeds" [ "$rc" -eq 0 ]

want="$(
    cat <<'EOF'
 root:owner 750
/backups owner:owner 700
/config owner:owner 700
/files 10001:10001 700
/inbox 10001:10010 2770
/postgres 999:999 700
/secrets owner:owner 700
/secrets/backend 10001:10001 700
/secrets/gnupg owner:owner 700
/simplex 10002:10002 700
EOF
)"
check "layout: owners and modes as on the live system (T-014 D-C table)" [ "${OUT}" = "$(sort <<<"${want}")" ]
[[ ${OUT} == "$(sort <<<"${want}")" ]] || diff <(sort <<<"${want}") <(printf '%s\n' "${OUT}") | sed 's/^/     | /'
check "layout: no subfolders under files/ (the app creates originals/)" [ -z "$(ls -A "$T/sb/files" 2>/dev/null)" ]
check "layout: no files/inbox" [ ! -e "$T/sb/files/inbox" ]

# Every DATA_DIRS entry of the config example matches the layout (uid, gid, mode).
# shellcheck source=/dev/null
DATA_DIRS="$(source "${CONF}" && printf '%s' "${DATA_DIRS}")"
n=0
for e in ${DATA_DIRS}; do
    IFS=: read -r name uid gid mode <<<"$e"
    n=$((n + 1))
    check "conf: DATA_DIRS ${name} matches the layout" \
        grep -qx "/${name} ${uid}:${gid} $(printf '%o' $((8#${mode})))" <<<"${OUT}"
done
check "conf: DATA_DIRS lists postgres, simplex, files, inbox" [ "$n" -eq 4 ]
check "conf: BIND_ALLOW example names secrets/backend" grep -q 'BIND_ALLOW="<data-root>/secrets/backend"' "${CONF}"
check "syntax: bash -n setup_data_volume.sh" bash -n "${SETUP}"

printf '\n%d passed, %d failed\n' "${PASS}" "${FAIL}"
[[ ${FAIL} -eq 0 ]]
