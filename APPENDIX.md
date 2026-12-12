# 附录 A · 联调 API 与标定用 Linux ELF 程序交付单

| 项目 | 内容 |
|---|---|
| **附录号（Appendix No.）** | **`APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB`** |
| 附录名称 | 校色台同一输入口联调：键盘样号录入与五字节色码标定 |
| 平台基线号 | `solo-baseline-920b01a6-2dd2-4dce-9617-9572c8b738db` |
| 联调服务版本 | `1.0.0` |
| 交付日期 | 2026-12-12 |
| 启动方式 | `docker compose up --build -d`（默认端口 8080） |
| 验收脚本 | `scripts/selftest.py`（73 项）+ `scripts/selftest_lightbox.py`（54 项），当前全部通过 |

> 说明：本次平台归档（初始提交 `72eaa4a`）为空树，未随包提供标定 ELF 与
> 附录正文；因此本附录号与标定 ELF 由本交付一并给出——ELF 源码、编译脚本、
> 已编译二进制、API 与自动化验收均在同一仓库内，可重复构建、可核验。

---

## A.1 随附的 Linux ELF 程序

### A.1.1 标定读取程序 `bin/calib_head`（核心交付物）

- 源码：[`src/calib_head.c`](src/calib_head.c)（C11，无第三方依赖）
- 二进制：[`bin/calib_head`](bin/calib_head)
- 格式：`ELF 64-bit LSB PIE executable, x86-64, dynamically linked`
  （Debian 12 / gcc 12.2 编译，运行时 glibc 2.36；Docker 镜像
  `python:3.11-slim-bookworm` 内置同代 glibc，多阶段构建在
  `gcc:12-bookworm` 中重新编译）
- 本次工作区二进制 SHA-256：
  `8dab2d982aca33a7fe8cf2429246a271ef12cf7e50cc31450eb51d97cf927682`
  （以 `scripts/build_binaries.sh` 重新编译为准；Docker 构建会生成镜像内副本）

**职责与契约**：作为联调服务拉起的“读取进程”，其 PID 即 API 返回的
`reader.pid` / `pid`。从 stdin（联调中是共享 PTY 的从端）**原样**循环
`read()` 直到凑满 `n` 字节（默认 5），不做行编辑、不做 CR/LF 转换、不擦除：

```text
用法：calib_head [read] <n> [--timeout-ms <ms>]
环境：CALIB_PROGRESS_FD=<fd>   每个 read 块向该 fd 写一行进度 JSON
stdout：恰好一行最终 JSON
```

最终 JSON 示例（验收五字节 `41 42 7F 43 0D`）：

```json
{"event":"result","pid":192,"want":5,"got":5,"complete":true,
 "timed_out":false,"eof":false,"io_error":false,
 "hex":"41427f430d","bytes":[65,66,127,67,13],"chunks":["41427f430d"]}
```

独立核验：

```bash
printf '\x41\x42\x7f\x43\x0d' | ./bin/calib_head read 5
# => "hex":"41427f430d","complete":true
```

### A.1.2 常驻录样号进程 `bin/sample_recorder`

- 源码：[`src/sample_recorder.c`](src/sample_recorder.c)
- 二进制：[`bin/sample_recorder`](bin/sample_recorder)
- 格式同为 x86-64 ELF；SHA-256：
  `66cec10d1fa94ef20352963ed6d35a1b39f268c63742da4454aa0154ae4a9dcd`

**职责与契约**：服务启动时拉起**一次**，整个联调期间 PID 不变。
PTY 处于 raw 模式，本进程实现键盘录号语义：

| 字节 | 行为 |
|---|---|
| `0x7F`（DEL）/ `0x08`（BS） | 退一格，删除样号缓冲末尾 |
| `0x0D`（CR）/ `0x0A`（LF，兼容） | 提交当前样号，上报 `submit` 并清空缓冲 |
| 其余字节 | 原样追加到样号缓冲（hex 全程可观测） |

控制管道（`REC_CTRL_FD`）接收 `PAUSE` / `RESUME` / `PING`：标定开始时
服务先发 `PAUSE` 再对本进程发 `SIGSTOP` 硬冻结（状态 `T`），冻结期间
本进程不会读取 PTY，但进程不退出、缓冲不丢；标定结束（或标定进程被
SIGKILL）后服务投递 `RESUME` 并发 `SIGCONT`，本进程继续编辑同一个样号。
状态管道（`REC_STATUS_FD`）逐块上报
`{"event":"state","read_hex":...,"buffer_hex":...,"submit":...}`。

### A.1.3 灯箱模拟进程 `bin/light_box`（新增）

- 源码：[`src/light_box.c`](src/light_box.c)（C11，无第三方依赖）
- 二进制：[`bin/light_box`](bin/light_box)
- 格式：同为本机 x86-64 ELF；**独立运行**，初始灯光为**日光（daylight）**。
- 由联调服务在启动时拉起一次（异常退出会自动重拉，初始仍为日光），PID 经
  `GET /api/lightbox/state` 与 `GET /api/processes` 暴露。

**职责与契约**：经 stdin 逐行接收命令，stdout 每行输出一个 JSON 事件，
内部用 `CLOCK_MONOTONIC` 打 `mono_ms` 时刻（服务据此换算到与标定字节相同的
墙钟时间轴）。stdout/stderr 已 `setvbuf(_IONBF)` 关闭全缓冲，保证管道下
事件实时可读。

| stdin 命令 | 作用 | stdout 事件 |
|---|---|---|
| `PING` | 健康探测 | `pong` |
| `LIGHT daylight\|warm` | 立即切光；熄灭时改恢复目标 | `state` / `light_deferred_until_relight` |
| `BLINK <off_ms> [delay_ms]` | 延时后熄灭片刻，再恢复**熄灭前的同一种光** | `blink_scheduled`、`off`、`relight`、`state` |
| `STATE` | 输出完整状态 | `state_reply` |
| `QUIT` | 结束进程 | `exit` |

独立核验：

```bash
./bin/light_box --demo 200          # 自灭 200ms 再亮（不读 stdin）
printf 'LIGHT warm\nBLINK 300 150\nSTATE\nQUIT\n' | ./bin/light_box
```

### A.1.4 `calib_head` 的暂停上报闸门（新增）

`calib_head` 新增 `--hold-after-full` 与环境变量 `CALIB_HOLD_FD`：读满
第 N 字节后不立即输出最终 JSON，而是在该 fd 上阻塞等放行（读到任意字节，
典型 `RELEASE\n`；fd 关闭也兜底放行），随后才输出带 `"held_back":true` 的
最终结果。联调服务据此实现“读完第五字节后暂停上报，再放行”。

---

## A.2 端口与字节约定

- 唯一输入口抽象为**一对伪终端**：服务持有 master，两个 ELF 以 slave 为
  stdin（不同时段只有当前属主读取）。所有测试字节都由服务
  `write(master, …)` 分次送入同一路径（如 `/dev/pts/0`，由
  `GET /api/state -> pty.path` 返回）。
- 十六进制传输大小写不敏感；`7F` = 127（DEL），`0D` = 13（CR），
  手输提交后内核规范模式下的 `0A` = 10（LF）。
- 色码块固定 **5 字节**；标定通道 raw 透传，任何字节值（含 `7F`、`0D`）
  都不得被解释或改写。

## A.3 标准验收序列与预期

| 编号 | 场景 | 输入（分次） | 预期观测 |
|---|---|---|---|
| S1 | 手输编辑 | `41` `42` `7F` `43` `0D` | 缓冲依次 `41→4142→41→4143→空`；提交样号 `4143`=`AC`；录号 PID 不变 |
| S2 | 旧手输规范设置对照 | 同 S1，经 `/api/diagnose/legacy` | `calib_head` PID 返回；实读 **`41 43 0A`**（3 字节），`block_formable=false` |
| S3 | 未就绪拒收 | 无标定会话时送 `01 02` | HTTP `409 CALIBRATION_NOT_READY`；不写 PTY；样号缓冲不变 |
| S4 | pending 待切 | 草稿 `4142` 时 `start(pending)` | `status=pending_switch,ready=false`；送色码 409；`7F 43 0D` 交号 AC 后自动 ready |
| S5 | 校正标定 | S4 就绪后逐字节送 `41 42 7F 43 0D` | `calib_head` 实读 `41427f430d`，`complete=true`；自动回 manual；录号 PID 同 S1 |
| S6 | preserve 保留草稿 | 草稿 `313233` 后 `start(preserve)` | 立即 ready；响应草稿仍 `313233`；标定 PID 为新 C2 |
| S7 | 强停残块作废 | 送 `AA` `BB` 后 `/kill` | SIGKILL C2；`residual=aabb`；`last_color_code=null`；回 manual；录号 PID 不变 |
| S8 | 强停后恢复 | 再送 `34` `7F` `0D` | 缓冲 `31323334→313233`；交号 `123`；录号 PID 仍为 R |
| S9 | 新块重启标定 | `start` 后送 `01 02` + `03 04 05` | 新标定 PID C3≠C2；收齐 `0102030405`，无残块污染 |
| S10 | preserve 完成后续改 | 草稿 `7879`→preserve→五字节 `10..50` 完成 | 回 manual 后草稿仍 `7879`；`7F` 后 `78`；`0D` 交号 `x` |

`scripts/selftest.py` 对 S1–S10 及接口形态共 **73 项断言**，最近一次
本地运行结果：`PASS=73 FAIL=0`（`scripts/run_e2e.sh` 自动复现）。

### A.3.1 灯箱 / 白板 / 测样验收序列（新增，L 系列）

| 编号 | 场景 | 操作 | 预期观测 |
|---|---|---|---|
| L1 | 灯箱初始日光 | `GET /api/lightbox/state` | `state=daylight, lit=true`，返回灯箱 PID 与 ELF 路径 |
| L2 | 切光 | `LIGHT warm` / `LIGHT daylight` | 状态实时切换；非法光种 400 |
| L3 | 延时闪灭 | `BLINK off=250 delay=150` | 延时后 `off`，到点 `relight` 恢复**熄灭前同一种光** |
| W1 | 缺省 generic 照旧 | `start` 不带 kind | 不产生白板/样片判定记录，旧行为不变 |
| W2 | 白板+多样片 | 白板后连测两张（同光常亮） | 样片 `accepted=true`，均引用同一白板会话号 |
| W3 | 测样途中闪灭 | 读到一半 `BLINK` | 样片 `accepted=false`，给 `LIGHT_INTERRUPTED` 等重测原因 |
| W4 | 换光失效与重标 | 暖光下用日白板测样 → 重标暖光白板 | 先判重测；重标后新样片 accepted 引用新白板 |
| W5 | 两字节强停沿用 | 重标白板读两字节即 kill，照明没变 | `whiteboard_kept=true`，沿用原白板会话号 |
| W6 | 两字节强停不沿用 | 同上但期间换光 | `whiteboard_kept=false`，`need_recalibrate=true` |
| W7 | 途中换光两策略 | `immediate` / `after_read` | 立即换光提示重测；after_read 读完才换、下张先重标 |
| H1 | 暂停上报 | `hold_after_full=true` 读满五字节 | 进程存活、`phase=holding`，`release` 后才出结果并回手输 |
| H2 | 暂停期换光 | holding 中 `LIGHT` 再 `release` | 不影响该张结论（accepted），但下一张须先重标白板 |
| T1 | 同一时间轴 | `GET /api/timeline?session_id=..` | 同时间轴给出实读首末字节与灯箱亮灭/换光，含两个 PID |

`scripts/selftest_lightbox.py` 对 L/W/H/T 系列共 **54 项断言**，最近一次
本地运行结果：`PASS=54 FAIL=0`。

## A.4 复现实验命令

```bash
docker compose up --build -d
python3 scripts/selftest.py http://127.0.0.1:8080            # 宿主：73 项
python3 scripts/selftest_lightbox.py http://127.0.0.1:8080   # 宿主：54 项
docker compose --profile test run --rm selftest              # 容器网络内（两套）
scripts/demo_curl.sh http://127.0.0.1:8080                   # 逐步 curl 演示
```

## A.5 安全与边界说明

- 服务仅绑定运维指定地址；无鉴权（联调工具，默认监听容器内 8080 并由
  Compose 映射到宿主）。如需暴露到不可信网络，请在 Compose 前加反向代理
  与访问控制。
- 三个 ELF 均由本仓库 C 源码在交付环境/镜像内编译，未使用任何下载的
  第三方二进制；`bin/` 下二进制可随时用 `scripts/build_binaries.sh` 重建。
- 强停只发送 `SIGKILL` 给当前标定子进程；录号进程、灯箱进程与服务自身不受
  影响。灯箱进程异常退出时服务会自动重拉（初始仍为日光），并在时间轴记录
  `lightbox_restart`。
