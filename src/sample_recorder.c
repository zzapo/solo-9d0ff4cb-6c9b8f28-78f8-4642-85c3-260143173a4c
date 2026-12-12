/*
 * sample_recorder.c — 校色台“键盘录样号”常驻进程（附录 A 交付的 Linux ELF）
 *
 * 联调服务启动时拉起一次，此后一直复用同一个 PID：
 *   - stdin(0)  是共享伪终端的从端；服务已把该 PTY 设为 raw，
 *                行编辑由本程序实现（与真实键盘录号台一致）：
 *                    0x7F (DEL) / 0x08 (BS)：退一格，删除样号缓冲末尾
 *                    0x0D (CR)  / 0x0A (LF) ：提交当前样号，缓冲清空
 *                    其余字节原样收入样号缓冲
 *   - REC_CTRL_FD  控制管道（服务→本进程）：PAUSE / RESUME / PING
 *                  标定期间 PAUSE 后不再读取 PTY（但进程不退出、缓冲不丢），
 *                  标定结束 RESUME 后继续编辑同一个样号。
 *   - REC_STATUS_FD 状态管道（本进程→服务）：每行一个 JSON：
 *                    {"event":"ready","pid":...}
 *                    {"event":"state","pid":...,"read_hex":...,"buffer_hex":...,
 *                     "buffer_text":...,"submit":{...}?}
 *                    {"event":"ctrl_ack","cmd":"PAUSE"|"RESUME"|"PING"}
 *
 * 强停标定程序不会影响本进程：服务只对 calib_head 发 SIGKILL，
 * 本进程始终存活，PID 不变，可继续退格 / 交号。
 */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define BUF_CAP 8192
#define CHUNK_CAP 4096

static void hex_encode(const unsigned char *b, size_t n, char *out) {
    static const char h[] = "0123456789abcdef";
    size_t i;
    for (i = 0; i < n; i++) {
        out[2 * i] = h[(b[i] >> 4) & 0x0f];
        out[2 * i + 1] = h[b[i] & 0x0f];
    }
    out[2 * n] = '\0';
}

/* 把字节缓冲转成 JSON 字符串内容（含首尾引号由调用方处理）。 */
static void json_escape(const unsigned char *s, size_t n, char *out, size_t outsz) {
    size_t o = 0;
    size_t i;
    for (i = 0; i < n; i++) {
        unsigned char c = s[i];
        const char *rep = NULL;
        char tmp[8];
        switch (c) {
            case '"': rep = "\\\""; break;
            case '\\': rep = "\\\\"; break;
            case '\b': rep = "\\b"; break;
            case '\f': rep = "\\f"; break;
            case '\n': rep = "\\n"; break;
            case '\r': rep = "\\r"; break;
            case '\t': rep = "\\t"; break;
            default:
                if (c < 0x20 || c == 0x7f) {
                    snprintf(tmp, sizeof(tmp), "\\u%04x", c);
                    rep = tmp;
                } else {
                    if (o + 1 >= outsz) return;
                    out[o++] = (char)c;
                    continue;
                }
        }
        while (*rep) {
            if (o + 1 >= outsz) return;
            out[o++] = *rep++;
        }
    }
    out[o] = '\0';
}

static void send_ack(int sfd, pid_t pid, const char *cmd) {
    if (sfd < 0) return;
    dprintf(sfd, "{\"event\":\"ctrl_ack\",\"pid\":%d,\"cmd\":\"%s\"}\n",
            (int)pid, cmd);
}

/* 一次 read() 处理完后上报完整状态；若本块内发生提交，附带 submit。 */
static void send_state(int sfd, pid_t pid,
                       const unsigned char *rbuf, size_t rlen,
                       const unsigned char *buf, size_t len,
                       int have_submit, unsigned long seq,
                       const unsigned char *sbuf, size_t slen) {
    char rh[2 * CHUNK_CAP + 1];
    char bh[2 * BUF_CAP + 1];
    char sh[2 * BUF_CAP + 1];
    char bt[BUF_CAP * 6 + 1];
    char st[BUF_CAP * 6 + 1];
    size_t i;
    if (sfd < 0) return;

    hex_encode(rbuf, rlen > CHUNK_CAP ? CHUNK_CAP : rlen, rh);
    hex_encode(buf, len, bh);
    json_escape(buf, len, bt, sizeof(bt));

    dprintf(sfd, "{\"event\":\"state\",\"pid\":%d,\"read_hex\":\"%s\",\"read_bytes\":[",
            (int)pid, rh);
    for (i = 0; i < rlen && i < CHUNK_CAP; i++)
        dprintf(sfd, "%s%u", i ? "," : "", rbuf[i]);
    dprintf(sfd, "],\"buffer_hex\":\"%s\",\"buffer_text\":\"%s\"", bh, bt);

    if (have_submit) {
        hex_encode(sbuf, slen, sh);
        json_escape(sbuf, slen, st, sizeof(st));
        dprintf(sfd,
                ",\"submit\":{\"seq\":%lu,\"hex\":\"%s\",\"text\":\"%s\"}",
                seq, sh, st);
    }
    dprintf(sfd, "}\n");
}

int main(void) {
    int ctrlfd = 3, statfd = 4;
    const char *e;
    pid_t pid = getpid();

    signal(SIGPIPE, SIG_IGN);

    if ((e = getenv("REC_CTRL_FD")) && *e) ctrlfd = atoi(e);
    if ((e = getenv("REC_STATUS_FD")) && *e) statfd = atoi(e);

    unsigned char buf[BUF_CAP];
    size_t len = 0;
    unsigned long submit_seq = 0;
    int paused = 0;

    char ctrlbuf[512];
    size_t cllen = 0;

    if (statfd >= 0)
        dprintf(statfd, "{\"event\":\"ready\",\"pid\":%d}\n", (int)pid);
    fprintf(stderr, "[sample_recorder pid=%d] keyboard sample recorder online "
            "(ctrl_fd=%d status_fd=%d)\n", (int)pid, ctrlfd, statfd);

    struct pollfd fds[2];
    fds[0].fd = 0;
    fds[0].events = POLLIN;
    fds[1].fd = ctrlfd;
    fds[1].events = POLLIN;

    for (;;) {
        nfds_t nfds = paused ? 1 : 2;
        int pr = poll(fds, nfds, -1);
        if (pr < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "[sample_recorder pid=%d] poll: %s\n",
                    (int)pid, strerror(errno));
            break;
        }

        if (!paused && (fds[0].revents & (POLLIN | POLLHUP | POLLERR))) {
            unsigned char chunk[CHUNK_CAP];
            ssize_t r = read(0, chunk, sizeof(chunk));
            if (r < 0) {
                if (errno == EINTR) continue;
                fprintf(stderr, "[sample_recorder pid=%d] read: %s\n",
                        (int)pid, strerror(errno));
                break;
            }
            if (r == 0) {
                fprintf(stderr, "[sample_recorder pid=%d] stdin closed\n",
                        (int)pid);
                break;
            }

            int have_submit = 0;
            unsigned char sbuf[BUF_CAP];
            size_t slen = 0;
            ssize_t i;
            for (i = 0; i < r; i++) {
                unsigned char c = chunk[i];
                if (c == 0x7f || c == 0x08) {
                    /* 退一格 */
                    if (len > 0) len--;
                } else if (c == 0x0d || c == 0x0a) {
                    /* 提交样号 */
                    submit_seq++;
                    have_submit = 1;
                    slen = len;
                    memcpy(sbuf, buf, len);
                    len = 0;
                } else {
                    if (len < BUF_CAP) buf[len++] = c;
                }
            }
            send_state(statfd, pid, chunk, (size_t)r, buf, len,
                       have_submit, submit_seq, sbuf, slen);
        }

        if (fds[1].revents & (POLLIN | POLLHUP | POLLERR)) {
            ssize_t r = read(ctrlfd, ctrlbuf + cllen, sizeof(ctrlbuf) - 1 - cllen);
            if (r > 0) {
                cllen += (size_t)r;
                ctrlbuf[cllen] = '\0';
                char *p = ctrlbuf;
                for (;;) {
                    char *nl = strchr(p, '\n');
                    if (!nl) break;
                    *nl = '\0';
                    char *cmd = p;
                    size_t L = strlen(cmd);
                    if (L > 0 && cmd[L - 1] == '\r') cmd[L - 1] = '\0';
                    if (!strcmp(cmd, "PAUSE")) {
                        paused = 1;
                        send_ack(statfd, pid, "PAUSE");
                        fprintf(stderr, "[sample_recorder pid=%d] PAUSE\n", (int)pid);
                    } else if (!strcmp(cmd, "RESUME")) {
                        paused = 0;
                        send_ack(statfd, pid, "RESUME");
                        fprintf(stderr, "[sample_recorder pid=%d] RESUME\n", (int)pid);
                    } else if (!strcmp(cmd, "PING")) {
                        send_ack(statfd, pid, "PING");
                    }
                    p = nl + 1;
                }
                size_t consumed = (size_t)(p - ctrlbuf);
                if (consumed > 0) {
                    memmove(ctrlbuf, p, cllen - consumed);
                    cllen -= consumed;
                }
                if (cllen >= sizeof(ctrlbuf) - 1) cllen = 0; /* 防溢出 */
                ctrlbuf[cllen] = '\0';
            } else if (r == 0) {
                /* 控制管道关闭（服务退出）：继续读 PTY 没有意义，退出。 */
                fprintf(stderr, "[sample_recorder pid=%d] ctrl pipe closed\n", (int)pid);
                break;
            }
        }
    }
    return 0;
}
