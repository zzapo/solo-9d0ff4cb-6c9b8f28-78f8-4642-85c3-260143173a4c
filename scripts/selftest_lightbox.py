#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
灯箱 / 白板 / 测样 / 暂停上报 联调自测（仅用 Python 标准库）。

用法：
  python3 scripts/selftest_lightbox.py [BASE_URL]

覆盖任务书新增要求：
  L1  灯箱 ELF 独立运行、初始日光、API 查 PID/状态、切日光/暖光
  L2  延时闪灭：自行熄灭片刻再恢复“熄灭前的同一种光”
  W1  /api/calibration/start 增 kind=whiteboard|sample，缺省 generic 照旧
  W2  同光常亮：白板 -> 多张样片 accepted 并引用白板会话号
  W3  测样途中闪灭 -> 样片需重测（给重测原因，不给白板号）
  W4  换光后旧白板失效；同光重标白板后新样片 accepted 引用新白板
  W5  重标白板只读两字节即强停：照明没变 -> 沿用原白板
  W6  重标白板读两字节强停但期间照明变了 -> 不沿用，须重标
  W7  测样途中立即换光 -> 提示重测；after_read 等读完再换
  H1  hold_after_full：读满第五字节暂停上报，release 放行后才出结果
  H2  暂停期间换光不影响该张样片；下一张须先重标白板
  T1  /api/timeline 按会话号在同一时间轴给出实读首末字节与灯箱亮灭/换光，
      且同时给出标定 PID 与灯箱 PID
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE_URL", "http://127.0.0.1:8099").rstrip("/")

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


def post_hex(path, hexstr, **extra):
    body = {"hex": hexstr}
    body.update(extra)
    return req("POST", path, body)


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


def wait_manual(timeout=6.0):
    return wait_state(lambda s: s.get("mode") == "manual", timeout)


def start(kind=None, hold=False, policy="preserve"):
    body = {"policy": policy}
    if kind:
        body["kind"] = kind
    if hold:
        body["hold_after_full"] = True
    return req("POST", "/api/calibration/start", body)


def ensure_manual_clean():
    """preserve 前若录号进程里还有未交号草稿，反复退格清空，避免待切/串台。"""
    for _ in range(20):
        st, j = req("GET", "/api/state")
        buf = j.get("state", j).get("recorder", {}).get("buffer_hex")
        if not buf:
            return
        req("POST", "/api/manual/keys", {"hex": "7f"})
        time.sleep(0.02)


def feed(hexes):
    last = None
    for h in hexes:
        st, last = post_hex("/api/calibration/bytes", h)
        assert st == 200, (st, last)
    return last


def five(prefix):
    return [f"{prefix}{i}" for i in range(1, 6)]


def last_sample():
    st, j = req("GET", "/api/records")
    return j["samples"][-1]


def last_whiteboard():
    st, j = req("GET", "/api/records")
    return j["current_whiteboard"]


def main():
    print(f"== 灯箱/白板/测样 自测 against {BASE} ==")

    # L0 健康与灯箱初始状态 ------------------------------------------------
    st, body = req("GET", "/healthz")
    check("healthz 200", st == 200 and body.get("ok") is True, str(st))
    st, lb0 = req("GET", "/api/lightbox/state")
    lb = lb0["lightbox"]
    check("灯箱进程在线且为 light_box ELF",
          st == 200 and isinstance(lb["pid"], int) and
          (lb["exe"] or "").endswith("light_box") and lb["alive"] is True,
          json.dumps(lb, ensure_ascii=False))
    check("灯箱初始为日光 daylight 且亮着",
          lb["state"] == "daylight" and lb["lit"] is True, str(lb))
    LB_PID = lb["pid"]

    st, procs = req("GET", "/api/processes")
    check("/api/processes 含灯箱 PID",
          procs.get("lightbox", {}).get("pid") == LB_PID, str(procs)[:200])

    # L1 切换暖光再切回日光 ------------------------------------------------
    st, j = req("POST", "/api/lightbox/light", {"light": "warm"})
    check("切暖光 200 且状态变 warm",
          st == 200 and j["state_after"] == "warm", json.dumps(j, ensure_ascii=False))
    st, j = req("POST", "/api/lightbox/light", {"light": "daylight"})
    check("切回日光 daylight", st == 200 and j["state_after"] == "daylight",
          json.dumps(j, ensure_ascii=False))
    st, j = req("POST", "/api/lightbox/light", {"light": "green"})
    check("非法光种 400 BAD_LIGHT", st == 400 and
          j.get("error", {}).get("code") == "BAD_LIGHT", str(j)[:200])

    # L2 延时闪灭：恢复“熄灭前的同一种光” ----------------------------------
    print("-- L2 延时闪灭 --")
    req("POST", "/api/lightbox/light", {"light": "warm"})
    st, j = req("POST", "/api/lightbox/blink",
                {"off_ms": 250, "delay_ms": 150})
    check("闪灭登记成功，恢复目标为暖光",
          st == 200 and j["resume_state"] == "warm" and j["pending_blink"] is True,
          json.dumps(j, ensure_ascii=False))
    time.sleep(0.12)
    st, mid = req("GET", "/api/lightbox/state")
    check("延时期间仍亮着 warm", mid["lightbox"]["state"] == "warm",
          str(mid["lightbox"]))
    time.sleep(0.2)
    st, off = req("GET", "/api/lightbox/state")
    check("到点熄灭 state=off lit=False",
          off["lightbox"]["state"] == "off" and off["lightbox"]["lit"] is False,
          str(off["lightbox"]))
    time.sleep(0.35)
    st, back = req("GET", "/api/lightbox/state")
    check("闪灭结束自动恢复熄灭前的暖光 warm",
          back["lightbox"]["state"] == "warm" and back["lightbox"]["lit"] is True,
          str(back["lightbox"]))
    req("POST", "/api/lightbox/light", {"light": "daylight"})
    time.sleep(0.1)

    # W1 缺省 generic 照旧（不产生白板/样片记录） ---------------------------
    print("-- W1 generic 缺省行为不变 --")
    n_before = len(req("GET", "/api/records")[1]["samples"])
    st, j = start()  # 无 kind
    check("缺省 start 的 kind=generic",
          st == 200 and j.get("kind") == "generic", str(j)[:200])
    feed(["01", "02", "03", "04", "05"])
    wait_manual()
    n_after = len(req("GET", "/api/records")[1]["samples"])
    check("generic 不产生样片判定记录", n_before == n_after,
          f"{n_before} -> {n_after}")
    st, j = start(kind="banana")
    check("非法 kind 400 BAD_KIND", st == 400 and
          j.get("error", {}).get("code") == "BAD_KIND", str(j)[:200])

    # W2 白板 + 两张样片，同光常亮，引用白板会话号 --------------------------
    print("-- W2 白板 + 多样片（同光常亮）--")
    st, j = start(kind="whiteboard")
    check("标白板就绪 kind=whiteboard", st == 200 and j["kind"] == "whiteboard",
          str(j)[:200])
    feed(five("1"))
    wait_manual()
    wb1 = last_whiteboard()
    check("白板有效、日光、全程常亮",
          wb1["valid"] is True and wb1["light_at_start"] == "daylight"
          and wb1["lit_throughout"] is True, json.dumps(wb1, ensure_ascii=False)[:300])
    WB1 = wb1["session_id"]

    accepted_sids = []
    for i, pfx in enumerate(("2", "3")):
        st, j = start(kind="sample")
        check(f"测样{i+1}就绪 kind=sample", st == 200 and j["kind"] == "sample",
              str(j)[:200])
        feed(five(pfx))
        wait_manual()
        s = last_sample()
        accepted_sids.append(s["session_id"])
        check(f"样片{i+1} accepted 并引用白板 {WB1}",
              s["accepted"] is True and s["whiteboard_session_id"] == WB1
              and s["retry_reasons"] == [], json.dumps(s, ensure_ascii=False)[:300])

    # W3 测样途中闪灭 -> 需重测 --------------------------------------------
    print("-- W3 测样途中闪灭 --")
    start(kind="sample")
    post_hex("/api/calibration/bytes", "41")
    req("POST", "/api/lightbox/blink", {"off_ms": 300})
    post_hex("/api/calibration/bytes", "42 43 44 45")
    time.sleep(0.45)
    wait_manual()
    s = last_sample()
    check("闪灭样片被拒（accepted=False）且无白板号引用",
          s["accepted"] is False and s["whiteboard_session_id"] == WB1,
          json.dumps(s, ensure_ascii=False)[:300])
    check("给出重测原因（熄灭/重标）",
          any("LIGHT_INTERRUPTED" in r or "NEED_RECALIBRATE" in r
              for r in s["retry_reasons"]), str(s["retry_reasons"]))

    # T1 时间轴：双 PID + 首末字节 + 灯箱亮灭 -------------------------------
    print("-- T1 同一时间轴 --")
    sid = s["session_id"]
    st, tl = req("GET", f"/api/timeline?session_id={sid}")
    check("时间轴 200 且同时给标定/灯箱两个 PID",
          st == 200 and isinstance(tl["calibration_pid"], int)
          and tl["lightbox_pid"] == LB_PID, json.dumps(tl, ensure_ascii=False)[:200])
    byte_rows = [r for r in tl["timeline"] if r["type"] == "byte_read"]
    light_rows = [r for r in tl["timeline"] if r["type"] != "byte_read"]
    check("时间轴含 5 条实读字节，且首末字节时刻齐全",
          len(byte_rows) == 5 and tl["first_byte_at"] and tl["last_byte_at"],
          f"bytes={len(byte_rows)}")
    check("时间轴含灯箱熄灭/闪灭事件",
          any(r["type"] in ("light_off", "blink_scheduled") for r in light_rows),
          str([r["type"] for r in light_rows]))
    check("熄灭窗口内的字节标记 lightbox_state=off",
          any(d["detail"].get("lightbox_state") == "off"
              for d in tl["timeline"] if d["type"] == "byte_read"),
          "no off-state byte")
    st, nope = req("GET", "/api/timeline?session_id=cal-doesnotexist")
    check("未知会话号 404 SESSION_NOT_FOUND",
          st == 404 and nope.get("error", {}).get("code") == "SESSION_NOT_FOUND",
          str(st))

    # W3b 白板首字节到样片末字节之间来一次闪灭（即使恢复同一种光、未打断
    # 任一读取）：按“须一直亮着同一种光”规则，样片仍需重测
    print("-- W3b 白板/样片之间闪灭（同光恢复）：仍判重测 --")
    ensure_manual_clean()
    start(kind="whiteboard")
    feed(five("b"))
    wait_manual()
    wb_3b = last_whiteboard()["session_id"]
    req("POST", "/api/lightbox/blink", {"off_ms": 120})
    time.sleep(0.4)  # 等闪灭结束、恢复同一种光
    check("闪灭后灯箱回到原光 daylight",
          req("GET", "/api/lightbox/state")[1]["lightbox"]["state"] == "daylight",
          "light not restored")
    ensure_manual_clean()
    start(kind="sample")
    feed(five("c"))
    wait_manual()
    s = last_sample()
    check("白板→样片区间内有熄灭：样片判重测（即使恢复同一种光）",
          s["accepted"] is False and
          any("LIGHT_CHANGED_SINCE_WHITEBOARD" in r for r in s["retry_reasons"]),
          json.dumps(s, ensure_ascii=False)[:300])
    # 重新标白板后，新样片才 accepted
    ensure_manual_clean()
    start(kind="whiteboard")
    feed(five("g"))
    wait_manual()
    wb_3b2 = last_whiteboard()["session_id"]
    ensure_manual_clean()
    start(kind="sample")
    feed(five("h"))
    wait_manual()
    s = last_sample()
    check("重标白板后新样片 accepted 并引用新白板",
          s["accepted"] is True and s["whiteboard_session_id"] == wb_3b2
          and wb_3b2 != wb_3b, json.dumps(s, ensure_ascii=False)[:300])

    # W4 换光后旧白板失效；同光重标后新样片引用新白板 -----------------------
    print("-- W4 换光 -> 旧白板失效 -> 重标 -> 新样片 --")
    req("POST", "/api/lightbox/light", {"light": "warm"})
    time.sleep(0.1)
    start(kind="sample")
    feed(five("5"))
    wait_manual()
    s = last_sample()
    check("暖光下仍用日白板的样片需重测",
          s["accepted"] is False and
          any("WHITEBOARD" in r or "NEED_RECALIBRATE" in r for r in s["retry_reasons"]),
          str(s["retry_reasons"]))
    # 暖光重标白板
    start(kind="whiteboard")
    feed(five("6"))
    wait_manual()
    wb2 = last_whiteboard()
    check("暖光白板有效且成为最新白板（区别于 WB1）",
          wb2["valid"] is True and wb2["light_at_start"] == "warm"
          and wb2["session_id"] != WB1, json.dumps(wb2, ensure_ascii=False)[:250])
    WB2 = wb2["session_id"]
    start(kind="sample")
    feed(five("7"))
    wait_manual()
    s = last_sample()
    check("暖光样片 accepted 并引用新白板 WB2",
          s["accepted"] is True and s["whiteboard_session_id"] == WB2,
          json.dumps(s, ensure_ascii=False)[:250])

    # W5 重标白板读两字节强停、照明没变 -> 沿用原白板 -----------------------
    print("-- W5 两字节强停且照明没变：沿用原白板 --")
    start(kind="whiteboard")
    post_hex("/api/calibration/bytes", "81")
    post_hex("/api/calibration/bytes", "82")
    st, k = req("POST", "/api/calibration/kill", {})
    check("强停返回 whiteboard_kept=true 并指向 WB2",
          st == 200 and k.get("whiteboard_kept") is True
          and k.get("kept_whiteboard_session_id") == WB2,
          json.dumps(k, ensure_ascii=False)[:300])
    check("当前白板仍是 WB2（未被残块替换）",
          last_whiteboard()["session_id"] == WB2, "board changed unexpectedly")

    # W6 重标白板读两字节强停但期间换光 -> 不沿用 ---------------------------
    print("-- W6 两字节强停但期间换光：不沿用 --")
    start(kind="whiteboard")
    post_hex("/api/calibration/bytes", "91")
    req("POST", "/api/lightbox/light", {"light": "daylight"})
    time.sleep(0.1)
    post_hex("/api/calibration/bytes", "92")
    st, k = req("POST", "/api/calibration/kill", {})
    check("期间换光后强停：whiteboard_kept=false",
          st == 200 and k.get("whiteboard_kept") is False,
          json.dumps(k, ensure_ascii=False)[:300])
    st, rec = req("GET", "/api/records")
    check("服务标记 need_recalibrate=true", rec["need_recalibrate"] is True,
          str(rec["need_recalibrate"]))
    # 回到暖光重标恢复有效白板，供后续 H 测试使用
    req("POST", "/api/lightbox/light", {"light": "warm"})
    time.sleep(0.1)
    start(kind="whiteboard")
    feed(five("a"))
    wait_manual()
    wb3 = last_whiteboard()
    check("重新标得有效暖光白板 WB3", wb3["valid"] is True,
          json.dumps(wb3, ensure_ascii=False)[:200])
    WB3 = wb3["session_id"]

    # W7 测样途中换光：立即（重测）与 after_read（读完再换） ----------------
    print("-- W7 途中换光两种策略 --")
    start(kind="sample")
    sid_imm = wait_state(lambda s: s.get("calibration"))["calibration"]["session_id"]
    post_hex("/api/calibration/bytes", "b1")
    st, j = req("POST", "/api/lightbox/light",
                {"light": "daylight", "when": "immediate"})
    check("立即换光被采纳并提示重测",
          st == 200 and j.get("deferred_until_relight") is False
          and "重测" in j.get("note_zh", ""),
          json.dumps(j, ensure_ascii=False)[:250])
    feed(["b2", "b3", "b4", "b5"])
    wait_manual()
    s = last_sample()
    check("立即换光的样片需重测", s["accepted"] is False,
          json.dumps(s, ensure_ascii=False)[:200])

    # 重新标白板（现在是日光）
    req("POST", "/api/lightbox/light", {"light": "daylight"})
    time.sleep(0.1)
    start(kind="whiteboard")
    feed(five("c"))
    wait_manual()
    wb4 = last_whiteboard()
    WB4 = wb4["session_id"]
    check("日光重标白板 WB4 有效", wb4["valid"] is True and
          wb4["light_at_start"] == "daylight", str(wb4)[:200])

    start(kind="sample")
    cal = wait_state(lambda s: s.get("calibration"))["calibration"]
    sid_def = cal["session_id"]
    st, j = req("POST", "/api/lightbox/light",
                {"light": "warm", "when": "after_read"})
    check("after_read 登记延时换光，指向本次会话",
          st == 200 and j.get("deferred") is True
          and j.get("apply_after_session") == sid_def,
          json.dumps(j, ensure_ascii=False)[:250])
    mid_state = req("GET", "/api/lightbox/state")[1]["lightbox"]["state"]
    check("读取期间灯箱仍为 daylight（未提前换）", mid_state == "daylight", mid_state)
    feed(five("d"))
    wait_manual()
    time.sleep(0.1)
    after_state = req("GET", "/api/lightbox/state")[1]["lightbox"]["state"]
    check("读完后自动换成 warm", after_state == "warm", after_state)

    # H1/H2 暂停上报 --------------------------------------------------------
    print("-- H1/H2 hold_after_full 暂停上报与放行 --")
    # 当前 warm，先重标 warm 白板
    start(kind="whiteboard")
    feed(five("e"))
    wait_manual()
    wb5 = last_whiteboard()
    WB5 = wb5["session_id"]
    check("warm 白板 WB5 有效", wb5["valid"] is True and
          wb5["light_at_start"] == "warm", str(wb5)[:200])

    st, j = start(kind="sample", hold=True)
    check("hold 会话就绪 hold_after_full=true",
          st == 200 and j["hold_after_full"] is True, str(j)[:200])
    hpid = j["calibration"]["pid"]
    feed(five("f"))
    time.sleep(0.3)
    st, state = req("GET", "/api/state")
    cal = state["calibration"]
    check("读满第五字节后 phase=holding 且进程仍存活",
          cal["phase"] == "holding" and cal["holding"] is True and
          cal["got"] == 5, json.dumps(cal, ensure_ascii=False)[:250])
    import os as _os
    check("标定 ELF 进程未退出（暂停上报中）",
          _os.path.exists(f"/proc/{hpid}"), f"pid={hpid}")
    # 未放行时 release 之外：mode 仍是 calibrating
    check("暂停期间 mode 仍为 calibrating（未回手输）",
          state["mode"] == "calibrating", state["mode"])

    # 暂停期间换光：不影响本张
    st, j = req("POST", "/api/lightbox/light", {"light": "daylight"})
    check("暂停期间换光提示不影响本张、下张重标",
          "不影响该样片" in j.get("note_zh", ""), json.dumps(j, ensure_ascii=False)[:250])
    st, rel = req("POST", "/api/calibration/release", {})
    check("放行 200 且回手输", st == 200 and rel.get("released") is True
          and rel.get("mode") == "manual", json.dumps(rel, ensure_ascii=False)[:250])
    v = rel.get("sample_verdict") or {}
    check("暂停期间换光不影响本张：accepted 且引用 WB5",
          v.get("accepted") is True and v.get("whiteboard_session_id") == WB5,
          json.dumps(v, ensure_ascii=False)[:300])
    st, rec = req("GET", "/api/records")
    check("下一张须先重标（need_recalibrate=true）",
          rec["need_recalibrate"] is True, str(rec["need_recalibrate"]))
    # 对非 hold 会话调用 release -> 409
    st, j = req("POST", "/api/calibration/release", {})
    check("无 hold 会话时 release 返回 409", st == 409,
          json.dumps(j, ensure_ascii=False)[:150])

    # 汇总 ----------------------------------------------------------------
    print("\n================ 灯箱自测汇总 ================")
    print(f"PASS={PASS}  FAIL={FAIL}  BASE={BASE}")
    if FAILURES:
        print("失败项：")
        for name, detail in FAILURES:
            print(f"  - {name}: {str(detail)[:200]}")
        return 1
    print("全部灯箱/白板/测样验收点通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
