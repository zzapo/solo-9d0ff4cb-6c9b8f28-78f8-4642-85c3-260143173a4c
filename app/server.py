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

DEFAULT_COLOR_LEN = 5
MAX_EVENTS = 500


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
# 会话状态机 + PTY 编排
# ---------------------------------------------------------------------------

class CalibSession:
    def __init__(self, cal_id: str, proc: subprocess.Popen, want: int,
                 exe_path: str | None = None):
        self.id = cal_id
        self.proc = proc
        self.pid = proc.pid
        self.want = want
        self.exe_path = exe_path or exe_of(proc.pid) or CALIB_BIN
        self.phase = "ready"          # ready | receiving | complete | aborted
        self.got = 0
        self.hex = ""
        self.bytes: list[int] = []
        self.progress: list[dict] = []
        self.result: dict | None = None
        self.killed = False
        self.started_at = time.time()
        self.finished_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "session_id": self.id,
            "pid": self.pid,
            "alive": alive_pid(self.pid) and self.proc.poll() is None,
            "exe": exe_of(self.pid) or self.exe_path,
            "exe_configured": CALIB_BIN,
            "role": "calib_head",
            "want": self.want,
            "got": self.got,
            "remaining": max(0, self.want - self.got),
            "hex": self.hex,
            "bytes": list(self.bytes),
            "phase": self.phase,
            "progress": list(self.progress[-12:]),
            "result": self.result,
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

        self._start_recorder()
        self.event("service_start", pty=self.pty_path,
                   recorder_pid=self.rec["pid"], appendix_no=APPENDIX_NO)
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
                    self.rec["paused"] = True
                elif cmd == "RESUME":
                    self.rec["paused"] = False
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
                    self._start_calibration_locked(policy="pending")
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
                            timeout_ms: int | None = None) -> CalibSession:
        prog_r, prog_w = os.pipe()
        try:
            fcntl.fcntl(prog_w, fcntl.F_SETFD, 0)
        except OSError:
            pass
        args = [CALIB_BIN, "read", str(want)]
        if timeout_ms is not None:
            args += ["--timeout-ms", str(timeout_ms)]
        env = os.environ.copy()
        env["CALIB_PROGRESS_FD"] = str(prog_w)
        proc = subprocess.Popen(
            args,
            stdin=self.slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            pass_fds=(prog_w,),
            cwd=str(ROOT),
        )
        os.close(prog_w)
        cal = CalibSession(f"cal-{uuid.uuid4().hex[:12]}", proc, want,
                           exe_path=CALIB_BIN)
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
                    if msg.get("event") != "progress":
                        continue
                    with self.cv:
                        cal.got = int(msg.get("got", cal.got))
                        cal.hex = msg.get("hex", cal.hex)
                        cal.bytes = list(msg.get("bytes", cal.bytes))
                        cal.progress.append({
                            "ts": time.time(),
                            "got": cal.got,
                            "hex": cal.hex,
                            "chunk_hex": msg.get("chunk_hex", ""),
                        })
                        del cal.progress[:-30]
                        if cal.got > 0 and cal.phase == "ready":
                            cal.phase = "receiving"
                        self.event("calibration_progress", session_id=cal.id,
                                   pid=cal.pid, got=cal.got, hex=cal.hex)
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
            if result and result.get("complete"):
                cal.phase = "complete"
                cal.got = int(result.get("got", cal.got))
                cal.hex = result.get("hex", cal.hex)
                cal.bytes = list(result.get("bytes", cal.bytes))
                self.last_cal = cal.to_dict()
                self.last_color_code = {
                    "session_id": cal.id,
                    "pid": cal.pid,
                    "hex": cal.hex,
                    "bytes": list(cal.bytes),
                    "received_at": time.time(),
                }
                self.event("calibration_completed", session_id=cal.id,
                           pid=cal.pid, hex=cal.hex, bytes=list(cal.bytes))
                self._return_to_manual_locked()
            else:
                cal.phase = "aborted"
                cal.result.setdefault("reason", "reader_exited_incomplete")
                self.last_cal = cal.to_dict()
                self.event("calibration_aborted", session_id=cal.id,
                           pid=cal.pid, hex=cal.hex,
                           reason="reader_exited_incomplete")
                self._return_to_manual_locked()
            self.cv.notify_all()

    def _return_to_manual_locked(self) -> None:
        """标定正常结束：恢复手输通道（原录号进程继续，PID 不变）。"""
        self._resume_recorder_locked()
        self.mode = "manual"
        self.pending = False
        self.policy = "pending"
        if self.cal is not None:
            self.cal = None
        self.event("switch_to_manual", recorder_pid=self.rec["pid"])

    # -- 对外操作 ----------------------------------------------------------
    def start_calibration(self, policy: str = "pending") -> dict:
        if policy not in ("pending", "preserve"):
            raise ApiError(400, "BAD_POLICY",
                           "policy 只能是 pending（待切）或 preserve（立即就绪并保留样号草稿）")
        with self.cv:
            return self._start_calibration_locked(policy)

    def _start_calibration_locked(self, policy: str = "pending") -> dict:
        if self.cal is not None and self.cal.proc.poll() is None:
            return {"status": "ready", "ready": True, "already_active": True,
                    "mode": self.mode, "policy": self.policy,
                    "calibration": self.cal.to_dict(),
                    "sample": self._recorder_view_locked()}

        draft_hex = self.rec["buffer_hex"] or ""
        draft_text = self.rec["buffer_text"] or ""

        # 方案一：样号没输完 → 报“待切”，交号后自动就绪
        if policy == "pending" and draft_hex:
            self.policy = "pending"
            self.pending = True
            self.mode = "pending_switch"
            self.event("calibration_pending", draft_hex=draft_hex,
                       draft_text=draft_text)
            self.cv.notify_all()
            return {
                "status": "pending_switch",
                "ready": False,
                "mode": self.mode,
                "policy": policy,
                "code": "PENDING_SWITCH",
                "message_zh": "样号尚未提交（7F 退格 / 0D 交号）；交号后自动切换到标定就绪。",
                "sample": self._recorder_view_locked(),
                "calibration": None,
            }

        # 方案二：立即就绪（preserve），草稿保留在原录号进程里
        self.policy = policy
        self.pending = False
        self._pause_recorder_locked()
        termios.tcflush(self.slave, termios.TCIFLUSH)
        self._set_raw_locked()
        cal = self._spawn_calib_locked(DEFAULT_COLOR_LEN)
        self.cal = cal
        self.mode = "calibrating"
        self.event("calibration_started", session_id=cal.id, pid=cal.pid,
                   policy=policy, draft_hex=draft_hex, draft_text=draft_text)
        self.cv.notify_all()
        return {
            "status": "ready",
            "ready": True,
            "mode": self.mode,
            "policy": policy,
            "code": "CALIBRATION_READY",
            "message_zh": "标定头已就绪：请分次送入五字节色码。",
            "calibration": cal.to_dict(),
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
                lambda: cal.got >= target_got or cal.phase in ("complete", "aborted"),
                timeout=3.0)
            # 若本批刚好凑满 want，等待标定 ELF 输出最终 JSON 并完成
            # “RESUME 录号进程 + mode 回到 manual”的全部收尾，
            # 使最后一个发送响应直接携带 result 与切换后的 mode。
            if cal.got >= cal.want and cal.phase not in ("complete", "aborted"):
                self.cv.wait_for(
                    lambda: cal.phase in ("complete", "aborted")
                    and self.mode == "manual", timeout=3.0)
            elif cal.got >= cal.want and self.mode != "manual":
                self.cv.wait_for(lambda: self.mode == "manual", timeout=3.0)
            cal_view = cal.to_dict()
            sample_view = self._recorder_view_locked()
            return {
                "ok": True,
                "channel": "calibration",
                "mode": self.mode,
                "sent": {"hex": hex_str(data), "bytes": list(data)},
                # 题面要求的三要素在顶层也给一份
                "pid": cal.pid,
                "read_hex": cal.hex,
                "read_bytes": list(cal.bytes),
                "color_hex": cal.hex,
                "color_bytes": list(cal.bytes),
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
            cal.result = {"event": "result", "pid": pid, "killed": True,
                          "signal": "SIGKILL", **residual}
            self.last_cal = cal.to_dict()
            self.last_color_code = None  # 残块作废
            try:
                termios.tcflush(self.slave, termios.TCIFLUSH)
            except termios.error:
                pass
            self.event("calibration_aborted", session_id=cal.id, pid=pid,
                       residual_hex=residual["hex"], residual_got=residual["got"],
                       reason="sigkill_after_partial_read")
            # 原录号进程不重启：仅 RESUME 同一个 PID
            self._resume_recorder_locked()
            self.mode = "manual"
            self.pending = False
            self.policy = "pending"
            self.cal = None
            self.cv.notify_all()
            rec_view = self._recorder_view_locked()
            self.event("switch_to_manual", recorder_pid=rec_view["pid"],
                       recorder_restarted=False)
            return {
                "ok": True,
                "status": "aborted",
                "code": "CALIBRATION_KILLED_RESIDUAL_DISCARDED",
                "message_zh": "标定进程已被 SIGKILL 强停，已读残块作废；原录号进程未重启。",
                "killed_pid": pid,
                "residual": residual,
                "discarded_color_code": residual,
                "mode": self.mode,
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
         "body": {"policy": "pending|preserve"},
         "desc": "申请标定；pending=样号未完则报待切、交号后就绪；preserve=立即就绪并保留草稿"},
        {"method": "POST", "path": "/api/calibration/bytes",
         "body": {"hex": "01 02 03 04 05"},
         "desc": "向标定通道送色码字节；未就绪返回 409 CALIBRATION_NOT_READY 且不改样号"},
        {"method": "POST", "path": "/api/calibration/kill",
         "desc": "SIGKILL 强停标定读取进程；残块作废；原录号进程不重启"},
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
                return self._send_json(self.session.start_calibration(policy))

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
            },
            "semantics": {
                "manual": {"0x7F": "退一格删除", "0x08": "退格(兼容)",
                           "0x0D": "提交样号(CR)", "0x0A": "提交样号(LF,兼容)"},
                "calibration": {"block_length": DEFAULT_COLOR_LEN,
                                "raw_passthrough": True},
                "policies": ["pending", "preserve"],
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
        return {"ok": True,
                "recorder": rec,
                "active_calibration": cal,
                "last_calibration": last}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    if "--host" in argv:
        host = argv[argv.index("--host") + 1]
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])

    for bin_path in (CALIB_BIN, RECORDER_BIN):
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
