#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/mman.h>
#include <sys/msg.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/sem.h>
#include <sys/shm.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAGIC_EOJ1 0x454F4A31U
#define OP_RUN_CASE 0x01
#define OP_SHUTDOWN 0x02
#define OP_RUN_BATCH 0x03
#define OP_RESP_CASE 0x81
#define OP_RESP_ACK 0x82
#define OP_RESP_BATCH 0x83

enum { ST_OK = 0, ST_TLE = 1, ST_MLE = 2, ST_OLE = 3, ST_RE = 4, ST_SYSERR = 5 };

static int g_tmp_fd = -1;
static struct stat g_tmp_base;
static int g_tmp_base_valid = 0;
static int g_shm_fd = -1;
static struct stat g_shm_base;
static int g_shm_base_valid = 0;
static rlim_t g_max_procs = 0;
static uint64_t g_page_kb = 4;
static int g_in_pid_ns = 0;
static uint8_t *g_out_buf = NULL;
static uint8_t *g_err_buf = NULL;
static size_t g_out_cap = 0;
static size_t g_err_cap = 0;

static int ensure_io_buffers(uint32_t max_out) {
    size_t need = max_out ? (size_t)max_out : 1;
    if (need > g_out_cap) {
        uint8_t *p = (uint8_t *)realloc(g_out_buf, need);
        if (!p) return -1;
        g_out_buf = p;
        g_out_cap = need;
    }
    if (need > g_err_cap) {
        uint8_t *p = (uint8_t *)realloc(g_err_buf, need);
        if (!p) return -1;
        g_err_buf = p;
        g_err_cap = need;
    }
    return 0;
}

static int read_exact(int fd, void *buf, size_t n) {
    uint8_t *p = (uint8_t *)buf;
    while (n > 0) {
        ssize_t r = read(fd, p, n);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

static int write_exact(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    while (n > 0) {
        ssize_t w = write(fd, p, n);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        p += w;
        n -= (size_t)w;
    }
    return 0;
}

static uint64_t now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)ts.tv_nsec / 1000ULL;
}

struct linux_dirent64_eoj {
    uint64_t d_ino;
    int64_t  d_off;
    uint16_t d_reclen;
    uint8_t  d_type;
    char     d_name[];
};

static int wipe_dir_fd(int dir_fd, int root_fd, dev_t root_dev, int depth, uint64_t *flat_seq) {
    if (dir_fd < 0 || depth > 256) return -1;
    uint8_t buf[8192];
    int ok = 0;
    int has_mount = 0;
    int max_passes = (depth == 0) ? 1024 : 8;
    for (int pass = 0; pass < max_passes; pass++) {
        if (lseek(dir_fd, 0, SEEK_SET) < 0) return -1;
        int removed = 0;
        for (;;) {
            long nread = syscall(SYS_getdents64, dir_fd, buf, sizeof(buf));
            if (nread < 0) {
                if (errno == EINTR) continue;
                return -1;
            }
            if (nread == 0) break;
            long pos = 0;
            while (pos < nread) {
                struct linux_dirent64_eoj *d = (struct linux_dirent64_eoj *)(buf + pos);
                const char *name = d->d_name;
                pos += d->d_reclen;
                if (!strcmp(name, ".") || !strcmp(name, "..")) continue;
                struct stat st;
                if (fstatat(dir_fd, name, &st, AT_SYMLINK_NOFOLLOW) < 0) {
                    if (errno == EACCES) {
                        if (fchmod(dir_fd, 0700) == 0) {}
                        if (fstatat(dir_fd, name, &st, AT_SYMLINK_NOFOLLOW) < 0) {
                            if (errno == ENOENT) continue;
                            ok = -1;
                            continue;
                        }
                    } else {
                        if (errno == ENOENT) continue;
                        ok = -1;
                        continue;
                    }
                }
                if (st.st_dev != root_dev) {
                    has_mount = 1;
                    continue;
                }
                if (S_ISDIR(st.st_mode)) {
                    if (depth >= 64 && root_fd >= 0 && dir_fd != root_fd && flat_seq != NULL) {
                        char flat_name[64];
                        snprintf(flat_name, sizeof(flat_name), ".eoj_flat_%llu", (unsigned long long)(++(*flat_seq)));
                        if (renameat(dir_fd, name, root_fd, flat_name) == 0) {
                            removed++;
                            continue;
                        }
                        if (errno == EACCES) {
                            if (fchmod(dir_fd, 0700) == 0) {}
                            if (fchmodat(dir_fd, name, 0700, 0) == 0) {}
                            if (renameat(dir_fd, name, root_fd, flat_name) == 0) {
                                removed++;
                                continue;
                            }
                        }
                    }
                    int sub = openat(dir_fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                    if (sub < 0 && errno == EACCES) {
                        if (fchmodat(dir_fd, name, 0700, 0) == 0) {}
                        sub = openat(dir_fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                    }
                    int sub_rc = 0;
                    if (sub >= 0) {
                        sub_rc = wipe_dir_fd(sub, root_fd, root_dev, depth + 1, flat_seq);
                        close(sub);
                    } else if (errno != ENOENT) {
                        sub_rc = -1;
                    }
                    if (sub_rc < 0) {
                        ok = -1;
                    } else if (sub_rc == 1) {
                        has_mount = 1;
                    } else {
                        if (unlinkat(dir_fd, name, AT_REMOVEDIR) == 0) {
                            removed++;
                        } else if (errno != ENOENT) {
                            if (fchmod(dir_fd, 0700) == 0) {}
                            if (fchmodat(dir_fd, name, 0700, 0) == 0) {}
                            if (unlinkat(dir_fd, name, AT_REMOVEDIR) == 0) {
                                removed++;
                            } else if (errno != ENOENT) {
                                ok = -1;
                            }
                        }
                    }
                } else {
                    if (unlinkat(dir_fd, name, 0) == 0) {
                        removed++;
                    } else if (errno != ENOENT) {
                        if (fchmod(dir_fd, 0700) == 0) {}
                        if (unlinkat(dir_fd, name, 0) == 0) {
                            removed++;
                        } else if (errno != ENOENT) {
                            ok = -1;
                        }
                    }
                }
            }
        }
        if (ok < 0) return -1;
        if (removed == 0) return has_mount ? 1 : 0;
    }
    return -1;
}

static int wipe_root_fd(int *fd_ptr, const char *path, struct stat *base, int *base_valid, int optional) {
    if (*fd_ptr < 0) {
        *fd_ptr = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (*fd_ptr < 0) return (optional && errno == ENOENT) ? 0 : -1;
        *base_valid = 0;
    }
    (void)fchmod(*fd_ptr, 01777);
    struct stat cur;
    if (fstat(*fd_ptr, &cur) < 0) {
        *base_valid = 0;
        return -1;
    }
    uint64_t flat_seq = 0;
    int rc = wipe_dir_fd(*fd_ptr, *fd_ptr, cur.st_dev, 0, &flat_seq);
    (void)fchmod(*fd_ptr, 01777);
    if (rc < 0) {
        *base_valid = 0;
        return -1;
    }
    if (rc == 0 && fstat(*fd_ptr, base) == 0) {
        *base_valid = 1;
    } else {
        *base_valid = 0;
    }
    return 0;
}

static uint64_t rusage_cpu_ms(const struct rusage *r) {
    return (uint64_t)r->ru_utime.tv_sec * 1000ULL + (uint64_t)r->ru_utime.tv_usec / 1000ULL +
           (uint64_t)r->ru_stime.tv_sec * 1000ULL + (uint64_t)r->ru_stime.tv_usec / 1000ULL;
}

static void sample_proc_tree(pid_t self_pid, uint32_t *out_count, uint32_t *out_threads, uint64_t *out_rss_kb, uint64_t *out_cpu_ms) {
    *out_count = 0;
    *out_threads = 0;
    *out_rss_kb = 0;
    if (out_cpu_ms) *out_cpu_ms = 0;
    long clk_tck = sysconf(_SC_CLK_TCK);
    if (clk_tck <= 0) clk_tck = 100;
    uint64_t total_ticks = 0;
    int pfd = open("/proc", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (pfd < 0) return;
    char dbuf[8192];
    for (;;) {
        long nread;
        do {
            nread = syscall(SYS_getdents64, pfd, dbuf, sizeof(dbuf));
        } while (nread < 0 && errno == EINTR);
        if (nread <= 0) break;
        long pos = 0;
        while (pos < nread) {
            struct linux_dirent64_eoj *d = (struct linux_dirent64_eoj *)(dbuf + pos);
            const char *name = d->d_name;
            pos += d->d_reclen;
            if (name[0] < '1' || name[0] > '9') continue;
            pid_t p = (pid_t)atoi(name);
            if (p <= 1 || p == self_pid) continue;
            (*out_count)++;
            char spath[64];
            snprintf(spath, sizeof(spath), "%d/statm", (int)p);
            int sfd = openat(pfd, spath, O_RDONLY | O_CLOEXEC);
            if (sfd >= 0) {
                char sbuf[128];
                ssize_t sr;
                do {
                    sr = read(sfd, sbuf, sizeof(sbuf) - 1);
                } while (sr < 0 && errno == EINTR);
                close(sfd);
                if (sr > 0) {
                    sbuf[sr] = '\0';
                    unsigned long size_pg = 0, res_pg = 0;
                    if (sscanf(sbuf, "%lu %lu", &size_pg, &res_pg) == 2) {
                        *out_rss_kb += (uint64_t)res_pg * g_page_kb;
                    }
                }
            }
            if (out_cpu_ms) {
                snprintf(spath, sizeof(spath), "%d/stat", (int)p);
                int cfd = openat(pfd, spath, O_RDONLY | O_CLOEXEC);
                if (cfd >= 0) {
                    char cbuf[512];
                    ssize_t cr;
                    do {
                        cr = read(cfd, cbuf, sizeof(cbuf) - 1);
                    } while (cr < 0 && errno == EINTR);
                    close(cfd);
                    if (cr > 0) {
                        cbuf[cr] = '\0';
                        char *rparen = strrchr(cbuf, ')');
                        if (rparen && rparen[1] == ' ') {
                            unsigned long long ut = 0, st = 0;
                            if (sscanf(rparen + 2, "%*c %*d %*d %*d %*d %*d %*u %*u %*u %*u %*u %llu %llu", &ut, &st) == 2) {
                                total_ticks += (uint64_t)(ut + st);
                            }
                        }
                    }
                }
            }
            snprintf(spath, sizeof(spath), "%d/status", (int)p);
            int stfd = openat(pfd, spath, O_RDONLY | O_CLOEXEC);
            if (stfd >= 0) {
                char stbuf[2048];
                ssize_t str;
                do {
                    str = read(stfd, stbuf, sizeof(stbuf) - 1);
                } while (str < 0 && errno == EINTR);
                close(stfd);
                if (str > 0) {
                    stbuf[str] = '\0';
                    const char *tp = strstr(stbuf, "\nThreads:");
                    if (!tp && strncmp(stbuf, "Threads:", 8) == 0) tp = stbuf;
                    if (tp) {
                        unsigned long thr = 0;
                        if (sscanf(tp + (tp[0] == '\n' ? 9 : 8), "%lu", &thr) == 1 && thr > 0) {
                            *out_threads += (uint32_t)thr;
                        }
                    }
                }
            }
        }
    }
    close(pfd);
    if (out_cpu_ms) {
        *out_cpu_ms = (total_ticks * 1000ULL) / (uint64_t)clk_tck;
    }
}

static int wipe_sysvipc_table(const char *path, int kind) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return (errno == ENOENT || errno == EACCES) ? 0 : -1;
    }
    FILE *fp = fdopen(fd, "r");
    if (!fp) {
        close(fd);
        return -1;
    }
    char line[512];
    int first = 1;
    int err = 0;
    while (fgets(line, sizeof(line), fp) != NULL) {
        if (first) {
            first = 0;
            continue;
        }
        unsigned long key = 0;
        int id = -1;
        if (sscanf(line, "%lu %d", &key, &id) == 2 && id >= 0) {
            int rc = 0;
            if (kind == 0) rc = shmctl(id, IPC_RMID, NULL);
            else if (kind == 1) rc = msgctl(id, IPC_RMID, NULL);
            else rc = semctl(id, 0, IPC_RMID);
            if (rc < 0 && errno != EINVAL && errno != EIDRM) {
                err = -1;
            }
        }
    }
    fclose(fp);
    return err;
}

static int wipe_sysvipc(void) {
    int r1 = wipe_sysvipc_table("/proc/sysvipc/shm", 0);
    int r2 = wipe_sysvipc_table("/proc/sysvipc/msg", 1);
    int r3 = wipe_sysvipc_table("/proc/sysvipc/sem", 2);
    return (r1 == 0 && r2 == 0 && r3 == 0) ? 0 : -1;
}

static int wipe_ephemeral_fs(void) {
    int r1 = wipe_root_fd(&g_tmp_fd, "/tmp", &g_tmp_base, &g_tmp_base_valid, 0);
    int r2 = wipe_root_fd(&g_shm_fd, "/dev/shm", &g_shm_base, &g_shm_base_valid, 1);
    int r3 = wipe_sysvipc();
    return (r1 == 0 && r2 == 0 && r3 == 0) ? 0 : -1;
}

static int is_java_exec(const char *arg0) {
    if (!arg0 || !arg0[0]) return 0;
    const char *slash = strrchr(arg0, '/');
    const char *base = slash ? slash + 1 : arg0;
    return strcmp(base, "java") == 0;
}

static int open_stdin_memfd(const uint8_t *data, uint32_t len) {
    int fd = memfd_create("eoj_in", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        fd = memfd_create("eoj_in", MFD_CLOEXEC);
    }
    if (fd >= 0) {
        if (len > 0 && write_exact(fd, data, len) < 0) {
            close(fd);
            return -1;
        }
        lseek(fd, 0, SEEK_SET);
#ifdef F_ADD_SEALS
        (void)fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL);
#endif
        return fd;
    }
    fd = open("/tmp/__eoj_in", O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd >= 0) {
        unlink("/tmp/__eoj_in");
        if (len > 0 && write_exact(fd, data, len) < 0) {
            close(fd);
            return -1;
        }
        lseek(fd, 0, SEEK_SET);
        g_tmp_base_valid = 0;
    }
    return fd;
}

/* Executes one case payload and writes serialized case response body into *resp_out (*rlen_out).
   Returns status code (ST_*) or -1 on protocol/internal error. */
static int run_one_case(const uint8_t *buf, uint32_t plen, uint8_t **resp_out, uint32_t *rlen_out) {
    const uint8_t *p = buf;
    const uint8_t *end = buf + plen;
    if (p + 28 > end) return -1;
    uint32_t case_id, wall_ms, max_out, stdin_len;
    uint64_t mem_kb, fsize_bytes;
    memcpy(&case_id, p, 4); p += 4;
    memcpy(&wall_ms, p, 4); p += 4;
    memcpy(&mem_kb, p, 8); p += 8;
    memcpy(&fsize_bytes, p, 8); p += 8;
    memcpy(&max_out, p, 4); p += 4;

    if (p + 2 > end) return -1;
    uint16_t c_argc = 0;
    memcpy(&c_argc, p, 2); p += 2;
    if (c_argc == 0 || c_argc > 63) return -1;
    char *c_argv[64];
    char str_pool[8192];
    size_t sp = 0;
    for (uint16_t i = 0; i < c_argc; i++) {
        if (p + 2 > end) return -1;
        uint16_t sl = 0;
        memcpy(&sl, p, 2); p += 2;
        if (p + sl > end || sp + sl + 1 > sizeof(str_pool)) return -1;
        c_argv[i] = str_pool + sp;
        memcpy(c_argv[i], p, sl);
        c_argv[i][sl] = '\0';
        sp += sl + 1;
        p += sl;
    }
    c_argv[c_argc] = NULL;

    if (p + 4 > end) return -1;
    memcpy(&stdin_len, p, 4); p += 4;
    if (p + stdin_len > end) return -1;
    const uint8_t *stdin_ptr = p;

    if (wipe_ephemeral_fs() < 0) return -1;
    int in_fd = open_stdin_memfd(stdin_ptr, stdin_len);
    if (in_fd < 0) return -1;

    int out_p[2], err_p[2];
    if (pipe2(out_p, O_CLOEXEC) < 0) {
        close(in_fd);
        return -1;
    }
    if (pipe2(err_p, O_CLOEXEC) < 0) {
        close(in_fd);
        close(out_p[0]); close(out_p[1]);
        return -1;
    }
    (void)fcntl(out_p[0], F_SETFL, O_NONBLOCK);
    (void)fcntl(err_p[0], F_SETFL, O_NONBLOCK);

    int java_exec = is_java_exec(c_argv[0]);
    uint64_t t0 = now_us();
    pid_t pid = fork();
    if (pid < 0) {
        close(in_fd);
        close(out_p[0]); close(out_p[1]);
        close(err_p[0]); close(err_p[1]);
        return -1;
    }
    if (pid == 0) {
        setpgid(0, 0);
        if (in_fd != STDIN_FILENO) {
            dup2(in_fd, STDIN_FILENO);
            close(in_fd);
        }
        dup2(out_p[1], STDOUT_FILENO);
        dup2(err_p[1], STDERR_FILENO);
        close(out_p[0]); close(out_p[1]);
        close(err_p[0]); close(err_p[1]);

        rlim_t cpu_s = (rlim_t)((wall_ms + 999) / 1000 + 1);
        struct rlimit rl_cpu = { cpu_s, cpu_s + 1 };
        setrlimit(RLIMIT_CPU, &rl_cpu);
        struct rlimit rl_core = { 0, 0 };
        setrlimit(RLIMIT_CORE, &rl_core);
        rlim_t nofile_lim = java_exec ? 512 : 256;
        struct rlimit rl_nofile = { nofile_lim, nofile_lim };
        setrlimit(RLIMIT_NOFILE, &rl_nofile);
        if (fsize_bytes > 0) {
            struct rlimit rl_fs = { (rlim_t)fsize_bytes, (rlim_t)fsize_bytes };
            setrlimit(RLIMIT_FSIZE, &rl_fs);
        }
        if (mem_kb > 0 && !java_exec) {
            uint64_t mem_b = mem_kb * 1024ULL;
            uint64_t opt_a = mem_b * 2ULL;
            uint64_t opt_b = mem_b + (256ULL * 1024ULL * 1024ULL);
            rlim_t as_b = (rlim_t)(opt_a > opt_b ? opt_a : opt_b);
            struct rlimit rl_as = { as_b, as_b };
            setrlimit(RLIMIT_AS, &rl_as);
        }
        if (g_max_procs > 0 && !java_exec) {
            struct rlimit rl_np = { g_max_procs, g_max_procs };
            setrlimit(RLIMIT_NPROC, &rl_np);
        }
        prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0);
        execvp(c_argv[0], c_argv);
        _exit(127);
    }

    setpgid(pid, pid);
    close(in_fd);
    close(out_p[1]);
    close(err_p[1]);

    if (ensure_io_buffers(max_out) < 0) {
        close(out_p[0]);
        close(err_p[0]);
        kill(-pid, SIGKILL);
        waitpid(pid, NULL, 0);
        return -1;
    }
    uint8_t *out_buf = g_out_buf;
    uint8_t *err_buf = g_err_buf;
    uint32_t out_len = 0, err_len = 0;
    int out_open = 1, err_open = 1;
    int ole = 0, timed_out = 0, mle_live = 0, proc_limit_hit = 0;
    uint64_t live_peak_kb = 0, last_sample_ms = 0, reaped_cpu_ms = 0;
    pid_t self_pid = getpid();
    int wstatus = 0;
    struct rusage ru;
    memset(&ru, 0, sizeof(ru));
    int exited = 0;

    while (out_open || err_open || !exited) {
        if (!exited) {
            pid_t r = wait4(pid, &wstatus, WNOHANG, &ru);
            if (r == pid) exited = 1;
        }
        struct pollfd pfds[2];
        memset(pfds, 0, sizeof(pfds));
        int nfds = 0;
        if (out_open) { pfds[nfds].fd = out_p[0]; pfds[nfds].events = POLLIN; nfds++; }
        if (err_open) { pfds[nfds].fd = err_p[0]; pfds[nfds].events = POLLIN; nfds++; }

        uint64_t elapsed_ms = (now_us() - t0) / 1000ULL;
        if (!exited && !ole && elapsed_ms >= last_sample_ms + 20ULL) {
            last_sample_ms = elapsed_ms;
            uint32_t pcnt = 0;
            uint32_t tcnt = 0;
            uint64_t rss_kb = 0;
            uint64_t tree_cpu_ms = 0;
            sample_proc_tree(self_pid, &pcnt, &tcnt, &rss_kb, &tree_cpu_ms);
            if (rss_kb > live_peak_kb) live_peak_kb = rss_kb;
            uint32_t max_threads = java_exec
                ? ((g_max_procs * 4U > 32U) ? (uint32_t)(g_max_procs * 4U) : 32U)
                : ((g_max_procs * 2U > 16U) ? (uint32_t)(g_max_procs * 2U) : 16U);
            if (mem_kb > 0 && rss_kb > mem_kb) {
                mle_live = 1;
                if (g_in_pid_ns) kill(-1, SIGKILL);
                kill(-pid, SIGKILL);
                kill(pid, SIGKILL);
                while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}
                exited = 1;
            } else if (g_max_procs > 0 && (pcnt > g_max_procs || tcnt > max_threads)) {
                proc_limit_hit = 1;
                if (g_in_pid_ns) kill(-1, SIGKILL);
                kill(-pid, SIGKILL);
                kill(pid, SIGKILL);
                while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}
                exited = 1;
            } else if (wall_ms > 0 && tree_cpu_ms > (uint64_t)wall_ms) {
                timed_out = 1;
                if (g_in_pid_ns) kill(-1, SIGKILL);
                kill(-pid, SIGKILL);
                kill(pid, SIGKILL);
                while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}
                exited = 1;
            }
        }
        if (!exited && !ole && elapsed_ms >= wall_ms) {
            timed_out = 1;
            kill(-pid, SIGKILL);
            kill(pid, SIGKILL);
            while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}
            exited = 1;
        }

        if (exited || timed_out || ole) {
            if (g_in_pid_ns) kill(-1, SIGKILL);
            kill(-pid, SIGKILL);
            kill(pid, SIGKILL);
            for (;;) {
                struct rusage child_ru;
                memset(&child_ru, 0, sizeof(child_ru));
                pid_t wr = wait4(-1, NULL, WNOHANG, &child_ru);
                if (wr > 0) {
                    reaped_cpu_ms += rusage_cpu_ms(&child_ru);
                    continue;
                }
                if (wr < 0 && errno == EINTR) continue;
                break;
            }
        }

        if (nfds > 0) {
            int to = exited ? 0 : (int)((wall_ms > elapsed_ms) ? (wall_ms - elapsed_ms) : 1);
            if (to > 5) to = 5;
            int pr = poll(pfds, (nfds_t)nfds, to);
            if (pr < 0) {
                if (errno == EINTR) continue;
                break;
            }
            if (pr == 0 && exited) {
                break;
            }
            for (int i = 0; i < nfds; i++) {
                if (pfds[i].revents == 0) continue;
                int fd = pfds[i].fd;
                uint8_t tmp[8192];
                for (;;) {
                    ssize_t n = read(fd, tmp, sizeof(tmp));
                    if (n > 0) {
                        if (fd == out_p[0]) {
                            if (out_len + (uint32_t)n > max_out) {
                                uint32_t rem = max_out > out_len ? max_out - out_len : 0;
                                if (rem) memcpy(out_buf + out_len, tmp, rem);
                                out_len += rem;
                                ole = 1;
                                kill(-pid, SIGKILL);
                                kill(pid, SIGKILL);
                                break;
                            } else {
                                memcpy(out_buf + out_len, tmp, (size_t)n);
                                out_len += (uint32_t)n;
                            }
                        } else {
                            if (err_len + (uint32_t)n > max_out) {
                                uint32_t rem = max_out > err_len ? max_out - err_len : 0;
                                if (rem) memcpy(err_buf + err_len, tmp, rem);
                                err_len += rem;
                                ole = 1;
                                kill(-pid, SIGKILL);
                                kill(pid, SIGKILL);
                                break;
                            } else {
                                memcpy(err_buf + err_len, tmp, (size_t)n);
                                err_len += (uint32_t)n;
                            }
                        }
                    } else if (n == 0) {
                        if (fd == out_p[0]) out_open = 0; else err_open = 0;
                        break;
                    } else {
                        if (errno == EAGAIN || errno == EWOULDBLOCK) break;
                        if (fd == out_p[0]) out_open = 0; else err_open = 0;
                        break;
                    }
                }
            }
            if (ole) {
                if (!exited) {
                    while (wait4(pid, &wstatus, 0, &ru) < 0 && errno == EINTR) {}
                    exited = 1;
                }
                break;
            }
        } else if (!exited) {
            usleep(500);
        }
    }
    close(out_p[0]);
    close(err_p[0]);
    if (g_in_pid_ns) kill(-1, SIGKILL);
    kill(-pid, SIGKILL);
    for (;;) {
        struct rusage child_ru;
        memset(&child_ru, 0, sizeof(child_ru));
        pid_t wr = wait4(-1, NULL, 0, &child_ru);
        if (wr > 0) {
            reaped_cpu_ms += rusage_cpu_ms(&child_ru);
            continue;
        }
        if (wr < 0 && errno == EINTR) continue;
        break;
    }
    int post_wipe_err = wipe_ephemeral_fs();

    uint64_t wall_us = now_us() - t0;
    uint32_t peak_kb = (uint32_t)ru.ru_maxrss;
    if (live_peak_kb > (uint64_t)peak_kb) {
        peak_kb = (live_peak_kb > 0xFFFFFFFFULL) ? 0xFFFFFFFFU : (uint32_t)live_peak_kb;
    }
    int32_t exit_code = 0, term_sig = 0;
    if (WIFEXITED(wstatus)) exit_code = WEXITSTATUS(wstatus);
    else if (WIFSIGNALED(wstatus)) {
        term_sig = WTERMSIG(wstatus);
        exit_code = -term_sig;
    }

    uint64_t cpu_ms = rusage_cpu_ms(&ru) + reaped_cpu_ms;
    int java_oom = java_exec && (exit_code == 3 || ((exit_code != 0 || term_sig != 0) && err_len >= 16 && memmem(err_buf, err_len, "OutOfMemoryError", 16) != NULL));
    uint8_t status = ST_OK;
    if (post_wipe_err < 0) status = ST_SYSERR;
    else if (mle_live || java_oom) status = ST_MLE;
    else if (proc_limit_hit) status = ST_RE;
    else if (timed_out || term_sig == SIGXCPU || (wall_ms > 0 && cpu_ms > (uint64_t)wall_ms)) status = ST_TLE;
    else if (mem_kb > 0 && (uint64_t)peak_kb > mem_kb) status = ST_MLE;
    else if (ole || term_sig == SIGXFSZ) status = ST_OLE;
    else if (exit_code != 0 || term_sig != 0) status = ST_RE;

    uint32_t wall_ms_out = (uint32_t)(wall_us / 1000ULL);
    uint32_t rlen = 25 + out_len + err_len;
    uint8_t *rp_buf = (uint8_t *)malloc(rlen);
    if (!rp_buf) return -1;
    uint8_t *rp = rp_buf;
    memcpy(rp, &case_id, 4); rp += 4;
    *rp++ = status;
    memcpy(rp, &exit_code, 4); rp += 4;
    memcpy(rp, &wall_ms_out, 4); rp += 4;
    memcpy(rp, &peak_kb, 4); rp += 4;
    memcpy(rp, &out_len, 4); rp += 4;
    memcpy(rp, &err_len, 4); rp += 4;
    if (out_len) memcpy(rp, out_buf, out_len);
    rp += out_len;
    if (err_len) memcpy(rp, err_buf, err_len);

    *resp_out = rp_buf;
    *rlen_out = rlen;
    return (int)status;
}

int main(int argc, char **argv) {
    (void)argc;
    (void)argv;
    long ps = sysconf(_SC_PAGESIZE);
    if (ps >= 1024) g_page_kb = (uint64_t)(ps / 1024);
    g_in_pid_ns = (getpid() <= 2) ? 1 : 0;
    (void)prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
    int req_fd = dup(STDIN_FILENO);
    int resp_fd = dup(STDOUT_FILENO);
    fcntl(req_fd, F_SETFD, FD_CLOEXEC);
    fcntl(resp_fd, F_SETFD, FD_CLOEXEC);
    int devnull_fd = open("/dev/null", O_RDWR | O_CLOEXEC);
    if (devnull_fd < 0) {
        return 1;
    }
    dup2(devnull_fd, STDIN_FILENO);
    dup2(devnull_fd, STDOUT_FILENO);
    if (devnull_fd > STDERR_FILENO) close(devnull_fd);

    const char *mp_env = getenv("EOJ_MAX_PROCS");
    if (mp_env && mp_env[0]) {
        long v = strtol(mp_env, NULL, 10);
        if (v > 0 && v <= 4096) g_max_procs = (rlim_t)v;
    }

    g_tmp_fd = open("/tmp", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    g_shm_fd = open("/dev/shm", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    wipe_ephemeral_fs();

    for (;;) {
        uint8_t hdr[9];
        if (read_exact(req_fd, hdr, 9) < 0) break;
        uint32_t magic = 0, plen = 0;
        uint8_t op = hdr[4];
        memcpy(&magic, hdr, 4);
        memcpy(&plen, hdr + 5, 4);
        if (magic != MAGIC_EOJ1) break;

        if (op == OP_SHUTDOWN) {
            uint8_t ack[9];
            uint32_t z = 0;
            memcpy(ack, &magic, 4);
            ack[4] = OP_RESP_ACK;
            memcpy(ack + 5, &z, 4);
            write_exact(resp_fd, ack, 9);
            break;
        }
        if ((op != OP_RUN_CASE && op != OP_RUN_BATCH) || plen > 64 * 1024 * 1024 + 65536) break;

        uint8_t *buf = (uint8_t *)malloc(plen ? plen : 1);
        if (!buf || (plen && read_exact(req_fd, buf, plen) < 0)) {
            free(buf);
            break;
        }

        if (op == OP_RUN_CASE) {
            uint8_t *rbody = NULL;
            uint32_t rlen = 0;
            int st = run_one_case(buf, plen, &rbody, &rlen);
            free(buf);
            if (st < 0 || !rbody) break;
            uint8_t rhdr[9];
            memcpy(rhdr, &magic, 4);
            rhdr[4] = OP_RESP_CASE;
            memcpy(rhdr + 5, &rlen, 4);
            if (write_exact(resp_fd, rhdr, 9) < 0 || write_exact(resp_fd, rbody, rlen) < 0) {
                free(rbody);
                break;
            }
            free(rbody);
        } else {
            /* OP_RUN_BATCH: [uint32 count][uint8 stop_on_fault] + count * [uint32 item_len][item_bytes] */
            if (plen < 5) { free(buf); break; }
            uint32_t count = 0;
            memcpy(&count, buf, 4);
            uint8_t stop_on_fault = buf[4];
            if (count > 512) { free(buf); break; }

            uint8_t **resps = (uint8_t **)calloc(count ? count : 1, sizeof(uint8_t *));
            uint32_t *rlens = (uint32_t *)calloc(count ? count : 1, sizeof(uint32_t));
            uint32_t executed = 0;
            uint64_t total_body = 4; /* uint32 executed */
            const uint8_t *p = buf + 5;
            const uint8_t *end = buf + plen;
            int proto_err = 0;

            for (uint32_t i = 0; i < count; i++) {
                if (p + 4 > end) { proto_err = 1; break; }
                uint32_t ilen = 0;
                memcpy(&ilen, p, 4); p += 4;
                if (p + ilen > end) { proto_err = 1; break; }
                int st = run_one_case(p, ilen, &resps[executed], &rlens[executed]);
                p += ilen;
                if (st < 0 || !resps[executed]) { proto_err = 1; break; }
                total_body += 4ULL + (uint64_t)rlens[executed];
                executed++;
                if (total_body > 64ULL * 1024ULL * 1024ULL) { proto_err = 1; break; }
                if (st == ST_SYSERR || (stop_on_fault && st != ST_OK)) break;
            }
            free(buf);
            if (proto_err) {
                for (uint32_t i = 0; i < executed; i++) free(resps[i]);
                free(resps); free(rlens);
                break;
            }

            uint32_t total_body32 = (uint32_t)total_body;
            uint8_t rhdr[9];
            memcpy(rhdr, &magic, 4);
            rhdr[4] = OP_RESP_BATCH;
            memcpy(rhdr + 5, &total_body32, 4);
            int write_err = (write_exact(resp_fd, rhdr, 9) < 0 || write_exact(resp_fd, &executed, 4) < 0);
            for (uint32_t i = 0; i < executed; i++) {
                if (!write_err && (write_exact(resp_fd, &rlens[i], 4) < 0 || write_exact(resp_fd, resps[i], rlens[i]) < 0)) {
                    write_err = 1;
                }
                free(resps[i]);
            }
            free(resps);
            free(rlens);
            if (write_err) break;
        }
    }
    if (g_tmp_fd >= 0) close(g_tmp_fd);
    if (g_shm_fd >= 0) close(g_shm_fd);
    free(g_out_buf);
    free(g_err_buf);
    return 0;
}
