# vmm-bench

MicroVM benchmark suites comparing **crosvm**, **Cloud Hypervisor**, and **Firecracker** on Linux/KVM.

## Suites

- [`boot-speed/`](boot-speed/) — Cold-boot latency and first-tool-call benchmarks for agentic microVM workloads (`virtio-vsock`, Ubuntu 24.04 ext4 rootfs, Python/git/ripgrep tool calls, THP/memory/vCPU/seccomp scaling). See [`boot-speed/results/REPORT.md`](boot-speed/results/REPORT.md) for baseline results.
