# shellcheck shell=bash
# Shared settings and helpers for the data-volume scripts. Sourced, not executed.
# Override any setting through the environment, e.g. `sudo SIZE=30G scripts/setup_data_volume.sh`
# (sudo may drop variables; use `sudo VAR=value script` as shown).

CONTAINER_FILE="${CONTAINER_FILE:-/srv/secondbrain.luks}"
MOUNT_POINT="${MOUNT_POINT:-/srv/secondbrain}"
MAPPER_NAME="${MAPPER_NAME:-secondbrain}"
MOUNT_OPTS="${MOUNT_OPTS:-noatime,nodev,nosuid}"
SENTINEL="${SENTINEL:-.secondbrain-volume}"
OWNER="${OWNER:-${SUDO_USER:-}}"

MAPPER_DEV="/dev/mapper/${MAPPER_NAME}"

log() { printf '==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

require_root() {
    [[ ${EUID} -eq 0 ]] || die "run with sudo"
}

require_owner() {
    [[ -n ${OWNER} ]] || die "OWNER is empty; run via sudo or set OWNER=<user>"
    id -u "${OWNER}" >/dev/null 2>&1 || die "user '${OWNER}' does not exist"
    [[ ${OWNER} != root ]] || die "OWNER must not be root"
}

require_cmds() {
    local c
    for c in "$@"; do
        command -v "$c" >/dev/null 2>&1 || die "missing command: $c"
    done
}

mapper_is_open() { [[ -e ${MAPPER_DEV} ]]; }

# Names of running containers that have a mount whose host source is inside MOUNT_POINT.
containers_using_mount() {
    command -v docker >/dev/null 2>&1 || return 0
    local ids
    ids="$(docker ps -q)" || return 0
    [[ -n ${ids} ]] || return 0
    # shellcheck disable=SC2086 # word splitting of container ids is intended
    docker inspect --format '{{.Name}}{{range .Mounts}} {{.Source}}{{end}}' ${ids} |
        awk -v mp="${MOUNT_POINT}" '{
            for (i = 2; i <= NF; i++)
                if ($i == mp || index($i, mp "/") == 1) { sub(/^\//, "", $1); print $1; break }
        }'
}
