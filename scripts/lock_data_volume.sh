#!/usr/bin/env bash
# Stop containers that use the encrypted data volume, unmount it and close the LUKS mapping.
#
#   sudo scripts/lock_data_volume.sh
#
# Containers stopped with `docker stop` are not restarted at boot (restart: unless-stopped).
# Containers outside the volume (e.g. Ollama) are left running.
set -euo pipefail

# shellcheck source=scripts/data_volume_common.sh
source "$(dirname "$(readlink -f "$0")")/data_volume_common.sh"

require_root
require_cmds cryptsetup mountpoint lsattr

if mountpoint -q "${MOUNT_POINT}"; then
    in_use="$(containers_using_mount)"
    if [[ -n ${in_use} ]]; then
        log "Stopping containers that use ${MOUNT_POINT}:"
        printf '      %s\n' "${in_use//$'\n'/$'\n'      }"
        # shellcheck disable=SC2086 # one container name per word
        docker stop ${in_use} >/dev/null
    fi

    log "Unmounting ${MOUNT_POINT}"
    sync
    if ! umount "${MOUNT_POINT}"; then
        warn "${MOUNT_POINT} is busy; processes using it:"
        fuser -vm "${MOUNT_POINT}" || true
        die "stop these processes and run the script again (nothing was forced)"
    fi
else
    log "${MOUNT_POINT} is not mounted"
fi

if mapper_is_open; then
    log "Closing ${MAPPER_DEV}"
    cryptsetup close "${MAPPER_NAME}"
fi

# Verify the guard on the bare mountpoint.
[[ -z "$(ls -A "${MOUNT_POINT}")" ]] || warn "${MOUNT_POINT} is not empty while unmounted"
lsattr -d "${MOUNT_POINT}" | awk '{ exit ($1 ~ /i/) ? 0 : 1 }' ||
    warn "${MOUNT_POINT} is not immutable; fix with: sudo chattr +i ${MOUNT_POINT}"
log "Done. Volume is locked."
