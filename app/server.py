#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
color-calib-joint-debug / app/server.py

校色台“同一输入口”联调服务（仅依赖 Python 标准库）。

架构
----
* 服务持有一对伪终端 master/slave，所有十六进制字节都 write() 到同一个
  PTY master，即“分次向同一伪终端送入字节”。
* 手动录样号通道：常驻 ELF 进程 bin/sample_recorder（PID 全程不变）从 PTY
  slave 读字节并在用户态实现 0x7F 退格、0x0D 提交；状态经管道回传。
* 标定通道：每次标定拉起附录交付的 ELF bin/calib_head（真实读取进程，
  PID 即返回值），PTY 切到 raw，原样读满 5 字节色码；完成 / 强停后
  恢复 raw 手输并 RESUME 原录号进程（不重启）。
* 提供 HTTP/JSON 联调 API 与一个零依赖网页控制台。

环境变量：
  HOST/PORT              监听地址（默认 0.0.0.0:8080）
  APPENDIX_NO            附录号
  CALIB_BIN/RECORDER_BIN 覆盖两个 ELF 路径
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
import pty
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

SERVICE_NAME = "color-calib-joint-debug-api"
VERSION = "1.0.0"
APPENDIX_NO = os.environ.get(
    "APPENDIX_NO", "APP-A-920B01A6-2DD2-4DCE-9617-9572C8B738DB"
)
APPENDIX_TITLE = "校色台同口联调：键盘录样号与五字节色码标定"
BASELINE_ID = "solo-baseline-920b01a6-2dd2-4dce-9617-9572c8b738db"

CALIB_BIN = os.environ.get("CALIB_BIN", str(ROOT / "bin" / "calib_head"))
RECORDER_BIN = os.environ.get("RECORDER_BIN", str(ROOT / "bin" / "sample_recorder"))
LIGHTBOX_BIN = os.environ.get("LIGHTBOX_BIN", str(ROOT / "bin" / "light_box"))

DEFAULT_COLOR_LEN = 5
MAX_EVENTS = 500
MAX_TIMELINE = 600
MAX_RECORDS = 50

DAYLIGHT = "daylight"
WARM = "warm"
LIGHT_OFF = "off"
VALID_LIGHTS = (DAYLIGHT, WARM)


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {msg}", flush=True)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# 十六进制 / 字节解析
# ---------------------------------------------------------------------------

def parse_hex_bytes(value) -> bytes:
    """接受 '41 42 7f'、'41427f'、'0x41,0x42'、[65,66] 等形式。"""
    if value is None:
        return b""
    if isinstance(value, (list, tuple)):
        out = bytearray()
        for x in value:
            if isinstance(x, str):
                out.extend(parse_hex_bytes(x))
            else:
                out.append(int(x) & 0xFF)
        return bytes(out)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        raise ApiError(400, "BAD_HEX", f"无法解析的字节输入: {value!r}")

    s = value.strip()
    if not s:
        return b""
    s = s.replace("0x", "").replace("0X", "")
    tokens = re.split(r"[\s,;:|]+", s)
    tokens = [t for t in tokens if t != ""]
    out = bytearray()
    if len(tokens) > 1:
        for tok in tokens:
            if re.fullmatch(r"[0-9a-fA-F]{1,2}", tok):
                out.append(int(tok, 16))
            else:
                raise ApiError(400, "BAD_HEX", f"非法十六进制字节: {tok!r}")
        return bytes(out)
    compact = re.sub(r"[^0-9a-fA-F]", "", s)
    if not compact:
        raise ApiError(400, "BAD_HEX", f"非法十六进制: {value!r}")
    if len(compact) % 2 == 1:
        compact = "0" + compact  # 单个 nibble 视为 0x0X
    try:
        return bytes.fromhex(compact)
    except ValueError as exc:
        raise ApiError(400, "BAD_HEX", f"非法十六进制: {value!r} ({exc})")


def alive_pid(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def exe_of(pid: int | None) -> str | None:
    if not pid:
        return None
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return None


def proc_state(pid: int | None) -> str | None:
    """读取 /proc/<pid>/stat 的进程状态：R/S/D/T(stopped)/Z ..."""
    if not pid:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rfind(")") + 2:].split()[0]
    except OSError:
        return None


def hex_str(data: bytes) -> str:
    return data.hex()


# ---------------------------------------------------------------------------
# 灯箱模拟进程（独立 ELF light_box）编排
# ---------------------------------------------------------------------------

# light_box ELF 事件 -> 服务时间轴事件类型
_LB_EVENT_MAP = {
    "start": "lightbox_start",
    "state": "light_change",
    "off": "light_off",
    "relight": "light_relight",
    "blink_scheduled": "blink_scheduled",
    "blink_rearmed": "blink_scheduled",
    "light_deferred_until_relight": "light_change_deferred",
    "exit": "lightbox_exit",
}


class LightBox:
    """灯箱 ELF 的进程封装：命令下行、事件上行、monotonic→wall 时间轴对齐。

    light_box 内部用 CLOCK_MONOTONIC 打 mono_ms；本管理器在收到首个事件时
    标定一次 mono→wall 偏移（同一主机、同一 boot 内恒定），之后把每个事件
    换算成服务统一的 time.time() 墙钟，便于和标定字节时刻画在同一时间轴上。
    """

    def __init__(self, bin_path: str):
        self.bin_path = bin_path
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.pid: int | None = None
        self.alive = False
        self.state = DAYLIGHT            # daylight | warm | off | unknown
        self.resume_state = DAYLIGHT
        self.pending_blink = False
        self.mono_offset: float | None = None
        self.timeline: list[dict] = []
        self.restarts = 0
        self.started_at: float | None = None
        self._start()

    # -- 进程生命周期 ------------------------------------------------------
    def _start(self) -> None:
        proc = subprocess.Popen(
            [self.bin_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
        )
        self.proc = proc
        self.pid = proc.pid
        self.alive = True
        self.state = DAYLIGHT
        self.resume_state = DAYLIGHT
        self.pending_blink = False
        if self.started_at is None:
            self.started_at = time.time()
        threading.Thread(target=self._drain_stderr, args=(proc.stderr,),
                         daemon=True).start()
        threading.Thread(target=self._event_loop, args=(proc,),
                         daemon=True).start()
        log(f"light_box started pid={proc.pid} exe={exe_of(proc.pid)}")

    def ensure_alive_locked(self) -> bool:
        """命令下发前确保灯箱进程在线；异常退出则自动拉起（初始仍为日光）。"""
        if self.proc is not None and self.proc.poll() is None:
            return False
        self.restarts += 1
        restart_no = self.restarts
        self._append("lightbox_restart", {"restart_no": restart_no},
                     wall=time.time(), mono_ms=None)
        log(f"light_box not alive; restarting (no={restart_no})")
        self._start()
        return True

    def _drain_stderr(self, pipe) -> None:
        try:
            for raw in iter(pipe.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    log(f"[light_box] {line}")
        except Exception as exc:  # pragma: no cover
            log(f"[light_box] stderr drain stopped: {exc}")

    def _event_loop(self, proc: subprocess.Popen) -> None:
        # 读 stdout 不持锁，避免与 set_light/blink 的“持锁等事件回填”互锁；
        # 仅在落状态时短暂进入 self.lock。
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    self._ingest(msg)
                except Exception as exc:  # pragma: no cover
                    log(f"[light_box] ingest failed: {exc!r}")
        except OSError:
            pass
        finally:
            with self.lock:
                self.alive = False
                self._append("lightbox_exit",
                             {"reason": "stdout_closed"}, wall=time.time(),
                             mono_ms=None)

    def _ingest(self, msg: dict) -> None:
        with self.lock:
            mono_ms = msg.get("mono_ms")
            now = time.time()
            if isinstance(mono_ms, (int, float)):
                if self.mono_offset is None:
                    # 首个事件到达瞬间标定偏移
                    self.mono_offset = now - mono_ms / 1000.0
                wall = mono_ms / 1000.0 + self.mono_offset
            else:
                wall = now
            ev = msg.get("event", "")
            typ = _LB_EVENT_MAP.get(ev, ev)
            state = msg.get("state")
            prev_state = self.state
            if state in (DAYLIGHT, WARM, LIGHT_OFF):
                if ev == "state":
                    # light_box 的普通 state 事件只在真实换光时发出；但
                    # relight 后还会补发一条 state，那种情况不是换光。
                    if prev_state == LIGHT_OFF or state == prev_state:
                        typ = "light_state"
                self.state = state
            if "resume_state" in msg:
                self.resume_state = msg.get("resume_state") or self.resume_state
            if ev in ("blink_scheduled", "blink_rearmed"):
                self.pending_blink = True
            if ev in ("relight", "state") and state in (DAYLIGHT, WARM):
                self.pending_blink = False
            detail = {k: v for k, v in msg.items()
                      if k not in ("event", "mono_ms")}
            self._append(typ, detail, wall=wall, mono_ms=mono_ms,
                         state=state or self.state, pid=msg.get("pid"))

    def _append(self, typ: str, detail: dict, wall: float,
                mono_ms=None, state: str | None = None,
                pid: int | None = None) -> None:
        entry = {
            "ts": wall,
            "mono_ms": mono_ms,
            "type": typ,
            "state": state if state is not None else self.state,
            "lightbox_pid": pid if pid is not None else self.pid,
            "detail": detail,
        }
        self.timeline.append(entry)
        del self.timeline[: len(self.timeline) - MAX_TIMELINE]

    # -- 命令 --------------------------------------------------------------
    def _cmd(self, cmd: str) -> None:
        with self.lock:
            self.ensure_alive_locked()
            assert self.proc and self.proc.stdin
            try:
                self.proc.stdin.write((cmd + "\n").encode())
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                log(f"light_box cmd {cmd!r} failed: {exc}; restarting")
                self.alive = False
                self.ensure_alive_locked()
                self.proc.stdin.write((cmd + "\n").encode())
                self.proc.stdin.flush()

    def set_light(self, light: str) -> dict:
        if light not in VALID_LIGHTS:
            raise ApiError(400, "BAD_LIGHT",
                           f"light 只能是 {DAYLIGHT}（日光）或 {WARM}（暖光）")
        with self.lock:
            before = self.state
            self._cmd(f"LIGHT {light}")
        # 关键：等待事件回填时必须释放 self.lock，否则事件线程拿不到锁
        # 来更新 state，形成“持锁等状态、状态线程等锁”的跨线程死锁。
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with self.lock:
                cur, resume = self.state, self.resume_state
            if cur == light or (cur == LIGHT_OFF and resume == light):
                break
            time.sleep(0.02)
        with self.lock:
            deferred = self.state == LIGHT_OFF
            return {
                "ok": True,
                "requested": light,
                "state_before": before,
                "state_after": self.state,
                "deferred_until_relight": deferred,
                "resume_state": self.resume_state,
                "lightbox_pid": self.pid,
            }

    def blink(self, off_ms: int, delay_ms: int = 0) -> dict:
        if not (1 <= off_ms <= 600000):
            raise ApiError(400, "BAD_BLINK", "off_ms 需在 [1,600000] 毫秒之间")
        if not (0 <= delay_ms <= 600000):
            raise ApiError(400, "BAD_BLINK", "delay_ms 需在 [0,600000] 毫秒之间")
        with self.lock:
            before = self.state
            self._cmd(f"BLINK {int(off_ms)} {int(delay_ms)}")
        # 释放锁等待 blink_scheduled 事件回填（避免跨线程锁死锁）
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with self.lock:
                pending = self.pending_blink
            if pending:
                break
            time.sleep(0.02)
        with self.lock:
            return {
                "ok": True,
                "off_ms": int(off_ms),
                "delay_ms": int(delay_ms),
                "state_before": before,
                "resume_state": self.resume_state,
                "pending_blink": self.pending_blink,
                "lightbox_pid": self.pid,
            }

    # -- 观测 --------------------------------------------------------------
    def snapshot_locked(self) -> dict:
        return {
            "role": "light_box",
            "pid": self.pid,
            "alive": self.alive and self.proc is not None
                     and self.proc.poll() is None,
            "exe": exe_of(self.pid) or self.bin_path,
            "exe_configured": self.bin_path,
            "state": self.state,
            "light": None if self.state == LIGHT_OFF else self.state,
            "lit": self.state in VALID_LIGHTS,
            "resume_state": self.resume_state,
            "pending_blink": self.pending_blink,
            "restarts": self.restarts,
            "started_at": self.started_at,
            "mono_offset_s": self.mono_offset,
            "timeline_len": len(self.timeline),
        }

    def events_between(self, t0: float, t1: float) -> list[dict]:
        with self.lock:
            return [dict(e) for e in self.timeline if t0 <= e["ts"] <= t1]

    def state_at(self, ts: float) -> str:
        """按时间轴推断某墙钟时刻灯箱处于何种状态（daylight/warm/off）。"""
        with self.lock:
            current = DAYLIGHT
            for e in self.timeline:
                if e["ts"] > ts:
                    break
                typ = e["type"]
                if typ in ("lightbox_start", "light_change", "light_relight",
                           "lightbox_restart"):
                    st = e.get("state")
                    if st in VALID_LIGHTS:
                        current = st
                elif typ == "light_off":
                    current = LIGHT_OFF
            return current

    def has_light_issue(self, t0: float, t1: float) -> dict:
        """区间 [t0,t1] 内是否出现熄灭或换光（用于白板/样片有效性判定）。"""
        evs = self.events_between(t0, t1)
        off_events = [e for e in evs if e["type"] == "light_off"]
        change_events = [e for e in evs if e["type"] in
                         ("light_change", "light_change_deferred")]
        lights = {self.state_at(t0), self.state_at(t1)}
        single = (not off_events and not change_events
                  and self.state_at(t0) == self.state_at(t1)
                  and self.state_at(t0) in VALID_LIGHTS)
        return {
            "ok": single,
            "off_events": off_events,
            "change_events": change_events,
            "light_at_start": self.state_at(t0),
            "light_at_end": self.state_at(t1),
            "lights_seen": sorted(lights),
        }

    def shutdown(self) -> None:
        with self.lock:
            if self.proc is None:
                return
            try:
                self.proc.stdin.write(b"QUIT\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# 会话状态机 + PTY 编排
# ---------------------------------------------------------------------------

class CalibSession:
    def __init__(self, cal_id: str, proc: subprocess.Popen, want: int,
                 exe_path: str | None = None, kind: str = "generic",
                 hold_after_full: bool = False, gate_w: int | None = None):
        self.id = cal_id
        self.proc = proc
        self.pid = proc.pid
        self.want = want
        self.exe_path = exe_path or exe_of(proc.pid) or CALIB_BIN
        # kind: whiteboard（标白板）| sample（测样）| generic（不选时照旧）
        self.kind = kind
        self.phase = "ready"          # ready | receiving | holding | complete | aborted
        self.got = 0
        self.hex = ""
        self.bytes: list[int] = []
        self.progress: list[dict] = []
        self.result: dict | None = None
        self.killed = False
        self.started_at = time.time()
        self.finished_at: float | None = None
        # 读满后暂停上报（hold）支持
        self.hold_after_full = hold_after_full
        self.gate_w = gate_w
        self.holding = False
        self.hold_since: float | None = None
        self.released = False
        # 灯光时间轴对齐：每个实读字节的时刻 + 当时灯箱状态/光种
        self.byte_events: list[dict] = []
        self.light_at_start: str | None = None
        self.light_at_end: str | None = None
        self.first_byte_at: float | None = None
        self.last_byte_at: float | None = None
        # 暂停上报（holding）期间发生的换光/闪灭：不影响本张，只影响下一张
        self.light_change_during_hold = False

    def to_dict(self) -> dict:
        return {
            "session_id": self.id,
            "pid": self.pid,
            "alive": alive_pid(self.pid) and self.proc.poll() is None,
            "exe": exe_of(self.pid) or self.exe_path,
            "exe_configured": CALIB_BIN,
            "role": "calib_head",
            "kind": self.kind,
            "want": self.want,
            "got": self.got,
            "remaining": max(0, self.want - self.got),
            "hex": self.hex,
            "bytes": list(self.bytes),
            "phase": self.phase,
            "progress": list(self.progress[-12:]),
            "result": self.result,
            "hold_after_full": self.hold_after_full,
            "holding": self.holding,
            "released": self.released,
            "hold_since": self.hold_since,
            "light_at_start": self.light_at_start,
            "light_at_end": self.light_at_end,
            "first_byte_at": self.first_byte_at,
            "last_byte_at": self.last_byte_at,
            "byte_events": list(self.byte_events),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class Session:
    """同一 PTY 上的手输 / 标定双模式编排（所有状态在 self.cv 保护下）。"""

    def __init__(self):
        self.cv = threading.Condition(threading.RLock())
        self._event_seq = 0
        self.events: list[dict] = []

        self.master, self.slave = pty.openpty()
        self.pty_path = os.ttyname(self.slave)
        self.default_attrs = termios.tcgetattr(self.slave)
        tty.setraw(self.slave)
        self.raw_attrs = termios.tcgetattr(self.slave)

        # mode: manual | pending_switch | calibrating
        self.mode = "manual"
        self.policy = "pending"        # pending | preserve
        self.pending = False
        self.pending_kind = "generic"  # 待切期间记住要启动的会话类型
        self.pending_hold = False

        self.rec = {
            "proc": None,
            "pid": None,
            "ctrl_w": None,
            "paused": False,
            "stopped": False,
            "ack": None,
            "read_seq": 0,
            "ready": False,
            "buffer_hex": "",
            "buffer_text": "",
            "last_read_hex": "",
            "last_read_bytes": [],
            "last_submitted": None,
            "samples": [],
        }

        self.cal: CalibSession | None = None
        self.last_cal: dict | None = None
        self.last_color_code: dict | None = None

        # 灯箱模拟进程（初始日光）
        self.lightbox = LightBox(LIGHTBOX_BIN)

        # 白板 / 样片记录
        self.whiteboards: list[dict] = []      # 收齐的白板（最新在末尾）
        self.samples: list[dict] = []          # 每张测样的结论
        self.cal_history: list[dict] = []      # 所有标定会话快照（含中止）
        self.need_recalibrate = False          # 照明变化后下一张样片须先重标
        self.pending_light_when_done = None    # 测样途中“读完再换”的待执行换光

        self._start_recorder()
        self.event("service_start", pty=self.pty_path,
                   recorder_pid=self.rec["pid"], appendix_no=APPENDIX_NO,
                   lightbox_pid=self.lightbox.pid, lightbox_state=DAYLIGHT)
        log(f"PTY ready: {self.pty_path} master={self.master} slave={self.slave}")
        log(f"recorder started pid={self.rec['pid']} exe={exe_of(self.rec['pid'])}")

    # -- 事件 --------------------------------------------------------------
    def event(self, typ: str, **detail) -> dict:
        with self.cv:
            self._event_seq += 1
            ev = {"seq": self._event_seq, "ts": time.time(), "type": typ,
                  "detail": detail}
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS:
                del self.events[: len(self.events) - MAX_EVENTS]
            self.cv.notify_all()
            return ev

    def events_after(self, after: int, limit: int = 200) -> list[dict]:
        with self.cv:
            return [e for e in self.events if e["seq"] > after][-limit:]

    # -- PTY 底层 ----------------------------------------------------------
    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self.master, view)
            if n <= 0:
                raise OSError("short write to pty master")
            view = view[n:]

    def _set_raw_locked(self) -> None:
        termios.tcsetattr(self.slave, termios.TCSANOW, self.raw_attrs)

    def _set_canonical_manual_locked(self) -> None:
        """恢复“键盘手输设置”：规范模式 + ICRNL(0D->0A) + VERASE=7F。

        这正是故障现场的端口设置：7F 被行规程吃掉做退格，0D 被翻译成 0A，
        标定程序在这种设置下只能读到整行 AC\\n = 41 43 0A。
        """
        attrs = [list(row) if isinstance(row, list) else row
                 for row in self.default_attrs]
        iflag = attrs[0]
        iflag |= termios.ICRNL
        iflag &= ~(termios.INLCR | termios.IGNCR | termios.IGNBRK
                    | termios.BRKINT | termios.PARMRK | termios.ISTRIP)
        attrs[0] = iflag
        attrs[1] &= ~termios.OPOST  # 关闭输出处理，观察更干净
        lflag = attrs[3]
        lflag |= termios.ICANON
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ISIG
                   | termios.IEXTEN)
        attrs[3] = lflag
        cc = attrs[6]
        cc[termios.VERASE] = 0x7F
        cc[termios.VEOF] = 0x04
        cc[termios.VMIN] = 1
        cc[termios.VTIME] = 0
        termios.tcsetattr(self.slave, termios.TCSANOW, attrs)

    # -- 录号进程（常驻，不重启） ------------------------------------------
    def _start_recorder(self) -> None:
        ctrl_r, ctrl_w = os.pipe()
        stat_r, stat_w = os.pipe()
        for fd in (ctrl_r, stat_w):
            try:
                fcntl.fcntl(fd, fcntl.F_SETFD, 0)
            except OSError:
                pass
        env = os.environ.copy()
        env["REC_CTRL_FD"] = str(ctrl_r)
        env["REC_STATUS_FD"] = str(stat_w)
        proc = subprocess.Popen(
            [RECORDER_BIN],
            stdin=self.slave,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=(ctrl_r, stat_w),
            cwd=str(ROOT),
        )
        os.close(ctrl_r)
        os.close(stat_w)
        self.rec["proc"] = proc
        self.rec["pid"] = proc.pid
        self.rec["ctrl_w"] = ctrl_w

        threading.Thread(target=self._drain_stderr, args=(proc.stderr, "recorder"),
                          daemon=True).start()
        threading.Thread(target=self._recorder_status_loop, args=(stat_r,),
                          daemon=True).start()

    def _drain_stderr(self, pipe, tag: str) -> None:
        try:
            for raw in iter(pipe.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    log(f"[{tag}] {line}")
        except Exception as exc:  # pragma: no cover
            log(f"[{tag}] stderr drain stopped: {exc}")

    def _recorder_status_loop(self, rfd: int) -> None:
        try:
            with os.fdopen(rfd, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        log(f"[recorder] bad status json: {line[:200]}")
                        continue
                    self._on_recorder_msg(msg)
        except OSError:
            pass

    def _on_recorder_msg(self, msg: dict) -> None:
        with self.cv:
            ev = msg.get("event")
            pid = msg.get("pid") or self.rec["pid"]
            if ev == "ready":
                self.rec["ready"] = True
                self.rec["pid"] = pid
                self.cv.notify_all()
            elif ev == "ctrl_ack":
                cmd = msg.get("cmd")
                self.rec["ack"] = cmd
                if cmd == "PAUSE":
                    # 仅在确实处于停顿时采纳 PAUSE 回执；SIGSTOP 期间迟到的
                    # PAUSE ack 可能在 RESUME 之后才到达，此时不得把 paused
                    # 重新置真（否则状态会卡在“已暂停”）。
                    if self.rec.get("stopped"):
                        self.rec["paused"] = True
                elif cmd == "RESUME":
                    self.rec["paused"] = False
                    self.rec["stopped"] = False
                self.cv.notify_all()
            elif ev == "state":
                self.rec["read_seq"] += 1
                self.rec["last_read_hex"] = msg.get("read_hex", "")
                self.rec["last_read_bytes"] = msg.get("read_bytes", [])
                self.rec["buffer_hex"] = msg.get("buffer_hex", "")
                self.rec["buffer_text"] = msg.get("buffer_text", "")
                submit = msg.get("submit")
                if submit:
                    sample = {
                        "seq": submit.get("seq"),
                        "hex": submit.get("hex", ""),
                        "text": submit.get("text", ""),
                        "ts": time.time(),
                    }
                    self.rec["last_submitted"] = sample
                    self.rec["samples"].append(sample)
                    del self.rec["samples"][:-50]
                    self.event("sample_submitted", **sample,
                               recorder_pid=self.rec["pid"])
                    # 待切策略：交号后自动切到标定（独立线程，避免占用
                    # 状态读取线程去等 ack 造成死锁）。
                    if self.pending and self.mode == "pending_switch":
                        threading.Thread(
                            target=self._auto_switch_worker, daemon=True).start()
                    self.event("manual_read",
                           read_hex=self.rec["last_read_hex"],
                           buffer_hex=self.rec["buffer_hex"],
                           buffer_text=self.rec["buffer_text"],
                           recorder_pid=self.rec["pid"])
                self.cv.notify_all()

    def _auto_switch_worker(self) -> None:
        try:
            with self.cv:
                if self.pending and self.mode == "pending_switch":
                    self._start_calibration_locked(
                        policy="pending", kind=getattr(self, "pending_kind", "generic"),
                        hold_after_full=getattr(self, "pending_hold", False))
        except Exception as exc:
            log(f"auto switch failed: {exc!r}")

    def _write_ctrl(self, cmd: str) -> None:
        try:
            os.write(self.rec["ctrl_w"], (cmd + "\n").encode())
        except OSError as exc:
            log(f"recorder ctrl {cmd} write failed: {exc}")

    def _pause_recorder_locked(self) -> None:
        """标定前交接：先发协作 PAUSE，再用 SIGSTOP 硬冻结同一录号进程。

        SIGSTOP 是权威保证：冻结期间该进程绝不可能从 PTY 读走色码字节；
        进程不退出、PID 不变、样号缓冲保留。
        """
        rec = self.rec
        pid = rec["pid"]
        if rec.get("stopped"):
            rec["paused"] = True
            return
        self._write_ctrl("PAUSE")
        rec["ack"] = None
        if alive_pid(pid):
            try:
                os.kill(pid, signal.SIGSTOP)
            except ProcessLookupError:
                pass
            deadline = time.time() + 0.5
            while time.time() < deadline and proc_state(pid) not in ("T", "t"):
                time.sleep(0.01)
        rec["stopped"] = True
        rec["paused"] = True

    def _resume_recorder_locked(self) -> None:
        """标定结束/强停后恢复同一个录号进程：先投递 RESUME，再 SIGCONT。

        不等待 ack（避免条件变量竞态造成的无谓延迟）；控制管道里的
        RESUME 会在进程继续后被其 poll 读到并复位用户态编辑标志。
        """
        rec = self.rec
        pid = rec["pid"]
        self._write_ctrl("RESUME")
        rec["ack"] = None
        if rec.get("stopped") and alive_pid(pid):
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        rec["stopped"] = False
        rec["paused"] = False

    def _recorder_view_locked(self) -> dict:
        pid = self.rec["pid"]
        return {
            "role": "sample_recorder",
            "pid": pid,
            "alive": alive_pid(pid),
            "exe": exe_of(pid),
            "paused": bool(self.rec["paused"]),
            "signal_stopped": bool(self.rec.get("stopped")),
            "proc_state": proc_state(pid),
            "ready": bool(self.rec["ready"]),
            "read_seq": self.rec["read_seq"],
            "buffer_hex": self.rec["buffer_hex"],
            "buffer_text": self.rec["buffer_text"],
            "last_read_hex": self.rec["last_read_hex"],
            "last_read_bytes": self.rec["last_read_bytes"],
            "last_submitted": self.rec["last_submitted"],
            "samples": list(self.rec["samples"][-20:]),
        }

    # -- 标定 ELF 生命周期 -------------------------------------------------
    def _spawn_calib_locked(self, want: int = DEFAULT_COLOR_LEN,
                            timeout_ms: int | None = None,
                            kind: str = "generic",
                            hold_after_full: bool = False) -> CalibSession:
        prog_r, prog_w = os.pipe()
        gate_r = gate_w = None
        pass_fds = [prog_w]
        env_extra: dict[str, str] = {}
        if hold_after_full:
            gate_r, gate_w = os.pipe()
            pass_fds.append(gate_r)
            env_extra["CALIB_HOLD_FD"] = str(gate_r)
        try:
            fcntl.fcntl(prog_w, fcntl.F_SETFD, 0)
            if gate_r is not None:
                fcntl.fcntl(gate_r, fcntl.F_SETFD, 0)
        except OSError:
            pass
        args = [CALIB_BIN, "read", str(want)]
        if timeout_ms is not None:
            args += ["--timeout-ms", str(timeout_ms)]
        if hold_after_full:
            args += ["--hold-after-full"]
        env = os.environ.copy()
        env["CALIB_PROGRESS_FD"] = str(prog_w)
        env.update(env_extra)
        proc = subprocess.Popen(
            args,
            stdin=self.slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=tuple(pass_fds),
            cwd=str(ROOT),
        )
        os.close(prog_w)
        if gate_r is not None:
            os.close(gate_r)
        cal = CalibSession(f"cal-{uuid.uuid4().hex[:12]}", proc, want,
                           exe_path=CALIB_BIN, kind=kind,
                           hold_after_full=hold_after_full, gate_w=gate_w)
        cal.light_at_start = self.lightbox.state
        threading.Thread(target=self._drain_stderr, args=(proc.stderr, f"calib/{cal.id}"),
                         daemon=True).start()
        threading.Thread(target=self._calib_progress_loop, args=(prog_r, cal),
                         daemon=True).start()
        threading.Thread(target=self._calib_stdout_loop, args=(cal,),
                         daemon=True).start()
        return cal

    def _calib_progress_loop(self, rfd: int, cal: CalibSession) -> None:
        try:
            with os.fdopen(rfd, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ev_name = msg.get("event")
                    with self.cv:
                        now = time.time()
                        if ev_name in ("hold_waiting", "hold_released"):
                            if ev_name == "hold_waiting":
                                cal.holding = True
                                cal.hold_since = now
                                cal.phase = "holding"
                                self.event("calibration_hold_waiting",
                                           session_id=cal.id, pid=cal.pid,
                                           hex=cal.hex,
                                           lightbox_state=self.lightbox.state)
                            else:
                                cal.holding = False
                                cal.released = True
                                self.event("calibration_hold_released",
                                           session_id=cal.id, pid=cal.pid)
                            self.cv.notify_all()
                            continue
                        if ev_name != "progress":
                            continue
                        prev_got = cal.got
                        cal.got = int(msg.get("got", cal.got))
                        cal.hex = msg.get("hex", cal.hex)
                        cal.bytes = list(msg.get("bytes", cal.bytes))
                        # 每个新增字节都记录时刻与当时灯箱状态（同一时间轴）
                        if cal.got > prev_got:
                            lb_state = self.lightbox.state
                            for idx in range(prev_got, cal.got):
                                b = cal.bytes[idx] if idx < len(cal.bytes) else None
                                cal.byte_events.append({
                                    "index": idx + 1,
                                    "byte": b,
                                    "ts": now,
                                    "lightbox_state": lb_state,
                                    "lit": lb_state in VALID_LIGHTS,
                                })
                            if cal.first_byte_at is None:
                                cal.first_byte_at = now
                            cal.last_byte_at = now
                            cal.light_at_end = lb_state
                        cal.progress.append({
                            "ts": now,
                            "got": cal.got,
                            "hex": cal.hex,
                            "chunk_hex": msg.get("chunk_hex", ""),
                        })
                        del cal.progress[:-30]
                        if cal.got > 0 and cal.phase in ("ready", "receiving") \
                                and not cal.holding:
                            cal.phase = "receiving"
                        self.event("calibration_progress", session_id=cal.id,
                                   pid=cal.pid, got=cal.got, hex=cal.hex,
                                   lightbox_state=self.lightbox.state)
                        self.cv.notify_all()
        except OSError:
            pass

    def _calib_stdout_loop(self, cal: CalibSession) -> None:
        try:
            raw = cal.proc.stdout.read()
        except Exception:
            raw = b""
        try:
            cal.proc.wait(timeout=10)
        except Exception:
            try:
                cal.proc.kill()
                cal.proc.wait()
            except Exception:
                pass
        text = raw.decode("utf-8", "replace").strip()
        result = None
        for line in reversed(text.splitlines()):
            try:
                result = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        with self.cv:
            cal.result = result or {"raw": text[-500:]}
            if cal.killed:
                # kill 接口已完成状态收尾
                self.cv.notify_all()
                return
            cal.finished_at = time.time()
            cal.holding = False
            if result and result.get("complete"):
                cal.phase = "complete"
                cal.got = int(result.get("got", cal.got))
                cal.hex = result.get("hex", cal.hex)
                cal.bytes = list(result.get("bytes", cal.bytes))
                self.last_cal = cal.to_dict()
                self.last_color_code = {
                    "session_id": cal.id,
                    "pid": cal.pid,
                    "kind": cal.kind,
                    "hex": cal.hex,
                    "bytes": list(cal.bytes),
                    "received_at": time.time(),
                }
                # “等本次读完再换”的换光在判定前落地：本次样片按读字节窗口
                # 判定（末字节时刻即第五字节），换光触发重标并影响下一张。
                self._apply_pending_light_locked(cal)
                self._record_completed_locked(cal)
                self.event("calibration_completed", session_id=cal.id,
                           pid=cal.pid, kind=cal.kind, hex=cal.hex,
                           bytes=list(cal.bytes),
                           lightbox_state=self.lightbox.state)
                self._return_to_manual_locked()
            else:
                cal.phase = "aborted"
                cal.result.setdefault("reason", "reader_exited_incomplete")
                self.last_cal = cal.to_dict()
                self._apply_pending_light_locked(cal)
                self._record_incomplete_locked(cal)
                self.event("calibration_aborted", session_id=cal.id,
                           pid=cal.pid, kind=cal.kind, hex=cal.hex,
                           reason="reader_exited_incomplete")
                self._return_to_manual_locked()
            self.cv.notify_all()

    # -- 白板 / 样片有效性判定 ---------------------------------------------
    def _current_whiteboard_locked(self) -> dict | None:
        return self.whiteboards[-1] if self.whiteboards else None

    def _record_completed_locked(self, cal: CalibSession) -> None:
        """五字节读齐：按 kind 落白板或样片记录，并做灯光有效性判定。"""
        t0 = cal.first_byte_at or cal.started_at
        t1 = cal.last_byte_at or cal.finished_at or time.time()
        light = self.lightbox
        check = light.has_light_issue(t0, t1)
        record = {
            "session_id": cal.id,
            "pid": cal.pid,
            "kind": cal.kind,
            "hex": cal.hex,
            "bytes": list(cal.bytes),
            "completed_at": cal.finished_at,
            "started_at": cal.started_at,
            "first_byte_at": t0,
            "last_byte_at": t1,
            "byte_events": [dict(b) for b in cal.byte_events],
            "light_at_start": check["light_at_start"],
            "light_at_end": check["light_at_end"],
            "lit_throughout": check["ok"],
            "hold_after_full": cal.hold_after_full,
            "light_change_during_hold": cal.light_change_during_hold,
            "light_events": [
                {"ts": e["ts"], "type": e["type"], "state": e["state"]}
                for e in (check["off_events"] + check["change_events"])
            ],
        }
        if cal.kind == "whiteboard":
            record["valid"] = check["ok"]
            if check["ok"]:
                # 以最近一次读齐的白板为准
                self.whiteboards.append(record)
                del self.whiteboards[: len(self.whiteboards) - MAX_RECORDS]
                self.need_recalibrate = False
                record["action_zh"] = "白板有效：已设为当前白板基准。"
            else:
                # 照明变化期间标成的白板不能作基准；原白板（若有）沿用
                self.need_recalibrate = True
                record["valid"] = False
                record["reject_reason"] = self._light_reason(check)
                record["action_zh"] = (
                    "白板无效：标白板期间灯箱熄灭或换光，未更新白板基准；"
                    "请重新标白板。")
            self.cal_history.append(record)
        elif cal.kind == "sample":
            wb = self._current_whiteboard_locked()
            reasons = []
            # 本张读满后进入暂停上报阶段才发生的照明变化：不构成本张的重测原因
            own_hold_change = cal.hold_after_full and cal.light_change_during_hold
            if self.need_recalibrate and not own_hold_change:
                reasons.append("NEED_RECALIBRATE:照明已变化，下一张样片须先重标白板")
            if wb is None:
                reasons.append("NO_WHITEBOARD:尚无可用白板，请先标白板")
            elif not check["ok"]:
                reasons.append("LIGHT_INTERRUPTED:" + self._light_reason(check))
            else:
                # 题面规则：从白板首字节到样片末字节须“一直亮着同一种光”。
                # 因此该时间轴上只要出现熄灭（含闪灭）或光种切换，即使后来
                # 恢复原光，也判重测；同光常亮才放行。
                span = light.has_light_issue(wb["first_byte_at"], t1)
                if not span["ok"]:
                    reasons.append(
                        "LIGHT_CHANGED_SINCE_WHITEBOARD:" + self._light_reason(span))
                elif check["light_at_start"] != wb["light_at_start"]:
                    reasons.append(
                        "LIGHT_MISMATCH_WHITEBOARD:样片光种与白板光种不同"
                        f"（白板={wb['light_at_start']} 样片={check['light_at_start']}）")
            verdict = {
                **record,
                "whiteboard_session_id": wb["session_id"] if wb else None,
                "whiteboard_light": wb["light_at_start"] if wb else None,
                "accepted": not reasons,
                "retry_reasons": reasons,
                "held_after_full": cal.hold_after_full,
                "released": cal.released,
            }
            if not reasons:
                verdict["verdict_zh"] = (
                    f"样片有效：使用白板会话 {wb['session_id']}"
                    f"（{wb['light_at_start']} 光，全程同光常亮）。")
            else:
                verdict["verdict_zh"] = "样片需重测：" + "；".join(reasons)
            self.samples.append(verdict)
            del self.samples[: len(self.samples) - MAX_RECORDS]
            self.cal_history.append(verdict)
        else:
            # generic（不选“标白板/测样”，照旧行为）：只记色码，不参与判定
            self.cal_history.append(record)

    def _record_incomplete_locked(self, cal: CalibSession) -> None:
        """未读齐（含强停、读两字节退出）：不作白板/样片，记录中止原因。"""
        t0 = cal.first_byte_at or cal.started_at
        t1 = cal.last_byte_at or cal.finished_at or time.time()
        light_changed = False
        if cal.first_byte_at is not None:
            light_changed = not self.lightbox.has_light_issue(t0, t1)["ok"]
        rec = {
            "session_id": cal.id,
            "pid": cal.pid,
            "kind": cal.kind,
            "hex": cal.hex,
            "got": cal.got,
            "phase": "aborted",
            "aborted_at": t1,
            "first_byte_at": cal.first_byte_at,
            "last_byte_at": cal.last_byte_at,
            "lightbox_state_at_abort": self.lightbox.state,
            "light_changed_during_partial_read": light_changed,
        }
        if cal.kind == "whiteboard":
            # 重标时只读两字节就被强停：照明没变则沿用原白板
            wb = self._current_whiteboard_locked()
            if wb is not None and not light_changed:
                rec["whiteboard_kept"] = True
                rec["kept_whiteboard_session_id"] = wb["session_id"]
                rec["action_zh"] = (
                    "白板重标未读齐即中止，期间照明未变：沿用原白板 "
                    f"{wb['session_id']}。")
            else:
                rec["whiteboard_kept"] = False
                rec["action_zh"] = (
                    "白板重标未读齐即中止；没有可沿用的白板或期间照明已变，"
                    "请重新标白板。")
                if wb is None:
                    self.need_recalibrate = True
        self.cal_history.append(rec)
        del self.cal_history[: len(self.cal_history) - MAX_RECORDS]

    @staticmethod
    def _light_reason(check: dict) -> str:
        if check["off_events"]:
            return "灯箱在读取期间熄灭（闪灭）"
        if check["change_events"]:
            return "灯箱在读取期间切换了光种"
        if check["light_at_start"] == LIGHT_OFF or check["light_at_end"] == LIGHT_OFF:
            return "读取区间起点或终点灯箱处于熄灭状态"
        return "读取期间灯光不是同一种常亮光"

    def _apply_pending_light_locked(self, cal: CalibSession) -> None:
        """测样结束/中止后，执行“等本次读完再换”的待处理换光。"""
        req = self.pending_light_when_done
        if not req:
            return
        self.pending_light_when_done = None
        light = req.get("light")
        if light not in VALID_LIGHTS:
            return
        self.event("pending_light_applied", session_id=cal.id, light=light)
        # 直接下发 ELF 命令并等待状态回填（调用方已持有 cv，不重复加锁）
        self.lightbox.set_light(light)
        # 换光后白板基准作废，下一张样片须先重标
        self.need_recalibrate = True
        self.event("recalibration_required", reason="light_switch_after_sample",
                   light=self.lightbox.state)

    def _return_to_manual_locked(self) -> None:
        """标定正常结束：恢复手输通道（原录号进程继续，PID 不变）。"""
        self._resume_recorder_locked()
        self.mode = "manual"
        self.pending = False
        self.policy = "pending"
        if self.cal is not None:
            # 关闭 hold 闸门写端（若有），避免 fd 泄漏
            gate_w = self.cal.gate_w
            if gate_w is not None:
                try:
                    os.close(gate_w)
                except OSError:
                    pass
            self.cal = None
        self.event("switch_to_manual", recorder_pid=self.rec["pid"])

    # -- 对外操作 ----------------------------------------------------------
    def start_calibration(self, policy: str = "pending",
                          kind: str = "generic",
                          hold_after_full: bool = False) -> dict:
        if policy not in ("pending", "preserve"):
            raise ApiError(400, "BAD_POLICY",
                           "policy 只能是 pending（待切）或 preserve（立即就绪并保留样号草稿）")
        if kind not in ("generic", "whiteboard", "sample"):
            raise ApiError(400, "BAD_KIND",
                           "kind 只能是 whiteboard（标白板）、sample（测样）或 generic（不选照旧）")
        with self.cv:
            return self._start_calibration_locked(
                policy, kind=kind, hold_after_full=hold_after_full)

    def _start_calibration_locked(self, policy: str = "pending",
                                  kind: str = "generic",
                                  hold_after_full: bool = False) -> dict:
        if self.cal is not None and self.cal.proc.poll() is None:
            return {"status": "ready", "ready": True, "already_active": True,
                    "mode": self.mode, "policy": self.policy,
                    "kind": self.cal.kind,
                    "calibration": self.cal.to_dict(),
                    "lightbox": self.lightbox.snapshot_locked(),
                    "sample": self._recorder_view_locked()}

        draft_hex = self.rec["buffer_hex"] or ""
        draft_text = self.rec["buffer_text"] or ""

        # 方案一：样号没输完 → 报“待切”，交号后自动就绪
        if policy == "pending" and draft_hex:
            self.policy = "pending"
            self.pending = True
            self.pending_kind = kind
            self.pending_hold = hold_after_full
            self.mode = "pending_switch"
            self.event("calibration_pending", draft_hex=draft_hex,
                       draft_text=draft_text, kind=kind)
            self.cv.notify_all()
            return {
                "status": "pending_switch",
                "ready": False,
                "mode": self.mode,
                "policy": policy,
                "kind": kind,
                "code": "PENDING_SWITCH",
                "message_zh": "样号尚未提交（7F 退格 / 0D 交号）；交号后自动切换到标定就绪。",
                "sample": self._recorder_view_locked(),
                "lightbox": self.lightbox.snapshot_locked(),
                "calibration": None,
            }

        # 方案二：立即就绪（preserve），草稿保留在原录号进程里
        self.policy = policy
        self.pending = False
        self._pause_recorder_locked()
        termios.tcflush(self.slave, termios.TCIFLUSH)
        self._set_raw_locked()
        cal = self._spawn_calib_locked(DEFAULT_COLOR_LEN, kind=kind,
                                       hold_after_full=hold_after_full)
        self.cal = cal
        self.mode = "calibrating"
        self.event("calibration_started", session_id=cal.id, pid=cal.pid,
                   policy=policy, kind=kind, hold_after_full=hold_after_full,
                   draft_hex=draft_hex, draft_text=draft_text,
                   lightbox_state=self.lightbox.state)
        self.cv.notify_all()
        kind_zh = {"whiteboard": "标白板", "sample": "测样",
                   "generic": "通用五字节色码"}[kind]
        hold_zh = "；读满第五字节后将暂停上报，等待放行" if hold_after_full else ""
        return {
            "status": "ready",
            "ready": True,
            "mode": self.mode,
            "policy": policy,
            "kind": kind,
            "hold_after_full": hold_after_full,
            "code": "CALIBRATION_READY",
            "message_zh": f"标定头已就绪（{kind_zh}）：请分次送入五字节色码{hold_zh}。",
            "calibration": cal.to_dict(),
            "lightbox": self.lightbox.snapshot_locked(),
            "sample": self._recorder_view_locked(),
        }

    def manual_send(self, data: bytes) -> dict:
        with self.cv:
            if self.mode == "calibrating" and self.cal is not None:
                raise ApiError(
                    409, "MANUAL_CHANNEL_BUSY",
                    "标定进行中，同一端口当前归标定程序读取；请先收齐五字节或强停标定。",
                    extra={"mode": self.mode, "calibration_pid": self.cal.pid})
            seq_before = self.rec["read_seq"]
            self._write_all(data)
            ok = self.cv.wait_for(
                lambda: self.rec["read_seq"] > seq_before, timeout=3.0)
            if not ok:
                log("warning: recorder did not report a read for manual batch")
            view = self._recorder_view_locked()
            submitted = view["last_submitted"] or {}
            return {
                "ok": True,
                "channel": "manual",
                "mode": self.mode,
                "sent": {"hex": hex_str(data), "bytes": list(data)},
                # 题面要求的三要素在顶层也给一份，方便简单客户端直接取
                "pid": view["pid"],
                "read_hex": view["last_read_hex"],
                "read_bytes": view["last_read_bytes"],
                "sample_number": view["buffer_text"] or submitted.get("text", ""),
                "sample_hex": view["buffer_hex"] or submitted.get("hex", ""),
                "reader": {
                    "role": "sample_recorder",
                    "pid": view["pid"],
                    "alive": view["alive"],
                    "exe": view["exe"],
                    "read_hex": view["last_read_hex"],
                    "read_bytes": view["last_read_bytes"],
                },
                "sample": {
                    "buffer_hex": view["buffer_hex"],
                    "buffer_text": view["buffer_text"],
                    "submitted": view["last_submitted"],
                },
                "received": {
                    "kind": "sample",
                    "hex": view["buffer_hex"] or submitted.get("hex", ""),
                    "text": view["buffer_text"] or submitted.get("text", ""),
                },
                "calibration": self.cal.to_dict() if self.cal else None,
            }

    def calibration_send(self, data: bytes) -> dict:
        with self.cv:
            cal = self.cal
            if cal is None or cal.proc.poll() is not None or \
                    cal.phase in ("complete", "aborted"):
                # 就绪前送色码：拒收，且绝不触碰样号缓冲
                raise ApiError(
                    409, "CALIBRATION_NOT_READY",
                    "标定尚未就绪：请先 POST /api/calibration/start；"
                    "就绪前送入的色码已拒收，样号未被修改。",
                    extra={
                        "mode": self.mode,
                        "pending_switch": self.pending,
                        "sample_buffer_hex": self.rec["buffer_hex"],
                        "hint": "pending 策略下需先用 0D 提交样号；或使用 policy=preserve 立即就绪。",
                    })
            target_got = cal.got + len(data)
            self._write_all(data)
            self.cv.wait_for(
                lambda: cal.got >= target_got or cal.phase in ("complete", "aborted")
                or cal.holding,
                timeout=3.0)
            # 若本批刚好凑满 want：
            #  - hold 模式：标定 ELF 读满后阻塞等放行，进度停在 got=want/holding；
            #  - 普通模式：等待最终 JSON 与“回手输”全部收尾。
            if cal.got >= cal.want and cal.hold_after_full and cal.holding:
                pass  # 暂停上报中，放行由 /api/calibration/release 触发
            elif cal.got >= cal.want and cal.phase not in ("complete", "aborted"):
                self.cv.wait_for(
                    lambda: cal.phase in ("complete", "aborted")
                    and self.mode == "manual", timeout=3.0)
            elif cal.got >= cal.want and self.mode != "manual":
                self.cv.wait_for(lambda: self.mode == "manual", timeout=3.0)
            cal_view = cal.to_dict()
            sample_view = self._recorder_view_locked()
            # 样片结论（测样会话读齐后可直接取到）
            verdict = None
            if cal.kind == "sample":
                verdict = next((s for s in reversed(self.samples)
                                if s.get("session_id") == cal.id), None)
            return {
                "ok": True,
                "channel": "calibration",
                "mode": self.mode,
                "kind": cal.kind,
                "sent": {"hex": hex_str(data), "bytes": list(data)},
                # 题面要求的三要素在顶层也给一份
                "pid": cal.pid,
                "read_hex": cal.hex,
                "read_bytes": list(cal.bytes),
                "color_hex": cal.hex,
                "color_bytes": list(cal.bytes),
                "holding": cal.holding,
                "hold_after_full": cal.hold_after_full,
                "release_hint": ("/api/calibration/release 放行后才会输出最终结果"
                                 if cal.holding else None),
                "lightbox": self.lightbox.snapshot_locked(),
                "sample_verdict": verdict,
                "reader": {
                    "role": "calib_head",
                    "pid": cal.pid,
                    "alive": cal_view["alive"],
                    "exe": cal_view["exe"],
                    "read_hex": cal.hex,
                    "read_bytes": list(cal.bytes),
                    "last_chunk_hex": (cal.progress[-1].get("chunk_hex")
                                       if cal.progress else ""),
                },
                "color_code": {
                    "session_id": cal.id,
                    "want": cal.want,
                    "got": cal.got,
                    "remaining": max(0, cal.want - cal.got),
                    "hex": cal.hex,
                    "bytes": list(cal.bytes),
                    "complete": cal.phase == "complete" or cal.got >= cal.want,
                    "phase": cal.phase,
                },
                "received": {
                    "kind": "color_code",
                    "hex": cal.hex,
                    "bytes": list(cal.bytes),
                    "complete": cal.phase == "complete" or cal.got >= cal.want,
                },
                "sample": {
                    "buffer_hex": sample_view["buffer_hex"],
                    "buffer_text": sample_view["buffer_text"],
                    "submitted": sample_view["last_submitted"],
                },
                "calibration": cal_view,
            }

    def kill_calibration(self) -> dict:
        with self.cv:
            cal = self.cal
            if cal is None:
                raise ApiError(409, "NO_ACTIVE_CALIBRATION",
                               "当前没有活动的标定读取进程。",
                               extra={"mode": self.mode})
            pid = cal.pid
            kind = cal.kind
            residual = {"got": cal.got, "hex": cal.hex, "bytes": list(cal.bytes)}
            cal.killed = True
            try:
                cal.proc.send_signal(signal.SIGKILL)  # 强停
            except ProcessLookupError:
                pass
            try:
                cal.proc.wait(timeout=5)
            except Exception:
                try:
                    cal.proc.kill()
                except Exception:
                    pass
            cal.phase = "aborted"
            cal.finished_at = time.time()
            cal.holding = False
            cal.result = {"event": "result", "pid": pid, "killed": True,
                          "signal": "SIGKILL", **residual}
            self.last_cal = cal.to_dict()
            # 白板/样片未读齐的语义记录（含“读两字节强停、照明没变沿用原白板”）
            self._record_incomplete_locked(cal)
            if kind == "generic":
                self.last_color_code = None  # 残块作废（旧语义）
            try:
                termios.tcflush(self.slave, termios.TCIFLUSH)
            except termios.error:
                pass
            self.event("calibration_aborted", session_id=cal.id, pid=pid,
                       kind=kind, residual_hex=residual["hex"],
                       residual_got=residual["got"],
                       reason="sigkill_after_partial_read",
                       lightbox_state=self.lightbox.state)
            # 若强停前留了“读完再换”的待处理换光：中止即视为本次结束，执行换光
            self._apply_pending_light_locked(cal)
            # 关闭 hold 闸门写端
            if cal.gate_w is not None:
                try:
                    os.close(cal.gate_w)
                except OSError:
                    pass
            # 原录号进程不重启：仅 RESUME 同一个 PID
            self._resume_recorder_locked()
            self.mode = "manual"
            self.pending = False
            self.policy = "pending"
            self.pending_kind = "generic"
            self.pending_hold = False
            self.cal = None
            self.cv.notify_all()
            rec_view = self._recorder_view_locked()
            self.event("switch_to_manual", recorder_pid=rec_view["pid"],
                       recorder_restarted=False)
            kept = next((r for r in reversed(self.cal_history)
                         if r.get("session_id") == cal.id), {})
            return {
                "ok": True,
                "status": "aborted",
                "code": "CALIBRATION_KILLED_RESIDUAL_DISCARDED",
                "message_zh": "标定进程已被 SIGKILL 强停，已读残块作废；原录号进程未重启。",
                "killed_pid": pid,
                "kind": kind,
                "residual": residual,
                "discarded_color_code": residual,
                "whiteboard_kept": kept.get("whiteboard_kept"),
                "kept_whiteboard_session_id": kept.get("kept_whiteboard_session_id"),
                "action_zh": kept.get("action_zh"),
                "mode": self.mode,
                "lightbox": self.lightbox.snapshot_locked(),
                "recorder": rec_view,
                "recorder_restarted": False,
            }

    def legacy_trial(self, data: bytes, step_delay: float = 0.03,
                     timeout_ms: int = 900) -> dict:
        """对照试验：在“手输规范设置”下把同一序列分次写入同一 PTY，
        由真实 calib_head 读取，复现 41 42 7F 43 0D -> 41 43 0A。"""
        with self.cv:
            if self.cal is not None and self.cal.proc.poll() is None:
                raise ApiError(409, "CALIBRATION_ACTIVE",
                               "标定进行中不能运行遗留对照试验。")
            self._pause_recorder_locked()
            prog_r, prog_w = os.pipe()
            try:
                fcntl.fcntl(prog_w, fcntl.F_SETFD, 0)
            except OSError:
                pass
            proc = None
            try:
                self._set_canonical_manual_locked()
                termios.tcflush(self.slave, termios.TCIFLUSH)
                env = os.environ.copy()
                env["CALIB_PROGRESS_FD"] = str(prog_w)
                proc = subprocess.Popen(
                    [CALIB_BIN, "read", "5", "--timeout-ms", str(timeout_ms)],
                    stdin=self.slave, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, pass_fds=(prog_w,),
                    cwd=str(ROOT))
                os.close(prog_w)
                prog_w = -1
                # 分次写入：每个字节一次 write()，模拟维修员逐键/逐批送入
                for b in data:
                    self._write_all(bytes([b]))
                    if step_delay > 0:
                        time.sleep(step_delay)
                try:
                    out, err = proc.communicate(timeout=timeout_ms / 1000.0 + 4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = proc.communicate()
                result = None
                for line in out.decode("utf-8", "replace").strip().splitlines()[::-1]:
                    try:
                        result = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
                err_text = err.decode("utf-8", "replace").strip()
                if err_text:
                    log(f"[legacy calib/{proc.pid}] {err_text[-400:]}")
                read_hex = (result or {}).get("hex", "")
                got = (result or {}).get("got", 0)
                complete = bool((result or {}).get("complete"))
                reader = {
                    "role": "calib_head",
                    "pid": proc.pid,
                    "alive": alive_pid(proc.pid),
                    "exe": exe_of(proc.pid) or CALIB_BIN,
                    "exe_configured": CALIB_BIN,
                    "read_hex": read_hex,
                    "read_bytes": (result or {}).get("bytes", []),
                    "result": result,
                }
                self.event("legacy_trial", sent_hex=hex_str(data),
                           reader_pid=proc.pid, read_hex=read_hex, got=got,
                           complete=complete)
                return {
                    "ok": True,
                    "trial": "legacy_canonical_manual_settings",
                    "sent": {"hex": hex_str(data), "bytes": list(data),
                             "step_delay_ms": int(step_delay * 1000)},
                    "settings": {"termios": "canonical", "ICRNL": True,
                                 "VERASE": "0x7F", "echo": False},
                    "reader": reader,
                    "read_hex": read_hex,
                    "got": got,
                    "block_want": 5,
                    "block_complete": complete,
                    "block_formable": complete and got == 5,
                    "conclusion_zh": (
                        f"手输规范设置下标定程序只读到 {read_hex.upper()}（{got} 字节），"
                        "7F 被行规程退格、0D 被译成 0A，凑不成五字节色码块；"
                        "校正后的 raw 标定通道可原样收齐五字节。"
                    ),
                    "recorder_pid": self.rec["pid"],
                    "mode_after": "manual",
                }
            finally:
                if prog_w != -1:
                    try:
                        os.close(prog_w)
                    except OSError:
                        pass
                try:
                    os.close(prog_r)
                except OSError:
                    pass
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    self._set_raw_locked()
                    termios.tcflush(self.slave, termios.TCIFLUSH)
                except termios.error:
                    pass
                self._resume_recorder_locked()
                self.mode = "manual"
                self.pending = False
                self.cv.notify_all()

    # -- 暂停上报 / 放行 ----------------------------------------------------
    def release_hold(self) -> dict:
        with self.cv:
            cal = self.cal
            if cal is None or not cal.hold_after_full:
                raise ApiError(409, "NOT_HOLDABLE",
                               "当前没有启用“读满暂停上报”的标定会话。")
            if not cal.holding:
                # 已放行或尚未读满
                return {"ok": True, "already_released": cal.released,
                        "holding": False, "calibration": cal.to_dict(),
                        "lightbox": self.lightbox.snapshot_locked()}
            if cal.gate_w is None:
                raise ApiError(409, "NO_GATE", "放行闸门不存在。")
            try:
                os.write(cal.gate_w, b"RELEASE\n")
            except OSError as exc:
                raise ApiError(500, "GATE_WRITE_FAILED", str(exc))
            cal.released = True
            self.event("calibration_release_requested", session_id=cal.id,
                       pid=cal.pid)
            # 等 ELF 输出最终 JSON、完成回手输收尾
            self.cv.wait_for(
                lambda: cal.phase in ("complete", "aborted")
                and self.mode == "manual", timeout=5.0)
            verdict = next((s for s in reversed(self.samples)
                            if s.get("session_id") == cal.id), None)
            return {
                "ok": True,
                "released": True,
                "mode": self.mode,
                "calibration": cal.to_dict(),
                "sample_verdict": verdict,
                "lightbox": self.lightbox.snapshot_locked(),
                "message_zh": "已放行：标定程序输出最终结果并结束，通道回到手输。",
            }

    # -- 灯箱控制 -----------------------------------------------------------
    def lightbox_status(self) -> dict:
        with self.cv:
            return self.lightbox.snapshot_locked()

    def lightbox_set_light(self, light: str, when: str = "immediate") -> dict:
        if when not in ("immediate", "now", "after_read", "wait", "deferred"):
            raise ApiError(400, "BAD_WHEN",
                           "when 只能是 immediate（立即切换）或 after_read（等本次读完/中止再换）")
        immediate = when in ("immediate", "now")
        with self.cv:
            if light not in VALID_LIGHTS:
                raise ApiError(400, "BAD_LIGHT",
                               f"light 只能是 {DAYLIGHT}（日光）或 {WARM}（暖光）")
            active = (self.cal is not None and
                      self.cal.proc.poll() is None and
                      self.cal.phase not in ("complete", "aborted"))
            # 暂停上报（holding）期间换光：不影响这一张的结论
            holding = bool(active and self.cal and self.cal.holding)
            if not immediate and active:
                # 等本次读完或中止再换：登记待执行
                self.pending_light_when_done = {"light": light,
                                                 "session_id": self.cal.id}
                self.event("light_change_deferred_request", light=light,
                           session_id=self.cal.id)
                return {
                    "ok": True,
                    "applied": False,
                    "deferred": True,
                    "requested": light,
                    "apply_after_session": self.cal.id,
                    "lightbox": self.lightbox.snapshot_locked(),
                    "message_zh": "已登记：本次标定读完或中止后再切换到 "
                                  f"{light}；下一张样片须先重标白板。",
                }
            resp = self.lightbox.set_light(light)
            self.event("light_change_request", light=light, when=when,
                       active_calibration=self.cal.id if active else None,
                       holding=holding)
            if active:
                if holding:
                    note = ("当前样片第五字节已读齐、处于暂停上报阶段，本次换光"
                            "不影响该样片结论；下一张样片须先重标白板。")
                    self.need_recalibrate = True
                    self.cal.light_change_during_hold = True
                else:
                    note = ("测样途中立即换光：本次样片需重测；"
                            "下一张样片须先重标白板。")
                    self.need_recalibrate = True
                    self.event("sample_retriable", reason="immediate_light_switch",
                               session_id=self.cal.id, light=light)
            else:
                note = "灯箱已切换；新样片前请确认白板光种。"
            resp["note_zh"] = note
            resp["need_recalibrate"] = self.need_recalibrate
            return resp

    def lightbox_blink(self, off_ms: int, delay_ms: int = 0) -> dict:
        with self.cv:
            active = (self.cal is not None and
                      self.cal.proc.poll() is None and
                      self.cal.phase not in ("complete", "aborted"))
            resp = self.lightbox.blink(off_ms, delay_ms)
            self.event("blink_request", off_ms=off_ms, delay_ms=delay_ms,
                       active_calibration=self.cal.id if active else None)
            if active:
                if self.cal.holding:
                    # 暂停上报阶段的闪灭不影响该张；但下一张须先重标白板
                    self.need_recalibrate = True
                    self.cal.light_change_during_hold = True
                # 闪灭恢复的是“同一种光”：不无条件要求重标，只有读取窗口
                # 与熄灭时段相交的白板/样片才按时间轴判定无效/重测。
                resp["warning_zh"] = (
                    "标定/测样进行中安排了闪灭：读取窗口与熄灭时段相交的白板或"
                    "样片将判定无效/需重测；恢复后仍是熄灭前的同一种光。"
                    + ("（当前处于读满暂停阶段，该张不受影响，下一张须重标白板。）"
                       if self.cal.holding else ""))
            else:
                resp["warning_zh"] = "闪灭已安排，灯箱会自行熄灭后恢复原光。"
            resp["need_recalibrate"] = self.need_recalibrate
            return resp

    # -- 时间轴 / 记录查询 --------------------------------------------------
    def timeline(self, session_id: str | None = None) -> dict:
        """按会话号把标定实读字节与灯箱亮灭/换光画到同一时间轴。"""
        with self.cv:
            cal = None
            if session_id:
                if self.cal and self.cal.id == session_id:
                    cal = self.cal
                else:
                    hit = next((c for c in self.cal_history
                                if c.get("session_id") == session_id), None)
                    if hit is None:
                        raise ApiError(404, "SESSION_NOT_FOUND",
                                       f"找不到标定会话 {session_id}")
                    cal = hit
            elif self.cal is not None:
                cal = self.cal
            if cal is None:
                # 没有活动会话时给最近一次
                if not self.cal_history:
                    return {"ok": True, "timeline": [], "message": "尚无标定会话"}
                sid = self.cal_history[-1]["session_id"]
                return self.timeline(sid)

            sid = cal.id if isinstance(cal, CalibSession) else cal["session_id"]
            pid = cal.pid if isinstance(cal, CalibSession) else cal.get("pid")
            if isinstance(cal, CalibSession):
                byte_events = [dict(b) for b in cal.byte_events]
                started = cal.started_at
                finished = cal.finished_at
                kind = cal.kind
                hexv = cal.hex
            else:
                byte_events = list(cal.get("byte_events") or [])
                started = cal.get("started_at") or cal.get("first_byte_at") \
                    or cal.get("aborted_at")
                finished = cal.get("last_byte_at") or cal.get("aborted_at") \
                    or cal.get("completed_at")
                kind = cal.get("kind")
                hexv = cal.get("hex")
            t0 = started if started is not None else time.time()
            t1 = (finished if finished is not None
                  else (byte_events[-1]["ts"] if byte_events else time.time()))
            lb_events = self.lightbox.events_between(t0 - 0.05, t1 + 0.05)
            rows: list[dict] = []
            for b in byte_events:
                rows.append({
                    "ts": b["ts"],
                    "source": "calib_head",
                    "pid": pid,
                    "type": "byte_read",
                    "detail": {"byte_index": b["index"], "byte": b["byte"],
                               "hex": f"{b['byte']:02x}" if b["byte"] is not None else "",
                               "lightbox_state": b["lightbox_state"]},
                })
            for e in lb_events:
                if e["type"] in ("lightbox_start", "lightbox_exit",
                                 "lightbox_restart", "light_state",
                                 "light_unchanged"):
                    continue
                rows.append({
                    "ts": e["ts"],
                    "source": "light_box",
                    "pid": e.get("lightbox_pid"),
                    "type": e["type"],
                    "detail": {**e.get("detail", {}), "state": e.get("state")},
                })
            rows.sort(key=lambda r: (r["ts"], 0 if r["source"] == "calib_head" else 1))
            return {
                "ok": True,
                "session_id": sid,
                "calibration_pid": pid,
                "kind": kind,
                "hex": hexv,
                "lightbox_pid": self.lightbox.pid,
                "window": {"start_ts": t0, "end_ts": t1},
                "first_byte_at": byte_events[0]["ts"] if byte_events else None,
                "last_byte_at": byte_events[-1]["ts"] if byte_events else None,
                "timeline": rows,
            }

    def records(self) -> dict:
        with self.cv:
            return {
                "ok": True,
                "whiteboards": list(self.whiteboards),
                "current_whiteboard": self._current_whiteboard_locked(),
                "samples": list(self.samples),
                "calibration_history": list(self.cal_history),
                "need_recalibrate": self.need_recalibrate,
                "pending_light_when_done": self.pending_light_when_done,
            }

    def snapshot(self) -> dict:
        with self.cv:
            return {
                "service": SERVICE_NAME,
                "version": VERSION,
                "appendix_no": APPENDIX_NO,
                "appendix_title": APPENDIX_TITLE,
                "baseline_id": BASELINE_ID,
                "time": time.time(),
                "mode": self.mode,
                "pending_switch": self.pending,
                "policy": self.policy,
                "pty": {"path": self.pty_path},
                "recorder": self._recorder_view_locked(),
                "calibration": self.cal.to_dict() if self.cal else None,
                "last_calibration": self.last_cal,
                "last_color_code": self.last_color_code,
                "lightbox": self.lightbox.snapshot_locked(),
                "current_whiteboard": self._current_whiteboard_locked(),
                "whiteboards": list(self.whiteboards[-10:]),
                "samples": list(self.samples[-10:]),
                "need_recalibrate": self.need_recalibrate,
                "pending_light_when_done": self.pending_light_when_done,
                "recent_samples": list(self.rec["samples"][-20:]),
                "latest_event_seq": self._event_seq,
            }

    def shutdown(self) -> None:
        log("shutting down session ...")
        with self.cv:
            if self.cal is not None and self.cal.proc.poll() is None:
                try:
                    self.cal.proc.kill()
                except Exception:
                    pass
            if self.cal is not None and self.cal.gate_w is not None:
                try:
                    os.close(self.cal.gate_w)
                except OSError:
                    pass
            rec_proc = self.rec["proc"]
            rec_pid = self.rec["pid"]
            if self.rec.get("stopped") and rec_pid:
                try:
                    os.kill(rec_pid, signal.SIGCONT)
                except OSError:
                    pass
            if rec_proc is not None and rec_proc.poll() is None:
                try:
                    rec_proc.terminate()
                    rec_proc.wait(timeout=3)
                except Exception:
                    try:
                        rec_proc.kill()
                    except Exception:
                        pass
            for fd in (self.master, self.slave):
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.lightbox.shutdown()


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8") if (STATIC_DIR / "index.html").exists() else "<h1>console missing</h1>"

CONTRACT = {
    "service": SERVICE_NAME,
    "version": VERSION,
    "appendix_no": APPENDIX_NO,
    "endpoints": [
        {"method": "GET", "path": "/healthz", "desc": "健康检查"},
        {"method": "GET", "path": "/api/meta", "desc": "附录号 / ELF 路径 / 能力说明"},
        {"method": "GET", "path": "/api/contract", "desc": "API 契约与标准场景字节序列"},
        {"method": "GET", "path": "/api/state", "desc": "完整状态：模式、录号进程 PID、样号缓冲、标定进程 PID 与实读字节"},
        {"method": "GET", "path": "/api/events?after=N", "desc": "事件流（序号增量拉取）"},
        {"method": "GET", "path": "/api/processes", "desc": "读取进程 PID 与 /proc/<pid>/exe 指向的 ELF"},
        {"method": "POST", "path": "/api/manual/keys",
         "body": {"hex": "41 42 7F 43 0D"}, "desc": "向手输通道送一批十六进制键；7F 退格、0D 交号"},
        {"method": "POST", "path": "/api/calibration/start",
         "body": {"policy": "pending|preserve",
                  "kind": "generic|whiteboard|sample",
                  "hold_after_full": False},
         "desc": "申请标定；kind=whiteboard 标白板 / sample 测样，缺省 generic 照旧；"
                 "hold_after_full=true 读满第五字节后暂停上报待放行"},
        {"method": "POST", "path": "/api/calibration/bytes",
         "body": {"hex": "01 02 03 04 05"},
         "desc": "向标定通道送色码字节；未就绪返回 409 CALIBRATION_NOT_READY 且不改样号"},
        {"method": "POST", "path": "/api/calibration/kill",
         "desc": "SIGKILL 强停标定读取进程；残块作废；白板重标读两字节强停且照明没变则沿用原白板"},
        {"method": "POST", "path": "/api/calibration/release",
         "desc": "放行处于“读满暂停上报”状态的标定程序，使其输出最终 JSON 并回手输"},
        {"method": "POST", "path": "/api/lightbox/light",
         "body": {"light": "daylight|warm", "when": "immediate|after_read"},
         "desc": "切换灯箱日光/暖光；after_read=等本次读完或中止再换；途中立即换光则样片需重测"},
        {"method": "POST", "path": "/api/lightbox/blink",
         "body": {"off_ms": 300, "delay_ms": 0},
         "desc": "安排灯箱延时 delay_ms 后熄灭 off_ms 毫秒，再自动恢复熄灭前的同一种光"},
        {"method": "GET", "path": "/api/lightbox/state",
         "desc": "灯箱进程 PID / 亮灭状态 / 当前光种 / 闪灭挂起状态"},
        {"method": "GET", "path": "/api/timeline?session_id=cal-..",
         "desc": "按会话号在同一时间轴给出标定实读首末字节与灯箱亮灭/换光时刻（含两个 PID）"},
        {"method": "GET", "path": "/api/records",
         "desc": "白板记录、每张样片结论（白板会话号或重测原因）、标定历史与重标标记"},
        {"method": "POST", "path": "/api/diagnose/legacy",
         "body": {"hex": "41 42 7F 43 0D"},
         "desc": "手输规范设置对照：真实 calib_head 应只读到 41 43 0A"},
        {"method": "POST", "path": "/api/send",
         "body": {"hex": "...", "channel": "auto|manual|calibration"},
         "desc": "统一发送入口，按当前模式路由并返回 PID/实读字节/已收样号或色码"},
    ],
    "canonical_scenarios": {
        "manual_edit_sequence": {
            "bytes_hex": ["41", "42", "7F", "43", "0D"],
            "keystrokes": ["A", "B", "DEL(退格)", "C", "CR(提交)"],
            "result_sample_hex": "4143",
            "result_sample_text": "AC",
        },
        "legacy_canonical_bug": {
            "sent_hex": "41427F430D",
            "calib_actual_read_hex": "41430A",
            "actual_read_bytes": [65, 67, 10],
            "block_length": 5,
            "formable": False,
            "reason": "7F 被规范行规程擦除，0D 经 ICRNL 变为 0A",
        },
        "corrected_raw_calibration": {
            "sent_hex": "41427F430D",
            "calib_actual_read_hex": "41427F430D",
            "actual_read_bytes": [65, 66, 127, 67, 13],
            "complete": True,
            "then_mode": "manual",
        },
        "kill_after_two_bytes": {
            "send_hex_steps": ["AA", "BB"],
            "calib_read_hex": "AABB",
            "kill": "SIGKILL",
            "residual_voided": True,
            "recorder_pid_stable": True,
        },
        "whiteboard_sample_light_rule": {
            "start_whiteboard": {"kind": "whiteboard"},
            "start_sample": {"kind": "sample"},
            "validity_rule": "从白板首字节到样片末字节须一直亮着同一种光",
            "verdict": "样片 accepted 时给白板会话号；否则给 retry_reasons 重测原因",
        },
        "whiteboard_rekill_keeps_old": {
            "step": "重标白板只读两字节即 SIGKILL",
            "if_light_unchanged": "沿用原白板（whiteboard_kept=true）",
            "if_light_changed": "原白板不可沿用，need_recalibrate=true",
        },
        "lightbox_blink_and_switch": {
            "initial": "daylight",
            "blink": {"off_ms": 300, "delay_ms": 0,
                      "effect": "自行熄灭后恢复熄灭前的同一种光"},
            "switch_during_sample": {
                "immediate": "立即切换并提示重测",
                "after_read": "等本次读完或中止再换，下一张须先重标白板",
            },
        },
        "hold_after_full": {
            "start": {"kind": "sample", "hold_after_full": True},
            "after_fifth_byte": "calib_head 阻塞等放行（phase=holding），不输出最终 JSON",
            "release": "POST /api/calibration/release 后输出结果并回手输",
            "light_change_while_holding": "不影响本张样片结论；下一张须先重标白板",
        },
    },
}


class Handler(BaseHTTPRequestHandler):
    server_version = "ColorCalibJD/1.0"
    protocol_version = "HTTP/1.1"

    # 静音默认访问日志，改用带前缀的精简日志
    def log_message(self, fmt, *args):
        log(f"http {self.command} {self.path} -> {fmt % args}")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_html(self, html: str, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, err: ApiError):
        self._send_json({"ok": False, "error": {
            "code": err.code, "message": err.message, **err.extra}},
            status=err.status)

    def _read_payload(self) -> tuple[dict, bytes]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        ctype = self.headers.get("Content-Type", "") or ""
        body: dict = {}
        if raw:
            if "application/json" in ctype.lower():
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    body = parsed if isinstance(parsed, dict) else {"value": parsed}
                except json.JSONDecodeError as exc:
                    raise ApiError(400, "BAD_JSON", f"请求体不是合法 JSON: {exc}")
            elif "application/octet-stream" in ctype.lower():
                return {"_raw": raw}, raw
            else:
                text = raw.decode("utf-8", "replace").strip()
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        body = parsed
                    else:
                        body = {"hex": text}
                except json.JSONDecodeError:
                    body = {"hex": text}
        return body, raw

    def _extract_bytes(self, body: dict, query: dict) -> bytes:
        if isinstance(body, dict) and body.get("_raw"):
            return bytes(body["_raw"])
        if isinstance(body, dict) and "value" in body and \
                not any(k in body for k in ("hex", "bytes", "text", "data")):
            return parse_hex_bytes(body["value"])
        for key in ("hex", "hex_string", "hex_data", "data_hex", "hex_bytes",
                    "hex_list", "payload_hex"):
            if key in body and body[key] is not None:
                return parse_hex_bytes(body[key])
        if "bytes" in body and body["bytes"] is not None:
            return parse_hex_bytes(body["bytes"])
        if "byte_array" in body and body["byte_array"] is not None:
            return parse_hex_bytes(body["byte_array"])
        if "base64" in body and body["base64"]:
            try:
                return base64.b64decode(str(body["base64"]), validate=True)
            except Exception as exc:
                raise ApiError(400, "BAD_BASE64", str(exc))
        if "b64" in body and body["b64"]:
            try:
                return base64.b64decode(str(body["b64"]), validate=True)
            except Exception as exc:
                raise ApiError(400, "BAD_BASE64", str(exc))
        if "text" in body and body["text"] is not None:
            return str(body["text"]).encode("utf-8")
        if "data" in body and body["data"] is not None:
            v = body["data"]
            if isinstance(v, (list, tuple)):
                return parse_hex_bytes(v)
            try:
                return parse_hex_bytes(v)
            except ApiError:
                try:
                    return base64.b64decode(str(v), validate=True)
                except Exception:
                    raise ApiError(400, "BAD_DATA", "data 既不是十六进制也不是 base64")
        # query 兜底
        if "hex" in query:
            return parse_hex_bytes(query["hex"][0])
        if "bytes" in query:
            return parse_hex_bytes(query["bytes"][0])
        if "text" in query:
            return query["text"][0].encode("utf-8")
        return b""

    @property
    def session(self) -> Session:
        return self.server.session  # type: ignore[attr-defined]

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/ui"):
            self._send_html(INDEX_HTML)
        else:
            self.send_response(200)
            self._cors()
            self.end_headers()

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            if path in ("/", "/index.html", "/ui"):
                return self._send_html(INDEX_HTML)
            if path in ("/healthz", "/health", "/api/health", "/api/healthz"):
                return self._send_json({"ok": True, "service": SERVICE_NAME,
                                        "version": VERSION, "time": time.time()})
            if path in ("/api/meta", "/api/info", "/meta", "/api"):
                return self._send_json(self._meta())
            if path in ("/api/contract", "/api/scenario", "/api/scenarios", "/contract"):
                return self._send_json(CONTRACT)
            if path in ("/api/state", "/api/status", "/state", "/status", "/api/session"):
                snap = self.session.snapshot()
                # 同时提供平铺字段与嵌套 state，兼容不同写法的联调客户端
                return self._send_json({"ok": True, "state": snap, **snap})
            if path in ("/api/events", "/events"):
                after = int(query.get("after", ["0"])[0] or "0")
                limit = int(query.get("limit", ["200"])[0] or "200")
                evs = self.session.events_after(after, limit)
                return self._send_json({"ok": True, "events": evs,
                                        "latest_seq": self.session._event_seq})
            if path in ("/api/processes", "/processes", "/api/pids"):
                return self._send_json(self._processes())
            if path in ("/api/lightbox", "/api/lightbox/state", "/api/light/state",
                        "/api/lightbox/status", "/api/light/status"):
                return self._send_json({"ok": True,
                                        "lightbox": self.session.lightbox_status()})
            if path in ("/api/timeline", "/api/calibration/timeline"):
                sid = query.get("session_id", [None])[0] or query.get("id", [None])[0]
                return self._send_json(self.session.timeline(sid))
            if path in ("/api/records", "/api/calibration/records",
                        "/api/whiteboards", "/api/samples"):
                return self._send_json(self.session.records())
            if path in ("/api/whiteboard", "/api/current-whiteboard",
                        "/api/calibration/whiteboard"):
                rec = self.session.records()
                return self._send_json({"ok": True,
                                        "current_whiteboard": rec["current_whiteboard"],
                                        "whiteboards": rec["whiteboards"],
                                        "need_recalibrate": rec["need_recalibrate"]})
            return self._send_json({"ok": False, "error": {
                "code": "NOT_FOUND", "message": f"未知路径 {path}；见 GET /api/contract"}},
                status=404)
        except ApiError as e:
            self._error(e)
        except Exception as exc:
            log(f"GET {self.path} failed: {exc!r}")
            self._send_json({"ok": False, "error": {"code": "INTERNAL",
                                                    "message": str(exc)}}, status=500)

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            body, _raw = self._read_payload()
            if not isinstance(body, dict):
                body = {}
            q = {k: v[0] for k, v in query.items()}

            if path in ("/api/manual/keys", "/api/manual/send", "/api/key",
                        "/manual/keys", "/api/keyboard", "/api/keys",
                        "/api/sample/keys", "/api/record/keys",
                        "/api/keyboard/send", "/api/manual/input"):
                data = self._extract_bytes(body, q)
                if not data:
                    raise ApiError(400, "EMPTY_BYTES", "请提供要送入的十六进制字节，如 {\"hex\":\"41 42 7F 43 0D\"}")
                return self._send_json(self.session.manual_send(data))

            if path in ("/api/calibration/start", "/api/calibrate/start",
                        "/api/calibration/begin", "/api/calibration/ready",
                        "/api/calib/start", "/api/calibrate",
                        "/api/calibration/request", "/api/calibration/switch",
                        "/api/mode/calibration", "/api/calibration/activate"):
                policy = str(body.get("policy") or q.get("policy") or "pending")
                # “标白板 / 测样”选项：不选(缺省 generic)时行为与旧版一致
                kind = str(body.get("kind") or body.get("mode_kind")
                           or q.get("kind") or "generic").lower()
                if kind in ("board", "white", "wb"):
                    kind = "whiteboard"
                if kind in ("specimen", "test", "measure", "measurement"):
                    kind = "sample"
                hold = body.get("hold_after_full", body.get("hold",
                                q.get("hold_after_full", q.get("hold", False))))
                if isinstance(hold, str):
                    hold = hold.lower() in ("1", "true", "yes", "on")
                hold = bool(hold)
                return self._send_json(self.session.start_calibration(
                    policy, kind=kind, hold_after_full=hold))

            if path in ("/api/calibration/bytes", "/api/calibration/send",
                        "/api/calibrate/bytes", "/api/calib/send",
                        "/api/calibration/color", "/api/color",
                        "/api/calibrate/color", "/api/calibration/color-bytes",
                        "/api/head/send", "/api/calibration/hex"):
                data = self._extract_bytes(body, q)
                if not data:
                    raise ApiError(400, "EMPTY_BYTES", "请提供色码十六进制字节，如 {\"hex\":\"01 02 03 04 05\"}")
                return self._send_json(self.session.calibration_send(data))

            if path in ("/api/calibration/kill", "/api/calibration/stop",
                        "/api/calibration/abort", "/api/calibrate/kill",
                        "/api/calib/kill", "/api/kill",
                        "/api/calibration/force-kill",
                        "/api/calibration/kill-process"):
                return self._send_json(self.session.kill_calibration())

            if path in ("/api/calibration/release", "/api/calibration/resume-report",
                        "/api/calib/release", "/api/calibration/hold/release"):
                return self._send_json(self.session.release_hold())

            # -- 灯箱模拟进程控制 ------------------------------------------
            if path in ("/api/lightbox/light", "/api/light/set",
                        "/api/lightbox/switch", "/api/light/switch",
                        "/api/lightbox"):
                light = str(body.get("light") or body.get("state")
                            or q.get("light") or "").lower()
                when = str(body.get("when") or q.get("when") or "immediate").lower()
                return self._send_json(
                    self.session.lightbox_set_light(light, when=when))

            if path in ("/api/lightbox/blink", "/api/light/blink",
                        "/api/lightbox/delay-off", "/api/light/blink"):
                off_ms = int(body.get("off_ms", q.get("off_ms", 0)) or 0)
                delay_ms = int(body.get("delay_ms", q.get("delay_ms", 0)) or 0)
                return self._send_json(
                    self.session.lightbox_blink(off_ms, delay_ms))

            if path in ("/api/lightbox/state", "/api/light/state",
                        "/api/lightbox/status"):
                return self._send_json({"ok": True,
                                        "lightbox": self.session.lightbox_status()})

            if path in ("/api/diagnose/legacy", "/api/legacy-trial",
                        "/api/diagnose/manual-canonical", "/api/diagnose/baseline",
                        "/api/legacy", "/api/diagnose/canonical",
                        "/api/diagnose/manual", "/api/debug/legacy"):
                data = self._extract_bytes(body, q) or parse_hex_bytes(
                    "41 42 7F 43 0D")
                delay = float(body.get("step_delay_ms", q.get("step_delay_ms", 30))) / 1000.0
                timeout_ms = int(body.get("timeout_ms", q.get("timeout_ms", 900)))
                return self._send_json(self.session.legacy_trial(
                    data, step_delay=max(0.0, delay), timeout_ms=timeout_ms))

            if path in ("/api/send", "/send", "/api/v1/send", "/api/pty/send",
                        "/api/input", "/input", "/api/hex", "/api/bytes",
                        "/api/write", "/api/ptysend", "/api/debug/send"):
                data = self._extract_bytes(body, q)
                if not data:
                    raise ApiError(400, "EMPTY_BYTES", "请提供要送入的字节")
                channel = str(body.get("channel") or q.get("channel") or "auto").lower()
                if channel == "manual":
                    return self._send_json(self.session.manual_send(data))
                if channel in ("calibration", "calib", "color", "head"):
                    return self._send_json(self.session.calibration_send(data))
                # auto：按当前模式路由
                st = self.session.snapshot()
                if st["mode"] == "calibrating" and st["calibration"]:
                    return self._send_json(self.session.calibration_send(data))
                return self._send_json(self.session.manual_send(data))

            return self._send_json({"ok": False, "error": {
                "code": "NOT_FOUND", "message": f"未知路径 {path}；见 GET /api/contract"}},
                status=404)
        except ApiError as e:
            self._error(e)
        except Exception as exc:
            log(f"POST {self.path} failed: {exc!r}")
            self._send_json({"ok": False, "error": {"code": "INTERNAL",
                                                    "message": f"{type(exc).__name__}: {exc}"}},
                            status=500)

    def _meta(self) -> dict:
        s = self.session
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "version": VERSION,
            "appendix_no": APPENDIX_NO,
            "appendix_title": APPENDIX_TITLE,
            "baseline_id": BASELINE_ID,
            "pty": {"path": s.pty_path},
            "elf": {
                "calibration": {"path": CALIB_BIN, "exists": Path(CALIB_BIN).exists(),
                                "role": "calib_head（五字节色码读取进程）"},
                "recorder": {"path": RECORDER_BIN, "exists": Path(RECORDER_BIN).exists(),
                             "role": "sample_recorder（常驻录样号进程）"},
                "lightbox": {"path": LIGHTBOX_BIN, "exists": Path(LIGHTBOX_BIN).exists(),
                             "role": "light_box（独立灯箱模拟进程，初始日光）"},
            },
            "semantics": {
                "manual": {"0x7F": "退一格删除", "0x08": "退格(兼容)",
                           "0x0D": "提交样号(CR)", "0x0A": "提交样号(LF,兼容)"},
                "calibration": {"block_length": DEFAULT_COLOR_LEN,
                                "raw_passthrough": True,
                                "kinds": ["generic", "whiteboard", "sample"],
                                "hold_after_full": "读满第五字节后暂停上报，/api/calibration/release 放行"},
                "policies": ["pending", "preserve"],
                "lightbox": {"initial_state": DAYLIGHT,
                             "lights": list(VALID_LIGHTS),
                             "rule": "从白板首字节到样片末字节须一直亮着同一种光"},
            },
            "docs": ["README.md", "docs/API.md", "APPENDIX.md",
                     "scripts/selftest.py"],
        }

    def _processes(self) -> dict:
        s = self.session
        with s.cv:
            rec = s._recorder_view_locked()
            cal = s.cal.to_dict() if s.cal else None
            last = s.last_cal
            lb = s.lightbox.snapshot_locked()
        return {"ok": True,
                "recorder": rec,
                "active_calibration": cal,
                "last_calibration": last,
                "lightbox": lb}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    if "--host" in argv:
        host = argv[argv.index("--host") + 1]
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])

    for bin_path in (CALIB_BIN, RECORDER_BIN, LIGHTBOX_BIN):
        if not Path(bin_path).exists():
            log(f"WARNING: ELF not found: {bin_path} "
                f"(run scripts/build_binaries.sh or build via Docker)")

    session = Session()
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.session = session  # type: ignore[attr-defined]

    def _shutdown(signum, frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log(f"{SERVICE_NAME} {VERSION} listening on http://{host}:{port} "
        f"(appendix_no={APPENDIX_NO})")
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        session.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
