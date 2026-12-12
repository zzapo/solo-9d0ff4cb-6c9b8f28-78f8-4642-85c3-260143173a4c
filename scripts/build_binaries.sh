#!/usr/bin/env bash
# 编译联调所需的三个 Linux ELF：
#   bin/calib_head      标定头五字节色码读取程序（附录 A 交付物）
#   bin/sample_recorder 键盘录样号常驻进程（7F 退格 / 0D 交号）
#   bin/light_box       独立灯箱模拟进程（初始日光，可切光/延时闪灭）
set -euo pipefail
cd "$(dirname "$0")/.."

# 注意：某些 Agent 镜像里 /usr/local/bin/cc 被入口脚本占用，
# 因此默认显式使用 gcc（Docker 构建阶段的 gcc 镜像同样提供 gcc）。
CC_BIN="${CC:-gcc}"
CFLAGS="-O2 -Wall -Wextra -Wpedantic -std=c11"

echo "==> compiling calib_head"
$CC_BIN $CFLAGS src/calib_head.c -o bin/calib_head

echo "==> compiling sample_recorder"
$CC_BIN $CFLAGS src/sample_recorder.c -o bin/sample_recorder

echo "==> compiling light_box"
$CC_BIN $CFLAGS src/light_box.c -o bin/light_box

file bin/calib_head bin/sample_recorder bin/light_box
echo "==> done"
