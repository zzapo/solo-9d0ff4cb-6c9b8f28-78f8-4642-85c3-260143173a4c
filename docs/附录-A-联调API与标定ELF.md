# 附录 A 技术正文：同口 PTY 编排与标定 ELF

- 附录号：`APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB`
- 交付清单与 ELF 指纹：[`../../APPENDIX.md`](../../APPENDIX.md)
- HTTP 字段参考：[`API.md`](API.md)
- 需求验收断言：[`../scripts/selftest.py`](../scripts/selftest.py)（73 项）

## A.1 为什么旧设置会丢字节

同一个 Linux 伪终端只有一套 termios 行规程，对该终端的所有读端生效。
键盘录号台的“手输设置”是规范模式：

- `ICANON`：输入按行缓冲，`read()` 只在收到行结束后返回整行；
- `VERASE = 0x7F`：`7F` 被行规程解释为擦除，**不会**进入读取进程的字节流；
- `ICRNL`：输入的 `0D`（CR）被翻译成 `0A`（NL）；
- 另有 `ECHO` 回显、`ISIG` 信号等。

因此把维修演练序列 `41 42 7F 43 0D` 写入 PTY master 时，行缓冲演变：

```
41        -> 行缓冲 [41]            （A）
41 42     -> 行缓冲 [41 42]         （AB）
7F        -> 擦除末字节 -> [41]     （B 被吃掉）
41 43     -> 行缓冲 [41 43]         （AC）
0D(CR)    -> ICRNL 译成 0A，行就绪  -> 读取端一次 read 得到 [41 43 0A]
```

标定程序按“五字节二进制块”解析，只拿到 3 字节，于是“色码少了字节、
凑不成一块”。`POST /api/diagnose/legacy` 用交付的同一个 `calib_head`
在这套设置下复现该现象，返回读取进程 PID 与实读 hex，供维修员核对。

## A.2 校正方案：模式切换 + 读取属主交接

联调服务（`app/server.py`）持有 PTY master，启动时：

1. `pty.openpty()` 得到 `(master, slave)` 与 `/dev/pts/N`；
2. 在 slave 上 `tty.setraw()`（关闭 ICANON/ECHO/ISIG/ICRNL 等，
   `VMIN=1,VTIME=0`），并快照 raw termios；
3. 拉起常驻 `bin/sample_recorder`（stdin=slave，控制/状态各一根管道），
   由它在用户态实现 `7F/08` 退格与 `0D/0A` 提交，逐块回传状态。

标定会话：

1. 按策略判断：`pending` 且样号缓冲非空 → 进入 `pending_switch`，
   保留录号进程；交号事件触发自动切换；`preserve` 或缓冲为空 → 立即切换；
2. 经控制管道向录号进程发 `PAUSE`，并对其 PID 发 `SIGSTOP`，轮询
   `/proc/<pid>/stat` 确认进入 `T`（stopped）态——冻结后它不可能读取
   PTY，进程不退出、PID 与样号缓冲都保留；
3. `tcflush(TCIFLUSH)` 清空输入队列，保证新块从空队列开始；
4. 拉起 `bin/calib_head read 5`（stdin=slave，进度管道 fd 由
   `CALIB_PROGRESS_FD` 传入，stdout 输出最终 JSON）；
5. API 把每批十六进制 `write()` 到 master；进度线程把 ELF 的实读块
   回填到会话状态并唤醒等待中的 HTTP 请求；
6. 收满 5 字节：ELF 输出结果并退出 → 服务记录 `last_color_code`、
   向录号进程控制管道投递 `RESUME` 并发 `SIGCONT` 恢复同一 PID、
   `mode=manual`；
7. 强停：`SIGKILL` 标定 PID → 回收 → 记录残块后将其作废
   （`last_color_code=null`）→ `tcflush` → 同样 `RESUME + SIGCONT`
   恢复同一录号进程。

遗留对照是上述流程的“参数化旁路”：临时写入 A.1 的规范 termios、
用带 `--timeout-ms` 的 `calib_head` 读取、逐字节延时写入，
`finally` 中无论成败都恢复 raw，并对录号进程 `RESUME + SIGCONT`。

## A.3 进程可观测性

- 每次发送响应与 `/api/state`、`/api/processes` 都给出当前/最近读取进程
  的 PID；`exe` 通过 `os.readlink("/proc/<pid>/exe")` 取得，
  活动进程应分别指向镜像内 `/app/bin/sample_recorder` 与
  `/app/bin/calib_head`（即本附录交付的 ELF）。
- 标定 ELF 的每个 `read()` 块通过进度管道上报 `got/hex/chunk_hex`；
  最终 JSON 含 `want/got/complete/timed_out/eof/hex/bytes/chunks`。
- 录号进程每个读取块上报 `read_hex/read_bytes` 与编辑后的
  `buffer_hex/buffer_text`，提交时带 `submit.seq/hex/text`。
- 服务维护最多 500 条内存事件环，`GET /api/events?after=N` 可增量拉取，
  网页控制台据此实时刷新。

## A.4 构建与复现

```bash
# 主机（Debian 12 + gcc-12）
./scripts/build_binaries.sh
python3 -m py_compile app/server.py scripts/selftest.py
./scripts/run_e2e.sh                         # 73 项断言，端口 8099

# 容器
docker compose up --build -d
python3 scripts/selftest.py http://127.0.0.1:8080
docker compose --profile test run --rm selftest
```

Dockerfile 为多阶段：`gcc:12-bookworm` 编译两个 C 程序；
`python:3.11-slim-bookworm` 仅运行标准库服务，以
`python -I app/server.py`（隔离模式）启动，健康检查用标准库 urllib。

## A.5 需求覆盖索引

| 任务书要求 | 落点 |
|---|---|
| 联调 API | `app/server.py`，`docs/API.md`，`GET /api/contract` |
| 附录号 | `APPENDIX.md`、`/api/meta.appendix_no`、README、页面页脚 |
| 标定 Linux ELF | `src/calib_head.c` → `bin/calib_head`，Docker 多阶段构建 |
| 分次向同一 PTY 送十六进制 | 所有发送端点均 `write(master)`；支持逐字节/批次 |
| 返回读取进程 PID、实读字节、已收样号或色码 | 发送响应顶层 `pid/read_hex/sample_*`、`color_*` 与 `reader` |
| 7F 退格、0D 提交 | `sample_recorder.c` + `/api/manual/keys`，S1 |
| 空样号试收 `41 42 7F 43 0D`，标定程序只读 `41 43 0A` | `/api/diagnose/legacy`，S2 |
| 校正后原样收齐五字节并回手输 | raw 标定通道 + 自动 RESUME，S5 |
| 样号未完申请可报待切、交号就绪 | `policy=pending` + 事件自动切换，S4 |
| 也可立即就绪、结束后接着改原号 | `policy=preserve` 草稿保留，S6/S10 |
| 就绪前送色码拒收且不改样号 | `409 CALIBRATION_NOT_READY`，S3/S4 |
| 读两字节后强停，残块作废 | `/api/calibration/kill`，S7 |
| 原录号进程不重启，仍可退格交号 | 同一 PID R 的 PAUSE/RESUME，S8 |
| 下次标定从新块开始 | 新 PID + tcflush + 新会话，S9 |
| Docker Compose 启动 | `docker-compose.yml` + `Dockerfile` |
