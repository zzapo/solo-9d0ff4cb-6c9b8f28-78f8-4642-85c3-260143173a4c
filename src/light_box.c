/*
 * light_box.c — 校色台灯箱模拟程序（独立运行的 Linux ELF）
 *
 * 初始灯光为日光（daylight）。可经 stdin 逐行接收命令，在
 * 日光（daylight）/ 暖光（warm）之间切换，也可安排一次“闪灭”：
 * 灯箱自行熄灭片刻，再自动恢复到熄灭前的同一种光。
 *
 * 用法：
 *   light_box [--demo <blink_ms>] [--idle-exit-ms <ms>]
 *
 *   --demo <ms>          启动后自动演示一次 <ms> 毫秒的闪灭（不读 stdin）
 *   --idle-exit-ms <ms>  stdin 关闭且无挂起降亮定时器时，<ms> 后自行退出
 *                        （默认 1000ms；联调服务靠它在服务关闭时回收）
 *
 * stdin 命令（每行一条，大小写不敏感）：
 *   PING                          健康探测，stdout 回一行 pong
 *   LIGHT daylight|warm           立即切换灯光；熄灭时则改“恢复目标光”
 *   BLINK <off_ms> [delay_ms]     delay_ms(默认0) 后熄灭 off_ms 毫秒，
 *                                 再恢复熄灭前的同一种光
 *   STATE                         输出当前完整状态 JSON
 *   QUIT                          输出退出事件后结束进程
 *
 * stdout：每行一个 JSON 事件（便于联调服务逐行解析）：
 *   {"event":"start","pid":..,"state":"daylight","mono_ms":..}
 *   {"event":"state","state":"daylight|warm","pid":..,"mono_ms":..}
 *   {"event":"blink_scheduled","delay_ms":..,"off_ms":..,"resume_state":.., ...}
 *   {"event":"off","reason":"blink",...}
 *   {"event":"relight","state":..,...}
 *   {"event":"state_reply",...} / {"event":"pong",...} / {"event":"exit",...}
 *
 * 设计要点：单进程、单线程，poll() 同时监听 stdin 与唯一的降亮定时器，
 * 不依赖任何第三方库；时间统一取 CLOCK_MONOTONIC，便于和其它进程对齐时间轴。
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum light_state { LS_DAYLIGHT = 0, LS_WARM = 1, LS_OFF = 2 };

static const char *STATE_NAMES[] = {"daylight", "warm", "off"};
static volatile sig_atomic_t g_quit = 0;

static long mono_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long)ts.tv_sec * 1000L + ts.tv_nsec / 1000000L;
}

static void on_term(int sig) {
    (void)sig;
    g_quit = 1;
}

static enum light_state parse_light(const char *s) {
    if (!strcasecmp(s, "daylight") || !strcasecmp(s, "day") ||
        !strcasecmp(s, "d")) {
        return LS_DAYLIGHT;
    }
    if (!strcasecmp(s, "warm") || !strcasecmp(s, "w")) {
        return LS_WARM;
    }
    return LS_OFF; /* 调用方负责校验 */
}

static int is_light_name(const char *s) {
    return !strcasecmp(s, "daylight") || !strcasecmp(s, "day") ||
           !strcasecmp(s, "d") || !strcasecmp(s, "warm") ||
           !strcasecmp(s, "w");
}

static void emit_base(const char *event, enum light_state state, pid_t pid) {
    dprintf(STDOUT_FILENO,
            "{\"event\":\"%s\",\"pid\":%d,\"state\":\"%s\",\"mono_ms\":%ld}\n",
            event, (int)pid, STATE_NAMES[state], mono_ms());
}

static void trim(char *s) {
    size_t n = strlen(s);
    while (n > 0 && (s[n - 1] == '\n' || s[n - 1] == '\r' ||
                     s[n - 1] == ' ' || s[n - 1] == '\t')) {
        s[--n] = '\0';
    }
}

int main(int argc, char **argv) {
    long demo_ms = -1;
    long idle_exit_ms = 1000;

    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_term;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--demo") && i + 1 < argc) {
            demo_ms = atol(argv[++i]);
        } else if (!strcmp(argv[i], "--idle-exit-ms") && i + 1 < argc) {
            idle_exit_ms = atol(argv[++i]);
        } else if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) {
            fprintf(stderr,
                    "usage: %s [--demo <blink_ms>] [--idle-exit-ms <ms>]\n"
                    "stdin commands: PING | LIGHT daylight|warm | "
                    "BLINK <off_ms> [delay_ms] | STATE | QUIT\n",
                    argv[0]);
            return 0;
        } else {
            fprintf(stderr, "light_box: unknown argument '%s'\n", argv[i]);
            return 2;
        }
    }
    if (demo_ms < 0) demo_ms = 0;
    if (idle_exit_ms < 0) idle_exit_ms = 0;

    pid_t pid = getpid();
    enum light_state state = LS_DAYLIGHT;   /* 初始为日光 */
    enum light_state resume_state = LS_DAYLIGHT;

    /* stdout 被服务以管道接收（非 TTY），默认全缓冲会让 JSON 事件滞留；
       关闭缓冲保证每行事件立即可读，服务才能实时观测亮灭/换光时刻。 */
    setvbuf(stdout, NULL, _IONBF, 0);
    setvbuf(stderr, NULL, _IONBF, 0);
    int pending = 0;                        /* 是否挂着一次闪灭 */
    long off_at_ms = 0;                     /* 计划熄灭时刻 */
    long relight_at_ms = 0;                 /* 计划恢复时刻 */

    fprintf(stderr,
            "[light_box pid=%d] lightbox online: initial=daylight demo_ms=%ld\n",
            (int)pid, demo_ms);
    emit_base("start", state, pid);

    if (demo_ms > 0) {
        /* 演示模式：自灭自亮一次后退出，不读 stdin。 */
        long t0 = mono_ms();
        dprintf(STDOUT_FILENO,
                "{\"event\":\"blink_scheduled\",\"pid\":%d,\"delay_ms\":0,"
                "\"off_ms\":%ld,\"resume_state\":\"%s\",\"mono_ms\":%ld}\n",
                (int)pid, demo_ms, STATE_NAMES[state], t0);
        struct timespec sl = {demo_ms / 1000, (demo_ms % 1000) * 1000000L};
        emit_base("off", LS_OFF, pid);
        nanosleep(&sl, NULL);
        emit_base("relight", state, pid);
        emit_base("state", state, pid);
        emit_base("exit", state, pid);
        return 0;
    }

    char line[512];
    size_t llen = 0;
    int stdin_open = 1;

    while (!g_quit) {
        long now = mono_ms();
        int timeout_ms;

        /* 定时器到点处理：先到 off_at 熄灭，再到 relight_at 恢复原光。 */
        if (pending && now >= off_at_ms && state != LS_OFF) {
            state = LS_OFF;
            emit_base("off", LS_OFF, pid);
        }
        if (pending && state == LS_OFF && now >= relight_at_ms) {
            state = resume_state;
            pending = 0;
            dprintf(STDOUT_FILENO,
                    "{\"event\":\"relight\",\"pid\":%d,\"state\":\"%s\","
                    "\"mono_ms\":%ld}\n",
                    (int)pid, STATE_NAMES[state], mono_ms());
            emit_base("state", state, pid);
        }

        if (!stdin_open && !pending) {
            timeout_ms = idle_exit_ms > 0 ? (int)idle_exit_ms : 0;
        } else if (pending) {
            long next = (state == LS_OFF) ? relight_at_ms : off_at_ms;
            long remain = next - mono_ms();
            timeout_ms = remain < 1 ? 1 : (remain > 60000 ? 60000 : (int)remain);
        } else {
            timeout_ms = 1000;
        }

        struct pollfd pfd = {STDIN_FILENO, POLLIN, 0};
        int pr = poll(&pfd, 1, timeout_ms);
        if (pr < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "[light_box pid=%d] poll: %s\n",
                    (int)pid, strerror(errno));
            break;
        }
        if (pr == 0) {
            if (!stdin_open && !pending) break;  /* 空闲退出 */
            continue;
        }
        if (!(pfd.revents & (POLLIN | POLLHUP | POLLERR))) continue;

        ssize_t r = read(STDIN_FILENO, line + llen, sizeof(line) - 1 - llen);
        if (r < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "[light_box pid=%d] read: %s\n",
                    (int)pid, strerror(errno));
            break;
        }
        if (r == 0) {
            stdin_open = 0;
            if (!pending && idle_exit_ms == 0) break;
            continue;
        }
        llen += (size_t)r;
        line[llen] = '\0';

        char *cursor = line;
        for (;;) {
            char *nl = strchr(cursor, '\n');
            if (!nl) break;
            *nl = '\0';
            char cmd[512];
            snprintf(cmd, sizeof(cmd), "%s", cursor);
            trim(cmd);
            cursor = nl + 1;
            if (cmd[0] == '\0') continue;

            char *argv2[8];
            int argc2 = 0;
            char *save = NULL;
            for (char *tok = strtok_r(cmd, " \t", &save);
                 tok && argc2 < 7; tok = strtok_r(NULL, " \t", &save)) {
                argv2[argc2++] = tok;
            }

            if (!strcasecmp(argv2[0], "PING")) {
                dprintf(STDOUT_FILENO,
                        "{\"event\":\"pong\",\"pid\":%d,\"mono_ms\":%ld}\n",
                        (int)pid, mono_ms());
            } else if (!strcasecmp(argv2[0], "QUIT") ||
                       !strcasecmp(argv2[0], "EXIT")) {
                g_quit = 1;
            } else if (!strcasecmp(argv2[0], "STATE")) {
                dprintf(STDOUT_FILENO,
                        "{\"event\":\"state_reply\",\"pid\":%d,\"state\":\"%s\","
                        "\"pending_blink\":%s,\"resume_state\":\"%s\","
                        "\"off_at_ms\":%ld,\"relight_at_ms\":%ld,"
                        "\"mono_ms\":%ld}\n",
                        (int)pid, STATE_NAMES[state], pending ? "true" : "false",
                        STATE_NAMES[resume_state], off_at_ms, relight_at_ms,
                        mono_ms());
            } else if (!strcasecmp(argv2[0], "LIGHT")) {
                if (argc2 < 2 || !is_light_name(argv2[1])) {
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"error\",\"pid\":%d,"
                            "\"message\":\"usage: LIGHT daylight|warm\","
                            "\"mono_ms\":%ld}\n", (int)pid, mono_ms());
                    continue;
                }
                enum light_state want = parse_light(argv2[1]);
                if (state == LS_OFF) {
                    /* 熄灭期间改光：改的是恢复目标，亮灯后再出 state 事件 */
                    int changed = resume_state != want;
                    resume_state = want;
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"light_deferred_until_relight\","
                            "\"pid\":%d,\"state\":\"off\",\"resume_state\":\"%s\","
                            "\"changed\":%s,\"mono_ms\":%ld}\n",
                            (int)pid, STATE_NAMES[want],
                            changed ? "true" : "false", mono_ms());
                } else if (want != state) {
                    state = want;
                    resume_state = want;
                    emit_base("state", state, pid);
                } else {
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"light_unchanged\",\"pid\":%d,"
                            "\"state\":\"%s\",\"mono_ms\":%ld}\n",
                            (int)pid, STATE_NAMES[state], mono_ms());
                }
            } else if (!strcasecmp(argv2[0], "BLINK")) {
                if (argc2 < 2) {
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"error\",\"pid\":%d,"
                            "\"message\":\"usage: BLINK <off_ms> [delay_ms]\","
                            "\"mono_ms\":%ld}\n", (int)pid, mono_ms());
                    continue;
                }
                long off_ms = atol(argv2[1]);
                long delay_ms = (argc2 >= 3) ? atol(argv2[2]) : 0;
                if (off_ms <= 0 || off_ms > 600000 || delay_ms < 0 ||
                    delay_ms > 600000) {
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"error\",\"pid\":%d,"
                            "\"message\":\"off_ms in [1,600000], "
                            "delay_ms in [0,600000]\",\"mono_ms\":%ld}\n",
                            (int)pid, mono_ms());
                    continue;
                }
                now = mono_ms();
                if (state == LS_OFF && pending) {
                    /* 灯已灭：把本次闪灭挂到当前恢复时刻之后，保持
                       “熄灭片刻再恢复原光”语义，不重复产生 off 事件。 */
                    off_at_ms = relight_at_ms;
                    relight_at_ms = off_at_ms + off_ms;
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"blink_rearmed\",\"pid\":%d,"
                            "\"delay_ms\":0,\"off_ms\":%ld,"
                            "\"resume_state\":\"%s\",\"off_at_ms\":%ld,"
                            "\"relight_at_ms\":%ld,\"mono_ms\":%ld}\n",
                            (int)pid, off_ms, STATE_NAMES[resume_state],
                            off_at_ms, relight_at_ms, now);
                } else {
                    resume_state = state;   /* 记住熄灭前的同一种光 */
                    off_at_ms = now + delay_ms;
                    relight_at_ms = off_at_ms + off_ms;
                    pending = 1;
                    dprintf(STDOUT_FILENO,
                            "{\"event\":\"blink_scheduled\",\"pid\":%d,"
                            "\"delay_ms\":%ld,\"off_ms\":%ld,"
                            "\"resume_state\":\"%s\",\"off_at_ms\":%ld,"
                            "\"relight_at_ms\":%ld,\"mono_ms\":%ld}\n",
                            (int)pid, delay_ms, off_ms,
                            STATE_NAMES[resume_state], off_at_ms,
                            relight_at_ms, now);
                }
            } else {
                dprintf(STDOUT_FILENO,
                        "{\"event\":\"error\",\"pid\":%d,"
                        "\"message\":\"unknown command\",\"cmd\":\"%s\","
                        "\"mono_ms\":%ld}\n",
                        (int)pid, (argc2 ? argv2[0] : ""), mono_ms());
            }
        }

        size_t consumed = (size_t)(cursor - line);
        if (consumed > 0) {
            memmove(line, cursor, llen - consumed);
            llen -= consumed;
            line[llen] = '\0';
        }
        if (llen >= sizeof(line) - 1) { /* 防御超长行 */
            llen = 0;
            line[0] = '\0';
        }
    }

    emit_base("exit", state, pid);
    fprintf(stderr, "[light_box pid=%d] lightbox exiting state=%s\n",
            (int)pid, STATE_NAMES[state]);
    return 0;
}
