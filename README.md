# 校色台同口联调 API（样号录入 × 五字节色码标定）

> **附录号：`APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB`**
> 对应平台基线：`solo-baseline-920b01a6-2dd2-4dce-9617-9572c8b738db`
>
> 本仓库交付：一个可经 **Docker Compose** 启动的联调服务、一份带附录号的
> 附录交付单（[`APPENDIX.md`](APPENDIX.md)）、标定用的 **Linux ELF 程序**
> [`bin/calib_head`](bin/calib_head)（源码 [`src/calib_head.c`](src/calib_head.c)）、
> 常驻键盘录号进程 ELF [`bin/sample_recorder`](bin/sample_recorder)
> （源码 [`src/sample_recorder.c`](src/sample_recorder.c)），以及独立运行的
> **灯箱模拟 ELF** [`bin/light_box`](bin/light_box)
> （源码 [`src/light_box.c`](src/light_box.c)，初始日光）。

校色台平时用键盘录样号（`7F` 退一格、`0D` 提交）；接上标定头后，**同一个
输入口（同一个伪终端）** 要原样收五字节色码。色码缺字节时，维修员需要看到
“标定程序实际读到了什么”。本服务把这条链路做成可分次喂字节、可观测
**读取进程 PID / 实读字节 / 已收样号或色码** 的 HTTP 联调 API，并完整实现
任务书要求的切换、拒收、待切、强停作废与进程不重启等语义。

在五字节标定之上，本版新增“**标白板 / 测样 + 灯箱联动**”：标定申请可选
`kind=whiteboard|sample`（不选照旧），服务随附独立灯箱模拟进程，可经 API
切日光/暖光、安排延时闪灭，并按“**从白板首字节到样片末字节须一直亮着同一
种光**”自动给出每张样片的白板会话号或重测原因，同时在同一时间轴对齐标定
实读字节与灯箱亮灭/换光时刻（含两个 PID）。

---

## 1. 快速开始（Docker Compose）

```bash
# 在仓库根目录
docker compose up --build -d

# 看日志 / 健康
docker compose logs -f joint-debug-api
curl http://127.0.0.1:8080/healthz

# 浏览器打开维修控制台
#   http://127.0.0.1:8080/
```

宿主端口可用 `CCJD_PORT` 覆盖，例如 `CCJD_PORT=18080 docker compose up -d`。

容器内一键全量验收（可选 profile）：

```bash
docker compose --profile test run --rm selftest
# 或在宿主机对已映射端口运行
python3 scripts/selftest.py http://127.0.0.1:8080
```

镜像为多阶段构建：`gcc:12-bookworm` 从 C 源码编译两个 ELF，运行时为
`python:3.11-slim-bookworm`，**服务只使用 Python 标准库，无 pip 依赖**。

### 不使用 Docker 直接运行（Debian 12 / gcc 12 已验证）

```bash
./scripts/build_binaries.sh          # 生成 bin/calib_head、bin/sample_recorder、bin/light_box
python3 app/server.py                # 默认 0.0.0.0:8080；PORT=8099 可改
python3 scripts/selftest.py http://127.0.0.1:8080
# 或一键： ./scripts/run_e2e.sh       # 自动构建 + 起 127.0.0.1:8099 + 全量自测
```

---

## 2. 维修控制台

浏览器打开 `http://<服务地址>:8080/`（[`app/static/index.html`](app/static/index.html)，
零外部依赖）：实时显示 PTY 路径、录号进程 PID/ELF/样号缓冲、标定进程
PID/阶段/实读 hex、最近色码、**灯箱进程 PID/亮灭/光种/闪灭挂起、白板基准与
样片结论**、事件流与原始状态 JSON；可点击完成全部场景：

- 手输字节（逐字节分次或整批），一键演练 `41 42 7F 43 0D`；
- 选择 `pending` / `preserve` 策略、`generic`/`whiteboard`/`sample` 用途与
  `hold_after_full` 申请标定、逐字节送色码、放行暂停、SIGKILL 强停；
- 灯箱切日光/暖光（立即或读完再换）、安排延时闪灭、查看合并时间轴；
- 运行“遗留规范设置对照试验”，直观看到旧设置下标定程序只读到 `41 43 0A`。

---

## 3. API 速览（完整字段见 [`docs/API.md`](docs/API.md) 与 `GET /api/contract`）

所有请求/响应均为 JSON；字节统一用十六进制表达，支持
`"41 42 7F"`、`"41427f"`、`"0x41,0x42"`、`[65,66,127]`、`{"bytes":[...]}`、
原始 `application/octet-stream` 等形式。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| GET | `/api/meta` | 附录号、ELF 路径、字节语义 |
| GET | `/api/contract` | 端点契约 + 标准场景字节序列 |
| GET | `/api/state` | 全量状态（模式、两个进程 PID、缓冲、实读、事件序号） |
| GET | `/api/events?after=N` | 事件流增量拉取 |
| GET | `/api/processes` | 读取进程 PID 与 `/proc/<pid>/exe` 指向的 ELF |
| POST | `/api/manual/keys` | 向**手输通道**送一批键字节；`7F` 退格、`0D` 交号 |
| POST | `/api/calibration/start` | 申请标定，body `{"policy":"pending"\|"preserve","kind":"generic"\|"whiteboard"\|"sample","hold_after_full":bool}` |
| POST | `/api/calibration/bytes` | 向**标定通道**送色码字节；未就绪 → `409` |
| POST | `/api/calibration/kill` | `SIGKILL` 强停标定进程，残块作废，回手输；白板两字节强停且照明没变则沿用原白板 |
| POST | `/api/calibration/release` | 放行“读满第五字节暂停上报”的标定程序，使其输出最终结果 |
| GET | `/api/lightbox/state` | 灯箱进程 PID / 亮灭 / 当前光种 / 闪灭挂起状态 |
| POST | `/api/lightbox/light` | 切日光/暖光；`when=immediate`（途中换光提示重测）或 `after_read`（读完/中止再换） |
| POST | `/api/lightbox/blink` | 延时闪灭：`{"off_ms":300,"delay_ms":0}`，自灭片刻后恢复熄灭前的同一种光 |
| GET | `/api/timeline?session_id=cal-..` | 按会话号在同一时间轴给出标定实读首末字节与灯箱亮灭/换光（含两个 PID） |
| GET | `/api/records` | 白板记录、每张样片结论（白板会话号或重测原因）、重标标记 |
| POST | `/api/diagnose/legacy` | 旧“手输规范设置”对照：真实 `calib_head` 读同一序列 |
| POST | `/api/send` | 统一发送入口，`channel=auto\|manual\|calibration` |

每个发送响应都在顶层给出题面三要素：

```json
{
  "ok": true, "channel": "manual", "mode": "manual",
  "pid": 212,                 // 实际读取进程的 PID（手输=录号 ELF；标定=calib_head ELF）
  "read_hex": "4143",         // 该读取进程本次实读字节
  "read_bytes": [65, 67],
  "sample_number": "AC",      // 已收样号（缓冲文本或刚提交的样号）
  "sample_hex": "4143",
  "reader": { "role": "sample_recorder", "exe": "/app/bin/sample_recorder", ... },
  "sample": { "buffer_hex": "4143", "buffer_text": "AC", "submitted": {...} },
  "calibration": null
}
```

标定通道响应同理，顶层为 `pid / read_hex / color_hex`，并带
`color_code.{got,want,complete,hex}` 与 `calibration.result`（ELF 最终 JSON）。

---

## 4. 任务书场景 ↔ 实现/验证对照

### 4.1 手输编辑：`41 42 7F 43 0D` → 样号 `AC`

逐字节 `POST /api/manual/keys`：

| 送入 | 录号进程实读 | 样号缓冲 |
|---|---|---|
| `41` A | `41` | `41` = `A` |
| `42` B | `42` | `4142` = `AB` |
| `7F` DEL | `7f`（退一格） | `41` = `A` |
| `43` C | `43` | `4143` = `AC` |
| `0D` CR | `0d`（提交） | 缓冲清空，`submitted={hex:"4143",text:"AC"}` |

### 4.2 故障复现（“少字节”的根因）：手输规范设置下标定程序只读到 `41 43 0A`

`POST /api/diagnose/legacy` 会把同一 PTY 切到**规范行规程**
（`ICANON | ICRNL`、`VERASE=0x7F`、关闭回显），拉起交付的 `calib_head`
（`read 5 --timeout-ms`），再把 `41 42 7F 43 0D` **逐字节 write 到同一 master**：

- `7F` 被内核行规程当作擦除键，删掉缓冲里的 `42`；
- `0D` 经 `ICRNL` 翻译成 `0A`；
- 标定程序的一次 `read()` 只拿到整行 `41 43 0A`（3 字节），
  响应 `read_hex="41430a"`、`got=3`、`block_formable=false` —— **凑不成五字节块**。

这正是“色码少了字节”的现场证据，且读取者是真实 ELF（响应返回其 PID 与
`/proc/<pid>/exe → .../bin/calib_head`）。

### 4.3 校正后：raw 标定通道原样收齐五字节，随后回到手输

`POST /api/calibration/start` 后服务把 PTY 置为 raw、暂停（非重启）常驻
录号进程并拉起 `calib_head read 5`；分次送入
`41 42 7F 43 0D`（故意包含 `7F`/`0D`），标定程序**原样**读到
`41427f430d`，`complete=true`；ELF 退出后服务自动 `RESUME` 原录号进程、
`mode` 回到 `manual`，`GET /api/state` 中 `recorder.pid` 全程不变。

### 4.4 样号没输完就申请标定：两种都支持，用 `policy` 选择

- **`policy=pending`（默认，对应“可以报待切，交号后就绪”）**：样号缓冲非空时
  `start` 返回 `200 {"status":"pending_switch","ready":false,"code":"PENDING_SWITCH"}`，
  模式 `pending_switch`，录号进程继续可用；维修员用 `7F/0D` 交号后，
  服务经事件回调**自动切换**到标定就绪（也可再次显式 `start`）。
- **`policy=preserve`（对应“也可以立即就绪，标定结束后能接着改原样号”）**：
  无论草稿是否为空都立即就绪；录号进程先收到协作 `PAUSE` 再被 `SIGSTOP`
  硬冻结（`/proc/<pid>/stat` 状态 `T`），其内存中的样号草稿保留、PID 不变；
  标定正常收齐（或被强停）后投递 `RESUME` 并 `SIGCONT` 恢复同一个进程，
  原草稿仍在，可继续退格/交号。

### 4.5 就绪前送色码一律拒收，不改样号

标定会话不存在或未就绪时调用 `POST /api/calibration/bytes` 返回
`409 CALIBRATION_NOT_READY`，服务**不向 PTY 写入任何字节**，响应的
`error.sample_buffer_hex` 回显当前样号缓冲；自测断言拒收前后缓冲一致。
待切期间送色码同样拒收。

### 4.6 读完前两字节后强停：残块作废，录号进程不重启，下次从新块开始

1. `preserve` 打草稿 `123` → 申请标定（PID `C2`）；
2. 分两次送 `AA`、`BB`，`GET /api/state` 可见 `calibration.got=2,hex="aabb"`；
3. `POST /api/calibration/kill`：对 `C2` 发 **SIGKILL** 并回收，返回
   `status=aborted,killed_pid=C2,residual={hex:"aabb"}`；服务执行
   `tcflush(TCIFLUSH)`、把 `last_color_code` 置空（**残块作废**）、
   对**同一个**录号 PID 发 `RESUME`（`recorder_restarted=false`）；
4. 录号进程仍能 `34 → 7F`（退掉新增字符）→ `0D` 交号 `123`，PID 始终为 `R`；
5. 再次 `start` 得到**新的**标定 PID `C3`（≠ `C2`），送 `01 02` + `03 04 05`
   收齐 `0102030405`，证明下次标定从干净新块开始，无 `AABB` 残留。

以上全部由 [`scripts/selftest.py`](scripts/selftest.py) 自动断言
（当前 **73 项检查全部通过**），并可在 Docker 网络内对
`http://joint-debug-api:8080` 运行。

### 4.7 “标白板 / 测样”选项与灯箱联动（不选时照旧）

`POST /api/calibration/start` 在 `policy` 之外新增两个可选字段：

| 字段 | 取值 | 说明 |
|---|---|---|
| `kind` | `generic`（默认）/ `whiteboard` / `sample` | 不选 `generic` 时与旧版完全一致；`whiteboard`=标白板，`sample`=测样 |
| `hold_after_full` | `true`/`false` | 读满第五字节后暂停上报，等 `/api/calibration/release` 放行 |

随服务拉起独立灯箱 ELF（**初始日光**），经 API 控制：

```bash
# 查灯箱进程 PID / 状态
curl -s $B/api/lightbox/state
# 切日光 / 暖光（途中立即换光会提示重测）
curl -s -X POST $B/api/lightbox/light -d '{"light":"warm"}'
# 等本次读完或中止再换（读取期间灯箱不变）
curl -s -X POST $B/api/lightbox/light -d '{"light":"daylight","when":"after_read"}'
# 延时 150ms 后熄灭 300ms，再自动恢复熄灭前的同一种光
curl -s -X POST $B/api/lightbox/blink -d '{"off_ms":300,"delay_ms":150}'
```

### 4.8 白板基准与样片结论（给白板会话号或重测原因）

- 以**最近一次读齐的白板**为当前基准（`GET /api/records -> current_whiteboard`）。
- 样片有效当且仅当**从白板首字节到样片末字节一直亮着同一种光**；有效时
  `samples[].accepted=true` 并给 `whiteboard_session_id`，否则给
  `retry_reasons`（熄灭、换光、光种不符、缺白板、需重标等）。

```bash
curl -s -X POST $B/api/calibration/start -d '{"policy":"preserve","kind":"whiteboard"}'
for h in 11 22 33 44 55; do curl -s -X POST $B/api/calibration/bytes -d "{\"hex\":\"$h\"}"; done
curl -s -X POST $B/api/calibration/start -d '{"policy":"preserve","kind":"sample"}'
for h in 61 62 63 64 65; do curl -s -X POST $B/api/calibration/bytes -d "{\"hex\":\"$h\"}"; done
curl -s $B/api/records   # accepted=true + whiteboard_session_id
```

### 4.9 重标白板只读两字节即强停：照明没变则沿用原白板

重标 `kind=whiteboard` 时若只读两字节就 `/kill`：服务比对该部分读取窗口内
的灯箱时间轴——**照明没变 → `whiteboard_kept=true` 并沿用原白板会话号**；
期间换过光/灭过 → 不沿用并要求重标。

### 4.10 同一时间轴：标定实读首末字节 × 灯箱亮灭/换光（双 PID）

`GET /api/timeline?session_id=cal-..` 返回合并时间轴，每条事件带 `source`
（`calib_head`/`light_box`）、对应进程 `pid`、墙钟 `ts`；字节事件含当时
灯箱状态，灯箱事件含 off/relight/change，可直接看出“哪些字节是在灭灯时读的”。

### 4.11 读满暂停上报（hold）与放行；暂停期间换光不影响本张

```bash
curl -s -X POST $B/api/calibration/start \
  -d '{"policy":"preserve","kind":"sample","hold_after_full":true}'
# 送满五字节后：calib_head 存活、phase=holding，不输出最终 JSON
curl -s $B/api/state | jq '.calibration | {phase,holding,got}'
curl -s -X POST $B/api/lightbox/light -d '{"light":"warm"}'   # 暂停期间换光
curl -s -X POST $B/api/calibration/release                    # 放行后才出结果
```

暂停期间的换光/闪灭**不影响这张样片的结论**（结论窗口止于第五字节），但服务
置 `need_recalibrate=true`，**下一张须先重标白板**。

以上新增场景由 [`scripts/selftest_lightbox.py`](scripts/selftest_lightbox.py)
自动断言（当前 **54 项检查全部通过**）。

---

## 5. 进程与 PTY 拓扑

```
                    ┌──────────────────────────────────────────────┐
                    │  Docker 容器 / 主机  python3 app/server.py     │
                    │                                                │
   HTTP 客户端 ─────▶│  ThreadingHTTPServer (8080)                   │
   (维修员/自测/     │     └─ Session（状态机 + Condition 串行化）      │
    评测脚本/UI)    │           │ write() 每批字节                    │
                    │           ▼                                    │
                    │   PTY master  ───── 内核行规程/raw ── PTY slave │
                    │           ▲                    │              │
                    │           │ 状态 JSON 行(管道)  ▼              │
                    │           │   ┌─────────────────────┐          │
                    │           └───│ sample_recorder ELF │ 常驻 PID R│
                    │  PAUSE/RESUME │ 7F 退格 / 0D 交号    │ (不重启)  │
                    │  +SIGSTOP/CONT│ 控制管道+信号交接     │ T→S      │
                    │   (控制管道)   └─────────────────────┘          │
                    │                ▲ stdin = slave                  │
                    │                │ 每次标定按需拉起                 │
                    │           ┌────┴──────────────┐                │
                    │           │ calib_head ELF PID C│ read 满 5 字节 │
                    │           │ 进度管道→服务; stdout→最终 JSON     │
                    │           └─────────────────────┘                │
                    └──────────────────────────────────────────────┘
```

- PTY 由 `pty.openpty()` 创建，路径如 `/dev/pts/0`，通过 `GET /api/state`
  的 `pty.path` 返回；标准 Docker（无需 privileged）即可分配。
- 手输模式 termios 为 raw，行编辑在 `sample_recorder` 用户态完成，语义与
  键盘录号台一致，且每个 `read()` 块都回传 `read_hex` 作为“实读字节”。
- 标定/对照试验开始前，服务经控制管道通知 `PAUSE` 并对录号进程发
  `SIGSTOP`（读 `/proc/<pid>/stat` 确认进入 `T` 态）——冻结期间它不可能
  抢读 PTY 字节；结束后投递 `RESUME` 并 `SIGCONT` 恢复**同一个 PID**。
  这样既保证读取属主唯一，又满足“原录号进程不重启”。
- 遗留对照试验临时切回规范 termios 来**复现旧故障**；结束后恢复 raw。
- 强停只对 `calib_head` 发 `SIGKILL`；录号进程始终存活并被 `SIGCONT` 恢复。

---

## 6. 目录结构

```
.
├── README.md                  本文件
├── APPENDIX.md                附录号交付单（编号 / ELF 指纹 / 约定 / 验收）
├── Dockerfile                 多阶段构建（gcc 编译 ELF + python:3.11-slim）
├── docker-compose.yml         一键启动；含可选 selftest profile
├── .dockerignore
├── requirements.txt           空依赖说明（仅标准库）
├── app/
│   ├── server.py              联调 API + PTY/灯箱/状态机编排（单文件标准库）
│   └── static/index.html      维修网页控制台（零依赖）
├── src/
│   ├── calib_head.c           标定五字节读取 ELF 源码（含 --hold-after-full）
│   ├── sample_recorder.c      常驻录号进程 ELF 源码
│   └── light_box.c            独立灯箱模拟 ELF 源码（初始日光/切光/闪灭）
├── bin/
│   ├── calib_head             已编译 Linux x86-64 ELF（附录交付物）
│   ├── sample_recorder        已编译 Linux x86-64 ELF
│   └── light_box              已编译 Linux x86-64 ELF（灯箱模拟）
├── scripts/
│   ├── build_binaries.sh      gcc 编译三个 ELF
│   ├── selftest.py            73 项端到端断言（纯标准库）
│   ├── selftest_lightbox.py   54 项灯箱/白板/测样/暂停断言（纯标准库）
│   ├── run_e2e.sh             本地一键：构建+起服务+两套自测
│   └── demo_curl.sh           按任务书顺序的 curl 联调演示
└── docs/
    ├── API.md                 API 字段与状态机详细参考
    └── 附录-A-联调API与标定ELF.md   附录正文
```

---

## 7. 故障排查

- **容器起不来 / 8080 被占**：`CCJD_PORT=18080 docker compose up -d`，或
  改 `.env`/环境变量；`docker compose logs joint-debug-api` 看日志。
- **`/api/state` 里 recorder 为 dead 或 exe 为 null**：镜像内
  `/app/bin/sample_recorder` 缺失或无执行位；重新 `docker compose build`
  （多阶段会从 `src/` 编译）。本地运行先 `./scripts/build_binaries.sh`。
- **标定响应一直 `got=0`**：确认已 `POST /api/calibration/start` 且
  `status=ready`；未就绪送字节会收到 409（这是设计行为）。
- **想直接验证 ELF 本身**：
  ```bash
  printf '\x41\x42\x7f\x43\x0d' | ./bin/calib_head read 5
  printf 'AC\r' | ./bin/calib_head read 5 --timeout-ms 300   # 管道 EOF/超时
  ```
- **复现“少字节”**：`POST /api/diagnose/legacy`，预期 `read_hex=41430a`；
  校正路径见 4.3，预期 `41427f430d`。
- **重新跑验收**：`python3 scripts/selftest.py http://127.0.0.1:8080`，
  或 `./scripts/run_e2e.sh`（默认本机 8099）。
