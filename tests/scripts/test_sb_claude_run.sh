#!/usr/bin/env bash
# Offline tests for scripts/root/sb-claude-run and sb-claude-inner. Runs as a normal user: the wrapper is
# sourced and the root-only commands (chown, runuser, systemd-run, systemctl, pgrep) are stubbed and logged.
# Run: bash tests/scripts/test_sb_claude_run.sh
# shellcheck disable=SC2016  # single quotes are intended: snippets run by the sourced wrapper
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAP="${ROOT}/scripts/root/sb-claude-run"
INNER_SRC="${ROOT}/scripts/root/sb-claude-inner"
PASS=0
FAIL=0
SKIP=0
T=""

ok() {
    PASS=$((PASS + 1))
    printf 'ok   %s\n' "$1"
}
bad() {
    FAIL=$((FAIL + 1))
    printf 'FAIL %s\n' "$1"
    [[ -f $T/out ]] && sed 's/^/     | /' "$T/out"
}
check() {
    local name=$1
    shift
    if "$@"; then ok "$name"; else bad "$name"; fi
}
calls_lack() { ! grep -qE -- "$1" "$T/calls"; }
calls_have() { grep -qE -- "$1" "$T/calls"; }

ME="$(id -un)"

setup() {
    T="$(mktemp -d)"
    : >"$T/calls"
    mkdir -p "$T/var/work" "$T/run" "$T/src/claude/headless" "$T/bin"
    echo '{}' >"$T/src/claude/headless/settings-plan.json"
    echo '{}' >"$T/src/claude/headless/settings-execute.json"
    echo '# rules' >"$T/src/CLAUDE.md"
    cat >"$T/conf" <<EOF
AGENT_USER=agent
CLAUDE_USER=sandbox
WORK_ROOT=$T/var/work
STEER_SOURCE=$T/src
RUN_ROOT=$T/run/sb-claude
CLAUDE_BIN=$T/bin/claude
UV_BIN=$T/bin/uv
PYTHON_DIR=$T/bin
TOKEN_FILE=$T/token
INNER=$T/bin/inner
PLAN_LIMIT=1200
EXECUTE_LIMIT=3600
MEMORY_MAX=6G
TASKS_MAX=512
CPU_QUOTA=250%
EOF
    chmod 644 "$T/conf"
}
teardown() { [[ -n $T && -d $T ]] && rm -rf -- "$T"; }

# Run a snippet with the wrapper sourced, stubs in place and the test config loaded.
# The snippet's exit code is returned; stdout/stderr go to $T/out.
wrap() { # snippet
    T="$T" WRAP="${WRAP}" ME="${ME}" bash -c '
        set -euo pipefail
        source "$WRAP"
        WRAPPER_CONF="$T/conf"; CONF_OWNER_UID=$(id -u); LOCK_FILE="$T/lock"
        PGREP_FILE="$T/pgrep"
        chown() { echo "chown $*" >>"$T/calls"; echo "${4%%:*}" >"$T/owner"; }
        systemctl() { echo "systemctl $*" >>"$T/calls"; }
        systemd-run() { printf "systemd-run %s\n" "$*" >>"$T/calls"; printf "%s\n" "$@" >"$T/unit-args"; return "${SR_RC:-0}"; }
        pgrep() { [[ -f $PGREP_FILE ]]; }
        sleep() { :; }
        runuser() { shift 3; "$@"; }   # runuser -u USER -- cmd…: run as ourselves
        install() { local a=() o; while (($#)); do case $1 in -o|-g) shift ;; *) a+=("$1") ;; esac; shift; done; command install "${a[@]}"; }
        owner_of() { local o; o=$(stat -c %U -- "$1"); [[ $o == "$ME" ]] && o=${FAKE_OWNER:-$(cat "$T/owner" 2>/dev/null || echo agent)}; echo "$o"; }
        load_conf
        '"$1" >"$T/out" 2>&1
}

# A prepared task dir as the poller leaves it.
task_dir() { # task
    local d="$T/var/work/$1"
    mkdir -p "$d/code/.claude" "$d/code/.sb-out" "$d/home"
    : >"$d/code/CLAUDE.md"
}

# ============================================================ tests
test_args() {
    setup
    local a rc
    for a in "execute T-003; id" "foo T-003" "execute T-003 extra" "plan" "check now" "reset ../T-003" \
        "plan T-03" "plan t-003" "execute T-0031" "" "prepare T-003 --x"; do
        rc=0
        # shellcheck disable=SC2086  # word splitting of the case is intended
        bash -c 'source "$1"; shift; validate_args "$@"' _ "${WRAP}" $a || rc=$?
        check "args: rejected: '${a}'" [ "$rc" -eq 64 ]
    done
    rc=0
    bash "${WRAP}" execute 'T-003; id' >"$T/out" 2>&1 || rc=$?
    check "args: executed wrapper exits 64 on bad input" [ "$rc" -eq 64 ]
    check "args: nothing started" calls_lack .
    for a in "check" "plan T-003" "execute T-123" "prepare T-000" "reset T-999"; do
        # shellcheck disable=SC2086
        check "args: accepted: '${a}'" bash -c 'source "$1"; shift; validate_args "$@"' _ "${WRAP}" $a
    done
    teardown
}

test_conf() {
    setup
    chmod 666 "$T/conf"
    local rc=0
    wrap 'true' || rc=$?
    check "conf: group/world-writable config refused (67)" [ "$rc" -eq 67 ]
    chmod 644 "$T/conf"
    sed -i '/^TOKEN_FILE=/d' "$T/conf"
    rc=0
    wrap 'true' || rc=$?
    check "conf: missing value refused (67)" [ "$rc" -eq 67 ]
    teardown
}

test_symlink_task_dir() {
    setup
    mkdir -p "$T/elsewhere/code/.claude" "$T/elsewhere/home"
    : >"$T/elsewhere/code/CLAUDE.md"
    ln -s "$T/elsewhere" "$T/var/work/T-301"
    local rc=0
    wrap 'TASK=T-301 MODE=plan; do_run' || rc=$?
    check "R1: symlinked task dir -> refused (65)" [ "$rc" -eq 65 ]
    check "R1: nothing chowned" calls_lack '^chown'
    check "R1: no unit started" calls_lack '^systemd-run'
    rc=0
    wrap 'TASK=T-301 MODE=prepare; do_prepare' || rc=$?
    check "R1: prepare on a symlink -> refused (65)" [ "$rc" -eq 65 ]
    check "R1: prepare chowned nothing" calls_lack '^chown'

    # mount point replaced by a symlink
    task_dir T-302
    rm -rf "$T/var/work/T-302/code/.claude"
    ln -s / "$T/var/work/T-302/code/.claude"
    rc=0
    wrap 'TASK=T-302 MODE=plan; do_run' || rc=$?
    check "R1: symlinked mount point -> refused (65)" [ "$rc" -eq 65 ]
    check "R1: mount point case chowned nothing" calls_lack '^chown'

    # task dir owned by someone unexpected
    task_dir T-303
    rc=0
    wrap 'TASK=T-303 MODE=plan; FAKE_OWNER=mallory; do_run' || rc=$?
    check "R1: foreign owner -> refused (65)" [ "$rc" -eq 65 ]
    teardown
}

test_prepare() {
    setup
    local rc=0
    wrap 'TASK=T-310 MODE=prepare; do_prepare' || rc=$?
    check "prepare: new task dir created" [ "$rc" -eq 0 -a -d "$T/var/work/T-310" ]
    check "prepare: mode 0700" [ "$(stat -c %a "$T/var/work/T-310")" = 700 ]
    : >"$T/pgrep"
    rc=0
    wrap 'TASK=T-310 MODE=prepare; do_prepare' || rc=$?
    check "prepare: left-over sandbox process -> 69, not handed back" [ "$rc" -eq 69 ]
    check "prepare: left-over unit stopped first" calls_have '^systemctl stop sb-claude-T-310.service'
    check "prepare: nothing chowned while a process runs" calls_lack '^chown'
    rm -f "$T/pgrep"
    rc=0
    wrap 'TASK=T-310 MODE=prepare; do_prepare' || rc=$?
    check "prepare: existing dir taken back" [ "$rc" -eq 0 ]
    check "prepare: chown -R -P -h to the agent" calls_have "^chown -R -P -h agent:agent -- $T/var/work/T-310$"
    teardown
}

test_work_root() {
    setup
    chmod 755 "$T/var" "$T/var/work"
    local rc=0
    wrap 'MODE=prepare TASK=T-360; dispatch' || rc=$?
    check "R1: root-owned work root -> prepare works" [ "$rc" -eq 0 -a -d "$T/var/work/T-360" ]
    local m
    for m in prepare reset plan execute; do
        chmod 777 "$T/var/work"
        rc=0
        wrap "MODE=$m TASK=T-361; dispatch" || rc=$?
        check "R1: agent-writable work root -> ${m} refused (67)" [ "$rc" -eq 67 ]
        check "R1: ${m}: nothing created" [ ! -e "$T/var/work/T-361" ]
        check "R1: ${m}: nothing chowned or started" calls_lack 'T-361'
        chmod 755 "$T/var/work"
        chmod 777 "$T/var"
        rc=0
        wrap "MODE=$m TASK=T-361; dispatch" || rc=$?
        check "R1: writable parent of the work root -> ${m} refused (67)" [ "$rc" -eq 67 ]
        check "R1: ${m}, writable parent: nothing created" [ ! -e "$T/var/work/T-361" ]
        check "R1: ${m}, writable parent: nothing chowned or started" calls_lack 'T-361'
        chmod 755 "$T/var"
    done
    rc=0
    wrap 'CONF_OWNER_UID=$(($(id -u) + 1)); MODE=prepare TASK=T-361; dispatch' || rc=$?
    check "R1: work root owned by another user -> refused (67)" [ "$rc" -eq 67 ]
    check "R1: other owner: nothing created" [ ! -e "$T/var/work/T-361" ]
    chmod 777 "$T/var/work"
    rc=0
    wrap 'MODE=check; dispatch' || rc=$?
    check "R1: check mode still reports (not refused by the work root check)" grep -q '^not ok: work root or its parent not root-owned$' "$T/out"
    chmod 755 "$T/var/work"
    mv "$T/var/work" "$T/var/real-work"
    ln -s real-work "$T/var/work"
    rc=0
    wrap 'MODE=prepare TASK=T-361; dispatch' || rc=$?
    check "R1: symlinked work root -> refused at config load (67)" [ "$rc" -eq 67 ]
    check "R1: symlink: nothing created" [ ! -e "$T/var/real-work/T-361" ]
    teardown
}

test_hardlink() {
    setup
    task_dir T-335
    echo data >"$T/outside"
    ln "$T/outside" "$T/var/work/T-335/code/linked"
    local rc=0
    wrap 'TASK=T-335 MODE=execute; do_run' || rc=$?
    check "S1: hard link in the task dir -> refused (65)" [ "$rc" -eq 65 ]
    check "S1: nothing chowned" calls_lack '^chown'
    check "S1: no unit started" calls_lack '^systemd-run'
    check "S1: logged" grep -q 'more than one hard link' "$T/out"
    rm "$T/var/work/T-335/code/linked"
    # A link made after the first check, while the agent user still owns the dir (race window).
    rc=0
    wrap 'TASK=T-335 MODE=execute
        runuser() { shift 3; [[ " $* " == *" chmod "* ]] && ln "$T/outside" "$T/var/work/T-335/code/raced"; "$@"; }
        do_run' || rc=$?
    check "S1: hard link made during the hand-over -> refused (65)" [ "$rc" -eq 65 ]
    check "S1: race: no unit started" calls_lack '^systemd-run'
    check "S1: race: handed back to the agent" calls_have "^chown -R -P -h agent:agent -- $T/var/work/T-335$"
    rm -f "$T/var/work/T-335/code/raced"
    : >"$T/calls"
    rc=0
    wrap 'TASK=T-335 MODE=execute; do_run' || rc=$?
    check "S1: without the hard link the run goes ahead" [ "$rc" -eq 0 ]
    teardown
}

test_steer_copy() {
    setup
    task_dir T-320
    ln -s /etc/passwd "$T/src/claude/evil"
    local rc=0
    wrap 'TASK=T-320 MODE=plan; do_run' || rc=$?
    check "R2: symlink in claude/ -> refused (66)" [ "$rc" -eq 66 ]
    check "R2: nothing chowned" calls_lack '^chown'
    check "R2: no unit started" calls_lack '^systemd-run'
    rm "$T/src/claude/evil"
    mkfifo "$T/src/claude/fifo"
    rc=0
    wrap 'TASK=T-320 MODE=plan; do_run' || rc=$?
    check "R2: FIFO in claude/ -> refused (66)" [ "$rc" -eq 66 ]
    rm "$T/src/claude/fifo"
    ln "$T/src/CLAUDE.md" "$T/src/claude/hard"
    rc=0
    wrap 'TASK=T-320 MODE=plan; do_run' || rc=$?
    check "R2: hard link in the copy -> refused (66)" [ "$rc" -eq 66 ]
    teardown
}

test_run() {
    setup
    task_dir T-330
    chmod u+s "$T/src/CLAUDE.md"
    local rc=0
    wrap 'TASK=T-330 MODE=execute; do_run' || rc=$?
    check "run: exit 0" [ "$rc" -eq 0 ]
    check "run: dir handed to the sandbox user" calls_have "^chown -R -P -h sandbox:sandbox -- $T/var/work/T-330$"
    check "run: dir handed back to the agent" calls_have "^chown -R -P -h agent:agent -- $T/var/work/T-330$"
    check "run: hand-back after the unit" bash -c "grep -n . '$T/calls' | grep -E 'systemd-run|agent:agent' | tail -1 | grep -q agent:agent"
    local u="$T/unit-args"
    check "run: runs as the sandbox user" grep -qx -- '--uid=sandbox' "$u"
    check "run: fixed unit name" grep -qx -- '--unit=sb-claude-T-330' "$u"
    check "run: inner gets only mode and task" bash -c "tail -4 '$u' | tr '\n' ' ' | grep -qx -- '-- $T/bin/inner execute T-330 '"
    for p in 'ProtectHome=yes' 'ProtectSystem=strict' 'NoNewPrivileges=yes' 'RestrictSUIDSGID=yes' 'PrivateTmp=yes' \
        'MemoryMax=6G' 'TasksMax=512' 'CPUQuota=250%' 'RuntimeMaxSec=4020' '--setenv=SB_DEPS_SECS=300' "BindPaths=$T/var/work/T-330 $T/var/work/T-330/code" \
        'RestrictNamespaces=yes' "--setenv=SB_SETTINGS=$T/run/sb-claude/T-330/claude/headless/settings-execute.json" \
        "LoadCredential=claude-token:$T/token" 'IPAddressAllow=127.0.0.53/32' '--setenv=UV_LOCKED=1' \
        '--setenv=SB_TIME_LIMIT=3600' "--setenv=HOME=$T/var/work/T-330/home"; do
        check "run: unit has ${p}" grep -qxF -- "$p" "$u"
    done
    check "run: IP filter blocks localhost and LAN" grep -qE '^IPAddressDeny=0\.0\.0\.0/8 127\.0\.0\.0/8 ::/128 ::1/128 .*192\.168\.0\.0/16' "$u"
    check "run: .claude and CLAUDE.md bound read-only from the root copy" \
        grep -qxF "BindReadOnlyPaths=$T/run/sb-claude/T-330/claude:$T/var/work/T-330/code/.claude $T/run/sb-claude/T-330/CLAUDE.md:$T/var/work/T-330/code/CLAUDE.md" "$u"
    check "run: caller environment not passed" bash -c "! grep -q 'SB_POLL\|GH_TOKEN' '$u'"
    check "run: steering copy removed afterwards" [ ! -e "$T/run/sb-claude/T-330" ]
    check "S2: task dir locked to 0700 for the run" calls_have "^chown -R -P -h sandbox:sandbox" # then chmod
    check "S2: task dir is 0700 after the run" [ "$(stat -c %a "$T/var/work/T-330")" = 700 ]

    task_dir T-331
    rc=0
    wrap 'TASK=T-331 MODE=plan; SR_RC=124; do_run' || rc=$?
    check "run: Claude exit code passed through (124)" [ "$rc" -eq 124 ]
    check "run: handed back after a failed run" calls_have "^chown -R -P -h agent:agent -- $T/var/work/T-331$"
    teardown
}

test_setid() {
    setup
    task_dir T-340
    : >"$T/var/work/T-340/code/x"
    chmod 4755 "$T/var/work/T-340/code/x"
    local rc=0
    wrap 'TASK=T-340 MODE=plan; do_run' || rc=$?
    check "S3: set-uid file after the run -> 70" [ "$rc" -eq 70 ]
    check "S3: root does not chmod inside the tree (bits go with the chown)" [ "$(stat -c %a "$T/var/work/T-340/code/x")" = 4755 ]
    check "S3: logged" grep -q 'set-uid/set-gid' "$T/out"
    check "S3: dir still handed back" calls_have "^chown -R -P -h agent:agent -- $T/var/work/T-340$"

    task_dir T-341
    rc=0
    wrap 'TASK=T-341 MODE=plan; touch "$T/pgrep"; do_run' || rc=$?
    check "procs: sandbox process already running -> 69" [ "$rc" -eq 69 ]
    check "procs: nothing chowned" calls_lack "T-341"
    teardown
}

test_self_check() {
    setup
    local rc=0
    wrap 'self_check' || rc=$?
    check "check: fails when not root and files missing (67)" [ "$rc" -eq 67 ]
    check "check: names the missing token file" grep -q 'token file not root 0600' "$T/out"
    printf 'PROTECTED_PATHS="%s"\n' "$T" >>"$T/conf"
    rc=0
    wrap 'self_check' || rc=$?
    check "check: readable protected path reported by number, not path" grep -q 'can read protected path #1$' "$T/out"
    printf 'EXTRA_IP_DENY="2001:db8::/64; id"\n' >>"$T/conf"
    rc=0
    wrap 'true' || rc=$?
    check "conf: EXTRA_IP_DENY with other characters refused (67)" [ "$rc" -eq 67 ]
    teardown
}

test_inner() {
    setup
    local rc
    local st="$T/run/sb-claude/T-350/claude/headless/settings-plan.json"
    mkdir -p "$T/code/.claude/headless" "$T/cred" "$T/ibin" "$(dirname "$st")"
    echo '{}' >"$T/code/.claude/headless/settings-plan.json"
    echo '{}' >"$st"
    chmod 444 "$st"
    printf 'tok-123' >"$T/cred/claude-token"
    printf '#!/bin/sh\nprintf "%%s\\n" "$@" >"%s/claude-args"; printf "%%s" "$CLAUDE_CODE_OAUTH_TOKEN" >"%s/claude-tok"\n' "$T" "$T" >"$T/ibin/claude"
    chmod +x "$T/ibin/claude"
    inner() { # SB_SETTINGS args...
        local s=$1
        shift
        (cd "$T/code" && env -i PATH="$T/ibin:/usr/bin:/bin" CREDENTIALS_DIRECTORY="$T/cred" SB_TIME_LIMIT=60 \
            SB_SETTINGS="$s" bash "${INNER_SRC}" "$@") >"$T/out" 2>&1
    }
    rc=0
    inner "$st" plan T-350 || rc=$?
    check "inner: runs claude" [ "$rc" -eq 0 ]
    check "inner: fixed prompt" grep -qx '/task-plan T-350' "$T/claude-args"
    check "S3: settings from the root copy, not the work dir" grep -qx "$st" "$T/claude-args"
    rc=0
    inner "$T/code/.claude/headless/settings-plan.json" plan T-350 || rc=$?
    check "S3: settings inside the work dir refused (66)" [ "$rc" -eq 66 ]
    chmod 644 "$st"
    rc=0
    inner "$st" plan T-350 || rc=$?
    check "S3: writable settings refused (66)" [ "$rc" -eq 66 ]
    chmod 444 "$st"
    rc=0
    inner "$st" execute T-350 || rc=$?
    check "S3: settings for another kind refused (66)" [ "$rc" -eq 66 ]
    check "inner: dontAsk" grep -qx dontAsk "$T/claude-args"
    check "inner: token from the credential" [ "$(cat "$T/claude-tok")" = tok-123 ]
    for a in "execute T-350; id" "plan" "shell T-350"; do
        rc=0
        # shellcheck disable=SC2086
        inner "$st" $a || rc=$?
        check "inner: rejects '${a}'" [ "$rc" -eq 64 ]
    done
    teardown
}

# T-007: deps.list hand-over checks, run limit, check output.
test_deps_wrapper() {
    setup
    local rc d="$T/var/work/T-370"
    task_dir T-370
    ln -s "$T/conf" "$d/deps.list"
    rc=0
    wrap 'TASK=T-370 MODE=execute; do_run' || rc=$?
    check "deps: symlinked deps.list -> refused (65)" [ "$rc" -eq 65 ]
    check "deps: symlink: nothing chowned" calls_lack '^chown'
    check "deps: symlink: no unit started" calls_lack '^systemd-run'
    rm "$d/deps.list"
    mkdir "$d/deps.list"
    rc=0
    wrap 'TASK=T-370 MODE=execute; do_run' || rc=$?
    check "deps: deps.list as a directory -> refused (65)" [ "$rc" -eq 65 ]
    rmdir "$d/deps.list"
    echo 'runtime foo>=1' >"$T/outside-deps"
    ln "$T/outside-deps" "$d/deps.list"
    rc=0
    wrap 'TASK=T-370 MODE=execute; do_run' || rc=$?
    check "deps: hard-linked deps.list -> refused (65)" [ "$rc" -eq 65 ]
    check "deps: hard link: no unit started" calls_lack '^systemd-run'
    rm "$d/deps.list"
    echo 'runtime foo>=1' >"$d/deps.list"
    rc=0
    wrap 'TASK=T-370 MODE=execute; do_run' || rc=$?
    check "deps: regular deps.list -> run goes ahead" [ "$rc" -eq 0 ]
    check "deps: the wrapper never reads deps.list" bash -c "! grep -E '(<|cat |source |head |tail )[^#]*deps\\.list' '${WRAP}'"
    check "deps: execute unit gets the deps time" grep -qxF -- '--setenv=SB_DEPS_SECS=300' "$T/unit-args"
    task_dir T-371
    rc=0
    wrap 'TASK=T-371 MODE=plan; do_run' || rc=$?
    check "deps: plan unit without the deps time (1200+120)" grep -qxF -- 'RuntimeMaxSec=1320' "$T/unit-args"
    task_dir T-372
    echo 'DEPS_STEP_SECS=60' >>"$T/conf"
    rc=0
    wrap 'TASK=T-372 MODE=execute; do_run' || rc=$?
    check "deps: DEPS_STEP_SECS from the config (3600+60+120)" grep -qxF -- 'RuntimeMaxSec=3780' "$T/unit-args"
    echo 'DEPS_STEP_SECS="60; id"' >>"$T/conf"
    rc=0
    wrap 'true' || rc=$?
    check "deps: non-numeric DEPS_STEP_SECS refused (67)" [ "$rc" -eq 67 ]
    check "R1: a passing self-check prints 'ok deps'" grep -qx '    echo "ok deps"' "${WRAP}"
    check "R1: no bare 'ok' success line left" [ "$(grep -c '^ *echo ok$' "${WRAP}")" -eq 0 ]
    teardown
}

# T-007: the dependency pre-step of sb-claude-inner (as a normal user, fake uv and claude).
test_inner_deps() {
    setup
    local rc l w="$T/w/T-380" st="$T/run/sb-claude/T-380/claude/headless/settings-execute.json"
    mkdir -p "$w/code/.sb-out" "$T/cred" "$T/ibin" "$(dirname "$st")"
    echo '{}' >"$st"
    echo '{}' >"${st/execute/plan}"
    chmod 444 "$st" "${st/execute/plan}"
    printf 'tok' >"$T/cred/claude-token"
    printf '[project]\n' >"$w/code/pyproject.toml"
    printf 'lock\n' >"$w/code/uv.lock"
    {
        echo '#!/bin/bash'
        printf 'T=%q\n' "$T"
        # shellcheck disable=SC2028  # the \n is for the generated script's printf
        echo 'printf "%s|locked=%s|nobuild=%s\n" "$*" "${UV_LOCKED-unset}" "${UV_NO_BUILD-unset}" >>"$T/uv-calls"'
        echo 'echo UV-STDOUT-LINE'
        echo 'echo "resolved 3 packages" >&2'
        echo '[[ -f $T/uv-fail ]] && exit 2'
        echo 'echo "# changed" >>pyproject.toml'
    } >"$T/ibin/uv"
    {
        echo '#!/bin/bash'
        printf 'T=%q\n' "$T"
        # shellcheck disable=SC2028  # the \n is for the generated script's printf
        echo 'printf "claude locked=%s\n" "${UV_LOCKED-unset}" >>"$T/claude-calls"'
        echo "echo '{\"type\":\"result\"}'"
    } >"$T/ibin/claude"
    chmod +x "$T/ibin/uv" "$T/ibin/claude"
    innerx() { # dir task [mode]
        rm -f "$T/uv-calls" "$T/claude-calls"
        (cd "$1" && env -i PATH="$T/ibin:/usr/bin:/bin" CREDENTIALS_DIRECTORY="$T/cred" SB_TIME_LIMIT=60 \
            SB_DEPS_SECS=30 UV_LOCKED=1 SB_SETTINGS="$(dirname "${st/T-380/$2}")/settings-${3:-execute}.json" bash "${INNER_SRC}" "${3:-execute}" "$2") \
            >"$T/stdout" 2>"$T/stderr"
    }
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: no deps.list -> claude runs" [ "$rc" -eq 0 -a -f "$T/claude-calls" ]
    check "inner deps: no deps.list -> no uv" [ ! -e "$T/uv-calls" ]

    printf 'runtime foo>=1.2\nruntime psycopg[binary]>=3.3\ndev pytest-mock>=3.14.0\n' >"$w/deps.list"
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: valid list -> exit 0" [ "$rc" -eq 0 ]
    check "inner deps: runtime specs in one uv add" grep -qxF 'add --no-sync -- foo>=1.2 psycopg[binary]>=3.3|locked=unset|nobuild=1' "$T/uv-calls"
    check "inner deps: dev specs with --dev" grep -qxF 'add --no-sync --dev -- pytest-mock>=3.14.0|locked=unset|nobuild=1' "$T/uv-calls"
    check "inner deps: runtime before dev" bash -c "head -1 '$T/uv-calls' | grep -q -- '-- foo'"
    check "inner deps: claude still runs with UV_LOCKED=1" grep -qx 'claude locked=1' "$T/claude-calls"
    check "inner deps: stdout is only Claude's JSON" [ "$(cat "$T/stdout")" = '{"type":"result"}' ]
    check "inner deps: uv output in deps.log" grep -q UV-STDOUT-LINE "$w/code/.sb-out/deps.log"
    check "inner deps: uv output tail on stderr" grep -q 'resolved 3 packages' "$T/stderr"
    check "inner deps: hash snapshot written outside code/" grep -q 'pyproject.toml$' "$w/deps-after.sha256"
    check "inner deps: snapshot matches the files after uv" bash -c "cd '$w/code' && sha256sum -c --quiet '$w/deps-after.sha256'"

    rc=0
    innerx "$w/code" T-380 plan || rc=$?
    check "inner deps: plan run ignores deps.list" [ "$rc" -eq 0 -a ! -e "$T/uv-calls" ]

    for l in 'runtime foo>=1; id' 'runtime foo' 'runtime --index-url=http://x>=1' 'runtime -r>=1' \
        'runtime $(id)>=1' 'runtime `id`>=1' 'build foo>=1' 'runtime foo>=1 bar>=2' 'runtime foo>=1'$'\r' \
        'runtime'$'\t''foo>=1' ' runtime foo>=1' 'runtime foo==1' 'runtime foo>=1.2.3.4.5' 'runtime foo-[x]>=1' ''; do
        printf 'dev ok>=1\n%s\n' "$l" >"$w/deps.list"
        rc=0
        innerx "$w/code" T-380 || rc=$?
        check "inner deps: bad line refused (71): $(printf '%q' "$l")" [ "$rc" -eq 71 ]
        check "inner deps: bad line: no uv, no claude" [ ! -e "$T/uv-calls" -a ! -e "$T/claude-calls" ]
    done
    check "inner deps: refusal names the line number, not its text" grep -q 'line 2 is not a valid spec' "$T/stderr"

    : >"$w/deps.list"
    for l in $(seq 1 11); do echo "runtime p${l}>=1" >>"$w/deps.list"; done
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: 11 lines refused (71)" [ "$rc" -eq 71 -a ! -e "$T/uv-calls" ]
    : >"$w/deps.list"
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: empty list refused (71)" [ "$rc" -eq 71 ]

    echo 'runtime foo>=1' >"$T/elsewhere-list"
    rm "$w/deps.list"
    ln -s "$T/elsewhere-list" "$w/deps.list"
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: symlinked deps.list refused (71)" [ "$rc" -eq 71 -a ! -e "$T/uv-calls" ]
    rm "$w/deps.list"

    echo 'runtime foo>=1' >"$w/deps.list"
    mv "$w/code/.sb-out" "$w/code/.sb-out-real"
    ln -s "$w/code/.sb-out-real" "$w/code/.sb-out"
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: symlinked .sb-out refused (71)" [ "$rc" -eq 71 -a ! -e "$T/uv-calls" ]
    rm "$w/code/.sb-out"
    mv "$w/code/.sb-out-real" "$w/code/.sb-out"

    mkdir -p "$T/w/T-381/code" "$T/run/sb-claude/T-381/claude/headless"
    echo 'runtime foo>=1' >"$T/w/T-381/deps.list"
    echo '{}' >"$T/run/sb-claude/T-381/claude/headless/settings-execute.json"
    chmod 444 "$T/run/sb-claude/T-381/claude/headless/settings-execute.json"
    rc=0
    innerx "$T/w/T-381/code" T-380 || rc=$?
    check "inner deps: task id does not match the work dir -> 71" [ "$rc" -eq 71 -a ! -e "$T/uv-calls" ]

    : >"$T/uv-fail"
    rm -f "$w/deps-after.sha256"
    rc=0
    innerx "$w/code" T-380 || rc=$?
    check "inner deps: failing uv -> 71" [ "$rc" -eq 71 ]
    check "inner deps: failing uv -> no claude" [ ! -e "$T/claude-calls" ]
    check "inner deps: failing uv -> no hash snapshot" [ ! -e "$w/deps-after.sha256" ]
    rm -f "$T/uv-fail"
    check "inner deps: exec line unchanged" grep -qF 'exec timeout --kill-after=30s "${SB_TIME_LIMIT}s" claude -p "/task-$1 $2"' "${INNER_SRC}"
    teardown
}

test_args
test_conf
test_deps_wrapper
test_symlink_task_dir
test_prepare
test_work_root
test_hardlink
test_steer_copy
test_run
test_setid
test_self_check
# sb-claude-inner refuses writable settings via [[ -w ]], which is always true for root (N1).
if [[ $EUID -eq 0 ]]; then
    SKIP=1
    printf 'skip inner cases: they need a normal user (root passes every -w test); run as a normal user\n'
else
    test_inner
    test_inner_deps
fi

printf '\n%d passed, %d failed%s\n' "${PASS}" "${FAIL}" "$( ((SKIP)) && echo ', inner cases skipped (root)')"
[[ ${FAIL} -eq 0 ]]
