#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
联调服务端到端自测（仅用 Python 标准库）。

用法：
  python3 scripts/selftest.py [BASE_URL]
  BASE_URL 默认 http://127.0.0.1:8080（Docker Compose 映射端口）

它会按任务书逐条验证：
  1. 手输 41 42 7F 43 0D -> 缓冲变化 41 / 4142 / 41 / 4143，0D 交号得 AC；
  2. 手输规范设置对照：真实 calib_head 只读到 41 43 0A，凑不成五字节块；
  3. 就绪前送色码 -> 409 CALIBRATION_NOT_READY，样号不变；
  4. pending 待切：样号未完申请 -> pending_switch；交号后自动就绪；
     校正后五字节 41 42 7F 43 0D 原样收齐，随后回到手输，录号 PID 不变；
  5. preserve 立即就绪：草稿保留；读两字节后 SIGKILL 强停 -> 残块作废，
     原录号进程不重启，仍可退格交号；下次标定从新块开始；
  6. preserve + 正常收齐后，可接着改原样号；
  7. 统一 /api/send、字节数组入参、事件流、/proc ELF 路径等。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE_URL", "http://127.0.0.1:8080").rstrip("/")

PASS = 0
FAIL = 0
FAILURES = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \033[32mPASS\033[0m  {name}")
    else:
        FAIL += 1
        FAILURES.append((name, detail))
        print(f"  \033[31mFAIL\033[0m  {name}  -- {detail}")


def req(method, path, payload=None, timeout=10):
    url = BASE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}
    except Exception as e:  # 连接失败等
        return 0, {"_exception": repr(e)}


def wait_state(predicate, timeout=6.0, interval=0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        st, body = req("GET", "/api/state")
        last = body.get("state", body)
        if st == 200 and predicate(last):
            return last
        time.sleep(interval)
    return last


def post_hex(path, hexstr, **extra):
    body = {"hex": hexstr}
    body.update(extra)
    return req("POST", path, body)


def result_hex(resp):
    """从发送响应中取标定 ELF 最终结果 hex（容忍 result 尚未回填的竞态）。"""
    cal = resp.get("calibration") or {}
    result = cal.get("result") or {}
    return result.get("hex")


def main():
    print(f"== 联调自测 against {BASE} ==")

    # 0. 健康 / 元数据 -----------------------------------------------------
    st, body = req("GET", "/healthz")
    check("healthz 200", st == 200 and body.get("ok") is True, f"status={st} body={body}")
    st, meta = req("GET", "/api/meta")
    appendix = meta.get("appendix_no", "")
    check("meta 返回附录号", st == 200 and appendix.startswith("APP-"),
          f"status={st} appendix={appendix!r}")
    check("meta 声明两个 ELF 存在",
          meta.get("elf", {}).get("calibration", {}).get("exists") and
          meta.get("elf", {}).get("recorder", {}).get("exists"),
          json.dumps(meta.get("elf"), ensure_ascii=False))
    print(f"  附录号: {appendix}")

    st, state0 = req("GET", "/api/state")
    s0 = state0.get("state", state0)
    R = s0.get("recorder", {}).get("pid")
    check("初始 mode=manual", s0.get("mode") == "manual", str(s0.get("mode")))
    check("录号进程 PID 存在且为 sample_recorder ELF",
          isinstance(R, int) and R > 0 and
          (s0.get("recorder", {}).get("exe") or "").endswith("sample_recorder"),
          json.dumps(s0.get("recorder"), ensure_ascii=False))
    print(f"  常驻录号进程 PID = {R}")

    # 1. 手输逐字节序列 ----------------------------------------------------
    print("-- 1. 手输 41 42 7F 43 0D（7F 退格 / 0D 交号）--")
    seq = [("41", "41", "A"), ("42", "4142", "AB"),
           ("7f", "41", "A"), ("43", "4143", "AC")]
    for h, exp_buf, exp_text in seq:
        st, r = post_hex("/api/manual/keys", h)
        smp = r.get("sample", {})
        check(f"手输 {h} -> 实读 {h} / 缓冲 {exp_buf}",
              st == 200 and r.get("reader", {}).get("read_hex") == h and
              smp.get("buffer_hex") == exp_buf and smp.get("buffer_text") == exp_text,
              f"status={st} resp={json.dumps(r, ensure_ascii=False)[:300]}")
        check(f"手输 {h} 读取进程 PID 稳定为 {R}",
              r.get("reader", {}).get("pid") == R,
              f"reader={r.get('reader')}")
    st, r = post_hex("/api/manual/keys", "0d")
    sub = r.get("sample", {}).get("submitted") or {}
    check("0D 提交样号 AC=4143",
          st == 200 and sub.get("hex") == "4143" and sub.get("text") == "AC",
          f"resp={json.dumps(r, ensure_ascii=False)[:300]}")
    st, state = req("GET", "/api/state")
    check("提交后缓冲清空且记录样号",
          state["state"]["recorder"]["buffer_hex"] == "" and
          state["state"]["recorder"]["last_submitted"]["hex"] == "4143",
          json.dumps(state["state"]["recorder"], ensure_ascii=False)[:300])

    # 2. 遗留规范模式对照：41 42 7F 43 0D -> 41 43 0A ----------------------
    print("-- 2. 手输设置对照（bug 复现）--")
    st, leg = req("POST", "/api/diagnose/legacy",
                  {"hex": "41 42 7F 43 0D", "step_delay_ms": 15,
                   "timeout_ms": 600})
    rd = leg.get("reader", {})
    check("遗留试验 200", st == 200, f"status={st} {leg}")
    check("标定 ELF 实读 = 41430A",
          leg.get("read_hex") == "41430a" and leg.get("got") == 3 and
          rd.get("read_bytes") == [65, 67, 10],
          json.dumps(leg, ensure_ascii=False)[:500])
    check("三字节凑不成五字节块",
          leg.get("block_formable") is False and
          (rd.get("result") or {}).get("complete") is False,
          json.dumps(leg.get("reader"), ensure_ascii=False)[:400])
    check("遗留试验读取者是 calib_head ELF（PID 已返回）",
          isinstance(rd.get("pid"), int) and
          (rd.get("exe") or "").endswith("calib_head"),
          f"pid={rd.get('pid')} exe={rd.get('exe')}")
    check("对照后回到 manual 且原录号 PID 不变",
          leg.get("mode_after") == "manual" and leg.get("recorder_pid") == R,
          f"mode={leg.get('mode_after')} rec={leg.get('recorder_pid')} R={R}")

    # 3. 就绪前送色码必须拒收 ---------------------------------------------
    print("-- 3. 未就绪送色码 -> 409 且不改样号 --")
    st, rej = post_hex("/api/calibration/bytes", "01 02")
    check("未就绪送色码返回 409 CALIBRATION_NOT_READY",
          st == 409 and rej.get("error", {}).get("code") == "CALIBRATION_NOT_READY",
          f"status={st} body={json.dumps(rej, ensure_ascii=False)[:300]}")
    st, state = req("GET", "/api/state")
    check("拒收后样号缓冲仍为空（未被污染）",
          state["state"]["recorder"]["buffer_hex"] == "",
          state["state"]["recorder"]["buffer_hex"])
    check("拒收后 mode 仍为 manual", state["state"]["mode"] == "manual",
          state["state"]["mode"])

    # 4. pending 待切 + 交号自动就绪 + 原样五字节 --------------------------
    print("-- 4. pending 待切流程 --")
    post_hex("/api/manual/keys", "41")
    post_hex("/api/manual/keys", "42")
    st, ps = req("POST", "/api/calibration/start", {"policy": "pending"})
    check("样号未完申请标定 -> pending_switch",
          st == 200 and ps.get("status") == "pending_switch" and
          ps.get("ready") is False and ps.get("code") == "PENDING_SWITCH",
          f"status={st} resp={json.dumps(ps, ensure_ascii=False)[:300]}")
    check("待切期间草稿 AB 保留", ps.get("sample", {}).get("buffer_hex") == "4142",
          json.dumps(ps.get("sample"), ensure_ascii=False)[:200])

    st, rej2 = post_hex("/api/calibration/bytes", "01")
    check("待切期间送色码同样 409 拒收",
          st == 409 and rej2.get("error", {}).get("code") == "CALIBRATION_NOT_READY",
          f"status={st} {rej2}")
    check("拒收响应回显样号缓冲仍为 4142",
          rej2.get("error", {}).get("sample_buffer_hex") == "4142",
          json.dumps(rej2.get("error"), ensure_ascii=False))
    st, state = req("GET", "/api/state")
    check("拒收不改样号（state 缓冲 4142）",
          state["state"]["recorder"]["buffer_hex"] == "4142",
          state["state"]["recorder"]["buffer_hex"])

    # 交号：7F 退掉 B，补 C，0D 提交 AC
    post_hex("/api/manual/keys", "7f")
    post_hex("/api/manual/keys", "43")
    st, sub_resp = post_hex("/api/manual/keys", "0d")
    check("待切中交号得到 AC",
          (sub_resp.get("sample", {}).get("submitted") or {}).get("hex") == "4143",
          json.dumps(sub_resp, ensure_ascii=False)[:300])

    ready = wait_state(lambda s: s.get("mode") == "calibrating" and
                        (s.get("calibration") or {}).get("phase") == "ready",
                        timeout=6)
    cal = ready.get("calibration") or {}
    C1 = cal.get("pid")
    check("交号后自动切换并就绪（新标定 ELF PID）",
          ready.get("mode") == "calibrating" and isinstance(C1, int) and C1 != R and
          (cal.get("exe") or "").endswith("calib_head"),
          json.dumps(ready, ensure_ascii=False)[:400])
    check("标定期录号进程仍是原 PID 且已暂停",
          ready.get("recorder", {}).get("pid") == R and
          ready.get("recorder", {}).get("paused") is True,
          json.dumps(ready.get("recorder"), ensure_ascii=False))

    print("-- 4b. 校正后分次送齐 41 42 7F 43 0D（含 7F/0D 特殊字节）--")
    five = ["41", "42", "7f", "43", "0d"]
    last_resp = None
    for i, h in enumerate(five, 1):
        st, r = post_hex("/api/calibration/bytes", h)
        cc = r.get("color_code", {})
        last_resp = r
        check(f"色码第 {i}/5 字节 {h} 被标定程序实读（got={i}）",
              st == 200 and cc.get("got") == i and cc.get("hex", "").startswith(
                  "".join(five[:i])),
              f"status={st} resp={json.dumps(r, ensure_ascii=False)[:300]}")
    check("第五字节后色码完整且原样 = 41427f430d",
          last_resp.get("color_code", {}).get("complete") is True and
          result_hex(last_resp) == "41427f430d",
          json.dumps(last_resp, ensure_ascii=False)[:500])

    done = wait_state(lambda s: s.get("mode") == "manual" and
                      (s.get("last_color_code") or {}).get("hex") ==
                      "41427f430d", timeout=6)
    check("收齐五字节后自动回到手输", done.get("mode") == "manual",
          f"mode={done.get('mode')}")
    check("last_color_code 原样保存五字节",
          (done.get("last_color_code") or {}).get("bytes") ==
          [65, 66, 127, 67, 13],
          json.dumps(done.get("last_color_code"), ensure_ascii=False))
    check("本次标定 PID 记录为 C1 且进程已结束",
          (done.get("last_calibration") or {}).get("pid") == C1 and
          (done.get("last_calibration") or {}).get("phase") == "complete",
          json.dumps(done.get("last_calibration"), ensure_ascii=False)[:300])
    check("回到手输后录号 PID 仍为 R（未重启）",
          done.get("recorder", {}).get("pid") == R and
          done.get("recorder", {}).get("paused") is False,
          json.dumps(done.get("recorder"), ensure_ascii=False))

    # 5. preserve 立即就绪 + 读两字节后强停 + 残块作废 + 恢复编辑 -----------
    print("-- 5. preserve 立即就绪 / SIGKILL 强停 / 残块作废 --")
    for h in ["31", "32", "33"]:  # "123"
        post_hex("/api/manual/keys", h)
    st, ps = req("POST", "/api/calibration/start", {"policy": "preserve"})
    C2 = (ps.get("calibration") or {}).get("pid")
    check("preserve 立即就绪",
          st == 200 and ps.get("status") == "ready" and ps.get("ready") is True and
          isinstance(C2, int) and C2 != R,
          f"status={st} {json.dumps(ps, ensure_ascii=False)[:300]}")
    check("立即就绪时原样号草稿 123 保留",
          ps.get("sample", {}).get("buffer_hex") == "313233" and
          ps.get("sample", {}).get("pid") == R,
          json.dumps(ps.get("sample"), ensure_ascii=False))

    st, r1 = post_hex("/api/calibration/bytes", "aa")
    check("强停前第 1 字节 AA 实读",
          r1.get("color_code", {}).get("got") == 1 and
          r1.get("reader", {}).get("read_hex") == "aa",
          json.dumps(r1, ensure_ascii=False)[:200])
    st, r2 = post_hex("/api/calibration/bytes", "bb")
    check("强停前第 2 字节 BB 实读（残块 AABB）",
          r2.get("color_code", {}).get("got") == 2 and
          r2.get("color_code", {}).get("hex") == "aabb",
          json.dumps(r2, ensure_ascii=False)[:200])

    st, k = req("POST", "/api/calibration/kill", {})
    check("强停接口 200 且报告 aborted",
          st == 200 and k.get("status") == "aborted" and
          k.get("killed_pid") == C2,
          f"status={st} {json.dumps(k, ensure_ascii=False)[:300]}")
    check("残块 = AABB 并标记作废",
          (k.get("residual") or {}).get("hex") == "aabb" and
          k.get("recorder_restarted") is False,
          json.dumps(k, ensure_ascii=False)[:400])
    st, state = req("GET", "/api/state")
    s = state["state"]
    check("强停后 mode=manual", s.get("mode") == "manual", s.get("mode"))
    check("last_calibration 为 aborted 且 PID=C2",
          (s.get("last_calibration") or {}).get("phase") == "aborted" and
          (s.get("last_calibration") or {}).get("pid") == C2 and
          (s.get("last_calibration") or {}).get("alive") is False,
          json.dumps(s.get("last_calibration"), ensure_ascii=False)[:300])
    check("残块不作色码（last_color_code=null）",
          s.get("last_color_code") is None, str(s.get("last_color_code")))
    check("原录号进程未重启：PID 仍为 R，草稿 123 仍在",
          s.get("recorder", {}).get("pid") == R and
          s.get("recorder", {}).get("buffer_hex") == "313233",
          json.dumps(s.get("recorder"), ensure_ascii=False)[:300])

    print("-- 5b. 强停后录号进程仍能退格 / 交号 --")
    post_hex("/api/manual/keys", "34")  # 1234
    st, r = post_hex("/api/manual/keys", "7f")  # 退一格 -> 123
    check("强停后退格生效（31323334 -> 313233）",
          st == 200 and r.get("sample", {}).get("buffer_hex") == "313233" and
          r.get("reader", {}).get("pid") == R,
          json.dumps(r, ensure_ascii=False)[:250])
    st, r = post_hex("/api/manual/keys", "0d")
    check("强停后交号得 123=313233",
          (r.get("sample", {}).get("submitted") or {}).get("hex") == "313233" and
          r.get("reader", {}).get("pid") == R,
          json.dumps(r, ensure_ascii=False)[:250])

    print("-- 5c. 下次标定从新块开始（01..05，无 AABB 残留）--")
    st, ps = req("POST", "/api/calibration/start", {"policy": "pending"})
    C3 = (ps.get("calibration") or {}).get("pid")
    check("样号已交（空缓冲）-> 直接就绪",
          ps.get("status") == "ready" and isinstance(C3, int) and C3 not in (R, C2),
          f"{json.dumps(ps, ensure_ascii=False)[:250]}")
    st, r = post_hex("/api/calibration/bytes", "01 02")
    check("新块首批 01 02", r.get("color_code", {}).get("hex") == "0102",
          json.dumps(r.get("color_code"), ensure_ascii=False))
    st, r = post_hex("/api/calibration/bytes", "03 04 05")
    check("新块收齐 0102030405",
          r.get("color_code", {}).get("complete") is True and
          result_hex(r) == "0102030405",
          json.dumps(r, ensure_ascii=False)[:300])
    done = wait_state(lambda s: s.get("mode") == "manual" and
                      (s.get("last_color_code") or {}).get("hex") == "0102030405", 6)
    check("新块完成并回手输，录号 PID 始终 R",
          done.get("mode") == "manual" and done["recorder"]["pid"] == R,
          f"mode={done.get('mode')} rec={done.get('recorder',{}).get('pid')}")

    # 6. preserve 正常完成后可接着改原样号 ----------------------------------
    print("-- 6. preserve 标定结束后继续编辑原草稿 --")
    post_hex("/api/manual/keys", "78")  # x
    post_hex("/api/manual/keys", "79")  # y -> "xy"
    st, ps = req("POST", "/api/calibration/start", {"policy": "preserve"})
    C4 = (ps.get("calibration") or {}).get("pid")
    check("preserve 再次立即就绪且草稿 xy 保留",
          ps.get("status") == "ready" and
          ps.get("sample", {}).get("buffer_hex") == "7879",
          json.dumps(ps.get("sample"), ensure_ascii=False))
    for h in ["10", "20", "30", "40", "50"]:
        post_hex("/api/calibration/bytes", h)
    done = wait_state(lambda s: s.get("mode") == "manual" and
                      (s.get("last_color_code") or {}).get("hex") == "1020304050", 6)
    check("preserve 标定收齐并回手输",
          done.get("mode") == "manual" and
          (done.get("last_color_code") or {}).get("hex") == "1020304050",
          json.dumps(done.get("last_color_code"), ensure_ascii=False))
    check("原草稿 xy 仍在原进程中",
          done.get("recorder", {}).get("pid") == R and
          done["recorder"].get("buffer_hex") == "7879",
          json.dumps(done.get("recorder"), ensure_ascii=False)[:300])
    st, r = post_hex("/api/manual/keys", "7f")  # 删掉 y -> x
    check("标定后可继续退格改原样号 -> 78",
          r.get("sample", {}).get("buffer_hex") == "78",
          json.dumps(r.get("sample"), ensure_ascii=False))
    st, r = post_hex("/api/manual/keys", "0d")
    check("改完交号得 x=78",
          (r.get("sample", {}).get("submitted") or {}).get("hex") == "78",
          json.dumps(r.get("sample"), ensure_ascii=False))

    # 7. 统一入口 / 数组入参 / 事件流 / 进程视图 ----------------------------
    print("-- 7. 统一 /api/send 与辅助接口 --")
    st, r = req("POST", "/api/send",
                {"channel": "manual", "bytes": [52, 53]})  # "45"
    check("/api/send 字节数组入参 -> 缓冲 3435",
          st == 200 and r.get("channel") == "manual" and
          r.get("reader", {}).get("read_hex") == "3435" and
          r.get("sample", {}).get("buffer_hex") == "3435",
          f"status={st} {json.dumps(r, ensure_ascii=False)[:300]}")
    post_hex("/api/manual/keys", "0d")
    st, r = req("POST", "/api/send", {"hex": "41 42 7f 43 0d"})  # 整批
    check("/api/send 整批序列被录号进程一次实读并交号 AC",
          st == 200 and r.get("reader", {}).get("read_hex") == "41427f430d" and
          (r.get("sample", {}).get("submitted") or {}).get("hex") == "4143",
          json.dumps(r, ensure_ascii=False)[:350])

    st, ev = req("GET", "/api/events?after=0&limit=500")
    types = {e.get("type") for e in ev.get("events", [])}
    for t in ("sample_submitted", "calibration_started",
              "calibration_completed", "calibration_aborted", "legacy_trial",
              "switch_to_manual"):
        check(f"事件流包含 {t}", t in types, f"types={sorted(types)}")

    st, procs = req("GET", "/api/processes")
    check("/api/processes 录号进程指向 sample_recorder",
          (procs.get("recorder") or {}).get("exe", "").endswith("sample_recorder") and
          procs["recorder"]["pid"] == R,
          json.dumps(procs.get("recorder"), ensure_ascii=False))
    check("/api/processes 最近标定指向 calib_head",
          (procs.get("last_calibration") or {}).get("exe", "").endswith("calib_head"),
          json.dumps(procs.get("last_calibration"), ensure_ascii=False)[:250])

    st, contract = req("GET", "/api/contract")
    check("/api/contract 给出标准场景",
          st == 200 and
          contract.get("canonical_scenarios", {}).get("legacy_canonical_bug", {})
          .get("calib_actual_read_hex") == "41430A",
          f"status={st}")

    # 汇总 ----------------------------------------------------------------
    print("\n================ 自测汇总 ================")
    print(f"PASS={PASS}  FAIL={FAIL}  BASE={BASE}")
    if FAILURES:
        print("失败项：")
        for name, detail in FAILURES:
            print(f"  - {name}: {detail[:200]}")
        return 1
    print("全部验收点通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
