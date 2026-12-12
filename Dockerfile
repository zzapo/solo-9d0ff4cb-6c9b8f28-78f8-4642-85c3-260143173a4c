# syntax=docker/dockerfile:1
# ---- 阶段 1：用 gcc 从源码编译两个真实 Linux ELF ----
FROM gcc:12-bookworm AS builder
WORKDIR /build
COPY src/calib_head.c ./calib_head.c
COPY src/sample_recorder.c ./sample_recorder.c
COPY src/light_box.c ./light_box.c
RUN gcc -O2 -Wall -Wextra -Wpedantic -std=c11 -o calib_head calib_head.c \
 && gcc -O2 -Wall -Wextra -Wpedantic -std=c11 -o sample_recorder sample_recorder.c \
 && gcc -O2 -Wall -Wextra -Wpedantic -std=c11 -o light_box light_box.c \
 && file calib_head sample_recorder light_box

# ---- 阶段 2：Python 标准库运行时（服务零第三方依赖）----
FROM python:3.11-slim-bookworm AS runtime
WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    HOST=0.0.0.0 \
    APPENDIX_NO=APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB

# 联调服务（单文件标准库 HTTP 服务 + 网页控制台）
COPY app/ ./app/
# 自测脚本与命令行示例
COPY scripts/selftest.py ./scripts/selftest.py
COPY scripts/selftest_lightbox.py ./scripts/selftest_lightbox.py
COPY scripts/demo_curl.sh ./scripts/demo_curl.sh
# 附录与 API 文档
COPY README.md APPENDIX.md ./
COPY docs/ ./docs/
# 编译产物（标定 ELF 是本交付的核心读取进程；light_box 为独立灯箱模拟）
COPY --from=builder /build/calib_head ./bin/calib_head
COPY --from=builder /build/sample_recorder ./bin/sample_recorder
COPY --from=builder /build/light_box ./bin/light_box
RUN chmod +x ./bin/calib_head ./bin/sample_recorder ./bin/light_box ./scripts/demo_curl.sh ./scripts/selftest.py \
 && python -V \
 && ./bin/calib_head --help >/dev/null 2>&1 || true

EXPOSE 8080

HEALTHCHECK --interval=5s --timeout=3s --start-period=2s --retries=12 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status==200 else 1)"

# -I 隔离模式运行：不读取 PYTHONPATH/用户 site，服务本身只依赖标准库
CMD ["python", "-I", "app/server.py"]
