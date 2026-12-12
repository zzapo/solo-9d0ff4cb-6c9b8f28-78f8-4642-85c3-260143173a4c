#!/usr/bin/env bash
# 本地一键端到端验证：编译 ELF -> 启动联调服务 -> 运行 scripts/selftest.py -> 收尾。
# 容器化部署请用：docker compose up --build（见 README）。
set -euo pipefail
cd "$(dirname "$0")/.."

E2E_PORT="${E2E_PORT:-8099}"
E2E_HOST="${E2E_HOST:-127.0.0.1}"
BASE="http://${E2E_HOST}:${E2E_PORT}"

echo "== [1/4] 构建 ELF =="
./scripts/build_binaries.sh

mkdir -p run
echo "== [2/4] 启动服务 ${BASE} =="
# 本脚本启动的子进程由下方 trap 负责回收；不做按命令行的 pkill，
# 以免误杀命令行中恰好含有 "app/server.py" 字样的外层 shell。
# 若端口已被占用（例如手工起过服务），直接给出明确提示。
if curl -sf -m 1 "${BASE}/healthz" >/dev/null 2>&1; then
  echo "端口 ${E2E_PORT} 上已有服务在运行：${BASE}" >&2
  echo "可先停掉旧实例，或用 E2E_PORT=xxxx ./scripts/run_e2e.sh 换端口。" >&2
  exit 1
fi

PORT="${E2E_PORT}" HOST="${E2E_HOST}" \
  python3 app/server.py > run/e2e-server.log 2>&1 &
SRV_PID=$!
cleanup() {
  kill "${SRV_PID}" 2>/dev/null || true
  wait "${SRV_PID}" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 60); do
  if curl -sf -m 2 "${BASE}/healthz" >/dev/null 2>&1; then break; fi
  if ! kill -0 "${SRV_PID}" 2>/dev/null; then
    echo "服务进程提前退出，日志末尾：" >&2
    tail -50 run/e2e-server.log >&2 || true
    exit 1
  fi
  sleep 0.1
done

echo "== [3/4] 运行原始联调自测 =="
set +e
python3 scripts/selftest.py "${BASE}"
RC1=$?
echo "== [4/4] 运行灯箱/白板/测样自测 =="
python3 scripts/selftest_lightbox.py "${BASE}"
RC2=$?
RC=$(( RC1 + RC2 ))
set -e

if [ "${RC}" -ne 0 ]; then
  echo "---- 服务日志末尾 ----"
  tail -80 run/e2e-server.log || true
fi
exit "${RC}"
