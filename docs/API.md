# 联调 API 参考（v1.0.0 · 附录号 `APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB`）

- Base URL：`http://<host>:8080`（容器内同样监听 8080；可用 `PORT`/`HOST` 改）
- 编码：请求/响应均为 `application/json; charset=utf-8`（原始字节可用
  `application/octet-stream` body）
- 字节表示：十六进制字符串 `"41 42 7f"` / `"41427f"` / `"0x41,0x42"`，
  或整数数组 `[65,66,127]`；字段名 `hex` / `bytes` / `hex_bytes` / `base64` / `text`
- 错误形态：HTTP 4xx/5xx， body 为
  `{"ok":false,"error":{"code":"...","message":"...", ...附加字段}}`

另有机器可读契约：`GET /api/contract`（含全部路径与标准场景字节序列）。
网页控制台：`GET /`。

---

## 1. 状态模型

`GET /api/state` 返回（同时平铺在顶层与 `state` 字段，兼容两种客户端）：

```jsonc
{
  "ok": true,
  "mode": "manual",          // manual | pending_switch | calibrating
  "pending_switch": false,
  "policy": "pending",       // pending | preserve
  "pty": { "path": "/dev/pts/0" },
  "recorder": {
    "role": "sample_recorder",
    "pid": 212,              // 常驻录号进程，生命周期内不变
    "alive": true,
    "exe": "/app/bin/sample_recorder",
    "paused": false,         // 标定交接期间为 true（配合 SIGSTOP 冻结）
    "signal_stopped": false, // 是否正被 SIGSTOP 冻结（/proc state=T）
    "proc_state": "S",       // /proc/<pid>/stat 状态：S/R/T/Z ...
    "ready": true,
    "read_seq": 12,
    "buffer_hex": "4143",    // 当前未交号的样号
    "buffer_text": "AC",
    "last_read_hex": "0d",   // 最近一次 read() 实读
    "last_read_bytes": [13],
    "last_submitted": {"seq": 1, "hex": "4143", "text": "AC", "ts": 1797...},
    "samples": [ ... ]       // 最近 20 条交号
  },
  "calibration": null,       // 活动标定会话；无则 null
  "last_calibration": { ... },   // 最近一次（含 complete/aborted）快照
  "last_color_code": {"session_id":"cal-..","pid":736,"kind":"whiteboard",
                      "hex":"41427f430d","bytes":[...],"received_at":...},
  "lightbox": {"role":"light_box","pid":863,"alive":true,"state":"daylight",
               "lit":true,"resume_state":"daylight","pending_blink":false,...},
  "current_whiteboard": { ... } | null,   // 最近一次读齐且有效的白板
  "whiteboards": [ ... ],                 // 白板历史
  "samples": [ ... ],                     // 每张测样的有效/重测结论
  "need_recalibrate": false,              // 照明变化后下一张须先重标白板
  "pending_light_when_done": null,        // “读完再换”的待执行换光
  "latest_event_seq": 88
}
```

`calibration` 对象：

```jsonc
{
  "session_id": "cal-771db9ccca15",
  "pid": 736, "alive": false,
  "exe": "/app/bin/calib_head",
  "want": 5, "got": 5, "remaining": 0,
  "hex": "41427f430d", "bytes": [65,66,127,67,13],
  "phase": "complete",       // ready | receiving | complete | aborted
  "progress": [{"got":1,"hex":"41","chunk_hex":"41"}, ...],
  "result": { "event":"result", "pid":736, "complete":true, ... },
  "started_at":..., "finished_at":...
}
```

### 状态机

```
                 启动
                  │
                  ▼
            ┌───────────┐  start(pending) 且 buffer 非空
            │  manual   │ ───────────────────────────────▶ ┌────────────────┐
            │ 录号进程读 │                                   │ pending_switch │
            │ 7F/0D 编辑 │ ◀───────────────  交号(0D)事件自动切换 ──────────┤
            └─────┬─────┘                                                  │
                  │ start(pending) 且缓冲空 / start(preserve)               │
                  ▼                                                        │
            ┌─────────────┐  收满5字节(complete)      ┌──────────────┐    │
            │ calibrating │ ───────────────────────▶ │  manual       │◀───┘
            │ calib_head  │  自动 RESUME 录号进程      │ (同一 R PID) │
            └─────┬───────┘                          └──────────────┘
                  │ POST /kill (SIGKILL)
                  ▼
            aborted（残块作废，tcflush，RESUME 录号进程）→ manual
```

- `pending_switch` 下录号进程仍在读取；`0D` 交号事件触发服务自动调用切换。
- 任何模式下，`/api/calibration/bytes` 仅在存在活动且未终态的标定会话时接受。

---

## 2. 端点明细

### GET /healthz
`200 {"ok":true,"service":...,"version":"1.0.0","time":...}`

### GET /api/meta
附录号、基线号、两个 ELF 的配置路径与存在性、字节语义、策略列表、文档清单。

### GET /api/contract
机器可读契约：端点列表 + `canonical_scenarios`（S1–S10 的标准输入/预期）。

### GET /api/state
见第 1 节。别名：`/api/status`、`/state`、`/status`、`/api/session`。

### GET /api/events?after=<seq>&limit=<n>
返回 `{"ok":true,"events":[{seq,ts,type,detail}],"latest_seq":N}`。
事件类型：`service_start`、`manual_read`、`sample_submitted`、
`calibration_pending`、`calibration_started`、`calibration_progress`、
`calibration_completed`、`calibration_aborted`、`legacy_trial`、
`switch_to_manual`，以及灯箱/暂停相关：`lightbox_start`、`lightbox_exit`、
`light_change`、`light_change_deferred`、`light_off`、`light_relight`、
`blink_scheduled`、`light_change_request`、`light_change_deferred_request`、
`blink_request`、`pending_light_applied`、`recalibration_required`、
`sample_retriable`、`calibration_hold_waiting`、`calibration_hold_released`、
`calibration_release_requested`。

### GET /api/processes
`{"ok":true,"recorder":{...},"active_calibration":{...}|null,"last_calibration":{...}}`。
其中 `exe` 来自容器内 `/proc/<pid>/exe`（进程退出后回退为配置的 ELF 路径）。

### POST /api/manual/keys
向手输通道送一批键字节（可一次多字节，也可逐次单字节）。

请求：`{"hex":"41 42 7F 43 0D"}` 或 `{"bytes":[65,66,127,67,13]}` 或
原始字节流。别名：`/api/manual/send`、`/api/key`、`/api/keyboard`、
`/api/keys`、`/api/sample/keys`、`/api/record/keys`、`/api/keyboard/send`、
`/api/manual/input`。

成功响应（逐字节 `41` 示例）：

```json
{
  "ok": true, "channel": "manual", "mode": "manual",
  "sent": {"hex":"41","bytes":[65]},
  "pid": 212, "read_hex": "41", "read_bytes": [65],
  "sample_number": "A", "sample_hex": "41",
  "reader": {"role":"sample_recorder","pid":212,"alive":true,
             "exe":"/app/bin/sample_recorder","read_hex":"41","read_bytes":[65]},
  "sample": {"buffer_hex":"41","buffer_text":"A","submitted":null},
  "received": {"kind":"sample","hex":"41","text":"A"},
  "calibration": null
}
```

在 `0D` 那一批，`sample.submitted` 为 `{"seq":n,"hex":"4143","text":"AC",...}`，
且 `sample_number/sample_hex` 取刚提交的值。

错误：`400 EMPTY_BYTES`（无字节）、`400 BAD_HEX`、
`409 MANUAL_CHANNEL_BUSY`（标定进行中仍向手输通道写字节）。

### POST /api/calibration/start
申请标定。请求体：`{"policy":"pending"}`（默认）或 `{"policy":"preserve"}`。
也支持 query `?policy=`。别名：`/api/calibrate/start`、`/api/calibration/begin`、
`/api/calibration/ready`、`/api/calib/start`、`/api/calibrate`、
`/api/calibration/request`、`/api/calibration/switch`、
`/api/mode/calibration`、`/api/calibration/activate`。

**新增“标白板 / 测样”选项 `kind`（缺省 `generic`，不选时行为与旧版完全一致）：**

| kind | 含义 | 读齐五字节后的处理 |
|---|---|---|
| `generic`（默认） | 通用五字节色码 | 只记色码，不参与白板/样片判定（旧行为） |
| `whiteboard` | 标白板 | 灯光有效则设为“当前白板基准”，以最近一次读齐者为准 |
| `sample` | 测样 | 按“从白板首字节到样片末字节一直亮着同一种光”给有效/重测结论 |

请求体还支持 `hold_after_full`（布尔）：为 `true` 时拉起的 `calib_head`
带 `--hold-after-full`，读满第五字节后**暂停上报**（进程存活、不输出最终
JSON、`phase=holding`），直到调用 `POST /api/calibration/release` 放行。

```jsonc
// 标白板
{"policy":"preserve","kind":"whiteboard"}
// 测样，并在读满后暂停上报
{"policy":"preserve","kind":"sample","hold_after_full":true}
```

**pending + 缓冲非空 → 200 待切：**

```json
{"status":"pending_switch","ready":false,"mode":"pending_switch","policy":"pending",
 "code":"PENDING_SWITCH",
 "message_zh":"样号尚未提交（7F 退格 / 0D 交号）；交号后自动切换到标定就绪。",
 "sample": {"pid":212,"buffer_hex":"4142","buffer_text":"AB", ...},
 "calibration": null}
```

**否则 → 200 就绪：**

```json
{"status":"ready","ready":true,"mode":"calibrating","policy":"preserve",
 "code":"CALIBRATION_READY","message_zh":"标定头已就绪：请分次送入五字节色码。",
 "calibration": {"session_id":"cal-..","pid":736,"phase":"ready","want":5,"got":0,...},
 "sample": {"buffer_hex":"313233","buffer_text":"123", ...}}
```

重复调用且已有活动会话时返回 `already_active:true` 与当前会话。
非法 policy → `400 BAD_POLICY`。

### POST /api/calibration/bytes
向活动标定会话送色码字节。别名：`/api/calibration/send`、
`/api/calibrate/bytes`、`/api/calib/send`、`/api/calibration/color`、
`/api/color`、`/api/calibrate/color`、`/api/calibration/color-bytes`、
`/api/head/send`、`/api/calibration/hex`。

服务写入 PTY master 后等待 `calib_head` 进度回填；若本批凑满 5 字节，
会继续等待 ELF 终态 JSON 与自动回手输收尾，因此最后一个响应通常已包含
`calibration.result` 且 `mode="manual"`。

成功响应关键字段：`pid`（标定 ELF PID）、`read_hex/read_bytes`（累计实读）、
`color_hex/color_bytes`、`color_code:{want,got,remaining,hex,bytes,complete,phase}`、
`reader`、`sample`（当前样号，preserve 草稿不受影响）、`calibration`。

**未就绪 → 409（拒收，不写 PTY，不改样号）：**

```json
{"ok":false,"error":{
  "code":"CALIBRATION_NOT_READY",
  "message":"标定尚未就绪：请先 POST /api/calibration/start；就绪前送入的色码已拒收，样号未被修改。",
  "mode":"manual","pending_switch":false,
  "sample_buffer_hex":"",
  "hint":"pending 策略下需先用 0D 提交样号；或使用 policy=preserve 立即就绪。"}}
```

### POST /api/calibration/kill
对活动标定进程发 `SIGKILL`、回收、`tcflush`、残块作废、RESUME 原录号进程。
别名：`/api/calibration/stop`、`/api/calibration/abort`、`/api/calibrate/kill`、
`/api/calib/kill`、`/api/kill`、`/api/calibration/force-kill`、
`/api/calibration/kill-process`。

```json
{"ok":true,"status":"aborted","code":"CALIBRATION_KILLED_RESIDUAL_DISCARDED",
 "message_zh":"标定进程已被 SIGKILL 强停，已读残块作废；原录号进程未重启。",
 "killed_pid":736,
 "residual":{"got":2,"hex":"aabb","bytes":[170,187]},
 "discarded_color_code":{"got":2,"hex":"aabb","bytes":[170,187]},
 "mode":"manual",
 "recorder":{"pid":212,"alive":true,"buffer_hex":"313233", ...},
 "recorder_restarted":false}
```

无活动会话 → `409 NO_ACTIVE_CALIBRATION`。

白板重标（`kind=whiteboard`）只读两字节就被强停时，响应额外给出
`whiteboard_kept`：**照明没变则沿用原白板**（`whiteboard_kept=true`、
`kept_whiteboard_session_id` 指向原白板）；期间照明已变则不沿用。

### POST /api/calibration/release
放行处于“读满第五字节暂停上报”（`hold_after_full=true`、`phase=holding`）
的标定程序：向其闸门写 `RELEASE`，`calib_head` 随后输出最终 JSON，服务完成
白板/样片判定并回到手输。无 hold 会话时返回 `409 NOT_HOLDABLE`。

```json
{"ok":true,"released":true,"mode":"manual",
 "sample_verdict":{"accepted":true,"whiteboard_session_id":"cal-..", ...}}
```

**暂停上报期间换光不影响这张样片的结论**（结论只看读到第五字节为止的窗口），
但服务会置 `need_recalibrate=true`，下一张样片须先重标白板。

---

## 2A. 灯箱模拟（独立 light_box ELF）

服务启动时随附拉起独立 ELF `bin/light_box`，**初始为日光（daylight）**。
它内部用 `CLOCK_MONOTONIC` 打时刻，服务在首个事件时标定 mono→墙钟偏移，
从而把灯箱亮灭/换光与标定字节画到同一时间轴。

### GET /api/lightbox/state
返回灯箱进程 PID、`/proc/<pid>/exe`、`state`（daylight/warm/off）、
`lit`、`resume_state`（熄灭期间的恢复目标光）、`pending_blink` 等。
别名：`/api/lightbox`、`/api/light/state`、`/api/lightbox/status`。

### POST /api/lightbox/light
切换日光/暖光。请求体：
`{"light":"daylight|warm","when":"immediate|after_read"}`。

- `when=immediate`（默认）：立即切换。若在测样途中，响应 `note_zh` 提示
  本次样片需重测，并置 `need_recalibrate=true`。
- `when=after_read`：测样进行中则登记“等本次读完或中止再换”
  （`deferred:true, apply_after_session:<sid>`），读取期间灯箱不变，
  会话结束后自动换光，下一张须先重标白板。
- 灯箱处于熄灭（off）时，改的是“恢复目标光”，亮灯后生效
  （`deferred_until_relight:true`）。
- 非法光种 → `400 BAD_LIGHT`。

别名：`/api/light/set`、`/api/lightbox/switch`、`/api/light/switch`。

### POST /api/lightbox/blink
安排一次闪灭：`{"off_ms":300,"delay_ms":0}`。灯箱在 `delay_ms` 后自行
熄灭 `off_ms` 毫秒，再**自动恢复熄灭前的同一种光**（`resume_state`）。
`off_ms∈[1,600000]`、`delay_ms∈[0,600000]`，越界 → `400 BAD_BLINK`。
别名：`/api/light/blink`、`/api/lightbox/delay-off`。

### GET /api/timeline?session_id=cal-..
按会话号把标定程序**实读首末字节**与灯箱**亮灭/换光**时刻合并到同一时间轴，
并同时给出两个进程 PID：

```jsonc
{
 "session_id":"cal-..","calibration_pid":888,"lightbox_pid":863,"kind":"sample",
 "first_byte_at":1797..,"last_byte_at":1797..,
 "timeline":[
   {"ts":..,"source":"calib_head","pid":888,"type":"byte_read",
    "detail":{"byte_index":1,"hex":"71","lightbox_state":"daylight"}},
   {"ts":..,"source":"light_box","pid":863,"type":"light_off","detail":{"state":"off"}},
   {"ts":..,"source":"calib_head","pid":888,"type":"byte_read",
    "detail":{"byte_index":2,"hex":"72","lightbox_state":"off"}}
 ]}
```

未知会话号 → `404 SESSION_NOT_FOUND`；不带 `session_id` 时取当前/最近会话。
别名：`/api/calibration/timeline`。

### GET /api/records
白板记录、每张样片结论、标定历史与重标标记：

```jsonc
{
 "current_whiteboard":{"session_id":"cal-..","light_at_start":"daylight","valid":true,...},
 "whiteboards":[...],
 "samples":[{"session_id":"cal-..","accepted":true,
             "whiteboard_session_id":"cal-..",            // 有效：所用白板会话号
             "retry_reasons":[], "verdict_zh":"..."},     // 无效：重测原因
            {"session_id":"cal-..","accepted":false,
             "retry_reasons":["LIGHT_INTERRUPTED:灯箱在读取期间熄灭（闪灭）", ...]}],
 "need_recalibrate":false,
 "pending_light_when_done":null}
```

样片重测原因码：`NO_WHITEBOARD`（无白板）、`NEED_RECALIBRATE`（照明已变须先
重标）、`LIGHT_INTERRUPTED`（本张读取窗口内熄灭/换光）、
`LIGHT_CHANGED_SINCE_WHITEBOARD`（白板首字节→样片末字节区间内出现熄灭或换光）、
`LIGHT_MISMATCH_WHITEBOARD`（样片光种与白板光种不同）。
别名：`/api/calibration/records`、`/api/whiteboards`、`/api/samples`。

### 判定规则（与任务书一致）
- 以**最近一次读齐的白板**为准；白板读取窗口内熄灭或换光 → 白板无效。
- 样片有效当且仅当：**从白板首字节到样片末字节一直亮着同一种光**，且样片
  光种与白板一致；否则给 `retry_reasons` 重测原因，不冒充有效。
- 重标白板只读两字节即强停：**照明没变 → 沿用原白板**；照明变了 → 不沿用。
- `hold_after_full` 暂停上报期间的换光/闪灭不影响该张（结论窗口止于第五
  字节），但下一张须先重标白板。

### POST /api/diagnose/legacy
故障对照试验：在同一 PTY 上临时套用手输规范 termios，由真实 `calib_head`
以 `read 5 --timeout-ms <timeout_ms>` 读取，字节按 `step_delay_ms`
（默认 30ms）逐字节写入，结束后恢复 raw 并 RESUME 录号进程。

请求：`{"hex":"41 42 7F 43 0D","step_delay_ms":15,"timeout_ms":600}`
（hex 缺省即验收序列）。别名：`/api/legacy-trial`、
`/api/diagnose/manual-canonical`、`/api/diagnose/baseline`、`/api/legacy`、
`/api/diagnose/canonical`、`/api/diagnose/manual`、`/api/debug/legacy`。

响应（关键）：

```json
{"ok":true,"trial":"legacy_canonical_manual_settings",
 "sent":{"hex":"41427f430d","bytes":[65,66,127,67,13],"step_delay_ms":15},
 "settings":{"termios":"canonical","ICRNL":true,"VERASE":"0x7F","echo":false},
 "reader":{"role":"calib_head","pid":253,"exe":"/app/bin/calib_head",
           "read_hex":"41430a","read_bytes":[65,67,10],
           "result":{"got":3,"complete":false,"timed_out":true,"hex":"41430a"}},
 "read_hex":"41430a","got":3,"block_want":5,
 "block_complete":false,"block_formable":false,
 "conclusion_zh":"…只读到 41430A（3 字节）…凑不成五字节色码块…",
 "recorder_pid":212,"mode_after":"manual"}
```

标定进行中调用 → `409 CALIBRATION_ACTIVE`。

### POST /api/send
统一入口。请求额外支持 `"channel":"auto"|"manual"|"calibration"`（默认 auto：
`mode=calibrating` 且有活动会话走标定，否则走手输）。别名：`/send`、
`/api/v1/send`、`/api/pty/send`、`/api/input`、`/input`、`/api/hex`、
`/api/bytes`、`/api/write`、`/api/ptysend`、`/api/debug/send`。
响应即对应通道端点的响应（含顶层 `pid/read_hex/...`）。

---

## 3. 典型联调时序（curl）

```bash
B=http://127.0.0.1:8080

# A. 手输样号
for h in 41 42 7F 43 0D; do
  curl -s -X POST $B/api/manual/keys -H 'Content-Type: application/json' -d "{\"hex\":\"$h\"}"
done

# B. 待切 → 交号自动就绪 → 五字节原样
curl -s -X POST $B/api/calibration/start -d '{"policy":"pending"}'
curl -s -X POST $B/api/manual/keys -d '{"hex":"41"}'
curl -s -X POST $B/api/manual/keys -d '{"hex":"42"}'
curl -s -X POST $B/api/calibration/start -d '{"policy":"pending"}'   # 若先打草稿再申请
# ...交号后自动切换；或直接轮询 /api/state 等 mode=calibrating
for h in 41 42 7F 43 0D; do
  curl -s -X POST $B/api/calibration/bytes -d "{\"hex\":\"$h\"}"
done

# C. 强停两字节残块
curl -s -X POST $B/api/calibration/start -d '{"policy":"preserve"}'
curl -s -X POST $B/api/calibration/bytes -d '{"hex":"AA"}'
curl -s -X POST $B/api/calibration/bytes -d '{"hex":"BB"}'
curl -s -X POST $B/api/calibration/kill -d '{}'

# D. 旧设置对照
curl -s -X POST $B/api/diagnose/legacy -d '{"hex":"41 42 7F 43 0D"}'
```

完整可执行版本：[`scripts/demo_curl.sh`](../scripts/demo_curl.sh)；
机器断言版本：[`scripts/selftest.py`](../scripts/selftest.py)。

## 4. 并发与时序说明

- HTTP 服务为 `ThreadingHTTPServer`；会话状态由可重入条件变量串行化，
  字节写入与“等待读取进程回报”在同一临界区的等待点释放锁，管道读取线程
  负责回填进度并 `notify_all`。
- 每个发送请求等待对应读取进程的状态回报（超时 2–3s 仍返回当前快照并在
  日志告警）；联调客户端也可轮询 `GET /api/state` 观察 `got/hex/phase`。
- 标定 ELF 按 `read()` 块上报进度；一次 write 的字节可能被 tty 合并为
  一个 read 块，也可能分次到达，`color_code.hex` 始终是累计实读。
