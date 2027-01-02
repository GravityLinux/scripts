#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Best-effort dump of early initramfs kernel logs (and Graviton Stage 2 log via
# phram MTD, when available) to the System ESP so boot failures before
# rootfs/display bringup remain inspectable from macOS.

type getarg > /dev/null 2>&1 || . /lib/dracut-lib.sh

(
    [ -e /proc/device-tree/chosen/gravity,efi-system-partition ] || exit 0
    [ -r /usr/share/gravity-scripts/functions.sh ] || exit 0

    mnt="/run/.system-efi-log"
    cleanup() {
        umount "$mnt" 2>/dev/null || true
    }
    trap cleanup EXIT

    . /usr/share/gravity-scripts/functions.sh
    mount_sys_esp "$mnt" >/dev/null 2>&1 || exit 0

    [ -d "$mnt/EFI" ] || exit 0

    # Leave at least 32 MiB free for ephemeral ESP operations (update-graviton,
    # vendorfw rebuilds, recovery staging).
    avail_kb="$(df -Pk "$mnt" 2>/dev/null | awk 'NR==2 {print $4}')"
    case "$avail_kb" in
        ''|*[!0-9]*) exit 0 ;;
    esac
    [ "$avail_kb" -ge 32768 ] || exit 0

    logdir="$mnt/EFI/gravity/logs"
    mkdir -p "$logdir" 2>/dev/null || exit 0

    modprobe phram 2>/dev/null || true
    for namef in /sys/class/mtd/mtd*/name; do
        [ -r "$namef" ] || continue
        if [ "$(cat "$namef" 2>/dev/null)" = "graviton_stage2.log" ]; then
            dev="/dev/$(basename "$(dirname "$namef")")"
            if [ -r "$dev" ]; then
                tr -d '\000' < "$dev" | tail -c 131072 > "$logdir/stage2.log.tmp" 2>/dev/null || true
                if [ -s "$logdir/stage2.log.tmp" ]; then
                    mv -f "$logdir/stage2.log.tmp" "$logdir/stage2.log" 2>/dev/null || true
                else
                    rm -f "$logdir/stage2.log.tmp" 2>/dev/null || true
                fi
            fi
            break
        fi
    done

    dmesg 2>/dev/null | tail -c 262144 > "$logdir/dmesg-initrd.log.tmp" 2>/dev/null || exit 0
    mv -f "$logdir/dmesg-initrd.log.tmp" "$logdir/dmesg-initrd.log" 2>/dev/null || exit 0
    sync
) >/dev/null 2>&1 || true

return 0 2>/dev/null || exit 0
