#!/usr/bin/env bash
# Offline tests for scripts/root/sb-deploy. Runs as a normal user: the script is sourced with its fixed paths
# pointed into a temp dir, and git, docker, curl, ss and mountpoint are fakes on PATH (calls logged).
# Run: bash tests/scripts/test_sb_deploy.sh   (needs jq, flock; no network, no Docker)
# shellcheck disable=SC2016  # single quotes are intended: snippets and jq filters
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEPLOY="${ROOT}/scripts/root/sb-deploy"
PASS=0
FAIL=0
T=""
SHA=0123456789abcdef0123456789abcdef01234567
OLDSHA=fedcba9876543210fedcba9876543210fedcba98
SECRET=supersecretvalue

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
out_has() { grep -qF -- "$1" "$T/out"; }
out_lacks() { ! grep -qF -- "$1" "$T/out"; }
calls_have() { grep -qE -- "$1" "$T/calls"; }
calls_lack() { ! grep -qE -- "$1" "$T/calls"; }
public_part() { sed '/^----- sb-deploy detail -----$/q' "$T/out"; }
detail_part() { sed '1,/^----- sb-deploy detail -----$/d' "$T/out"; }

# The JSON shape of `docker compose config --format json --no-env-resolution` for deploy/compose.yml
# (checked with Compose v5.6.1), with the test paths.
compose_fixture() {
    jq -n --arg dd "$T/deploy/second-brain" --arg dr "$T/data" --arg om "$T/models" '{
      name: "secondbrain",
      networks: {secondbrain: {name: "secondbrain"}, chat: {name: "chat"}},
      services: {
        backend: {build: {context: $dd, dockerfile: "Dockerfile"}, command: null, entrypoint: null,
          depends_on: {postgres: {condition: "service_healthy", required: true}},
          env_file: [{path: ($dr + "/config/.env"), required: false}],
          healthcheck: {test: ["CMD", "python", "-c", "x"], interval: "10s"}, networks: {secondbrain: null, chat: null},
          ports: [{mode: "ingress", host_ip: "127.0.0.1", target: 8000, published: "8000", protocol: "tcp"}],
          restart: "unless-stopped"},
        "backend-test": {build: {context: $dd, dockerfile: "Dockerfile", target: "test"}, command: ["pytest"],
          entrypoint: null, depends_on: {postgres: {condition: "service_healthy", required: true}},
          env_file: [{path: ($dr + "/config/.env"), required: false}], environment: {SB_TEST_FROM_ENV: "1"},
          networks: {secondbrain: null}, profiles: ["test"], restart: "no",
          volumes: [{type: "bind", source: ($dd + "/tests"), target: "/app/tests", read_only: true, bind: {}}]},
        ollama: {command: null, entrypoint: null, environment: {OLLAMA_HOST: "0.0.0.0"}, image: "ollama/ollama:0.40.13",
          networks: {secondbrain: null},
          ports: [{mode: "ingress", host_ip: "127.0.0.1", target: 11434, published: "11434", protocol: "tcp"}],
          restart: "unless-stopped",
          volumes: [{type: "bind", source: $om, target: "/root/.ollama", bind: {create_host_path: false}}]},
        postgres: {command: null, entrypoint: null, env_file: [{path: ($dr + "/config/.env"), required: false}],
          healthcheck: {test: ["CMD-SHELL", "pg_isready"]}, image: "pgvector/pgvector:pg18",
          networks: {secondbrain: null}, restart: "unless-stopped",
          volumes: [{type: "bind", source: ($dr + "/postgres"), target: "/var/lib/postgresql", bind: {create_host_path: false}}]},
        simplex: {build: {context: ($dd + "/deploy/simplex"), dockerfile: "Dockerfile"}, command: null, entrypoint: null,
          environment: {SIMPLEX_BOT_NAME: "Second Brain"}, healthcheck: {test: ["CMD", "/usr/local/bin/healthcheck.sh"]},
          networks: {chat: null}, restart: "unless-stopped",
          volumes: [{type: "bind", source: ($dr + "/simplex"), target: "/data", bind: {create_host_path: false}}]}
      }}' >"$T/compose.json"
}

setup() {
    T="$(mktemp -d)"
    chmod 700 "$T"
    : >"$T/calls"
    mkdir -p "$T/bin" "$T/etc" "$T/log" "$T/run" "$T/deploy/second-brain/.git" "$T/data/config" "$T/data/postgres" \
        "$T/data/simplex" "$T/models"
    chmod 700 "$T/data/postgres" "$T/data/simplex"
    mkdir -p "$T/deploy/second-brain/deploy"
    printf 'name: secondbrain\nservices: {}\n' >"$T/deploy/second-brain/deploy/compose.yml"
    chmod 755 "$T/deploy" "$T/deploy/second-brain" "$T/deploy/second-brain/.git" "$T/data"
    : >"$T/data/.secondbrain-volume"
    printf 'POSTGRES_PASSWORD=%s\nPOSTGRES_USER=sb\nAPI_KEY="quotedsecret123"\n' "${SECRET}" >"$T/data/config/.env"
    echo "${OLDSHA}" >"$T/git-head"
    echo "${SHA}" >"$T/git-main"
    local me
    me="$(id -u):$(id -g)"
    cat >"$T/etc/deploy.conf" <<EOF
DEPLOY_DIR="$T/deploy/second-brain"
PUBLIC_URL="https://example.invalid/owner/second-brain.git"
DATA_ROOT="$T/data"
SENTINEL=".secondbrain-volume"
ENV_FILE="$T/data/config/.env"
OLLAMA_MODELS_DIR="$T/models"
DATA_DIRS="postgres:${me}:0700 simplex:${me}:0700"
BIND_ALLOW=""
HEALTH_URL="http://127.0.0.1:8000/health"
HEALTH_WAIT=30
TIME_LIMIT=600
LISTENERS_ALLOWED="0.0.0.0:22 [::]:22"
CHAT_MEMBERS="backend simplex"
LOG_GROUP="$(id -gn)"
EOF
    chmod 644 "$T/etc/deploy.conf"
    compose_fixture
    printf 'LISTEN 0 4096 127.0.0.1:8000 0.0.0.0:*\nLISTEN 0 4096 127.0.0.1:11434 0.0.0.0:*\nLISTEN 0 128 0.0.0.0:22 0.0.0.0:*\nLISTEN 0 128 [::]:22 [::]:*\nLISTEN 0 4096 127.0.0.53%%lo:53 0.0.0.0:*\n' >"$T/ss-out"
    echo "secondbrain-backend-1 secondbrain-simplex-1 " >"$T/net-members"

    {
        echo '#!/usr/bin/env bash'
        printf 'T=%q\n' "$T"
        cat <<'EOF'
a=("$@")
while [[ ${1:-} == -C || ${1:-} == -c ]]; do shift 2; done
echo "git $* | env:$(env | grep -c .)" >>"$T/calls"
case $1 in
rev-parse)
    case "${*: -1}" in
    'HEAD^{commit}') cat "$T/git-head" ;;
    'FETCH_HEAD^{commit}') cat "$T/git-fetch-head" 2>/dev/null || exit 1 ;;
    *) exit 1 ;;
    esac ;;
fetch) [[ -f $T/fetch-fail ]] && { echo "fatal: unable to access" >&2; exit 128; }; cp "$T/git-main" "$T/git-fetch-head" ;;
checkout) echo "${*: -1}" >"$T/git-head" ;;
ls-tree) cat "$T/git-tree" 2>/dev/null ;;
clean) ;;
*) exit 1 ;;
esac
EOF
    } >"$T/bin/git"
    {
        echo '#!/usr/bin/env bash'
        printf 'T=%q\n' "$T"
        cat <<'EOF'
echo "docker $*" >>"$T/calls"
if [[ $1 == compose ]]; then
    shift
    while [[ ${1:-} == -p || ${1:-} == -f || ${1:-} == --env-file ]]; do shift 2; done
    case " $* " in
    *" config "*) [[ -f $T/compose-fail ]] && { echo "INCLUDED-FILE-CONTENT root:x:0:0" >&2; exit 1; }; cat "$T/compose.json" ;;
    *" up "*) echo "building backend"; echo "arg leak ${SECRET_ECHO:-supersecretvalue} here"
        [[ -f $T/up-echo ]] && cat "$T/up-echo"
        [[ -f $T/up-sleep ]] && sleep "$(cat "$T/up-sleep")"
        exit "$(cat "$T/up-rc" 2>/dev/null || echo 0)" ;;
    *" ps "*) echo cid-backend ;;
    *" run "*)
        if [[ -t 0 ]]; then
            echo "run-stdin tty" >>"$T/calls"
            # writing the terminal settings (unchanged) is what stops a background process group (SIGTTOU);
            # only reading them (stty -g) would not
            [[ -f $T/tty-touch ]] && s="$(stty -g 2>/dev/null)" && stty "$s" >/dev/null 2>&1
        else
            echo "run-stdin notty" >>"$T/calls"
        fi
        echo "===== 5 passed, 2 skipped in 1.0s ====="; exit "$(cat "$T/test-rc" 2>/dev/null || echo 0)" ;;
    *) exit 1 ;;
    esac
elif [[ $1 == inspect ]]; then
    cat "$T/health" 2>/dev/null || echo healthy
elif [[ $1 == network ]]; then
    cat "$T/net-members"
else
    exit 1
fi
EOF
    } >"$T/bin/docker"
    {
        echo '#!/usr/bin/env bash'
        printf 'T=%q\n' "$T"
        echo 'echo "curl $*" >>"$T/calls"; [[ -f $T/curl-fail ]] && exit 22; echo "{\"status\":\"ok\",\"db\":\"ok\"}"'
    } >"$T/bin/curl"
    {
        echo '#!/usr/bin/env bash'
        printf 'T=%q\n' "$T"
        echo 'echo "ss $*" >>"$T/calls"; cat "$T/ss-out"'
    } >"$T/bin/ss"
    {
        echo '#!/usr/bin/env bash'
        printf 'T=%q\n' "$T"
        echo 'echo "mountpoint $*" >>"$T/calls"; [[ ! -f $T/unmounted ]]'
    } >"$T/bin/mountpoint"
    chmod +x "$T/bin/"*
}
teardown() { [[ -n $T && -d $T ]] && rm -rf -- "$T"; }

# Run main with the script sourced and its fixed paths moved into $T.
run() { # sha  [extra snippet before main]
    T="$T" DEPLOY="${DEPLOY}" bash -c '
        source "$DEPLOY"
        DEPLOY_CONF="$T/etc/deploy.conf"; ROOT_UID=$(id -u); LOCK_FILE="$T/lock"; LOG_DIR="$T/log"; RUN_BASE="$T/run"
        SAFE_PATH="$T/bin:/usr/bin:/bin"; PATH="$SAFE_PATH"
        install() { local a=() ; while (($#)); do case $1 in -o|-g) echo "install-owner $2" >>"$T/calls"; shift ;; *) a+=("$1") ;; esac; shift; done
            echo "install ${a[*]}" >>"$T/calls"; command install "${a[@]}"; }
        chown() { echo "chown $*" >>"$T/calls"; }
        sleep() { :; }
        '"${2:-}"'
        main "$1"' _ "$1" >"$T/out" 2>&1
}

# ============================================================ tests
test_args() {
    setup
    local a rc
    for a in 'x; id' '' "${SHA^^}" "${SHA:0:39}" "${SHA}0" "${SHA} ${SHA}" "--help" "../${SHA:3}"; do
        rc=0
        # shellcheck disable=SC2086  # word splitting of the case is intended
        PATH="$T/bin:$PATH" bash "${DEPLOY}" $a >"$T/out" 2>&1 || rc=$?
        check "args: rejected (64): '$a'" [ "$rc" -eq 64 ]
    done
    rc=0
    PATH="$T/bin:$PATH" bash "${DEPLOY}" "x; id" >"$T/out" 2>&1 || rc=$?
    check "args: nothing ran for a bad argument" [ ! -s "$T/calls" ]
    rc=0
    PATH="$T/bin:$PATH" bash "${DEPLOY}" "${SHA}" >"$T/out" 2>&1 || rc=$?
    check "args: valid sha as a normal user -> not root (67)" [ "$rc" -eq 67 ]
    check "args: not root: nothing ran" [ ! -s "$T/calls" ]
    teardown
}

test_conf() {
    setup
    local rc
    chmod 664 "$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "conf: group-writable config refused (67)" [ "$rc" -eq 67 ]
    chmod 644 "$T/etc/deploy.conf"
    local bad
    for bad in 'DATA_DIRS="postgres:999:999:0700 ../x:1:1:0700"' 'PUBLIC_URL="http://example.invalid/x.git"' \
        'DEPLOY_DIR="relative/dir"' 'ENV_FILE="/srv/../etc/shadow"' 'HEALTH_URL="http://10.0.0.1:8000/health"' \
        'LISTENERS_ALLOWED="0.0.0.0:22;id"' 'SENTINEL="../x"' 'TIME_LIMIT="1; id"' 'CHAT_MEMBERS="backend $(id)"'; do
        cp "$T/etc/deploy.conf" "$T/conf.bak"
        echo "$bad" >>"$T/etc/deploy.conf"
        rc=0
        run "${SHA}" || rc=$?
        check "conf: refused (67): ${bad%%=*}" [ "$rc" -eq 67 ]
        check "conf: ${bad%%=*}: nothing ran" [ ! -s "$T/calls" ]
        cp "$T/conf.bak" "$T/etc/deploy.conf"
    done
    sed -i '/^LOG_GROUP=/d' "$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "conf: missing key refused (67)" [ "$rc" -eq 67 ]
    teardown
}

test_preconditions() {
    setup
    local rc
    : >"$T/unmounted"
    rc=0
    run "${SHA}" || rc=$?
    check "pre: volume not mounted -> 65" [ "$rc" -eq 65 ]
    check "pre: not mounted -> no fetch" calls_lack '^git fetch'
    rm "$T/unmounted"
    rm "$T/data/.secondbrain-volume"
    rc=0
    run "${SHA}" || rc=$?
    check "pre: sentinel missing -> 65" [ "$rc" -eq 65 ]
    : >"$T/data/.secondbrain-volume"
    mv "$T/data/config/.env" "$T/env.real"
    ln -s "$T/env.real" "$T/data/config/.env"
    rc=0
    run "${SHA}" || rc=$?
    check "pre: env file is a symlink -> 65" [ "$rc" -eq 65 ]
    rm "$T/data/config/.env"
    mv "$T/env.real" "$T/data/config/.env"
    chmod 775 "$T/deploy/second-brain"
    rc=0
    run "${SHA}" || rc=$?
    check "pre: group-writable deploy checkout -> 67" [ "$rc" -eq 67 ]
    chmod 755 "$T/deploy/second-brain"
    exec 7>"$T/lock"
    flock -n 7
    rc=0
    run "${SHA}" || rc=$?
    exec 7>&-
    check "pre: lock held -> 75" [ "$rc" -eq 75 ]
    check "pre: lock held -> nothing ran" calls_lack '^(git|docker)'
    teardown
}

test_checkout() {
    setup
    local rc
    echo "${OLDSHA}" >"$T/git-main"
    rc=0
    run "${SHA}" || rc=$?
    check "checkout: main is not at the given sha -> 66" [ "$rc" -eq 66 ]
    check "checkout: mismatch -> no checkout" calls_lack '^git checkout'
    check "checkout: mismatch -> nothing started" calls_lack '^docker'
    check "checkout: fetch over the configured https URL only" calls_have '^git fetch --no-tags --no-recurse-submodules -q https://example.invalid/owner/second-brain.git main'
    check "checkout: git without the caller's environment" calls_have '^git fetch .*\| env:[0-9]$'
    check "checkout: rollback hint with the previous sha" out_has "previous sha ${OLDSHA:0:12}; roll back: runbook O19"
    echo "${SHA}" >"$T/git-main"
    : >"$T/fetch-fail"
    : >"$T/calls"
    rc=0
    run "${SHA}" || rc=$?
    check "checkout: fetch failure -> 66" [ "$rc" -eq 66 ]
    rm "$T/fetch-fail"
    sed -i 's/^TIME_LIMIT=.*/TIME_LIMIT=0/' "$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "time limit: no time left -> 74" [ "$rc" -eq 74 ]
    teardown
}

policy_case() { # name jq-filter expected
    compose_fixture
    jq "$2" "$T/compose.json" >"$T/c.json" && mv "$T/c.json" "$T/compose.json"
    : >"$T/calls"
    local rc=0
    run "${SHA}" || rc=$?
    check "policy: $1 -> refused (68)" [ "$rc" -eq 68 ]
    check "policy: $1 -> reason '$3'" out_has "$3"
    check "policy: $1 -> nothing started" calls_lack '^docker compose .* up '
}

test_policy() {
    setup
    local rc
    rc=0
    run "${SHA}" || rc=$?
    check "policy: the current compose shape passes" bash -c "[ $rc -eq 0 ] && grep -q '^step 3 policy: ok' '$T/out'"
    check "policy: config read with --no-env-resolution and all profiles" calls_have "^docker compose .*--profile \\* config --format json --no-env-resolution"
    local k
    for k in privileged network_mode pid ipc uts userns_mode cgroup cgroup_parent runtime volumes_from sysctls gpus \
        device_cgroup_rules devices cap_add security_opt extra_hosts logging secrets configs dns deploy foo; do
        policy_case "service key ${k}" ".services.backend[\"$k\"] = \"x\"" "service backend: key ${k} not allowed"
    done
    policy_case "env_file /etc/shadow" '.services.postgres.env_file = [{path: "/etc/shadow", required: false}]' 'service postgres: env_file other than'
    policy_case "env_file string form" '.services.postgres.env_file = ["/etc/shadow"]' 'service postgres: env_file other than'
    for k in network secrets ssh additional_contexts extra_hosts privileged entitlements; do
        policy_case "build.${k}" ".services.backend.build[\"$k\"] = \"host\"" "service backend: build key ${k} not allowed"
    done
    policy_case "build context outside" '.services.backend.build.context = "/etc"' 'build context outside the deploy checkout'
    policy_case "build context URL" '.services.backend.build.context = "https://github.com/x/y.git"' 'build context outside the deploy checkout'
    policy_case "build context ..'" ".services.backend.build.context = \"$T/deploy/second-brain/../../etc\"" 'build context outside'
    policy_case "dockerfile absolute" '.services.backend.build.dockerfile = "/etc/Dockerfile"' 'dockerfile must be a plain relative path'
    policy_case "dockerfile .." '.services.backend.build.dockerfile = "../../x/Dockerfile"' 'dockerfile must be a plain relative path'
    policy_case "port on all interfaces" '.services.backend.ports[0].host_ip = "0.0.0.0"' 'port not bound to 127.0.0.1'
    policy_case "port without host ip" '.services.backend.ports[0] |= del(.host_ip)' 'port not bound to 127.0.0.1'
    policy_case "port range" '.services.backend.ports[0].published = "8000-8010"' 'port range'
    policy_case "bind /etc" '.services.postgres.volumes[0].source = "/etc"' 'bind source outside the allowed paths'
    policy_case "bind data root (not a data dir)" ".services.postgres.volumes[0].source = \"$T/data\"" 'bind source outside'
    policy_case "bind secrets dir" ".services.postgres.volumes[0].source = \"$T/data/secrets\"" 'bind source outside'
    policy_case "bind with .." ".services.postgres.volumes[0].source = \"$T/data/postgres/../../etc\"" 'bind source outside'
    policy_case "bind prefix trick" ".services.postgres.volumes[0].source = \"$T/data/postgres-evil\"" 'bind source outside'
    policy_case "docker socket" '.services.backend.volumes = [{type: "bind", source: "/var/run/docker.sock", target: "/var/run/docker.sock"}]' 'runtime socket'
    policy_case "host /run as bind source" '.services.backend.volumes = [{type: "bind", source: "/run/user", target: "/x"}]' 'runtime socket or host /run mount'
    policy_case "host /var/run as bind source" '.services.backend.volumes = [{type: "bind", source: "/var/run", target: "/x"}]' 'runtime socket or host /run mount'
    policy_case "containerd socket as target" '.services.backend.volumes = [{type: "volume", source: "v", target: "/run/containerd/containerd.sock"}]' 'runtime socket'
    policy_case "group_add by name" '.services.backend.group_add = ["docker"]' 'group_add must be numeric gids'
    policy_case "group_add mixed" '.services.backend.group_add = ["10010", "0; id"]' 'group_add must be numeric gids'
    policy_case "tmpfs with exec option" '.services.backend.tmpfs = ["/run/x:exec,mode=0700"]' 'tmpfs entry not allowed'
    policy_case "tmpfs relative path" '.services.backend.tmpfs = ["run/x:mode=0700"]' 'tmpfs entry not allowed'
    policy_case "tmpfs with .." '.services.backend.tmpfs = ["/run/../etc:mode=0700"]' 'tmpfs entry not allowed'
    policy_case "tmpfs object form" '.services.backend.tmpfs = [{"target": "/x"}]' 'tmpfs entry not allowed'
    policy_case "volume type npipe" '.services.backend.volumes = [{type: "npipe", source: "x", target: "/x"}]' 'volume type not allowed'
    policy_case "bind propagation" '.services.postgres.volumes[0].bind.propagation = "rshared"' 'bind options not allowed'
    policy_case "short volume syntax" '.services.backend.volumes = ["/:/host"]' 'unparsed volume'
    policy_case "top-level secrets" '.secrets = {s: {file: "/etc/shadow"}}' 'top-level key secrets not allowed'
    policy_case "top-level configs" '.configs = {c: {file: "/etc/passwd"}}' 'top-level key configs not allowed'
    policy_case "named volume driver_opts" '.volumes = {v: {driver_opts: {type: "none", device: "/", o: "bind"}}}' 'only plain local volumes'
    policy_case "external volume" '.volumes = {v: {external: true}}' 'only plain local volumes'
    policy_case "nfs volume driver" '.volumes = {v: {driver: "nfs"}}' 'only plain local volumes'
    policy_case "host network driver" '.networks.chat.driver = "host"' 'network chat: driver not allowed'
    policy_case "macvlan network" '.networks.chat.driver = "macvlan"' 'network chat: driver not allowed'
    policy_case "external network" '.networks.chat.external = true' 'network chat: external not allowed'
    policy_case "ipam driver" '.networks.chat.ipam = {driver: "macvlan"}' 'network chat: ipam driver not allowed'
    policy_case "foreign named volume" '.volumes = {v: {name: "otherproject_pgdata"}}' 'volume v: name must be the project'"'"'s own'
    policy_case "named volume extra key" '.volumes = {v: {name: "secondbrain_v", driver_opts_x: 1}}' 'volume v: key driver_opts_x not allowed'
    policy_case "cache_from local dir" '.services.backend.build.cache_from = ["type=local,src=/root"]' 'cache_from other than a registry'
    policy_case "child of a data dir" ".services.postgres.volumes[0].source = \"$T/data/postgres/sub\"" 'bind source outside the allowed paths'
    policy_case "child of the models dir" ".services.ollama.volumes[0].source = \"$T/models/x\"" 'bind source outside the allowed paths'
    policy_case "tests bind read-write" '.["services"]["backend-test"].volumes[0] |= del(.read_only)' "tests/ must be read_only"
    policy_case "no services at all" '.services = {}' 'no services'
    policy_ok() { # name jq-filter -> policy must pass
        compose_fixture
        jq "$2" "$T/compose.json" >"$T/c.json" && mv "$T/c.json" "$T/compose.json"
        local rc=0
        run "${SHA}" || rc=$?
        check "policy: allowed: $1" grep -q '^step 3 policy: ok' "$T/out"
    }
    policy_ok "read-only child of tests/" ".[\"services\"][\"backend-test\"].volumes[0].source = \"$T/deploy/second-brain/tests/data\""
    policy_ok "cache_from registry ref" '.services.backend.build.cache_from = ["type=registry,ref=example.invalid/x:cache", "busybox:1"]'
    policy_ok "own named volume" '.volumes = {v: {name: "secondbrain_v"}}'

    compose_fixture
    printf '120000 blob 0123456789abcdef0123456789abcdef01234567\ttests\n' >"$T/git-tree"
    rc=0
    run "${SHA}" || rc=$?
    check "policy: tracked symlink in the checkout -> 68" bash -c "[ $rc -eq 68 ] && grep -q 'the checkout contains a symlink' '$T/out'"
    rm "$T/git-tree"
    local cf="$T/deploy/second-brain/deploy/compose.yml"
    cp "$cf" "$T/cf.bak"
    printf 'include:\n  - path: x.yml\n    env_file: /etc/shadow\n' >>"$cf"
    rc=0
    run "${SHA}" || rc=$?
    check "policy: include in the compose file -> 68" bash -c "[ $rc -eq 68 ] && grep -q 'include/extends' '$T/out'"
    cp "$T/cf.bak" "$cf"
    printf 'x-svc:\n  backend:\n    extends:\n      file: /etc/x.yml\n' >>"$cf"
    rc=0
    run "${SHA}" || rc=$?
    check "policy: extends in the compose file -> 68" [ "$rc" -eq 68 ]
    cp "$T/cf.bak" "$cf"
    mv "$cf" "$T/real-compose.yml"
    ln -s "$T/real-compose.yml" "$cf"
    rc=0
    run "${SHA}" || rc=$?
    check "policy: symlinked compose file -> 68" [ "$rc" -eq 68 ]
    rm "$cf"
    mv "$T/real-compose.yml" "$cf"
    cp "$T/etc/deploy.conf" "$T/conf.bak"
    sed -i 's/^DATA_DIRS=.*/DATA_DIRS=" "/' "$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "conf: blank DATA_DIRS refused (67)" [ "$rc" -eq 67 ]
    cp "$T/conf.bak" "$T/etc/deploy.conf"

    compose_fixture
    : >"$T/compose-fail"
    rc=0
    run "${SHA}" || rc=$?
    check "policy: compose config fails (e.g. include outside) -> 68" [ "$rc" -eq 68 ]
    check "policy: compose stderr never printed" out_lacks 'INCLUDED-FILE-CONTENT'
    check "policy: compose stderr not in the log" bash -c "! grep -rq INCLUDED-FILE-CONTENT '$T/log'"
    rm "$T/compose-fail"
    teardown
}

# T-008's compose shape (encrypted file store): files + inbox on backend, inbox on simplex, secrets/backend
# read-only on backend at /run/sb-secrets, tmpfs for the GPG home, group_add for the inbox group.
t008_fixture() {
    jq --arg dr "$T/data" '
      .services.backend.group_add = ["10010"]
      | .services.backend.tmpfs = ["/run/sb-gnupg:uid=10001,mode=0700,size=16m"]
      | .services.backend.volumes = [
          {type: "bind", source: ($dr + "/files"), target: "/data/files", bind: {create_host_path: false}},
          {type: "bind", source: ($dr + "/inbox"), target: "/data/inbox", bind: {create_host_path: false}},
          {type: "bind", source: ($dr + "/secrets/backend"), target: "/run/sb-secrets", read_only: true, bind: {create_host_path: false}}]
      | .services.simplex.group_add = ["10010"]
      | .services.simplex.volumes += [{type: "bind", source: ($dr + "/inbox"), target: "/inbox", bind: {create_host_path: false}}]
    ' "$T/compose.json" >"$T/c.json" && mv "$T/c.json" "$T/compose.json"
    local me
    me="$(id -u):$(id -g)"
    sed -i "s|^DATA_DIRS=.*|DATA_DIRS=\"postgres:${me}:0700 simplex:${me}:0700 files:${me}:0700 inbox:${me}:2770\"|" "$T/etc/deploy.conf"
    sed -i "s|^BIND_ALLOW=.*|BIND_ALLOW=\"$T/data/secrets/backend\"|" "$T/etc/deploy.conf"
    mkdir -p "$T/data/secrets/backend"
}

test_data_root_only() { # F1
    setup
    local rc=0
    chmod 0775 "$T/data"
    run "${SHA}" || rc=$?
    check "F1: group-writable data root -> 65, 'data root not root-only', nothing started" bash -c \
        "[ $rc -eq 65 ] && grep -q '^step 1 preconditions: FAILED (exit 65) - data root not root-only' '$T/out' && ! grep -q 'compose.* up ' '$T/calls'"
    teardown
}

test_t008_shape() {
    setup
    local rc
    t008_fixture
    rc=0
    run "${SHA}" || rc=$?
    check "T-008 shape: whole deploy passes" [ "$rc" -eq 0 ]
    check "T-008 shape: policy ok" grep -q '^step 3 policy: ok' "$T/out"
    check "T-008 shape: inbox created with the 4-digit mode 2770" [ "$(stat -c %a "$T/data/inbox")" = 2770 ]
    check "T-008 shape: files created 0700" [ "$(stat -c %a "$T/data/files")" = 700 ]
    chmod 0770 "$T/data/inbox"
    rc=0
    run "${SHA}" || rc=$?
    check "T-008 shape: existing inbox gets the setgid mode back (chmod only)" [ "$rc" -eq 0 -a "$(stat -c %a "$T/data/inbox")" = 2770 ]
    check "T-008 shape: still no chown" calls_lack '^chown'

    # nested BIND_ALLOW: only that path and its children, not its parent or a same-prefix sibling
    compose_fixture
    t008_fixture
    jq --arg dr "$T/data" '.services.backend.volumes[2].source = ($dr + "/secrets")' "$T/compose.json" >"$T/c.json" && mv "$T/c.json" "$T/compose.json"
    rc=0
    run "${SHA}" || rc=$?
    check "BIND_ALLOW nested: parent of the allowed path refused (68)" [ "$rc" -eq 68 ]
    compose_fixture
    t008_fixture
    jq --arg dr "$T/data" '.services.backend.volumes[2].source = ($dr + "/secrets/backend-other")' "$T/compose.json" >"$T/c.json" && mv "$T/c.json" "$T/compose.json"
    rc=0
    run "${SHA}" || rc=$?
    check "BIND_ALLOW nested: sibling with the same prefix refused (68)" [ "$rc" -eq 68 ]
    echo 'BIND_ALLOW="'"$T"'/data/secrets/../secrets/backend"' >>"$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "BIND_ALLOW with .. refused at config load (67)" [ "$rc" -eq 67 ]
    teardown

    setup
    t008_fixture
    mkdir -p "$T/elsewhere"
    rmdir "$T/data/secrets/backend"
    ln -s "$T/elsewhere" "$T/data/secrets/backend"
    rc=0
    run "${SHA}" || rc=$?
    check "symlink: BIND_ALLOW path is a symlink -> refused (68)" [ "$rc" -eq 68 ]
    check "symlink: public reason" out_has 'a bind source path contains a symlink'
    check "symlink: nothing started" calls_lack '^docker compose .* up '
    rm "$T/data/secrets/backend"
    mkdir "$T/data/secrets/backend"
    mkdir -p "$T/realtests"
    ln -s "$T/realtests" "$T/deploy/second-brain/tests"
    rc=0
    run "${SHA}" || rc=$?
    check "symlink: merged tests/ symlink -> refused (68)" [ "$rc" -eq 68 ]
    teardown
}

test_data_dirs() {
    setup
    local rc
    rm -rf "$T/data/simplex"
    ln -s "$T/models" "$T/data/simplex"
    rc=0
    run "${SHA}" || rc=$?
    check "data: symlinked data dir (also a bind source) -> refused before anything starts (68)" [ "$rc" -eq 68 ]
    check "data: symlink -> nothing started" calls_lack '^docker compose .* up '
    rm "$T/data/simplex"
    : >"$T/data/simplex"
    rc=0
    run "${SHA}" || rc=$?
    check "data: data dir is a file -> 69" [ "$rc" -eq 69 ]
    rm "$T/data/simplex"
    : >"$T/calls"
    rc=0
    run "${SHA}" || rc=$?
    check "data: missing data dir created" [ "$rc" -eq 0 -a -d "$T/data/simplex" ]
    check "data: created with the config owner" calls_have "^install-owner $(id -u)$"
    check "data: created with the config mode" calls_have "^install -d -m 0700 -- $T/data/simplex$"
    sed -i "s/^DATA_DIRS=.*/DATA_DIRS=\"postgres:47474:47474:0700 simplex:$(id -u):$(id -g):0700\"/" "$T/etc/deploy.conf"
    : >"$T/calls"
    rc=0
    run "${SHA}" || rc=$?
    check "R3: existing dir with another owner -> 69" [ "$rc" -eq 69 ]
    check "R3: no chown at all" calls_lack '^chown'
    check "R3: no install on the existing dir" calls_lack "install .*$T/data/postgres"
    check "R3: mismatch named in the detail part" bash -c "sed '1,/^----- sb-deploy detail -----\$/d' '$T/out' | grep -q 'owner $(id -u) $(id -g), config 47474 47474 (not changed)'"
    check "R3: public part names the dir, not the uids" bash -c "sed '/^----- sb-deploy detail -----\$/q' '$T/out' | grep -q 'data dir postgres has another owner' && ! sed '/^----- sb-deploy detail -----\$/q' '$T/out' | grep -q 47474"
    sed -i "s/^DATA_DIRS=.*/DATA_DIRS=\"postgres:$(id -u):$(id -g):0700 simplex:$(id -u):$(id -g):0700\"/" "$T/etc/deploy.conf"
    chmod 755 "$T/data/postgres"
    rc=0
    run "${SHA}" || rc=$?
    check "data: same owner, other mode -> chmod to the config mode" [ "$rc" -eq 0 -a "$(stat -c %a "$T/data/postgres")" = 700 ]
    teardown
}

test_up_health_tests() {
    setup
    local rc
    echo 1 >"$T/up-rc"
    rc=0
    run "${SHA}" || rc=$?
    check "up: failure -> 70" [ "$rc" -eq 70 ]
    check "up: build output not in the summary" out_lacks 'building backend'
    check "up: last lines of the failing command in the log" bash -c "grep -q 'last 20 lines of the failing command' '$T'/log/*.log"
    check "up: env value redacted in the log" bash -c "! grep -rq '${SECRET}' '$T/log' && grep -rqF 'arg leak [redacted] here' '$T/log'"
    rm "$T/up-rc"
    echo starting >"$T/health"
    sed -i 's/^HEALTH_WAIT=.*/HEALTH_WAIT=0/' "$T/etc/deploy.conf"
    rc=0
    run "${SHA}" || rc=$?
    check "health: backend not healthy in time -> 71" [ "$rc" -eq 71 ]
    check "health: no tests run" calls_lack 'run --build --rm -T backend-test'
    rm "$T/health"
    sed -i 's/^HEALTH_WAIT=.*/HEALTH_WAIT=30/' "$T/etc/deploy.conf"
    echo 1 >"$T/test-rc"
    rc=0
    run "${SHA}" || rc=$?
    check "tests: failure -> 72" [ "$rc" -eq 72 ]
    check "tests: counts in the summary" out_has 'tests: 5 passed 2 skipped'
    rm "$T/test-rc"
    : >"$T/curl-fail"
    rc=0
    run "${SHA}" || rc=$?
    check "checks: /health down -> 73" [ "$rc" -eq 73 ]
    rm "$T/curl-fail"
    teardown
}

test_env_forms() {
    setup
    local rc
    printf 'A_TOKEN=plainsecret1 # comment\nB_SECRET="quotedsec22" # comment\n  export D_PASSWORD=  spacedsec33\nF_KEY=trailsecret5   \n' >>"$T/data/config/.env"
    printf 'value plainsecret1 used\nvalue quotedsec22 used\nvalue spacedsec33 used\nvalue trailsecret5 used\n' >"$T/up-echo"
    rc=0
    run "${SHA}" || rc=$?
    check "redact: run ok" [ "$rc" -eq 0 ]
    check "redact: inline comment, quotes, spaces -> values still redacted in the log" \
        bash -c "! grep -rqE 'plainsecret1|quotedsec22|spacedsec33|trailsecret5' '$T/log'"
    check "redact: the four lines kept, values replaced" [ "$(grep -rh '^value \[redacted\] used$' "$T/log" | wc -l)" -eq 4 ]
    check "redact: no line dropped (old marker gone)" bash -c "! grep -rq 'line removed' '$T/log'"
    teardown
}

# T-014 D-B: the value is replaced, the line stays; only secret-looking or token-like values.
test_redact_values() {
    setup
    local rc
    printf 'POSTGRES_DB=secondbrain\nPOSTGRES_USER=secondbrain\nSECRET_PART=supersecret\nSOME_ID=abcdefghijklmnopqrstuvwx\nTZ_NAME=Europe/Berlin\nSTORE_PATH=/srv/secondbrain/files/originals/xyz\nWS=ws://simplex:5225\n' >>"$T/data/config/.env"
    printf 'Container secondbrain-backend-1  Started\nurl postgresql://secondbrain:%s@postgres/secondbrain\nid abcdefghijklmnopqrstuvwx end\npath /srv/secondbrain/files/originals/xyz tz Europe/Berlin ws://simplex:5225\n' "${SECRET}" >"$T/up-echo"
    rc=0
    run "${SHA}" || rc=$?
    check "redact2: run ok" [ "$rc" -eq 0 ]
    check "redact2: container name with secondbrain stays readable" grep -rqF 'Container secondbrain-backend-1  Started' "$T/log"
    check "redact2: password replaced inside a longer line" grep -rqF 'url postgresql://secondbrain:[redacted]@postgres/secondbrain' "$T/log"
    check "redact2: secret containing another value replaced whole" bash -c "! grep -rqF '[redacted]value' '$T/log' && ! grep -rqF '${SECRET}' '$T/log'"
    check "redact2: 24-char token under a plain key replaced" grep -rqF 'id [redacted] end' "$T/log"
    check "redact2: path, time zone and URL stay readable" \
        grep -rqF 'path /srv/secondbrain/files/originals/xyz tz Europe/Berlin ws://simplex:5225' "$T/log"
    check "redact2: summary readable (project name kept)" out_has "sb-deploy ${SHA:0:12}"
    teardown
}

# T-014 D-A: no terminal reaches a step command; `compose run` gets -T.
test_no_tty() {
    setup
    local rc
    rc=0
    run "${SHA}" || rc=$?
    check "tty: run ok" [ "$rc" -eq 0 ]
    check "tty: compose run gets -T" calls_have '^docker compose .* --profile test run --build --rm -T backend-test$'
    check "tty: compose run sees no terminal on stdin" bash -c "grep -qx 'run-stdin notty' '$T/calls' && ! grep -q 'run-stdin tty' '$T/calls'"
    if command -v script >/dev/null 2>&1; then
        # A real pseudo-terminal on stdin (as when run by hand). The fake `docker run` touches the terminal if it
        # gets one; before the fix this stopped the whole `timeout` group and the run never finished.
        : >"$T/tty-touch"
        : >"$T/calls"
        local inner
        inner="$(declare -f run); T=$(printf %q "$T"); DEPLOY=$(printf %q "${DEPLOY}"); SHA=${SHA}; run \"\$SHA\"; echo \"rc=\$?\" >\"\$T/tty-rc\""
        timeout 60s script -qec "bash -c $(printf %q "$inner")" /dev/null >/dev/null 2>&1 </dev/null
        # on failure the stopped group outlives `script`: kill what is left of this run
        pkill -KILL -f -- "$T/" 2>/dev/null || true
        check "tty: run by hand under a real terminal finishes with result ok" \
            bash -c "grep -qx 'rc=0' '$T/tty-rc' && grep -qx 'result: ok' '$T/out'"
        check "tty: no terminal reached compose run" bash -c "! grep -q 'run-stdin tty' '$T/calls'"
    else
        printf 'skip tty: real terminal test (no script command)\n'
    fi
    teardown
}

test_time_limit_summary() {
    setup
    local rc
    sed -i 's/^TIME_LIMIT=.*/TIME_LIMIT=2/' "$T/etc/deploy.conf"
    echo 5 >"$T/up-sleep"
    rc=0
    run "${SHA}" || rc=$?
    check "R3: time limit inside a step -> 74" [ "$rc" -eq 74 ]
    check "R3: the summary still reaches stdout" bash -c "grep -q '^step 5 up: FAILED (exit 74) - time limit' '$T/out' && grep -q '^result: FAILED (exit 74)' '$T/out'"
    check "R3: separator on stdout" grep -qx -- '----- sb-deploy detail -----' "$T/out"
    check "R3: summary not in the log" bash -c "! grep -rq '^result:' '$T/log'"
    teardown
}

test_checks() {
    setup
    local rc
    printf 'LISTEN 0 4096 0.0.0.0:5432 0.0.0.0:*\n' >>"$T/ss-out"
    rc=0
    run "${SHA}" || rc=$?
    check "R2: unlisted non-loopback listener -> 73" [ "$rc" -eq 73 ]
    check "R2: listener named in the detail part only" bash -c "sed '1,/^----- sb-deploy detail -----\$/d' '$T/out' | grep -q '0.0.0.0:5432' && ! sed '/^----- sb-deploy detail -----\$/q' '$T/out' | grep -q 5432"
    sed -i '/5432/d' "$T/ss-out"
    rc=0
    run "${SHA}" || rc=$?
    check "R2: allowed listeners (sshd) pass" [ "$rc" -eq 0 ]
    printf 'LISTEN 0 4096 127.0.0.1:9999 0.0.0.0:*\n' >>"$T/ss-out"
    rc=0
    run "${SHA}" || rc=$?
    check "R2: new loopback listener -> still ok" [ "$rc" -eq 0 ]
    check "R2: new loopback listener -> warning in the detail part" bash -c "sed '1,/^----- sb-deploy detail -----\$/d' '$T/out' | grep -q 'warning: new loopback listener 127.0.0.1:9999'"
    printf 'LISTEN 0 4096 [::]:8000 [::]:*\n' >>"$T/ss-out"
    rc=0
    run "${SHA}" || rc=$?
    check "R2: IPv6 wildcard listener -> 73" [ "$rc" -eq 73 ]
    sed -i '/\[::\]:8000/d' "$T/ss-out"
    echo "secondbrain-backend-1 secondbrain-simplex-1 secondbrain-ollama-1 " >"$T/net-members"
    rc=0
    run "${SHA}" || rc=$?
    check "network: extra member in chat -> 73" [ "$rc" -eq 73 ]
    echo "secondbrain-backend-1 " >"$T/net-members"
    rc=0
    run "${SHA}" || rc=$?
    check "network: missing member in chat -> 73" [ "$rc" -eq 73 ]
    teardown
}

test_success_output() {
    setup
    local rc i
    for i in $(seq 1 25); do
        : >"$T/log/old${i}.log"
        touch -d "2026-01-01 00:00:$(printf '%02d' "$i")" "$T/log/old${i}.log"
    done
    rc=0
    run "${SHA}" || rc=$?
    check "success: exit 0" [ "$rc" -eq 0 ]
    check "success: result ok" out_has 'result: ok'
    check "success: every step ok" [ "$(public_part | grep -c '^step [1-7] .*: ok')" -eq 7 ]
    check "success: separator present once" [ "$(grep -cx -- '----- sb-deploy detail -----' "$T/out")" -eq 1 ]
    check "success: old -> new sha" out_has "sb-deploy ${SHA:0:12} (previous ${OLDSHA:0:12})"
    check "success: checked out the sha (detached)" calls_have "^git checkout -q --detach --force ${SHA}"
    check "success: health status only" out_has 'health: status=ok'
    check "success: public part has no paths" bash -c "! sed '/^----- sb-deploy detail -----\$/q' '$T/out' | grep -qF '$T'"
    check "success: public part has no ports" bash -c "! sed '/^----- sb-deploy detail -----\$/q' '$T/out' | grep -qE ':(8000|11434|22|53)\\b'"
    check "success: detail part has the listeners" bash -c "sed '1,/^----- sb-deploy detail -----\$/d' '$T/out' | grep -q 'loopback listeners: 127.0.0.1:11434 127.0.0.1:8000 127.0.0.53%lo:53'"
    check "success: no env value in the output" bash -c "! grep -qE '${SECRET}|quotedsecret123' '$T/out'"
    check "success: no env value in the log" bash -c "! grep -rqE '${SECRET}|quotedsecret123' '$T/log'"
    check "success: up -d --build with the env file" calls_have "^docker compose -p secondbrain -f $T/deploy/second-brain/deploy/compose.yml --env-file $T/data/config/.env up -d --build$"
    check "success: test profile run" calls_have '^docker compose .* --profile test run --build --rm -T backend-test$'
    check "success: log rotation keeps ${LOG_KEEP:-20}" [ "$(find "$T/log" -name '*.log' | wc -l)" -eq 20 ]
    check "success: newest log kept" bash -c "ls '$T/log' | grep -q '^${SHA:0:12}-'"
    check "success: oldest logs removed" [ ! -e "$T/log/old1.log" ]
    check "success: temp dir removed" [ -z "$(ls -A "$T/run")" ]
    teardown
}

test_script_text() {
    setup
    local lines
    lines="$(grep -nE 'DC\[@\]|DK\[@\]|\bdc |\bdk |docker ' "${DEPLOY}" | grep -v '^[0-9]*: *#')"
    check "text: docker commands exist" [ -n "$lines" ]
    check "text: no down/prune/kill/stop/rmi/volume/-v in docker commands" \
        bash -c '! grep -Eq "\b(down|prune|kill|stop|rmi|volume)\b| rm |(^| )-v( |$)|--volumes|ollama" <<<"$1"' _ "$lines"
    check "text: no eval" bash -c "! grep -qE '\\beval\\b' '${DEPLOY}'"
    check "text: no chown anywhere" bash -c "! grep -qE '\\bchown\\b' '${DEPLOY}'"
    check "text: compose config output never echoed" bash -c "! grep -nE 'config --format json' '${DEPLOY}' | grep -vE '^[0-9]+: *#' | grep -qvE '\\| policy_violations|\\|\$'"
    teardown
}

test_args
test_conf
test_preconditions
test_checkout
test_policy
test_data_dirs
test_t008_shape
test_data_root_only
test_up_health_tests
test_checks
test_env_forms
test_redact_values
test_no_tty
test_time_limit_summary
test_success_output
test_script_text

printf '\n%d passed, %d failed\n' "${PASS}" "${FAIL}"
[[ ${FAIL} -eq 0 ]]
