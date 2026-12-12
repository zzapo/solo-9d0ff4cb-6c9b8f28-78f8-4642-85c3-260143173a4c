/*
 * calib_head.c — 校色台标定头读取程序（附录 A 交付的 Linux ELF 源码）
 *
 * 用途：联调服务把本程序作为“读取进程”拉起，令其从同一个伪终端从端
 *       (stdin) 原样读取标定头送来的五字节色码，并把实读结果以 JSON 输出。
 *
 * 用法：
 *   calib_head [read] <n> [--timeout-ms <ms>] [--hold-after-full]
 *   calib_head                      # 等价于 calib_head read 5（阻塞等满 5 字节）
 *
 * 环境变量：
 *   CALIB_PROGRESS_FD=<fd>         每收到一个 read() 块，向该 fd 写一行进度 JSON
 *   CALIB_HOLD_FD=<fd>             与 --hold-after-full 配合：读满后在该 fd 上
 *                                  阻塞等一行放行指令（读到任意数据即放行，
 *                                  典型为 "RELEASE\n"），随后才输出最终 JSON。
 *                                  联调服务据此实现“读完第五字节后暂停上报，
 *                                  再放行”。
 *
 * stdout 输出且仅输出一行最终 JSON（hold 模式下为放行之后）：
 *   {"pid":..,"want":5,"got":5,"complete":true,"hex":"0102030405",
 *    "bytes":[1,2,3,4,5],"chunks":["0102","030405"], ...}
 *
 * 设计要点：循环 read() 直到凑满 n 字节（tty 上一次 read 可能只返回 1 字节），
 * 不做任何行编辑 / CR 转换 / 擦除处理 —— 字节原样进、原样出。
 */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <signal.h>
#include <unistd.h>

static void hex_encode(const unsigned char *b, size_t n, char *out) {
    static const char h[] = "0123456789abcdef";
    size_t i;
    for (i = 0; i < n; i++) {
        out[2 * i] = h[(b[i] >> 4) & 0x0f];
        out[2 * i + 1] = h[b[i] & 0x0f];
    }
    out[2 * n] = '\0';
}

static void write_bytes_array(FILE *f, const unsigned char *b, size_t n) {
    size_t i;
    fputc('[', f);
    for (i = 0; i < n; i++) {
        if (i) fputc(',', f);
        fprintf(f, "%u", b[i]);
    }
    fputc(']', f);
}

/* 向进度管道写一行 JSON；fd 无效或对端关闭时静默忽略。 */
static void emit_progress(int pfd, pid_t pid, int want,
                          const unsigned char *acc, size_t got,
                          const unsigned char *chunk, size_t chunk_len) {
    char hex[2 * 65536 + 1];
    char chex[2 * 65536 + 1];
    if (pfd < 0) return;
    hex_encode(acc, got, hex);
    hex_encode(chunk, chunk_len, chex);
    dprintf(pfd,
            "{\"event\":\"progress\",\"pid\":%d,\"want\":%d,\"got\":%zu,"
            "\"hex\":\"%s\",\"bytes\":",
            (int)pid, want, got, hex);
    if (pfd >= 0) {
        /* dprintf 不支持数组，直接用 write 风格的多次 dprintf 也可以；
           这里复用 stdio 缓冲不便（fd 可能不是 FILE*），逐字节 dprintf。 */
        dprintf(pfd, "[");
        for (size_t i = 0; i < got; i++)
            dprintf(pfd, "%s%u", i ? "," : "", acc[i]);
        dprintf(pfd, "],\"chunk_hex\":\"%s\",\"chunk_bytes\":[", chex);
        for (size_t i = 0; i < chunk_len; i++)
            dprintf(pfd, "%s%u", i ? "," : "", chunk[i]);
        dprintf(pfd, "]}\n");
    }
}

int main(int argc, char **argv) {
    int want = 5;
    int timeout_ms = -1;
    int hold_after_full = 0;
    int ai = 1;
    int pfd = -1;
    int hfd = -1;
    pid_t pid = getpid();
    const char *penv;

    signal(SIGPIPE, SIG_IGN);

    /* stdout/stderr 经管道被服务接收（非 TTY），关闭 stdio 全缓冲，
       保证进度与 hold/result JSON 每行立即可读。 */
    setvbuf(stdout, NULL, _IONBF, 0);
    setvbuf(stderr, NULL, _IONBF, 0);

    /* 帮助优先：允许 calib_head --help / -h（无论是否带 read 子命令） */
    for (int k = 1; k < argc; k++) {
        if (!strcmp(argv[k], "-h") || !strcmp(argv[k], "--help")) {
            fprintf(stderr,
                    "usage: %s [read <n>] [--timeout-ms <ms>] [--hold-after-full]\n"
                    "  read exactly <n> raw bytes from stdin (default 5)\n"
                    "  env CALIB_PROGRESS_FD=<fd> emits per-read progress JSON\n"
                    "  env CALIB_HOLD_FD=<fd> with --hold-after-full: block after\n"
                    "  a full read until the fd is readable (release gate)\n",
                    argv[0]);
            return 0;
        }
    }

    if (argc >= 2 && strcmp(argv[1], "read") == 0) ai = 2;
    if (ai < argc) {
        want = atoi(argv[ai++]);
    }
    for (; ai < argc; ai++) {
        if (!strcmp(argv[ai], "--timeout-ms") && ai + 1 < argc) {
            timeout_ms = atoi(argv[++ai]);
        } else if (!strcmp(argv[ai], "--hold-after-full")) {
            hold_after_full = 1;
        } else if (!strcmp(argv[ai], "-h") || !strcmp(argv[ai], "--help")) {
            fprintf(stderr,
                    "usage: %s [read <n>] [--timeout-ms <ms>] [--hold-after-full]\n"
                    "  read exactly <n> raw bytes from stdin (default 5)\n"
                    "  env CALIB_PROGRESS_FD=<fd> emits per-read progress JSON\n"
                    "  env CALIB_HOLD_FD=<fd> with --hold-after-full: block after\n"
                    "  a full read until the fd is readable (release gate)\n",
                    argv[0]);
            return 0;
        } else {
            fprintf(stderr, "calib_head: unknown argument '%s'\n", argv[ai]);
            return 2;
        }
    }
    if (want <= 0 || want > 1 << 20) {
        fprintf(stderr, "calib_head: want must be in [1, %d]\n", 1 << 20);
        return 2;
    }
    penv = getenv("CALIB_PROGRESS_FD");
    if (penv && *penv) pfd = atoi(penv);
    penv = getenv("CALIB_HOLD_FD");
    if (penv && *penv) hfd = atoi(penv);
    if (hold_after_full && hfd < 0) {
        fprintf(stderr, "calib_head: --hold-after-full needs CALIB_HOLD_FD\n");
        return 2;
    }

    fprintf(stderr,
            "[calib_head pid=%d] calibration reader online: want=%d bytes, "
            "timeout=%s, progress_fd=%d, stdin=/dev/pts\n",
            (int)pid, want, timeout_ms < 0 ? "block" : "poll", pfd);

    unsigned char *buf = malloc((size_t)want + 1);
    if (!buf) {
        perror("calib_head: malloc");
        return 2;
    }

    /* 记录每个 read() 块的十六进制，最终 JSON 里给出 chunks。 */
    char **chunks = NULL;
    size_t nchunks = 0;

    size_t got = 0;
    int timed_out = 0, eof_seen = 0, io_error = 0;
    struct pollfd pfd0;
    pfd0.fd = 0;
    pfd0.events = POLLIN;

    while (got < (size_t)want) {
        int pr;
        if (timeout_ms >= 0) {
            pr = poll(&pfd0, 1, timeout_ms);
            if (pr == 0) {
                timed_out = 1;
                break;
            }
            if (pr < 0) {
                if (errno == EINTR) continue;
                io_error = 1;
                fprintf(stderr, "[calib_head pid=%d] poll: %s\n",
                        (int)pid, strerror(errno));
                break;
            }
            if ((pfd0.revents & (POLLERR | POLLHUP)) &&
                !(pfd0.revents & POLLIN)) {
                eof_seen = 1;
                break;
            }
        }

        ssize_t r = read(0, buf + got, (size_t)want - got);
        if (r < 0) {
            if (errno == EINTR) continue;
            io_error = 1;
            fprintf(stderr, "[calib_head pid=%d] read: %s\n",
                    (int)pid, strerror(errno));
            break;
        }
        if (r == 0) {
            eof_seen = 1;
            break;
        }

        size_t chunk_len = (size_t)r;
        char *chex = malloc(2 * chunk_len + 1);
        if (chex) {
            hex_encode(buf + got, chunk_len, chex);
            chunks = realloc(chunks, (nchunks + 1) * sizeof(char *));
            chunks[nchunks++] = chex;
        }
        emit_progress(pfd, pid, want, buf, got + chunk_len, buf + got, chunk_len);
        got += chunk_len;
    }

    int complete = (got == (size_t)want);
    char *hex = malloc(2 * got + 1);
    if (hex) hex_encode(buf, got, hex);

    int held_back = 0;
    if (hold_after_full && complete && hfd >= 0) {
        /* 已读满五字节：暂停上报，阻塞在放行闸门上（CALIB_HOLD_FD）。
           服务写入任意字节（典型 "RELEASE\n"）或关闭该 fd 后才继续。 */
        held_back = 1;
        dprintf(pfd < 0 ? STDERR_FILENO : pfd,
                "{\"event\":\"hold_waiting\",\"pid\":%d,\"want\":%d,\"got\":%zu,"
                "\"hex\":\"%s\"}\n", (int)pid, want, got, hex ? hex : "");
        fprintf(stderr,
                "[calib_head pid=%d] full read (%zu bytes); holding result, "
                "waiting release on fd %d\n", (int)pid, got, hfd);
        char gate[16];
        for (;;) {
            ssize_t gr = read(hfd, gate, sizeof(gate));
            if (gr > 0) break;                 /* 收到放行指令 */
            if (gr == 0) break;                /* 闸门关闭，兜底放行 */
            if (errno != EINTR) break;
        }
        dprintf(pfd < 0 ? STDERR_FILENO : pfd,
                "{\"event\":\"hold_released\",\"pid\":%d,\"got\":%zu}\n",
                (int)pid, got);
        fprintf(stderr, "[calib_head pid=%d] release received, emitting result\n",
                (int)pid);
    }

    /* 最终结果：stdout 一行 JSON（联调服务按行解析；hold 模式下为放行之后）。 */
    printf("{\"event\":\"result\",\"pid\":%d,\"want\":%d,\"got\":%zu,"
           "\"complete\":%s,\"timed_out\":%s,\"eof\":%s,\"io_error\":%s,"
           "\"held_back\":%s,\"hex\":\"%s\",\"bytes\":",
           (int)pid, want, got,
           complete ? "true" : "false",
           timed_out ? "true" : "false",
           eof_seen ? "true" : "false",
           io_error ? "true" : "false",
           held_back ? "true" : "false",
           hex ? hex : "");
    write_bytes_array(stdout, buf, got);
    fputs(",\"chunks\":[", stdout);
    for (size_t i = 0; i < nchunks; i++) {
        if (i) fputc(',', stdout);
        printf("\"%s\"", chunks[i]);
    }
    fputs("]}\n", stdout);
    fflush(stdout);

    fprintf(stderr,
            "[calib_head pid=%d] finished: got=%zu/%d complete=%s "
            "timed_out=%s hex=%s\n",
            (int)pid, got, want, complete ? "true" : "false",
            timed_out ? "true" : "false", hex ? hex : "");

    free(hex);
    for (size_t i = 0; i < nchunks; i++) free(chunks[i]);
    free(chunks);
    free(buf);
    return complete ? 0 : (timed_out || eof_seen ? 0 : 3);
}
