#!/usr/bin/env bash
# One-time setup of the encrypted data volume and the file-encryption GPG key.
#
#   sudo scripts/setup_data_volume.sh
#
# Creates a LUKS2 container file (no keyfile; passphrase only), formats it as ext4, mounts it,
# creates the directory layout, and generates a GPG key whose keyring lives on the volume.
# Backups (LUKS header + GPG secret key) are written to BACKUP_DIR for moving to offline storage.
#
# Guard: the empty mountpoint is made immutable (chattr +i), so nothing can create files in it
# while the volume is not mounted (e.g. a database container starting on the bare folder).
#
# It never overwrites an existing container file and adds nothing to /etc/crypttab or /etc/fstab.
# Sourcing it (tests) only defines the settings and create_layout; nothing runs.
set -euo pipefail

# shellcheck source=scripts/data_volume_common.sh
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/data_volume_common.sh"

SIZE="${SIZE:-20G}"
KEY_NAME="${KEY_NAME:-Second Brain files}"
FS_LABEL="${FS_LABEL:-secondbrain}"

# Container users. Must match the deploy config's DATA_DIRS (scripts/root/deploy.conf.example) and the images:
PG_UID=999        # postgres user of the pgvector/postgres Debian image (postgres/)
BACKEND_UID=10001 # backend user and group, Dockerfile (files/, inbox/ owner, secrets/backend/)
SIMPLEX_UID=10002 # SimpleX CLI user and group, deploy/simplex/Dockerfile (simplex/)
INBOX_GID=10010   # shared inbox group, group_add of backend and simplex in deploy/compose.yml (inbox/)

# The directory layout under root ($1), for owner $2. The data root itself is root-owned (sb-deploy refuses
# anything else); the app creates files/originals itself, so files/ stays empty.
create_layout() { # root owner
    local r=$1 o=$2
    install -d -o root -g "$o" -m 0750 "$r"
    # The postgres image only chowns PGDATA (a subdirectory), so the bind source itself must be owned by its uid.
    install -d -o "${PG_UID}" -g "${PG_UID}" -m 0700 "$r/postgres"
    install -d -o "${SIMPLEX_UID}" -g "${SIMPLEX_UID}" -m 0700 "$r/simplex"
    install -d -o "${BACKEND_UID}" -g "${BACKEND_UID}" -m 0700 "$r/files"
    install -d -o "${BACKEND_UID}" -g "${INBOX_GID}" -m 2770 "$r/inbox"
    install -d -o "$o" -g "$o" -m 0700 "$r/config" "$r/secrets" "$r/secrets/gnupg" "$r/backups"
    install -d -o "${BACKEND_UID}" -g "${BACKEND_UID}" -m 0700 "$r/secrets/backend"
    # install -m sets the mode without setgid on some systems; set it explicitly
    chmod 2770 "$r/inbox"
}

[[ ${BASH_SOURCE[0]} == "$0" ]] || return 0

require_root
require_owner
require_cmds cryptsetup mkfs.ext4 chattr lsattr mountpoint fallocate blockdev numfmt gpg gpgconf runuser
OWNER_HOME="$(getent passwd "${OWNER}" | cut -d: -f6)"
BACKUP_DIR="${BACKUP_DIR:-${OWNER_HOME}/secondbrain-key-backup-$(date +%Y%m%d)}"
GNUPG_HOME="${MOUNT_POINT}/secrets/gnupg"

# ---------------------------------------------------------------- preflight
log "Preflight checks"
[[ ! -e ${CONTAINER_FILE} ]] || die "${CONTAINER_FILE} already exists; refusing to overwrite"
[[ ! -e ${BACKUP_DIR} ]] || die "${BACKUP_DIR} already exists; move it away or set BACKUP_DIR"
mapper_is_open && die "${MAPPER_DEV} is already open"
if [[ -e ${MOUNT_POINT} ]]; then
    [[ -d ${MOUNT_POINT} ]] || die "${MOUNT_POINT} exists and is not a directory"
    mountpoint -q "${MOUNT_POINT}" && die "${MOUNT_POINT} is already a mountpoint"
    [[ -z "$(ls -A "${MOUNT_POINT}")" ]] || die "${MOUNT_POINT} is not empty; move its contents first"
fi
in_use="$(containers_using_mount)"
[[ -z ${in_use} ]] || die "running containers use ${MOUNT_POINT}: ${in_use//$'\n'/ }"

size_bytes="$(numfmt --from=iec "${SIZE}")"
parent_dir="$(dirname "${CONTAINER_FILE}")"
free_bytes="$(df --output=avail -B1 "${parent_dir}" | tail -n1 | tr -d ' ')"
((free_bytes > size_bytes + 1024 * 1024 * 1024)) ||
    die "not enough free space in ${parent_dir}: need ${SIZE} + 1G"

cat <<EOF

About to:
  - create ${CONTAINER_FILE} (${SIZE}) and format it as LUKS2 + ext4
  - mount it at ${MOUNT_POINT} (owner ${OWNER}); the empty mountpoint becomes immutable
  - create a GPG key "${KEY_NAME}" with keyring ${GNUPG_HOME}
  - write the LUKS header and GPG secret-key backups to ${BACKUP_DIR}

You will be asked for two passphrases: the volume passphrase, then the GPG key passphrase.
EOF
read -r -p "Continue? [y/N] " answer </dev/tty
[[ ${answer} == [yY] ]] || die "aborted"

# --------------------------------------------------------- cleanup on error
opened_here=0
mounted_here=0
cleanup() {
    local rc=$?
    if ((rc != 0)); then
        warn "setup failed (exit ${rc}); cleaning up mount and mapper"
        ((mounted_here)) && umount "${MOUNT_POINT}" || true
        ((opened_here)) && cryptsetup close "${MAPPER_NAME}" || true
        [[ -e ${CONTAINER_FILE} ]] &&
            warn "${CONTAINER_FILE} was left in place; inspect it, then remove it before re-running"
    fi
}
trap cleanup EXIT

# ---------------------------------------------------- container + LUKS2
log "Creating ${CONTAINER_FILE} (${SIZE})"
install -d -m 755 "${parent_dir}"
(umask 077 && fallocate -l "${SIZE}" "${CONTAINER_FILE}")
chown root:root "${CONTAINER_FILE}"
chmod 600 "${CONTAINER_FILE}"

log "Formatting as LUKS2 (choose the volume passphrase; type YES in capitals to confirm)"
cryptsetup luksFormat --type luks2 --pbkdf argon2id --verify-passphrase "${CONTAINER_FILE}"

log "Opening the container"
cryptsetup open --type luks2 "${CONTAINER_FILE}" "${MAPPER_NAME}"
opened_here=1

log "Filling the volume with encrypted zeros (unused space looks random on disk)"
dev_bytes="$(blockdev --getsize64 "${MAPPER_DEV}")"
head -c "${dev_bytes}" /dev/zero |
    dd of="${MAPPER_DEV}" bs=4M iflag=fullblock oflag=direct status=progress
sync

log "Creating ext4 on ${MAPPER_DEV}"
mkfs.ext4 -q -L "${FS_LABEL}" -m 0 "${MAPPER_DEV}"

# ---------------------------------------------------- mountpoint guard + mount
log "Preparing the mountpoint guard"
install -d -m 755 -o root -g root "${MOUNT_POINT}"
chattr +i "${MOUNT_POINT}"

log "Mounting at ${MOUNT_POINT}"
mount -o "${MOUNT_OPTS}" "${MAPPER_DEV}" "${MOUNT_POINT}"
mounted_here=1
rmdir "${MOUNT_POINT}/lost+found" 2>/dev/null || true

# ---------------------------------------------------- directory layout
log "Creating the directory layout"
create_layout "${MOUNT_POINT}" "${OWNER}"
printf 'Encrypted data volume. Created %s.\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"${MOUNT_POINT}/${SENTINEL}"
chown "${OWNER}:${OWNER}" "${MOUNT_POINT}/${SENTINEL}"
chmod 444 "${MOUNT_POINT}/${SENTINEL}"

# ---------------------------------------------------- backups dir + LUKS header
install -d -o "${OWNER}" -g "${OWNER}" -m 700 "${BACKUP_DIR}"
log "Backing up the LUKS header"
cryptsetup luksHeaderBackup "${CONTAINER_FILE}" --header-backup-file "${BACKUP_DIR}/luks-header.img"
chown "${OWNER}:${OWNER}" "${BACKUP_DIR}/luks-header.img"
chmod 600 "${BACKUP_DIR}/luks-header.img"

# ---------------------------------------------------- GPG key
log "Creating the GPG key \"${KEY_NAME}\""
gpg_owner() { runuser -u "${OWNER}" -- gpg --homedir "${GNUPG_HOME}" --batch --quiet "$@"; }

pp=""
pp2=""
while :; do
    read -r -s -p "GPG key passphrase: " pp </dev/tty
    echo
    read -r -s -p "Repeat GPG key passphrase: " pp2 </dev/tty
    echo
    if [[ -z ${pp} ]]; then
        warn "empty passphrase not allowed"
    elif [[ ${pp} != "${pp2}" ]]; then
        warn "passphrases do not match"
    else
        break
    fi
done
unset pp2
# printf is a bash builtin: the passphrase goes through a pipe, never argv, env or a file.
with_pp() { printf '%s\n' "${pp}" | gpg_owner --pinentry-mode loopback --passphrase-fd 0 "$@"; }

with_pp --quick-gen-key "${KEY_NAME}" ed25519 cert never
fpr="$(gpg_owner --with-colons --list-secret-keys "${KEY_NAME}" | awk -F: '/^fpr:/ { print $10; exit }')"
[[ -n ${fpr} ]] || die "could not read the new key fingerprint"
with_pp --quick-add-key "${fpr}" cv25519 encr never

log "Exporting key backups to ${BACKUP_DIR}"
umask 077
with_pp --armor --output "${BACKUP_DIR}/gpg-secret-key.asc" --export-secret-keys "${fpr}"
gpg_owner --armor --output "${BACKUP_DIR}/gpg-public-key.asc" --export "${fpr}"
gpg_owner --export-ownertrust >"${BACKUP_DIR}/gpg-ownertrust.txt"
unset pp
if [[ -f "${GNUPG_HOME}/openpgp-revocs.d/${fpr}.rev" ]]; then
    install -m 600 "${GNUPG_HOME}/openpgp-revocs.d/${fpr}.rev" "${BACKUP_DIR}/gpg-revocation.rev"
fi
chown -R "${OWNER}:${OWNER}" "${BACKUP_DIR}"
chmod 600 "${BACKUP_DIR}"/*
runuser -u "${OWNER}" -- gpgconf --homedir "${GNUPG_HOME}" --kill gpg-agent || true

trap - EXIT

# ---------------------------------------------------- summary
cat <<EOF

Done.
  Volume:      ${CONTAINER_FILE} -> ${MAPPER_DEV} -> ${MOUNT_POINT}
  GPG key:     ${fpr}
  GPG home:    ${GNUPG_HOME}
  Backups:     ${BACKUP_DIR}
                 luks-header.img, gpg-secret-key.asc, gpg-public-key.asc,
                 gpg-ownertrust.txt, gpg-revocation.rev

Next:
  1. Copy ${BACKUP_DIR} to an offline USB stick, verify the copy
     (e.g. compare: cd ${BACKUP_DIR} && sha256sum * ; then the same on the stick),
     then delete the local copy:  rm -r ${BACKUP_DIR}
     (On an SSD, deleting or shredding does not reliably erase the data. That is acceptable
     here: the LUKS header backup and the GPG secret key are useless without their strong
     passphrases.)
  2. Write down both passphrases offline. Without them the volume and files are unreadable,
     and the LUKS and GPG backups are useless.
  3. Put the stack's env file at ${MOUNT_POINT}/config/.env (mode 600).
  4. Backend key material, by hand (the backend gets no certify key and no passphrase): export the
     encryption subkey only into ${MOUNT_POINT}/secrets/backend/gnupg and create a 32-byte
     ${MOUNT_POINT}/secrets/backend/hmac.key, all owned by ${BACKEND_UID}; follow the backend-keyring
     step of your deploy runbook. Then list the data dirs and secrets/backend in the deploy config.
  5. After every reboot: sudo scripts/unlock_data_volume.sh
EOF
