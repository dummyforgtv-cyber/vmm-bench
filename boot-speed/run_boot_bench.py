#!/usr/bin/env python3
"""Boot-time speed benchmark comparing crosvm, cloud-hypervisor, and firecracker
for agentic microVM workloads.
"""

import argparse
import csv
import http.client
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_BASE = Path(os.environ.get("VMM_BENCH_BASE", Path(__file__).resolve().parent))


def resolve_bin(env_var: str, fallback: Path, binary_name: str) -> Path:
    if env_val := os.environ.get(env_var):
        return Path(env_val)
    if fallback.exists():
        return fallback
    if which := shutil.which(binary_name):
        return Path(which)
    return fallback


BASE = DEFAULT_BASE
BIN_CROSVM = resolve_bin("CROSVM_BIN", BASE / "bin/crosvm", "crosvm")
BIN_FC = resolve_bin("FIRECRACKER_BIN", BASE / "bin/firecracker", "firecracker")
BIN_CH = resolve_bin("CLOUD_HYPERVISOR_BIN", BASE / "bin/cloud-hypervisor", "cloud-hypervisor")

KERNEL_ELF = BASE / "kernel/vmlinux-ch-7.2.8"
KERNEL_BZ = BASE / "kernel/bzImage-ch-7.2.8"
ROOTFS = BASE / "images/agent-rootfs.ext4"
WORKSPACE_CLEAN = BASE / "images/workspace-clean.ext4"
WORKSPACE = BASE / "images/workspace.ext4"
SECCOMP_BPF = BASE / "seccomp-bpf"
PIVOT_ROOT = Path("/tmp/crosvm-empty")
RESULTS_DIR = BASE / "results"

# Realistic Python agent tool-call executed over virtio-vsock right after boot
PY_TOOL_CMD = (
    "EXEC python3 -c 'import json, os, sys, hashlib; "
    "p=\"/workspace/result.json\"; "
    "d={\"py\": list(sys.version_info[:3]), \"pid\": os.getpid(), \"cpus\": os.cpu_count()}; "
    "open(p,\"w\").write(json.dumps(d)); "
    "print(\"TOOL_OK\", hashlib.sha256(open(p,\"rb\").read()).hexdigest()[:12])'\n"
)

# Multi-tool coding-agent workload (copy repo, git init, ripgrep, run python)
CODING_TOOL_CMD = (
    "EXEC cp -r /opt/sample-repo /workspace/repo && cd /workspace/repo && "
    "git init -q && git config user.email a@b && git config user.name a && "
    "git add . && rg -q 'def fib' app.py && python3 app.py\n"
)


def read_rss_mib(pid: int) -> float:
    """Sum VmRSS across process and direct/descendant children (captures crosvm multiprocess!)."""
    total_kb = 0
    pids = [pid]
    # Find child processes via /proc/<pid>/task/*/children
    seen = set()
    while pids:
        cur = pids.pop()
        if cur in seen:
            continue
        seen.add(cur)
        try:
            with open(f"/proc/{cur}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total_kb += int(line.split()[1])
                        break
        except OSError:
            pass
        task_dir = Path(f"/proc/{cur}/task")
        try:
            for t in task_dir.iterdir():
                try:
                    children = (t / "children").read_text().split()
                    for c in children:
                        pids.append(int(c))
                except OSError:
                    pass
        except OSError:
            pass
    return total_kb / 1024.0


def connect_vsock_af(cid: int, port: int, deadline: float) -> socket.socket:
    while time.monotonic() < deadline:
        s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        s.settimeout(0.2)
        try:
            s.connect((cid, port))
            return s
        except OSError:
            s.close()
            time.sleep(0.0005)
    raise TimeoutError(f"AF_VSOCK connect timeout (cid={cid}, port={port})")


def connect_vsock_uds(uds_path: str, port: int, deadline: float) -> socket.socket:
    while time.monotonic() < deadline:
        if not os.path.exists(uds_path):
            time.sleep(0.0005)
            continue
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(uds_path)
            s.sendall(f"CONNECT {port}\n".encode())
            line = b""
            while not line.endswith(b"\n"):
                ch = s.recv(1)
                if not ch:
                    break
                line += ch
            if line.startswith(b"OK "):
                return s
            s.close()
        except OSError:
            s.close()
        time.sleep(0.0005)
    raise TimeoutError(f"UDS vsock connect timeout ({uds_path}, port={port})")


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, uds_path: str, timeout: float = 5.0):
        super().__init__("localhost", timeout=timeout)
        self.uds_path = uds_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.uds_path)


def fc_api_put(uds_path: str, endpoint: str, body: dict):
    conn = UnixHTTPConnection(uds_path)
    payload = json.dumps(body).encode()
    conn.request("PUT", endpoint, body=payload, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    if resp.status >= 300:
        raise RuntimeError(f"FC API PUT {endpoint} failed ({resp.status}): {data.decode()}")


def parse_ok_header(line: str) -> dict:
    # OK rc=0 init_ms=93.037 fs_ms=96.713 vsock_ms=96.739 exec_ms=40.075 done_ms=138.568
    m = re.match(
        r"OK rc=(-?\d+) init_ms=([0-9.]+) fs_ms=([0-9.]+) vsock_ms=([0-9.]+) exec_ms=([0-9.]+) done_ms=([0-9.]+)",
        line.strip(),
    )
    if not m:
        raise RuntimeError(f"Unexpected agent response header: {line!r}")
    return {
        "rc": int(m.group(1)),
        "guest_init_ms": float(m.group(2)),
        "guest_fs_ms": float(m.group(3)),
        "guest_vsock_ms": float(m.group(4)),
        "guest_exec_ms": float(m.group(5)),
        "guest_done_ms": float(m.group(6)),
    }


def run_single(
    vmm: str,
    cpus: int = 2,
    mem_mib: int = 1024,
    tool_cmd: str = PY_TOOL_CMD,
    expect_substr: str = "TOOL_OK",
    cid: int = 100,
) -> dict:
    shutil.copyfile(WORKSPACE_CLEAN, WORKSPACE)
    PIVOT_ROOT.mkdir(parents=True, exist_ok=True)

    tmp_files = []
    vsock_sock = f"/tmp/bench-vsock-{vmm}-{os.getpid()}.sock"
    api_sock = f"/tmp/bench-api-{vmm}-{os.getpid()}.sock"
    fc_cfg_path = f"/tmp/bench-fc-{vmm}-{os.getpid()}.json"
    for f in (vsock_sock, api_sock, fc_cfg_path):
        if os.path.exists(f):
            os.unlink(f)

    base_cmdline = (
        "console=ttyS0 quiet loglevel=0 root=/dev/vda ro rootfstype=ext4 "
        "init=/sbin/agent-init panic=1 agent_mode=vsock"
    )

    p = None
    try:
        t0 = time.monotonic()

        if vmm.startswith("crosvm"):
            trimmed = any(k in vmm for k in ("trimmed", "sandboxed", "tuned"))
            sandboxed = "sandboxed" in vmm
            tuned = "tuned" in vmm
            use_bz = "bzimage" in vmm
            kernel = KERNEL_BZ if use_bz else KERNEL_ELF
            cmd = [str(BIN_CROSVM), "run"]
            if sandboxed:
                cmd += ["--pivot-root", str(PIVOT_ROOT), "--seccomp-policy-dir", str(SECCOMP_BPF)]
            else:
                cmd += ["--disable-sandbox"]
            cmd += ["--cpus", str(cpus), "--mem", str(mem_mib), "--no-balloon"]
            if trimmed:
                cmd += ["--no-usb", "--no-i8042", "--no-rtc", "--no-smt"]
            if tuned:
                cmd += ["--hugepages", "--break-linux-pci-config-io"]
            cmd += [
                "--block", f"path={ROOTFS},ro",
                "--block", f"path={WORKSPACE}",
                "--vsock", f"cid={cid}",
                "--serial", "type=sink,hardware=serial,num=1,console=true",
                "-p", f"{base_cmdline} reboot=t agent_exit=restart",
                str(kernel),
            ]
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            connect_fn = lambda d: connect_vsock_af(cid, 5000, d)

        elif vmm.startswith("cloud-hypervisor"):
            seccomp = "false" if "no-seccomp" in vmm else "true"
            thp = ",thp=off" if "no-thp" in vmm else ""
            tmp_files.append(vsock_sock)
            cmd = [
                str(BIN_CH),
                "--kernel", str(KERNEL_ELF),
                "--cpus", f"boot={cpus}",
                "--memory", f"size={mem_mib}M{thp}",
                "--disk", f"path={ROOTFS},readonly=on,image_type=raw", f"path={WORKSPACE},image_type=raw",
                "--vsock", f"cid={cid},socket={vsock_sock}",
                "--rng", "src=/dev/urandom",
                "--seccomp", seccomp,
                "--serial", "null",
                "--console", "off",
                "--cmdline", base_cmdline,
            ]
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            connect_fn = lambda d: connect_vsock_uds(vsock_sock, 5000, d)

        elif vmm.startswith("firecracker"):
            use_pci = "pci" in vmm
            no_seccomp = "no-seccomp" in vmm
            use_api = "api" in vmm
            tmp_files.extend([vsock_sock, fc_cfg_path, api_sock])
            fc_cmdline = (
                f"{base_cmdline} reboot=k i8042.noaux i8042.nokbd agent_exit=restart"
                + ("" if use_pci else " pci=off")
            )

            if use_api:
                cmd = [str(BIN_FC), "--api-sock", api_sock, "--level", "Off"]
                if use_pci:
                    cmd.append("--enable-pci")
                if no_seccomp:
                    cmd.append("--no-seccomp")
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                deadline = t0 + 5.0
                while not os.path.exists(api_sock):
                    if time.monotonic() > deadline:
                        raise TimeoutError("FC API socket did not appear")
                    time.sleep(0.0005)
                fc_api_put(api_sock, "/boot-source", {"kernel_image_path": str(KERNEL_ELF), "boot_args": fc_cmdline})
                fc_api_put(api_sock, "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": str(ROOTFS), "is_root_device": True, "is_read_only": True})
                fc_api_put(api_sock, "/drives/workspace", {"drive_id": "workspace", "path_on_host": str(WORKSPACE), "is_root_device": False, "is_read_only": False})
                fc_api_put(api_sock, "/machine-config", {"vcpu_count": cpus, "mem_size_mib": mem_mib, "smt": False})
                fc_api_put(api_sock, "/vsock", {"guest_cid": cid, "uds_path": vsock_sock})
                fc_api_put(api_sock, "/entropy", {})
                fc_api_put(api_sock, "/actions", {"action_type": "InstanceStart"})
            else:
                cfg = {
                    "boot-source": {"kernel_image_path": str(KERNEL_ELF), "boot_args": fc_cmdline},
                    "drives": [
                        {"drive_id": "rootfs", "path_on_host": str(ROOTFS), "is_root_device": True, "is_read_only": True},
                        {"drive_id": "workspace", "path_on_host": str(WORKSPACE), "is_root_device": False, "is_read_only": False},
                    ],
                    "machine-config": {"vcpu_count": cpus, "mem_size_mib": mem_mib, "smt": False},
                    "vsock": {"guest_cid": cid, "uds_path": vsock_sock},
                    "entropy": {},
                }
                with open(fc_cfg_path, "w") as f:
                    json.dump(cfg, f)
                cmd = [str(BIN_FC), "--no-api", "--level", "Off", "--config-file", fc_cfg_path]
                if use_pci:
                    cmd.append("--enable-pci")
                if no_seccomp:
                    cmd.append("--no-seccomp")
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            connect_fn = lambda d: connect_vsock_uds(vsock_sock, 5000, d)
        else:
            raise ValueError(f"Unknown vmm: {vmm}")

        deadline = t0 + 10.0
        s = connect_fn(deadline)
        t_conn = (time.monotonic() - t0) * 1000.0

        s.settimeout(10.0)
        s.sendall(tool_cmd.encode())
        resp = b""
        while True:
            chunk = s.recv(8192)
            if not chunk:
                break
            resp += chunk
        s.close()
        t_rpc = (time.monotonic() - t0) * 1000.0

        text = resp.decode(errors="replace")
        lines = text.splitlines()
        if not lines:
            raise RuntimeError(f"Empty response from guest ({vmm})")
        parsed = parse_ok_header(lines[0])
        body = "\n".join(lines[1:])
        if parsed["rc"] != 0 or expect_substr not in body:
            raise RuntimeError(f"Tool failed ({vmm}): rc={parsed['rc']} body={body!r}")

        rss_mib = read_rss_mib(p.pid)

        # Clean shutdown
        s2 = connect_fn(time.monotonic() + 3.0)
        s2.sendall(b"SHUTDOWN\n")
        try:
            s2.recv(64)
        except OSError:
            pass
        s2.close()
        p.wait(timeout=5.0)
        t_exit = (time.monotonic() - t0) * 1000.0

        return {
            "vmm": vmm,
            "cpus": cpus,
            "mem_mib": mem_mib,
            "vmm_pre_kernel_ms": t_conn - parsed["guest_vsock_ms"],
            "guest_init_ms": parsed["guest_init_ms"],
            "guest_fs_delta_ms": parsed["guest_fs_ms"] - parsed["guest_init_ms"],
            "guest_vsock_ms": parsed["guest_vsock_ms"],
            "agent_ready_ms": t_conn,
            "tool_exec_ms": parsed["guest_exec_ms"],
            "first_tool_done_ms": t_rpc,
            "full_lifecycle_ms": t_exit,
            "rss_mib": rss_mib,
        }
    finally:
        if p is not None and p.poll() is None:
            p.kill()
            p.wait()
        for f in tmp_files:
            if os.path.exists(f):
                try:
                    os.unlink(f)
                except OSError:
                    pass


def summarize(rows: list[dict], fields: list[str]) -> dict:
    out = {"n": len(rows)}
    for k in fields:
        vals = [r[k] for r in rows]
        svals = sorted(vals)
        p95_idx = min(len(svals) - 1, int(round(0.95 * (len(svals) - 1))))
        out[k] = {
            "median": round(statistics.median(vals), 2),
            "mean": round(statistics.mean(vals), 2),
            "stdev": round(statistics.stdev(vals), 2) if len(vals) > 1 else 0.0,
            "min": round(min(vals), 2),
            "p95": round(svals[p95_idx], 2),
            "max": round(max(vals), 2),
        }
    return out


METRICS = [
    "vmm_pre_kernel_ms",
    "guest_init_ms",
    "guest_fs_delta_ms",
    "agent_ready_ms",
    "tool_exec_ms",
    "first_tool_done_ms",
    "full_lifecycle_ms",
    "rss_mib",
]


def run_group(suite: str, label: str, vmm: str, n: int, warmup: int, **kwargs):
    cid_base = kwargs.pop("cid_base", 100)
    for w in range(warmup):
        run_single(vmm, cid=cid_base + w, **kwargs)
    rows = []
    for i in range(n):
        r = run_single(vmm, cid=cid_base + warmup + i, **kwargs)
        r["suite"] = suite
        r["label"] = label
        r["iter"] = i
        rows.append(r)
    s = summarize(rows, METRICS)
    print(
        f"[{suite}] {label:32s} | "
        f"pre={s['vmm_pre_kernel_ms']['median']:5.1f}  "
        f"kern={s['guest_init_ms']['median']:5.1f}  "
        f"ready={s['agent_ready_ms']['median']:5.1f} (p95={s['agent_ready_ms']['p95']:5.1f})  "
        f"tool={s['first_tool_done_ms']['median']:5.1f} (exec={s['tool_exec_ms']['median']:4.1f})  "
        f"life={s['full_lifecycle_ms']['median']:5.1f}  "
        f"rss={s['rss_mib']['median']:5.1f}MiB",
        flush=True,
    )
    return rows, s


def parse_args():
    ap = argparse.ArgumentParser(
        description="Boot-time speed benchmark comparing crosvm, cloud-hypervisor, and firecracker."
    )
    ap.add_argument("--base", type=Path, default=DEFAULT_BASE, help="Base directory for bin/, kernel/, images/, seccomp-bpf/, results/ (default: script dir or $VMM_BENCH_BASE)")
    ap.add_argument("--crosvm", type=Path, default=None, help="Path to crosvm binary (default: $CROSVM_BIN, <base>/bin/crosvm, or PATH)")
    ap.add_argument("--firecracker", type=Path, default=None, help="Path to firecracker binary (default: $FIRECRACKER_BIN, <base>/bin/firecracker, or PATH)")
    ap.add_argument("--cloud-hypervisor", type=Path, default=None, help="Path to cloud-hypervisor binary (default: $CLOUD_HYPERVISOR_BIN, <base>/bin/cloud-hypervisor, or PATH)")
    ap.add_argument("--kernel-elf", type=Path, default=None, help="Path to uncompressed vmlinux ELF kernel")
    ap.add_argument("--kernel-bz", type=Path, default=None, help="Path to compressed bzImage kernel")
    ap.add_argument("--rootfs", type=Path, default=None, help="Path to read-only ext4 rootfs image")
    ap.add_argument("--workspace", type=Path, default=None, help="Path to clean scratch workspace ext4 image")
    ap.add_argument("--seccomp-dir", type=Path, default=None, help="Path to precompiled crosvm seccomp BPF directory")
    ap.add_argument("--results-dir", type=Path, default=None, help="Directory for output CSV and JSON results")
    ap.add_argument("--suites", default="1,2,3,4,5", help="Comma-separated suite numbers to run (default: 1,2,3,4,5)")
    return ap.parse_args()


def main():
    global BASE, BIN_CROSVM, BIN_FC, BIN_CH
    global KERNEL_ELF, KERNEL_BZ, ROOTFS, WORKSPACE_CLEAN, WORKSPACE, SECCOMP_BPF, RESULTS_DIR

    args = parse_args()
    BASE = args.base.resolve()
    BIN_CROSVM = args.crosvm or resolve_bin("CROSVM_BIN", BASE / "bin/crosvm", "crosvm")
    BIN_FC = args.firecracker or resolve_bin("FIRECRACKER_BIN", BASE / "bin/firecracker", "firecracker")
    BIN_CH = args.cloud_hypervisor or resolve_bin("CLOUD_HYPERVISOR_BIN", BASE / "bin/cloud-hypervisor", "cloud-hypervisor")
    KERNEL_ELF = args.kernel_elf or (BASE / "kernel/vmlinux-ch-7.2.8")
    KERNEL_BZ = args.kernel_bz or (BASE / "kernel/bzImage-ch-7.2.8")
    ROOTFS = args.rootfs or (BASE / "images/agent-rootfs.ext4")
    WORKSPACE_CLEAN = args.workspace or (BASE / "images/workspace-clean.ext4")
    WORKSPACE = WORKSPACE_CLEAN.with_name("workspace.ext4")
    SECCOMP_BPF = args.seccomp_dir or (BASE / "seccomp-bpf")
    RESULTS_DIR = args.results_dir or (BASE / "results")

    suites = {s.strip() for s in args.suites.split(",") if s.strip()}

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    all_rows = []
    summary = {}

    if "1" in suites:
        print("=== SUITE 1: Core Agentic Cold-Boot + Python Tool Call (2 vCPU, 1 GiB RAM, N=15) ===", flush=True)
        suite1_configs = [
            ("cloud-hypervisor (default THP)", "cloud-hypervisor"),
            ("cloud-hypervisor (thp=off)", "cloud-hypervisor-no-thp"),
            ("firecracker (mmio)", "firecracker-mmio"),
            ("firecracker (mmio, api)", "firecracker-mmio-api"),
            ("firecracker (pci)", "firecracker-pci"),
            ("crosvm (tuned, no-sandbox)", "crosvm-tuned"),
            ("crosvm (tuned, sandboxed)", "crosvm-tuned-sandboxed"),
            ("crosvm (trimmed, no-sandbox)", "crosvm-trimmed"),
            ("crosvm (default, no-sandbox)", "crosvm-default"),
            ("crosvm (bzImage, tuned)", "crosvm-tuned-bzimage"),
        ]
        summary["suite1_core"] = {}
        for idx, (label, vmm) in enumerate(suite1_configs):
            rows, s = run_group("suite1_core", label, vmm, n=15, warmup=2, cpus=2, mem_mib=1024, cid_base=100 + idx * 30)
            all_rows.extend(rows)
            summary["suite1_core"][label] = s

    if "2" in suites:
        print("\n=== SUITE 2: Coding-Agent Multi-Tool Workload (git + rg + python3, 2 vCPU, 1 GiB, N=10) ===", flush=True)
        suite2_configs = [
            ("cloud-hypervisor", "cloud-hypervisor"),
            ("firecracker (mmio)", "firecracker-mmio"),
            ("crosvm (tuned, no-sandbox)", "crosvm-tuned"),
            ("crosvm (tuned, sandboxed)", "crosvm-tuned-sandboxed"),
        ]
        summary["suite2_coding"] = {}
        for idx, (label, vmm) in enumerate(suite2_configs):
            rows, s = run_group(
                "suite2_coding", label, vmm, n=10, warmup=2, cpus=2, mem_mib=1024,
                tool_cmd=CODING_TOOL_CMD, expect_substr="fib(20)=6765", cid_base=500 + idx * 30,
            )
            all_rows.extend(rows)
            summary["suite2_coding"][label] = s

    if "3" in suites:
        print("\n=== SUITE 3: Memory Scaling (256 MiB / 1024 MiB / 4096 MiB @ 2 vCPU, N=10) ===", flush=True)
        summary["suite3_mem"] = {}
        for mem in (256, 1024, 4096):
            for idx, (short, vmm) in enumerate([
                ("cloud-hypervisor", "cloud-hypervisor"),
                ("firecracker", "firecracker-mmio"),
                ("crosvm-tuned", "crosvm-tuned"),
                ("crosvm-tuned-sandboxed", "crosvm-tuned-sandboxed"),
                ("crosvm-no-thp", "crosvm-trimmed"),
            ]):
                label = f"{short} ({mem}M)"
                rows, s = run_group("suite3_mem", label, vmm, n=10, warmup=1, cpus=2, mem_mib=mem, cid_base=700 + mem + idx * 30)
                all_rows.extend(rows)
                summary["suite3_mem"][label] = s

    if "4" in suites:
        print("\n=== SUITE 4: vCPU Scaling (1 / 2 / 4 vCPUs @ 1024 MiB RAM, N=10) ===", flush=True)
        summary["suite4_vcpu"] = {}
        for cpus in (1, 2, 4):
            for idx, (short, vmm) in enumerate([
                ("cloud-hypervisor", "cloud-hypervisor"),
                ("firecracker", "firecracker-mmio"),
                ("crosvm-tuned", "crosvm-tuned"),
                ("crosvm-tuned-sandboxed", "crosvm-tuned-sandboxed"),
            ]):
                label = f"{short} ({cpus}vcpu)"
                rows, s = run_group("suite4_vcpu", label, vmm, n=10, warmup=1, cpus=cpus, mem_mib=1024, cid_base=10000 + cpus * 200 + idx * 30)
                all_rows.extend(rows)
                summary["suite4_vcpu"][label] = s

    if "5" in suites:
        print("\n=== SUITE 5: Seccomp / Sandbox Overhead Isolation (2 vCPU, 1 GiB, N=10) ===", flush=True)
        summary["suite5_seccomp"] = {}
        for idx, (label, vmm) in enumerate([
            ("cloud-hypervisor (seccomp ON)", "cloud-hypervisor"),
            ("cloud-hypervisor (seccomp OFF)", "cloud-hypervisor-no-seccomp"),
            ("firecracker (seccomp ON)", "firecracker-mmio"),
            ("firecracker (seccomp OFF)", "firecracker-mmio-no-seccomp"),
            ("crosvm tuned (sandboxed BPF)", "crosvm-tuned-sandboxed"),
            ("crosvm tuned (no-sandbox)", "crosvm-tuned"),
        ]):
            rows, s = run_group("suite5_seccomp", label, vmm, n=10, warmup=1, cpus=2, mem_mib=1024, cid_base=12000 + idx * 30)
            all_rows.extend(rows)
            summary["suite5_seccomp"][label] = s

    # Save raw CSV and summary JSON
    csv_path = RESULTS_DIR / "boot_bench_raw.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["suite", "label", "iter", "vmm", "cpus", "mem_mib", "guest_vsock_ms"] + METRICS,
            extrasaction="ignore",
        )
        w.writeheader()
        w.writerows(all_rows)

    json_path = RESULTS_DIR / "boot_bench_summary.json"
    with open(json_path, "w") as f:
        json.dump(summary, f, indent=2)

    print(f"\nSaved raw results to {csv_path} and summary to {json_path}", flush=True)


if __name__ == "__main__":
    main()
