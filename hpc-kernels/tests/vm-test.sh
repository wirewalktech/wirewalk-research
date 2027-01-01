#!/bin/sh
# Build the modules for each test kernel, boot that kernel in QEMU with a
# small initramfs, and run tests/guest-init.sh inside it.
#
#   tests/vm-test.sh [KVER ...]        default: every kernel in /lib/modules
#                                      that has a build tree and a vmlinuz
#
# Environment:
#   VMLINUZ_DIR   where vmlinuz-<KVER> lives (default /boot; falls back to
#                 /lib/modules/<KVER>/vmlinuz, the RHEL layout)
#   KDIR, MODROOT for a kernel unpacked from packages and not installed:
#                 its build tree, and the directory that holds its lib/modules
#   WORK          scratch directory (default /tmp/wwhpc-vm)
#   MEM, TIMEOUT  VM memory in MB (1024) and time limit in seconds (900);
#                 a kernel built with KASAN and lockdep wants more of both
#
# Needs: qemu-system-x86_64, a static busybox, cpio, mke2fs, gcc with static
# libc, and the kernel build tree for each KVER. No root, no KVM required
# (KVM is used when /dev/kvm is writable).
set -eu
SRC=$(cd "$(dirname "$0")/.." && pwd)
VMLINUZ_DIR=${VMLINUZ_DIR:-/boot}
WORK=${WORK:-/tmp/wwhpc-vm}
BUSYBOX=${BUSYBOX:-$(command -v busybox)}

if [ $# -eq 0 ]; then
	for d in /lib/modules/*/build; do
		k=$(basename "$(dirname "$d")")
		[ -e "$VMLINUZ_DIR/vmlinuz-$k" ] || [ -e "/lib/modules/$k/vmlinuz" ] || continue
		set -- "$@" "$k"
	done
fi
[ $# -gt 0 ] || { echo "no test kernels found" >&2; exit 1; }

accel=tcg
[ -w /dev/kvm ] && accel=kvm
rc=0
for KVER in "$@"; do
	W=$WORK/$KVER
	rm -rf "$W"; mkdir -p "$W/src" "$W/root/bin" "$W/root/ww/bin" "$W/root/ww/mod"
	( cd "$SRC" && tar cf - --exclude='*.ko' --exclude='*.o' . ) | ( cd "$W/src" && tar xf - )
	echo "== $KVER: build"
	make -s -C "$W/src" KVER="$KVER" ${KDIR:+KDIR="$KDIR"} >"$W/build.log" 2>&1 &&
	make -s -C "$W/src" KVER="$KVER" ${KDIR:+KDIR="$KDIR"} test-module >>"$W/build.log" 2>&1 ||
		{ cat "$W/build.log"; echo "== $KVER: BUILD FAILED"; rc=1; continue; }
	cp "$W"/src/wwpcache/wwpcache.ko "$W"/src/wwhung/wwhung.ko \
	   "$W"/src/tests/wwtest_block/wwtest_block.ko "$W/root/ww/mod/"
	cp "$SRC"/bin/wwpcache "$SRC"/bin/wwhung "$W/root/ww/bin/"
	gcc -static -O1 -o "$W/root/ww/bin/vforkwait" "$SRC/tests/vforkwait.c"
	cp "$BUSYBOX" "$W/root/bin/busybox"
	# Kernels that ship the disk driver or ext4 as modules (RHEL family):
	# put those in the initramfs, uncompressed, in load order.
	mkdir -p "$W/root/ww/kmod"; n=0
	for m in virtio_blk ext4; do
		modprobe ${MODROOT:+-d "$MODROOT"} -S "$KVER" --show-depends $m 2>/dev/null
	done |
	awk '$1 == "insmod" { print $2 }' | while read -r ko; do
		n=$((n + 1)); out="$W/root/ww/kmod/$(printf %02d $n)-$(basename "${ko%%.ko*}").ko"
		case $ko in
		*.xz)  xz -dc "$ko" >"$out" ;;
		*.zst) zstd -dcq "$ko" >"$out" ;;
		*.gz)  gzip -dc "$ko" >"$out" ;;
		*)     cp "$ko" "$out" ;;
		esac
	done
	KERNEL=$VMLINUZ_DIR/vmlinuz-$KVER
	[ -e "$KERNEL" ] || KERNEL=${MODROOT:-}/lib/modules/$KVER/vmlinuz
	cp "$SRC/tests/guest-init.sh" "$W/root/init"; chmod +x "$W/root/init"
	( cd "$W/root" && find . | cpio -o -H newc 2>/dev/null | gzip -1 ) >"$W/initramfs.gz"
	rm -f "$W/disk.img"; truncate -s 128M "$W/disk.img"
	mke2fs -q -t ext4 -F "$W/disk.img"

	echo "== $KVER: boot ($accel)"
	timeout "${TIMEOUT:-900}" qemu-system-x86_64 -accel $accel -m "${MEM:-1024}" -smp 2 -nographic -no-reboot \
		-kernel "$KERNEL" -initrd "$W/initramfs.gz" \
		-drive file="$W/disk.img",format=raw,if=virtio \
		-append "console=ttyS0 panic=-1 loglevel=4" >"$W/console.log" 2>&1 </dev/null || true
	tr -d '\r' <"$W/console.log" | sed -n '/=== kernel [0-9]/,$p' | grep -v 'reboot: Power down'
	grep -q "WWTEST PASS" "$W/console.log" || { echo "== $KVER: FAILED (log: $W/console.log)"; rc=1; }
done
exit $rc
