#!/usr/bin/env bash
# Mount a memory-backed block device that completes every request after the same
# time (Linux null_blk).  The cooler cells of the pilot still read evicted pages
# from a device; only the variance of a real disk is gone.  The data are lost by
# "down" and by a restart of the host, so keep the evidence elsewhere.
set -euo pipefail

usage() {
    printf 'usage: %s up DIRECTORY [SIZE_MIB [LATENCY_US]]\n       %s down DIRECTORY\n' "$0" "$0" >&2
    exit 2
}

name=qib06-steady
config=/sys/kernel/config/nullb/$name
set_attribute() {
    printf '%s\n' "$2" | sudo -n tee "$config/$1" >/dev/null
}
remove_device() {
    sudo -n rmdir "$config"
}
# Print the node of the device, or nothing without power.  Older kernels name it after the index.
device_node() {
    if [[ $(<"$config/power") != 1 ]]; then
        return
    elif [[ -b /dev/$name ]]; then
        printf '/dev/%s\n' "$name"
    else
        printf '/dev/nullb%s\n' "$(<"$config/index")"
    fi
}

action=${1:-}
directory=${2:-}
[[ -n $directory ]] || usage
case "$action" in
    up)
        size=${3:-6144}
        latency=${4:-200}
        [[ $size =~ ^[1-9][0-9]*$ && $latency =~ ^[1-9][0-9]*$ ]] || usage
        if [[ -e $config ]] || mountpoint -q -- "$directory"; then
            printf '%s exists or %s is a mount point already\n' "$config" "$directory" >&2
            exit 1
        fi
        mkdir -p -- "$directory"
        sudo -n modprobe null_blk nr_devices=0
        sudo -n mkdir "$config"
        trap remove_device EXIT
        set_attribute size "$size"
        set_attribute memory_backed 1
        set_attribute blocksize 4096
        # irqmode 2 completes a request with a timer of completion_nsec.
        set_attribute irqmode 2
        set_attribute completion_nsec "$((latency * 1000))"
        set_attribute queue_mode 2
        set_attribute submit_queues "$(nproc)"
        set_attribute power 1
        node=$(device_node)
        sudo -n mkfs.ext4 -q -E nodiscard "$node"
        # A signal during the mount would remove the device below it.
        trap '' HUP INT TERM
        sudo -n mount -o noatime -- "$node" "$directory"
        trap - EXIT HUP INT TERM
        sudo -n chown -- "$(id -u):$(id -g)" "$directory"
        chmod -- 700 "$directory"
        printf '%s on %s, %s MiB, %s us\n' "$node" "$directory" "$size" "$latency"
        ;;
    down)
        if [[ ! -e $config ]]; then
            printf '%s does not exist\n' "$config" >&2
            exit 1
        fi
        node=$(device_node)
        if mountpoint -q -- "$directory"; then
            if [[ -z $node || $(findmnt -n -o SOURCE --mountpoint "$directory") != "$node" ]]; then
                printf '%s is not the mount of %s\n' "$directory" "$config" >&2
                exit 1
            fi
            sudo -n umount -- "$directory"
        fi
        # The kernel would remove the device below a file system in use.  This entry
        # also covers a lazy unmount and other mount namespaces, unlike findmnt.
        if [[ -n $node && -e /sys/fs/ext4/${node##*/} ]]; then
            findmnt -n --source "$node" >&2 || true
            printf '%s is still in use\n' "$node" >&2
            exit 1
        fi
        remove_device
        ;;
    *)
        usage
        ;;
esac
