#!/usr/bin/env bash
# Unlock and mount the encrypted data volume, then start the stack. Run after every reboot.
#
#   sudo scripts/unlock_data_volume.sh
#
# Containers are only started after the mount and the sentinel file have been verified.
# Set COMPOSE_FILE="" to only mount without starting anything.
set -euo pipefail

SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
# shellcheck source=scripts/data_volume_common.sh
source "${SCRIPT_DIR}/data_volume_common.sh"

COMPOSE_FILE="${COMPOSE_FILE-${SCRIPT_DIR}/../deploy/compose.yml}"
ENV_FILE="${ENV_FILE:-${MOUNT_POINT}/config/.env}"

require_root
require_cmds cryptsetup mountpoint fsck.ext4

start_stack() {
    [[ -n ${COMPOSE_FILE} ]] || {
        log "COMPOSE_FILE is empty; not starting containers"
        return 0
    }
    [[ -f ${COMPOSE_FILE} ]] || die "compose file not found: ${COMPOSE_FILE}"
    [[ -f ${ENV_FILE} ]] || die "env file not found: ${ENV_FILE}; not starting containers"
    log "Starting the stack (${COMPOSE_FILE})"
    docker compose -f "${COMPOSE_FILE}" --env-file "${ENV_FILE}" up -d
    docker compose -f "${COMPOSE_FILE}" --env-file "${ENV_FILE}" ps
}

if mountpoint -q "${MOUNT_POINT}"; then
    [[ -f "${MOUNT_POINT}/${SENTINEL}" ]] ||
        die "${MOUNT_POINT} is mounted but the sentinel file is missing; wrong filesystem?"
    log "${MOUNT_POINT} is already mounted"
    start_stack
    exit 0
fi

[[ -f ${CONTAINER_FILE} ]] || die "container file not found: ${CONTAINER_FILE}"
[[ -z "$(ls -A "${MOUNT_POINT}")" ]] ||
    die "${MOUNT_POINT} is not mounted but not empty; something wrote to the bare folder. Investigate first."

opened_here=0
cleanup() {
    local rc=$?
    if ((rc != 0)) && ((opened_here)); then
        mountpoint -q "${MOUNT_POINT}" && umount "${MOUNT_POINT}" || true
        cryptsetup close "${MAPPER_NAME}" || true
    fi
}
trap cleanup EXIT

if mapper_is_open; then
    log "${MAPPER_DEV} is already open"
else
    log "Unlocking ${CONTAINER_FILE}"
    cryptsetup open --type luks2 "${CONTAINER_FILE}" "${MAPPER_NAME}"
    opened_here=1
fi

log "Checking the filesystem"
rc=0
fsck.ext4 -p "${MAPPER_DEV}" || rc=$?
# 0 = clean, 1 = errors corrected; anything else needs a human.
((rc <= 1)) || die "fsck.ext4 returned ${rc}; run 'fsck.ext4 ${MAPPER_DEV}' manually"

log "Mounting at ${MOUNT_POINT}"
mount -o "${MOUNT_OPTS}" "${MAPPER_DEV}" "${MOUNT_POINT}"
[[ -f "${MOUNT_POINT}/${SENTINEL}" ]] || die "sentinel file missing after mount; wrong filesystem?"

trap - EXIT
start_stack
log "Done. ${MOUNT_POINT} is mounted."
