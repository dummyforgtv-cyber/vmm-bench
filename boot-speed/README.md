# Agentic MicroVM Boot-Time Benchmark

Compares cold-boot latency, memory footprint, and end-to-end first-tool-call latency across **crosvm**, **Cloud Hypervisor**, and **Firecracker** using an identical guest kernel, Ubuntu 24.04 ext4 rootfs, read-write scratch workspace disk, and `virtio-vsock` control plane.

See [`results/REPORT.md`](results/REPORT.md) for baseline numbers (AMD EPYC 7282, Linux 7.3.10).

## Layout

- `run_boot_bench.py` — Benchmark driver running 5 suites (core agentic boot, coding-agent multi-tool, memory scaling, vCPU scaling, seccomp/sandbox isolation).
- `agent_init.c` — Minimal static C PID 1 daemon booted inside the guest. Mounts `/proc`, `/sys`, `/dev`, `/tmp`, `/workspace`, listens on `virtio-vsock` port `5000`, executes `EXEC <cmd>` tool calls, and reports guest `CLOCK_MONOTONIC` milestones.
- `Containerfile.agent` — Ubuntu 24.04 guest rootfs definition (`python3`, `git`, `ripgrep`, `curl`, `jq`, `bash`, `iproute2`).
- `results/` — Saved baseline report (`REPORT.md`), per-iteration CSV (`boot_bench_raw.csv`), and aggregated JSON (`boot_bench_summary.json`).

## Building Guest Artifacts

All paths below default to subdirectories of `--base` (default: this directory, or `$VMM_BENCH_BASE`).

### 1. Build `agent-init`

```bash
mkdir -p bin images kernel
gcc -O2 -static -Wall -Wextra -o bin/agent-init agent_init.c
```

### 2. Build the Ubuntu 24.04 ext4 Rootfs and Scratch Workspace

```bash
podman build -f Containerfile.agent -t agent-rootfs:latest .
cid=$(podman create agent-rootfs:latest /bin/true)

mkdir -p /tmp/agent-rootfs-tree
podman export "$cid" | tar -C /tmp/agent-rootfs-tree -xf -
podman rm "$cid"

# Install PID 1 daemon (Ubuntu 24.04 symlinks /sbin -> /usr/sbin)
cp bin/agent-init /tmp/agent-rootfs-tree/usr/sbin/agent-init
chmod 0755 /tmp/agent-rootfs-tree/usr/sbin/agent-init

# Optional sample repo used by Suite 2 (coding-agent workload)
mkdir -p /tmp/agent-rootfs-tree/opt/sample-repo
cat <<'EOF' > /tmp/agent-rootfs-tree/opt/sample-repo/app.py
def fib(n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a

if __name__ == "__main__":
    print(f"fib(20)={fib(20)}")
EOF

truncate -s 512M images/agent-rootfs.ext4
mkfs.ext4 -d /tmp/agent-rootfs-tree -F images/agent-rootfs.ext4
rm -rf /tmp/agent-rootfs-tree

# Clean 64 MiB read-write workspace copied before each run
truncate -s 64M images/workspace-clean.ext4
mkfs.ext4 -F images/workspace-clean.ext4
```

### 3. Kernel & VMM Binaries

Place (or point CLI flags / env vars at):
- `kernel/vmlinux-ch-7.2.8` — Uncompressed 64-bit ELF guest kernel with built-in `PVH`, `ACPI`, `VIRTIO_PCI`, `VIRTIO_MMIO`, `VIRTIO_BLK`, `VIRTIO_VSOCK`, `VIRTIO_RNG`, `EXT4` (e.g., from [cloud-hypervisor/linux](https://github.com/cloud-hypervisor/linux)).
- `kernel/bzImage-ch-7.2.8` — Optional compressed `bzImage` for Suite 1 compression comparison.
- `bin/crosvm` (or `--crosvm` / `$CROSVM_BIN`)
- `bin/cloud-hypervisor` (or `--cloud-hypervisor` / `$CLOUD_HYPERVISOR_BIN`)
- `bin/firecracker` (or `--firecracker` / `$FIRECRACKER_BIN`)

### 4. Precompiled crosvm Seccomp BPF Policies (for sandboxed runs)

From a crosvm checkout (x86_64):

```bash
CROSVM_DIR=/path/to/crosvm
mkdir -p seccomp-bpf
for p in "$CROSVM_DIR"/jail/seccomp/x86_64/*.policy; do
    name=$(basename "$p" .policy)
    python3 "$CROSVM_DIR/third_party/minijail/tools/compile_seccomp_policy.py" \
        --arch-json "$CROSVM_DIR/third_party/minijail/tools/constants.json" \
        "$p" "seccomp-bpf/${name}.bpf"
done
```

## Running

```bash
# Run all 5 suites using default paths under ./
python3 run_boot_bench.py

# Or specify custom binary/artifact paths and subset of suites
python3 run_boot_bench.py \
    --crosvm /path/to/crosvm \
    --cloud-hypervisor /path/to/cloud-hypervisor \
    --firecracker /path/to/firecracker \
    --kernel-elf kernel/vmlinux-ch-7.2.8 \
    --suites 1,5
```

Pass `--help` to see all path, suite, and iteration flags.
