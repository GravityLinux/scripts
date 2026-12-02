#!/bin/sh
# SPDX-License-Identifier: MIT

type getarg > /dev/null 2>&1 || . /lib/dracut-lib.sh

if [ -e /vendorfw ]; then
    info ":: Gravity: Vendor firmware was loaded by the bootloader"
    return 0
fi

if [ ! -e /proc/device-tree/chosen/gravity,efi-system-partition ]; then
    info ":: Gravity: Missing efi-system-partition variable, firmware will not be loaded!"
    return 0
fi

info ":: Gravity: Triggering early load of NVMe and filesystem modules..."
modprobe apple-mailbox 2>/dev/null || true
modprobe nvme-apple 2>/dev/null || true
modprobe vfat 2>/dev/null || true

info ":: Gravity: Waiting for System ESP and unpacking vendor firmware into initramfs..."

VENDORFW="/run/.system-efi/vendorfw/"
mounted=0
for i in $(seq 0 50); do
    if [ "$i" -eq 50 ]; then
        if (
            . /usr/share/gravity-scripts/functions.sh
            mount_sys_esp /run/.system-efi
        ); then
            mounted=1
            break
        fi
    elif (
        . /usr/share/gravity-scripts/functions.sh
        mount_sys_esp /run/.system-efi
    ) >/dev/null 2>&1; then
        mounted=1
        break
    fi
    sleep 0.1
done

if [ "$mounted" -ne 1 ]; then
    warn ":: Gravity: Timed out mounting System ESP for vendor firmware"
    return 1
fi

if [ ! -e "$VENDORFW/firmware.cpio" ]; then
    warn ":: Gravity: Vendor firmware not found in ESP."
    umount /run/.system-efi
    return 1
fi

( cd /; cpio --quiet -i < "$VENDORFW/firmware.cpio" )
info ":: Gravity firmware unpacked successfully"
umount /run/.system-efi
