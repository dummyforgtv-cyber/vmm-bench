#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/reboot.h>
#include <linux/vm_sockets.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static void log_console(const char *fmt, ...) {
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n > 0) {
        ssize_t r = write(STDOUT_FILENO, buf, (size_t)n);
        (void)r;
    }
}

static void read_cmdline(char *out, size_t len) {
    out[0] = '\0';
    int fd = open("/proc/cmdline", O_RDONLY);
    if (fd < 0) return;
    ssize_t n = read(fd, out, len - 1);
    if (n > 0) out[n] = '\0';
    close(fd);
}

static bool has_cmdline_arg(const char *cmdline, const char *needle) {
    return strstr(cmdline, needle) != NULL;
}

static void mkdir_p(const char *path, mode_t mode) {
    mkdir(path, mode);
}

static int run_shell_cmd(const char *cmd, char *out_buf, size_t out_cap) {
    int pipefd[2];
    if (pipe(pipefd) < 0) return -1;
    pid_t pid = fork();
    if (pid == 0) {
        close(pipefd[0]);
        dup2(pipefd[1], STDOUT_FILENO);
        dup2(pipefd[1], STDERR_FILENO);
        close(pipefd[1]);
        execl("/bin/bash", "bash", "-c", cmd, (char *)NULL);
        _exit(127);
    }
    close(pipefd[1]);
    size_t total = 0;
    while (total + 1 < out_cap) {
        ssize_t n = read(pipefd[0], out_buf + total, out_cap - 1 - total);
        if (n <= 0) break;
        total += (size_t)n;
    }
    out_buf[total] = '\0';
    close(pipefd[0]);
    int status = 0;
    waitpid(pid, &status, 0);
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    return -1;
}

static bool g_exit_restart = false;

static void poweroff_now(void) {
    sync();
    umount2("/workspace", MNT_DETACH);
    if (g_exit_restart) {
        reboot(LINUX_REBOOT_CMD_RESTART);
    }
    reboot(LINUX_REBOOT_CMD_POWER_OFF);
    reboot(LINUX_REBOOT_CMD_RESTART);
    reboot(LINUX_REBOOT_CMD_HALT);
    for (;;) pause();
}

static void serve_vsock(double t_init, double t_fs) {
    int sfd = socket(AF_VSOCK, SOCK_STREAM, 0);
    if (sfd < 0) {
        log_console("AGENT_ERR vsock socket failed: %s\n", strerror(errno));
        poweroff_now();
    }
    struct sockaddr_vm addr;
    memset(&addr, 0, sizeof(addr));
    addr.svm_family = AF_VSOCK;
    addr.svm_cid = VMADDR_CID_ANY;
    addr.svm_port = 5000;

    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        log_console("AGENT_ERR vsock bind failed: %s\n", strerror(errno));
        poweroff_now();
    }
    if (listen(sfd, 8) < 0) {
        log_console("AGENT_ERR vsock listen failed: %s\n", strerror(errno));
        poweroff_now();
    }
    double t_vsock = now_ms();
    log_console("AGENT_READY init_ms=%.3f fs_ms=%.3f vsock_ms=%.3f\n",
                t_init, t_fs, t_vsock);

    for (;;) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        char req[4096];
        size_t req_len = 0;
        while (req_len + 1 < sizeof(req)) {
            ssize_t n = read(cfd, req + req_len, 1);
            if (n <= 0) break;
            if (req[req_len] == '\n') break;
            req_len++;
        }
        req[req_len] = '\0';

        if (strcmp(req, "PING") == 0) {
            const char *resp = "PONG\n";
            ssize_t w = write(cfd, resp, strlen(resp));
            (void)w;
            close(cfd);
        } else if (strncmp(req, "EXEC ", 5) == 0) {
            double t0 = now_ms();
            char out[8192];
            int rc = run_shell_cmd(req + 5, out, sizeof(out));
            double t1 = now_ms();
            char hdr[256];
            int hn = snprintf(hdr, sizeof(hdr),
                              "OK rc=%d init_ms=%.3f fs_ms=%.3f vsock_ms=%.3f exec_ms=%.3f done_ms=%.3f\n",
                              rc, t_init, t_fs, t_vsock, t1 - t0, t1);
            if (hn > 0) {
                ssize_t w1 = write(cfd, hdr, (size_t)hn);
                (void)w1;
            }
            if (out[0]) {
                ssize_t w2 = write(cfd, out, strlen(out));
                (void)w2;
            }
            close(cfd);
        } else if (strcmp(req, "SHUTDOWN") == 0) {
            const char *resp = "BYE\n";
            ssize_t w = write(cfd, resp, strlen(resp));
            (void)w;
            close(cfd);
            close(sfd);
            poweroff_now();
        } else {
            const char *resp = "ERR unknown\n";
            ssize_t w = write(cfd, resp, strlen(resp));
            (void)w;
            close(cfd);
        }
    }
    poweroff_now();
}

int main(void) {
    double t_init = now_ms();

    /* Basic environment for agent workloads */
    setenv("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", 1);
    setenv("HOME", "/root", 1);
    setenv("LANG", "C.UTF-8", 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);

    mkdir_p("/proc", 0555);
    mkdir_p("/sys", 0555);
    mkdir_p("/dev", 0755);
    mkdir_p("/tmp", 01777);
    mkdir_p("/run", 0755);
    mkdir_p("/workspace", 0755);

    mount("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
    mount("sysfs", "/sys", "sysfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
    mount("devtmpfs", "/dev", "devtmpfs", MS_NOSUID, "mode=0755");
    mkdir_p("/dev/pts", 0755);
    mkdir_p("/dev/shm", 01777);
    mount("devpts", "/dev/pts", "devpts", MS_NOSUID | MS_NOEXEC, NULL);
    mount("tmpfs", "/dev/shm", "tmpfs", MS_NOSUID | MS_NODEV, "size=128m");
    mount("tmpfs", "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, "size=256m");
    mount("tmpfs", "/run", "tmpfs", MS_NOSUID | MS_NODEV, "size=64m");

    /* Mount writable scratch workspace disk if /dev/vdb is attached */
    if (access("/dev/vdb", F_OK) == 0) {
        if (mount("/dev/vdb", "/workspace", "ext4", MS_NOATIME, NULL) != 0) {
            mount("tmpfs", "/workspace", "tmpfs", 0, "size=128m");
        }
    } else {
        mount("tmpfs", "/workspace", "tmpfs", 0, "size=128m");
    }

    /* Ensure console is open on stdout/stderr */
    int cfd = open("/dev/console", O_RDWR);
    if (cfd >= 0) {
        dup2(cfd, STDIN_FILENO);
        dup2(cfd, STDOUT_FILENO);
        dup2(cfd, STDERR_FILENO);
        if (cfd > 2) close(cfd);
    }

    double t_fs = now_ms();

    char cmdline[2048];
    read_cmdline(cmdline, sizeof(cmdline));

    if (has_cmdline_arg(cmdline, "agent_exit=restart")) {
        g_exit_restart = true;
    }

    if (has_cmdline_arg(cmdline, "agent_mode=vsock")) {
        serve_vsock(t_init, t_fs);
    } else if (has_cmdline_arg(cmdline, "agent_mode=oneshot")) {
        char out[2048];
        int rc = run_shell_cmd(
            "python3 -c 'import json, os, sys, hashlib; "
            "p=\"/workspace/result.json\"; "
            "d={\"py\": list(sys.version_info[:3]), \"pid\": os.getpid(), \"cwd\": os.getcwd()}; "
            "open(p,\"w\").write(json.dumps(d)); "
            "print(\"TOOL_OK\", hashlib.sha256(open(p,\"rb\").read()).hexdigest()[:12])'",
            out, sizeof(out));
        double t_tool = now_ms();
        /* Strip trailing newline from out */
        size_t olen = strlen(out);
        while (olen > 0 && (out[olen - 1] == '\n' || out[olen - 1] == '\r')) {
            out[--olen] = '\0';
        }
        log_console("AGENT_ONESHOT rc=%d init_ms=%.3f fs_ms=%.3f tool_ms=%.3f out=\"%s\"\n",
                    rc, t_init, t_fs, t_tool, out);
        poweroff_now();
    } else {
        log_console("AGENT_MINIMAL init_ms=%.3f fs_ms=%.3f\n", t_init, t_fs);
        poweroff_now();
    }
    return 0;
}
