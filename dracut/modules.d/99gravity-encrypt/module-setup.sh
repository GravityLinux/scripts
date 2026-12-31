#!/bin/bash

check() {
    require_binaries cryptsetup blkid udevadm || return 1
    return 0
}

depends() {
    echo crypt
    return 0
}

install() {
    inst_multiple cryptsetup blkid udevadm modprobe grep sed awk
    inst_hook pre-mount 20 "$moddir/gravity-encrypt-premount.sh"
}
