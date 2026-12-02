#!/bin/bash
# Prepare a DeepVariant -gpu rootfs for GPU fine-tuning in an unprivileged container (run as root).
#
#   python3 scripts/deepvariant/pull_image.py /opt/dv-root-gpu 1.10.0-gpu
#   sudo bash scripts/deepvariant/gpu_rootfs_prep.sh /opt/dv-root-gpu
#   python3 scripts/finetune_dv.py train --gpu --dv-root /opt/dv-root-gpu --examples-from /opt/dv-root ...
#
# Training only. make_examples, call_variants and every scoring step must keep using the pinned CPU image,
# or your benchmark numbers will not match the validators'.
#
# Does what nvidia-container-runtime would do, without mounts: the /dev,/proc,/sys prep from
# run_bench.sh, the GPU device nodes, a /proc/driver/nvidia snapshot, the host driver's userspace libraries
# (exact running version), and noprocname.c (libcuda cannot start with a static /proc otherwise).
# Re-run after a host driver update or a re-pull.
set -euo pipefail
R=$(readlink -f "${1:-/opt/dv-root-gpu}")
HERE=$(cd "$(dirname "$0")" && pwd)
DRV=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1)
[ -x "$R/opt/deepvariant/bin/run_deepvariant" ] || { echo "no DeepVariant rootfs at $R" >&2; exit 1; }
[ -d "$R/usr/local/cuda" ] || { echo "$R is not a -gpu image (no /usr/local/cuda)" >&2; exit 1; }

# 1. same prep as the CPU rootfs (scripts/deepvariant/run_bench.sh)
mkdir -p "$R/dev/shm" "$R/proc/self/fd" "$R/proc/sys/vm" "$R/sys/devices/system/cpu" "$R/tmp" "$R/svs/tasks"
chmod 1777 "$R/dev/shm" "$R/tmp"
for d in null:3 zero:5 random:8 urandom:9; do
  [ -e "$R/dev/${d%%:*}" ] || mknod -m 666 "$R/dev/${d%%:*}" c 1 "${d##*:}"
done
for f in cpuinfo meminfo stat loadavg uptime version sys/vm/mmap_min_addr; do cat "/proc/$f" > "$R/proc/$f"; done
cat /proc/self/status > "$R/proc/self/status"; : > "$R/proc/self/maps"
printf 'python3\0' > "$R/proc/self/cmdline"; ln -sfn /usr/bin/python3.10 "$R/proc/self/exe"
for f in possible online present; do cat "/sys/devices/system/cpu/$f" > "$R/sys/devices/system/cpu/$f"; done

# 2. GPU device nodes (same major/minor as the container's own)
for n in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-uvm-tools /dev/nvidia-modeset /dev/nvidia[0-9]*; do
  [ -e "$n" ] && { rm -f "$R$n"; cp -a "$n" "$R$n"; }
done

# 3. /proc/driver/nvidia snapshot
( cd /proc/driver/nvidia && find . -type f ) | while read -r f; do
  mkdir -p "$R/proc/driver/nvidia/$(dirname "$f")"
  cat "/proc/driver/nvidia/$f" > "$R/proc/driver/nvidia/$f" 2>/dev/null || true
done

# 4. host driver userspace libraries, matching the running kernel module. The image's own
#    /usr/local/cuda/compat libcuda is not on the loader path and must stay off it.
L="$R/usr/local/nvidia/lib64"; mkdir -p "$L"
for lib in libcuda libnvidia-ptxjitcompiler libnvidia-ml libnvidia-nvvm libnvidia-gpucomp; do
  src="/usr/lib/x86_64-linux-gnu/$lib.so.$DRV"
  [ -e "$src" ] || { echo "missing $src" >&2; exit 1; }
  cp -f "$src" "$L/"
done
ln -sfn "libcuda.so.$DRV" "$L/libcuda.so.1"; ln -sfn libcuda.so.1 "$L/libcuda.so"
ln -sfn "libnvidia-ptxjitcompiler.so.$DRV" "$L/libnvidia-ptxjitcompiler.so.1"
ln -sfn "libnvidia-ml.so.$DRV" "$L/libnvidia-ml.so.1"
ln -sfn "libnvidia-nvvm.so.$DRV" "$L/libnvidia-nvvm.so.4"
[ -x /usr/bin/nvidia-smi ] && cp -f /usr/bin/nvidia-smi "$R/usr/local/bin/nvidia-smi"
chroot "$R" /sbin/ldconfig

# 5. the /proc shim, built with the image's own compiler so it matches its glibc
cp "$HERE/noprocname.c" "$R/tmp/noprocname.c"
chroot "$R" /usr/bin/env -i PATH=/usr/bin:/bin gcc -shared -fPIC -O2 -Wall \
  -o /usr/local/lib/libnoprocname.so /tmp/noprocname.c -ldl
rm -f "$R/tmp/noprocname.c"

# 6. check: TensorFlow must see the GPU
chroot "$R" /usr/bin/env -i HOME=/tmp PATH=/usr/local/bin:/usr/bin:/bin TF_CPP_MIN_LOG_LEVEL=3 \
  TF_USE_LEGACY_KERAS=1 LD_PRELOAD=/usr/local/lib/libnoprocname.so \
  python3 -c "import tensorflow as tf, sys; g = tf.config.list_physical_devices('GPU'); print('GPUs:', g); sys.exit(0 if g else 1)" \
  2>/dev/null | tail -1
echo "GPU_ROOTFS_READY driver $DRV"
