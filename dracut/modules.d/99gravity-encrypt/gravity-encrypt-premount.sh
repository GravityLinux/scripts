#!/bin/sh
# Opt-in first-boot in-place LUKS2 encryption of the Gravity Linux root partition.
# Triggered exclusively by kernel parameter: gravity.encrypt=1 (with console=tty0 quiet).

type getarg >/dev/null 2>&1 || . /lib/dracut-lib.sh

if ! getargbool 0 gravity.encrypt; then
    return 0 2>/dev/null || exit 0
fi

resolve_root_dev() {
    raw_root="$(getarg root=)"
    case "$raw_root" in
        UUID=*)
            uuid="${raw_root#UUID=}"
            blkid -U "$uuid" 2>/dev/null || readlink -f "/dev/disk/by-uuid/${uuid}" 2>/dev/null
            ;;
        PARTUUID=*)
            puuid="${raw_root#PARTUUID=}"
            readlink -f "/dev/disk/by-partuuid/${puuid}" 2>/dev/null
            ;;
        /dev/*)
            readlink -f "$raw_root" 2>/dev/null
            ;;
        *)
            return 1
            ;;
    esac
}

ROOT_DEV="$(resolve_root_dev || true)"
if [ -z "$ROOT_DEV" ] || [ ! -b "$ROOT_DEV" ]; then
    warn "gravity-encrypt: could not resolve root block device; skipping."
    return 0 2>/dev/null || exit 0
fi

if grep -q "^${ROOT_DEV} " /proc/mounts 2>/dev/null; then
    warn "gravity-encrypt: ${ROOT_DEV} is already mounted; refusing to encrypt."
    return 0 2>/dev/null || exit 0
fi

FSTYPE="$(blkid -s TYPE -o value "$ROOT_DEV" 2>/dev/null || true)"
if [ "$FSTYPE" = "crypto_LUKS" ]; then
    info "gravity-encrypt: ${ROOT_DEV} is already crypto_LUKS; skipping."
    return 0 2>/dev/null || exit 0
fi

case "$FSTYPE" in
    btrfs|ext4)
        ;;
    *)
        warn "gravity-encrypt: unexpected filesystem '${FSTYPE}' on ${ROOT_DEV}; refusing."
        return 0 2>/dev/null || exit 0
        ;;
esac

modprobe dm_crypt 2>/dev/null || true

{
    echo ""
    echo "================================================================"
    echo " Gravity Linux First-Boot LUKS2 Disk Encryption"
    echo " Target partition: ${ROOT_DEV} (${FSTYPE})"
    echo "================================================================"
    echo "Confirm with YES and enter a new LUKS2 passphrase."
    echo "Do not power off until encryption reaches 100%."
    echo ""
} >/dev/console

# Fedora's cryptsetup is built with PWQUALITY, whose cracklib dictionary is absent
# inside initramfs ("error loading dictionary"); pass --force-password here.
if ! cryptsetup reencrypt --encrypt --type luks2 --reduce-device-size 32M --force-password "$ROOT_DEV" </dev/console >/dev/console 2>&1; then
    warn "gravity-encrypt: cryptsetup reencrypt failed on ${ROOT_DEV}."
    return 1 2>/dev/null || exit 1
fi

LUKS_UUID="$(cryptsetup luksUUID "$ROOT_DEV" 2>/dev/null || true)"
if [ -z "$LUKS_UUID" ]; then
    warn "gravity-encrypt: failed to read LUKS UUID from ${ROOT_DEV}."
    return 1 2>/dev/null || exit 1
fi

MAPPER_NAME="luks-${LUKS_UUID}"
echo "Unlocking ${ROOT_DEV} as ${MAPPER_NAME} to complete first-boot setup..." >/dev/console
until cryptsetup open --allow-discards "$ROOT_DEV" "$MAPPER_NAME" </dev/console >/dev/console 2>&1; do
    echo "Passphrase failed; please try again." >/dev/console
done

udevadm trigger --settle 2>/dev/null || true
