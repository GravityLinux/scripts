# SPDX-License-Identifier: MIT

# The extractor owns the supported-board list. Read the product number from
# the device tree so adding a firmware profile does not also require a shell edit.
get_firmware_machine() {
    compatible=${1:-/proc/device-tree/compatible}
    [ -r "$compatible" ] || return 1
    machine=$(tr '\0' '\n' < "$compatible" |
        sed -n 's/^apple,\(j[0-9][0-9]*[a-z]*\)$/\1/p')
    [ -n "$machine" ] || return 1
    case "$machine" in
        *'
'*) return 1 ;; # Ambiguous product numbers must not select a wrong profile.
    esac
    printf '%s\n' "$machine"
}

get_acoustic_id() {
    dt_root=${1:-/proc/device-tree}
    for rel in \
        chosen/apple,acoustic-id \
        audio/acoustic-id \
        arm-io/mca-switch/acoustic-id \
        arm-io/aop/aop-audio/acoustic-id \
        product/audio/acoustic-id \
        acoustic-id
    do
        p="$dt_root/$rel"
        if [ -r "$p" ] && [ "$(wc -c < "$p")" -eq 4 ]; then
            set -- $(od -An -tu1 "$p")
            if [ "$#" -eq 4 ]; then
                printf '%u\n' "$(( ($1 << 24) | ($2 << 16) | ($3 << 8) | $4 ))"
                return 0
            fi
        fi
    done
    return 1
}

# NOTE: These functions are used in the initramfs, so they must be ash/busybox compatible!

info() {
    quiet=0
    if [ -e /lib/dracut-lib.sh ]; then
        if grep -q "rd.debug" /proc/cmdline; then
            quiet=0
        elif grep -q "quiet" /proc/cmdline; then
            quiet=1
        fi
    fi

    if [ "$quiet" -eq 0 ]; then
        echo "$@" 1>&2
    fi
}

warn() {
    echo "$@" 1>&2
}

get_system_esp_uuid() {
    path="/proc/device-tree/chosen/gravity,efi-system-partition"
    [ -r "$path" ] || return 1
    tr -d '\000' < "$path"
}

mount_sys_esp() {
    set -e
    mountpoint="$1"

    mkdir -p "$mountpoint"
    while grep -q " $mountpoint " /proc/mounts; do
        umount "$mountpoint"
    done

    esp_uuid="$(get_system_esp_uuid 2>/dev/null || true)"
    if [ -e /boot/efi/.builder ] || [ -e /boot/.builder ] || [ -z "$esp_uuid" ]; then
        if [ -e "/boot/efi/graviton" ] || [ -e "/boot/efi/m1n1" ]; then
            bootmnt="/boot/efi"
        elif [ -e "/boot/graviton" ] || [ -e "/boot/m1n1" ]; then
            bootmnt="/boot"
        else
            warn "ESP not found and cannot determine ESP PARTUUID."
            warn "Make sure that your bootloader has the right gravity,efi-system-partition configuration,"
            warn "or that your ESP is mounted at /boot/efi or /boot."
            return 1
        fi
        mount --bind "$bootmnt" "$mountpoint"
        warn "System ESP not identified in device tree, using $bootmnt"
    else
        mount "PARTUUID=$esp_uuid" "$mountpoint"
    fi
    dev="$(grep "$mountpoint" /proc/mounts | cut -d" " -f1)"
    info "Mounted System ESP $dev at $mountpoint"
}

mount_boot_esp() {
    set -e
    mountpoint="$1"

    mkdir -p "$mountpoint"
    while grep -q " $mountpoint " /proc/mounts; do
        umount "$mountpoint"
    done

    if [ -e "/boot/efi/efi/boot" ]; then
        mount --bind "/boot/efi" "$mountpoint"
    elif [ -e "/boot/efi/boot" ]; then
        mount --bind "/boot" "$mountpoint"
    else
        esp_uuid="$(get_system_esp_uuid 2>/dev/null || true)"

        if [ -z "$esp_uuid" ]; then
            echo "Boot ESP not found and cannot determine ESP PARTUUID."
            echo "Make sure your ESP is mounted at /boot/efi or /boot,"
            echo "or that your bootloader has the right gravity,efi-system-partition configuration."
            return 1
        fi

        mount "PARTUUID=$esp_uuid" "$mountpoint"
    fi
    info "Mounted Boot ESP at $mountpoint"
}
