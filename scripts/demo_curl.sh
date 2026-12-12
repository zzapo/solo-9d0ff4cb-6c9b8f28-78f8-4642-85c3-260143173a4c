#!/usr/bin/env bash
# 维修员命令行联调演示：按任务书顺序把十六进制字节分次送入同一 PTY。
# 用法：scripts/demo_curl.sh [BASE_URL]   默认 http://127.0.0.1:8080
set -euo pipefail
BASE="${1:-http://127.0.0.1:8080}"
CURL="curl -sS --fail-with-body"
j() { jq -C "$@"; }

echo "== 0. 健康 / 附录号 =="
$CURL "$BASE/healthz" | j .
$CURL "$BASE/api/meta" | j '{appendix_no, appendix_title, elf}'

echo; echo "== 1. 手输序列 41 42 7F 43 0D（7F 退格、0D 交号 -> 样号 AC）=="
for h in 41 42 7f 43 0d; do
  echo "-- 发送 $h"
  $CURL -X POST "$BASE/api/manual/keys" -H 'Content-Type: application/json' \
    -d "{\"hex\":\"$h\"}" | j '{pid, read_hex, sample_number, sample_hex,
                               buffer:.sample.buffer_hex, submitted:.sample.submitted}'
done

echo; echo "== 2. 遗留手输规范设置对照：标定程序应只读到 41 43 0A =="
$CURL -X POST "$BASE/api/diagnose/legacy" -H 'Content-Type: application/json' \
  -d '{"hex":"41 42 7F 43 0D","step_delay_ms":20,"timeout_ms":700}' \
  | j '{sent:.sent.hex, reader_pid:.reader.pid, exe:.reader.exe,
       read_hex, got, block_formable, conclusion_zh}'

echo; echo "== 3. 未就绪送色码（应 409 拒收，样号不变）=="
curl -sS -o /tmp/demo-rej.json -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/api/calibration/bytes" -H 'Content-Type: application/json' \
  -d '{"hex":"01 02"}' || true
jq . /tmp/demo-rej.json

echo; echo "== 4. pending 待切：先打草稿 AB，申请标定，交号后自动就绪 =="
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"41"}' >/dev/null
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"42"}' >/dev/null
$CURL -X POST "$BASE/api/calibration/start" -H 'Content-Type: application/json' \
  -d '{"policy":"pending"}' | j '{status, ready, code, message_zh, buffer:.sample.buffer_hex}'
echo "-- 待切期间送色码（应拒收）"
curl -sS -o /tmp/demo-rej2.json -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/api/calibration/bytes" -d '{"hex":"01"}' || true
jq '.error | {code,message,sample_buffer_hex}' /tmp/demo-rej2.json
echo "-- 继续编辑并交号：7F 退掉 B，43 补 C，0D 提交 AC"
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"7f"}' >/dev/null
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"43"}' >/dev/null
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"0d"}' | j '{submitted:.sample.submitted}'

echo "-- 等待自动就绪"
for _ in $(seq 1 50); do
  MODE=$($CURL "$BASE/api/state" | j -r '.mode')
  [ "$MODE" = calibrating ] && break
  sleep 0.1
done
$CURL "$BASE/api/state" | j '{mode, cal_pid:.calibration.pid, phase:.calibration.phase,
                                rec_pid:.recorder.pid, rec_paused:.recorder.paused}'

echo; echo "== 5. 校正后分次送齐五字节 41 42 7F 43 0D（原样收齐）=="
for h in 41 42 7f 43 0d; do
  $CURL -X POST "$BASE/api/calibration/bytes" -H 'Content-Type: application/json' \
    -d "{\"hex\":\"$h\"}" | j '{pid, read_hex, color_code:.color_code, mode}'
done

echo; echo "== 6. preserve + 读两字节后强停（残块作废，录号进程不重启）=="
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"31"}' >/dev/null
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"32"}' >/dev/null
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"33"}' >/dev/null
$CURL -X POST "$BASE/api/calibration/start" -H 'Content-Type: application/json' \
  -d '{"policy":"preserve"}' | j '{status, cal_pid:.calibration.pid, draft:.sample.buffer_hex}'
$CURL -X POST "$BASE/api/calibration/bytes" -d '{"hex":"aa"}' >/dev/null
$CURL -X POST "$BASE/api/calibration/bytes" -d '{"hex":"bb"}' | j '{read_hex, got:.color_code.got}'
$CURL -X POST "$BASE/api/calibration/kill" -H 'Content-Type: application/json' -d '{}' \
  | j '{status, killed_pid, residual, recorder_pid:.recorder.pid, recorder_restarted}'
echo "-- 强停后仍可退格交号（草稿 123）"
$CURL -X POST "$BASE/api/manual/keys" -d '{"hex":"0d"}' | j '{submitted:.sample.submitted, pid}'

echo; echo "== 7. 最终状态 =="
$CURL "$BASE/api/state" | j '{mode, recorder:{pid:.recorder.pid, buffer:.recorder.buffer_hex},
                              last_color:.last_color_code.hex,
                              last_cal:{pid:.last_calibration.pid, phase:.last_calibration.phase,
                                        hex:.last_calibration.hex}}'
echo; echo "演示完成。完整断言见：python3 scripts/selftest.py $BASE"
