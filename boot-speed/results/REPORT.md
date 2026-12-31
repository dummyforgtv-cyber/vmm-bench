# Agentic MicroVM Boot-Time Benchmark: crosvm vs Cloud Hypervisor vs Firecracker

## 1. Environment & Methodology

### Host & VMM Versions
- **Host CPU**: AMD EPYC 7282 (16C/32T, AMD-V / `kvm_amd`), 251 GiB RAM
- **Host Kernel**: Linux 7.3.10-6-omarchy (`THP=madvise`, `nr_hugepages=0`)
- **crosvm**: built in `--release` (`a46a89731`)
- **cloud-hypervisor**: `v55.0-1004-g0b6579e47` (release binary)
- **firecracker**: `v1.19.0` (official release binary)

### Guest Image & Agentic Configuration
Designed to mirror production AI coding/tool-use agent sandboxes (E2B, Modal, Kata/Firecracker microVM sandboxes):
- **Shared Kernel**: Uncompressed 64-bit ELF `vmlinux-ch-7.2.8` (Linux 7.2.8+, 46 MiB, built-in `PVH`, `ACPI`, `VIRTIO_PCI`, `VIRTIO_MMIO`, `VIRTIO_BLK`, `VIRTIO_VSOCK`, `VIRTIO_RNG`, `EXT4`, `OVERLAYFS`) — identical binary booted across all three VMMs (plus `bzImage-ch-7.2.8`, 8.5 MiB, to quantify decompression overhead).
- **Rootfs (`/dev/vda`, read-only)**: 512 MiB Ubuntu 24.04 ext4 image containing `python3` (3.12), `git`, `bash`, `ripgrep`, `curl`, `jq`, `coreutils`, `iproute2`, `ca-certificates`, `/opt/sample-repo`, and a static C PID 1 daemon (`/sbin/agent-init`).
- **Scratch Workspace (`/dev/vdb`, read-write)**: 64 MiB ext4 volume mounted at `/workspace` (reset to a clean copy before every iteration).
- **Control Plane**: `virtio-vsock` port 5000 (`AF_VSOCK` via `/dev/vhost-vsock` for crosvm; hybrid Unix domain socket `CONNECT 5000` for Cloud Hypervisor and Firecracker).
- **Baseline Hardware**: 2 vCPUs, 1024 MiB RAM, `virtio-rng`, `console=ttyS0 quiet loglevel=0`.
- **Measurements** (from host `CLOCK_MONOTONIC` at VMM `execve` + guest `CLOCK_MONOTONIC` inside PID 1):
  - `Pre-Kernel`: `Ready - guest_vsock_ms` (VMM startup, device/jail creation, KVM setup, kernel load, early boot before Linux clock init)
  - `Kernel`: Linux kernel boot to PID 1 `/sbin/agent-init` entry
  - `Agent Ready`: Host wall time until first host->guest `virtio-vsock` connection succeeds
  - `Tool Exec`: Guest-side execution duration of the first agent command
  - `First Tool Done`: End-to-end host wall time from VMM spawn until verified tool output returns over vsock
  - `Full Lifecycle`: Spawn -> vsock RPC -> clean shutdown -> VMM exited

Raw data: [`boot_bench_raw.csv`](boot_bench_raw.csv)  
Summary JSON: [`boot_bench_summary.json`](boot_bench_summary.json)

---

## 2. Suite 1 — Core Agentic Cold-Boot + Python 3.12 Tool Call (2 vCPU, 1 GiB, N=15)

Workload: Host spawns VMM -> connects over `virtio-vsock` -> runs `python3` script importing `json/os/sys/hashlib`, writing `/workspace/result.json`, returning SHA-256 -> clean shutdown.

| Configuration | Pre-Kernel | Kernel | Agent Ready (p95) | Tool Exec | **First Tool Done** | Full Lifecycle | True PSS (1G) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **cloud-hypervisor (default, THP=on)** | **47.2 ms** | 108.2 ms | **160.3 ms** (174.5) | 36.1 ms | **196.8 ms** | **261.7 ms** | 104.3 MiB |
| **crosvm (tuned, no-sandbox)** | 80.5 ms | **91.5 ms** | 177.6 ms (189.2) | **34.7 ms** | **218.9 ms** | 303.2 ms | 112.2 MiB |
| **firecracker (mmio, `--no-api`)** | 63.3 ms | 104.9 ms | 172.2 ms (177.3) | 65.1 ms | **237.3 ms** | 302.0 ms | **95.6 MiB** |
| **firecracker (mmio, REST API)** | 63.6 ms | 105.8 ms | 174.1 ms (181.7) | 63.5 ms | **240.2 ms** | 304.9 ms | ~95.6 MiB |
| **firecracker (pci, `--enable-pci`)** | 64.2 ms | 130.5 ms | 197.2 ms (206.4) | 55.2 ms | **254.9 ms** | 319.4 ms | ~94.5 MiB |
| **crosvm (tuned, sandboxed BPF)** | 112.4 ms | 98.8 ms | 215.1 ms (225.6) | 35.5 ms | **260.1 ms** | 367.6 ms | 113.2 MiB |
| **cloud-hypervisor (`thp=off`)** | 68.1 ms | 138.9 ms | 213.5 ms (223.1) | 54.9 ms | **270.4 ms** | 363.2 ms | ~103 MiB |
| **crosvm (`bzImage`, tuned)** | 186.7 ms | 89.9 ms | 282.3 ms (285.1) | 33.0 ms | **319.0 ms** | 402.8 ms | ~136 MiB |
| **crosvm (default, no-sandbox, no THP)** | 99.6 ms | 187.2 ms | 290.2 ms (301.8) | 66.2 ms | **356.9 ms** | 478.9 ms | ~107 MiB |
| **crosvm (trimmed, no-sandbox, no THP)** | 115.3 ms | 161.2 ms | 281.4 ms (291.7) | 77.7 ms | **357.1 ms** | 477.2 ms | ~111 MiB |

*Note: `crosvm (tuned)` uses `--hugepages --break-linux-pci-config-io --no-balloon --no-usb --no-i8042 --no-rtc --no-smt`. `crosvm (sandboxed)` runs 9 minijail processes with precompiled `.bpf` seccomp policies; true host memory (`Pss` from `smaps_rollup`) is 113.2 MiB (+1.0 MiB over single-process crosvm).*

---

## 3. Suite 2 — Coding-Agent Multi-Tool Workload (`cp` + `git init/add` + `rg` + `python3`, 2 vCPU, 1 GiB, N=10)

| Configuration | Pre-Kernel | Kernel | Agent Ready (p95) | Tool Exec | **First Tool Done** | Full Lifecycle |
|---|---:|---:|---:|---:|---:|---:|
| **cloud-hypervisor** | **42.5 ms** | 101.2 ms | **150.9 ms** (171.5) | **41.7 ms** | **196.2 ms** | **261.2 ms** |
| **crosvm (tuned, no-sandbox)** | 81.7 ms | **92.5 ms** | 178.8 ms (187.9) | 46.7 ms | **226.4 ms** | 293.9 ms |
| **firecracker (mmio)** | 62.6 ms | 102.4 ms | 168.3 ms (183.4) | 70.3 ms | **242.0 ms** | 306.7 ms |
| **crosvm (tuned, sandboxed BPF)** | 111.6 ms | 99.8 ms | 215.3 ms (228.0) | 45.9 ms | **263.3 ms** | 379.4 ms |

---

## 4. Suite 3 — Memory Scaling (256 MiB / 1024 MiB / 4096 MiB @ 2 vCPU, N=10)

Medians for **Agent Ready / First Tool Done (ms)**:

| VMM | 256 MiB | 1024 MiB | 4096 MiB | Δ (256M → 4096M) |
|---|---:|---:|---:|---:|
| **cloud-hypervisor (THP=on)** | 146.3 / **183.5** | 147.8 / **186.5** | 177.5 / **215.0** | **+31.2 / +31.5 ms** |
| **crosvm (tuned, no-sandbox)** | 169.3 / **214.7** | 179.9 / **215.4** | 203.7 / **255.5** | **+34.4 / +40.8 ms** |
| **crosvm (tuned, sandboxed BPF)** | 213.8 / **261.4** | 221.4 / **258.7** | 247.1 / **290.3** | **+33.3 / +28.9 ms** |
| **firecracker (mmio, no THP)** | 152.9 / **212.3** | 172.7 / **242.8** | 310.0 / **384.9** | **+157.1 / +172.6 ms** |
| **crosvm (trimmed, no THP)** | 262.2 / **327.5** | 287.8 / **357.5** | 446.2 / **528.0** | **+184.0 / +200.5 ms** |

---

## 5. Suite 4 — vCPU Scaling (1 / 2 / 4 vCPUs @ 1024 MiB, N=10)

Medians for **Agent Ready / First Tool Done (ms)**:

| VMM | 1 vCPU | 2 vCPUs | 4 vCPUs | Δ (1 → 4 vCPU) |
|---|---:|---:|---:|---:|
| **cloud-hypervisor** | 138.7 / **172.6** | 152.4 / **194.7** | 175.3 / **220.0** | +36.6 / +47.4 ms |
| **crosvm (tuned, no-sandbox)** | 151.9 / **183.9** | 179.2 / **223.9** | 227.8 / **283.2** | +75.9 / +99.3 ms |
| **firecracker (mmio)** | 154.5 / **215.8** | 173.5 / **237.9** | 188.4 / **274.3** | +33.9 / +58.5 ms |
| **crosvm (tuned, sandboxed BPF)** | 190.2 / **223.2** | 214.7 / **263.0** | 269.6 / **317.7** | +79.4 / +94.5 ms |

---

## 6. Suite 5 — Seccomp & Sandboxing Overhead (2 vCPU, 1 GiB, N=10)

| Configuration | Pre-Kernel | Agent Ready | First Tool Done | Overhead vs Unsandboxed |
|---|---:|---:|---:|---:|
| **cloud-hypervisor (seccomp OFF → ON)** | 40.6 → 41.9 ms | 140.5 → 148.9 ms | 178.0 → 187.6 ms | **+8.4 ms** ready / +9.6 ms tool |
| **firecracker (seccomp OFF → ON)** | 62.6 → 65.1 ms | 172.1 → 174.4 ms | 239.8 → 246.1 ms | **+2.3 ms** ready / +6.3 ms tool |
| **crosvm tuned (no-sandbox → multiprocess BPF)** | 82.3 → 113.1 ms | 176.5 → 219.9 ms | 217.6 → 263.9 ms | **+43.4 ms** ready / +46.3 ms tool |

---

## 7. Key Engineering Takeaways

1. **THP (`MADV_HUGEPAGE`) is the single biggest hidden variable in agentic cold-boot latency.**
   - On standard Linux (`THP=madvise`), Cloud Hypervisor enables `MADV_HUGEPAGE` by default (`thp=on`), whereas crosvm requires `--hugepages` and Firecracker only supports explicit pre-allocated `hugetlbfs` (`huge_pages: "2M"`).
   - Passing `--hugepages` + `--break-linux-pci-config-io` cut crosvm's 1 GiB cold-boot + Python tool time by **-138 ms (-39%: 357 ms → 219 ms)** and 4 GiB time by **-273 ms (-52%: 528 ms → 256 ms)**, putting single-process crosvm **ahead of Firecracker** at 1 GiB (`219 ms` vs `237 ms`) and **129 ms ahead of Firecracker** at 4 GiB (`256 ms` vs `385 ms`).
   - Even during the first Python/git tool call (`Tool Exec`), THP cuts guest page-fault latency nearly in half (`~35 ms` on CH & tuned crosvm vs `~65–70 ms` on Firecracker).

2. **Where the remaining ~33 ms pre-kernel gap in crosvm lives (vs Cloud Hypervisor).**
   - Guest kernel boot (`Kernel`) on tuned crosvm (`91.5 ms`) is actually **faster** than both Cloud Hypervisor (`108.2 ms`) and Firecracker (`104.9 ms`).
   - The gap is almost entirely in **Pre-Kernel VMM setup**: `42–47 ms` (Cloud Hypervisor) vs `63 ms` (Firecracker) vs `80 ms` (crosvm single-process) vs `112 ms` (crosvm multi-process sandboxed).
   - Inside crosvm's `80 ms` pre-kernel budget: ~7.5 ms process init, ~22 ms ELF kernel load into guest RAM, and ~50 ms KVM/vCPU/PCI/device setup + early non-PVH boot before Linux `CLOCK_MONOTONIC` starts. At 4 vCPUs, crosvm's pre-kernel time also rises more (`69.6 → 114.2 ms`, +45 ms) than CH (`50.5 → 44.8 ms`) or Firecracker (`65.2 → 62.7 ms`), pointing to per-vCPU setup serialization.

3. **Security architecture trade-off.**
   - Firecracker and Cloud Hypervisor run single-process with per-thread seccomp (`+2–9 ms` overhead).
   - crosvm's default defense-in-depth spawns **9 isolated minijail processes** with per-device BPF seccomp policies, adding **~31 ms pre-kernel / ~43 ms total** to boot and only **+1.0 MiB true PSS** (`113.2 MiB` vs `112.2 MiB`).

4. **Uncompressed `vmlinux` ELF matters hugely.**
   - Booting compressed `bzImage` on crosvm added **+105 ms** of pure decompression time (`186.7 ms` vs `80.5 ms` pre-kernel).

5. **Firecracker MMIO vs PCI & REST API.**
   - Firecracker's `--enable-pci` added **+25 ms** of guest PCI enumeration (`104.9 → 130.5 ms` kernel), partially offset by faster virtio-pci I/O during tool execution (`65.1 → 55.2 ms`).
   - Configuring Firecracker over its REST API socket added only **~2–3 ms** over `--no-api --config-file`.
