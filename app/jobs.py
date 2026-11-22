"""作业进程组管理：启动、暂停(SIGSTOP)、继续(SIGCONT)、超时强杀、进度统计、退出诊断。

关键设计：
- 样例整体以 start_new_session=True 启动，自成一个会话/进程组，pgid == 主进程 pid。
  主进程退出后，残留的子进程仍在这个进程组里，信号按组投递即可全部管住。
- 暂停 = 向进程组发 SIGSTOP，然后轮询 /proc 确认全部存活进程进入 T/t 状态，
  才置为 PAUSED 并冻结剩余时限（停止计时）。
- 继续 = 向进程组发 SIGCONT，并用冻结的剩余时限重设截止时间，原进程接着跑。
- 运行中(RUNNING)与暂停确认中(PAUSING)都按截止时间判超时：到点 SIGKILL 整组。
- 终态（已完成/已超时/失败）下，迟到的暂停/继续请求一律拒绝且不改动任何状态。
- 诊断：本进程注册为 child subreaper，样例主进程先退后，worker 孤儿会 reparent 到本进程，
  waitpid 才能拿到它们真实的退出码/终止信号；样例主进程另写 workers.json 清单，
  把 worker 序号、PID 和负责的图片编号段告诉作业台。
"""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid

STATE_RUNNING = "RUNNING"
STATE_PAUSING = "PAUSING"
STATE_PAUSED = "PAUSED"
STATE_COMPLETED = "COMPLETED"
STATE_TIMEOUT = "TIMEOUT"
STATE_FAILED = "FAILED"

TERMINAL_STATES = {STATE_COMPLETED, STATE_TIMEOUT, STATE_FAILED}

STATE_LABELS = {
    STATE_RUNNING: "运行中",
    STATE_PAUSING: "暂停确认中",
    STATE_PAUSED: "已暂停",
    STATE_COMPLETED: "已完成",
    STATE_TIMEOUT: "已超时",
    STATE_FAILED: "失败",
}

# 诊断阶段：未退出 / 进程组退出中 / 退出结果收集中 / 可查看
DIAG_NOT_EXITED = "NOT_EXITED"
DIAG_TERMINATING = "TERMINATING"
DIAG_COLLECTING = "COLLECTING"
DIAG_READY = "READY"

DIAG_PHASE_LABELS = {
    DIAG_NOT_EXITED: "作业未结束，整组退出后显示诊断",
    DIAG_TERMINATING: "进程组正在退出，退出结果待确认",
    DIAG_COLLECTING: "退出结果待确认",
    DIAG_READY: "诊断已就绪",
}

PR_SET_CHILD_SUBREAPER = 36

_SAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample.py")
_MANIFEST_NAME = "workers.json"


def _enable_child_subreaper():
    """把本进程设为 child subreaper（Linux）。

    这样样例主进程先退出后，它的 worker 子进程会 reparent 到本进程而不是 PID 1，
    监控线程 waitpid 才能收到它们真正的退出状态。失败不影响原有作业管控，
    只是退出码可能无法确认（诊断里会标成"未能确认"）。
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except Exception:
        return False


def _signal_name(sig):
    try:
        return signal.Signals(sig).name
    except (ValueError, TypeError):
        return "SIG%d" % sig


def _decode_wait_status(status):
    """把 waitpid 返回的原始状态转成可 JSON 化的退出结果。"""
    info = {
        "reaped_at": time.time(),
        "reaped_mono": time.monotonic(),
    }
    if os.WIFEXITED(status):
        info.update({"kind": "exited", "code": os.WEXITSTATUS(status), "signal": None})
    elif os.WIFSIGNALED(status):
        sig = os.WTERMSIG(status)
        info.update({"kind": "signaled", "code": None, "signal": sig,
                     "signal_name": _signal_name(sig)})
    else:
        info.update({"kind": "unknown", "code": None, "signal": None})
    return info


def group_processes(pgid):
    """扫描 /proc，返回进程组 pgid 内的 [(pid, state)]，state 取自 /proc/<pid>/stat。"""
    result = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name, "r") as fh:
                data = fh.read()
        except OSError:
            continue
        rparen = data.rfind(")")
        if rparen < 0:
            continue
        fields = data[rparen + 2:].split()
        if len(fields) < 3:
            continue
        try:
            pgrp = int(fields[2])
        except ValueError:
            continue
        if pgrp == pgid:
            result.append((int(name), fields[0]))
    return result


def live_processes(pgid):
    """组内存活进程（排除僵尸 Z / 已销毁 X）。"""
    return [(pid, st) for pid, st in group_processes(pgid) if st not in ("Z", "X")]


def count_outputs(out_dir):
    """已完成的缩略图数（样例先写 .tmp 再 rename，只数正式 .png）。"""
    try:
        return sum(1 for f in os.listdir(out_dir) if f.endswith(".png"))
    except OSError:
        return 0


def _thumb_name(index):
    return "thumb-%03d.png" % index


class Job:
    def __init__(self, limit, total, workers, delay, out_root, pause_confirm_delay=0.0,
                 fault=False):
        self.id = uuid.uuid4().hex[:8]
        self.limit = float(limit)
        self.total = int(total)
        self.workers = int(workers)
        self.delay = float(delay)
        self.fault = bool(fault)
        # 测试钩子：模拟"停止确认"耗时，便于复现"暂停确认期间超时"的场景
        self.pause_confirm_delay = max(0.0, float(pause_confirm_delay))
        self.out_dir = os.path.join(out_root, self.id)
        self.state = STATE_RUNNING
        self.message = "作业已创建"
        self.popen = None
        self.pgid = None
        self.created_at = time.time()
        self.ended_at = None
        now = time.monotonic()
        self.deadline = now + self.limit   # PAUSED 时置 None
        self.remaining = None              # PAUSED 时冻结的剩余秒数
        self.pause_confirm_after = None    # pause_confirm_delay 生效的时刻
        self.run_started = now             # 最近一次进入运行态的单调时刻
        self.run_accum = 0.0               # 已累计的运行时长（不含暂停）
        self.pause_count = 0
        self.resume_count = 0

        # ---- 退出诊断 ----
        self.manifest = None               # workers.json 内容
        self.manifest_loaded = False
        self.manifest_error = None
        self.exit_status = {}              # pid -> decode_wait_status() 结果
        self.kill_targets = set()          # 作业台发 SIGKILL 时仍在跑的 pid
        self.kill_sent_mono = None
        self.console_terminated = False    # 作业台是否因超时发过终止信号
        self.console_terminated_at = None  # 墙钟时间，便于页面展示
        self.group_exited_at = None        # 首次观察到整组无存活进程的单调时刻

    @property
    def ended(self):
        return self.state in TERMINAL_STATES

    def elapsed_active(self):
        acc = self.run_accum
        if self.run_started is not None:
            acc += time.monotonic() - self.run_started
        return acc


class JobManager:
    def __init__(self, out_root, monitor_interval=0.2, diag_grace=5.0):
        self.out_root = os.path.abspath(out_root)
        self.monitor_interval = max(0.05, float(monitor_interval))
        # 整组退出后，若仍有 worker 退出结果没收齐，最多等这么久再标"未能确认"
        self.diag_grace = max(0.0, float(diag_grace))
        self.jobs = {}
        self.lock = threading.RLock()
        self.subreaper = _enable_child_subreaper()
        self.pid_owner = {}       # pid -> Job，已知归属的子进程
        self.pending_status = {}  # pid -> 退出结果，清单尚未读到时的暂存
        os.makedirs(self.out_root, exist_ok=True)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._monitor_loop, name="job-monitor", daemon=True)
        self._thread.start()

    # ---------------- 对外操作 ----------------
    def start_job(self, limit, total, workers, delay, pause_confirm_delay=0.0,
                  fault=False):
        with self.lock:
            # 已结束作业的 pid 归属可清理，避免 pid 复用后把新作业的退出结果记到旧作业上
            for pid, owner in list(self.pid_owner.items()):
                if owner.ended:
                    self.pid_owner.pop(pid, None)
            job = Job(limit, total, workers, delay, self.out_root, pause_confirm_delay,
                      fault=fault)
            self.jobs[job.id] = job
            os.makedirs(job.out_dir, exist_ok=True)
            cmd = [sys.executable, _SAMPLE,
                   "--out", job.out_dir,
                   "--total", str(job.total),
                   "--workers", str(job.workers),
                   "--delay", str(job.delay)]
            if job.fault:
                cmd += ["--fault-first-worker-exit-code", "3"]
            try:
                log = open(os.path.join(job.out_dir, "sample.log"), "ab")
                # start_new_session=True：样例整体成为新会话/新进程组，pgid == 主进程 pid
                popen = subprocess.Popen(
                    cmd, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
                log.close()
            except OSError as exc:
                job.state = STATE_FAILED
                job.message = "启动失败：%s" % exc
                job.ended_at = time.time()
                job.deadline = None
                job.run_started = None
                return job
            job.popen = popen
            job.pgid = popen.pid
            # 主进程是本进程的直接子进程；先登记，避免监控线程回收时找不到归属
            self.pid_owner[popen.pid] = job
            job.state = STATE_RUNNING
            job.message = "运行中（主进程 pid=%d，进程组 pgid=%d）" % (popen.pid, popen.pid)
            if job.fault:
                job.message += "；样例故障已启用：首个工作进程出 1 张图后以退出码 3 退出"
            return job

    def pause(self, job_id):
        """请求暂停。仅 RUNNING 受理；终态/其他状态一律不改动结果。"""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None, False, "作业不存在"
            if job.ended:
                return job, False, "作业已结束（%s），迟到的暂停请求已忽略" % STATE_LABELS[job.state]
            if job.state != STATE_RUNNING:
                return job, False, "当前状态为「%s」，暂停请求已忽略" % STATE_LABELS[job.state]
            if time.monotonic() >= job.deadline:
                self._timeout(job)
                return job, False, "暂停请求到达时时限已到，作业按超时处理"
            try:
                os.killpg(job.pgid, signal.SIGSTOP)
            except ProcessLookupError:
                self._finalize_natural(job)
                return job, False, "进程组已退出，按结束处理"
            job.state = STATE_PAUSING
            job.pause_confirm_after = time.monotonic() + job.pause_confirm_delay
            job.message = "已向进程组发送 SIGSTOP，等待全部存活进程停住…"
            return job, True, "暂停请求已受理，等待进程停住"

    def resume(self, job_id):
        """请求继续。仅 PAUSED 受理；用冻结的剩余时限重设截止时间，原进程接着跑。"""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None, False, "作业不存在"
            if job.ended:
                return job, False, "作业已结束（%s），迟到的继续请求已忽略" % STATE_LABELS[job.state]
            if job.state != STATE_PAUSED:
                return job, False, "当前状态为「%s」，继续请求已忽略" % STATE_LABELS[job.state]
            try:
                os.killpg(job.pgid, signal.SIGCONT)
            except ProcessLookupError:
                self._finalize_natural(job)
                return job, False, "进程组已退出，按结束处理"
            now = time.monotonic()
            job.deadline = now + (job.remaining or 0.0)
            job.remaining = None
            job.run_started = now
            job.state = STATE_RUNNING
            job.resume_count += 1
            job.message = "已继续，按剩余时限 %.1fs 接着跑" % (job.deadline - now)
            return job, True, "已继续"

    def get(self, job_id):
        with self.lock:
            return self.jobs.get(job_id)

    def all_jobs(self):
        with self.lock:
            return sorted(self.jobs.values(), key=lambda j: j.created_at)

    def diagnostics(self, job_id):
        """按工作进程给出未落盘编号与退出码/终止信号。

        整组退出、但退出结果还没收齐时，phase 为 COLLECTING（页面显示"待确认"）；
        超过 diag_grace 仍收不齐则把缺失项标成"未能确认"，避免页面一直卡在待确认。
        """
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            # 请求诊断时顺手回收一次：终态作业的退出结果不必等下一个监控周期
            self._reap_zombies()
            self._ensure_manifest(job)
            self._observe_group(job)
            self._note_group_exit(job)
            return self._build_diagnostics(job)

    # ---------------- 监控线程 ----------------
    def _monitor_loop(self):
        while not self._stop.is_set():
            with self.lock:
                self._reap_zombies()
                self._prune_pending()
                for job in list(self.jobs.values()):
                    try:
                        self._tick(job)
                    except Exception:
                        traceback.print_exc()
            time.sleep(self.monitor_interval)

    def _reap_zombies(self):
        """回收本进程的子进程/孤儿，并记录真实退出结果。

        样例主进程先退出后，worker 会 reparent 到本进程（child subreaper），
        waitpid(-1) 才能拿到它们的退出码或终止信号。
        """
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except (ChildProcessError, OSError):
                return
            if pid <= 0:
                return
            self._record_exit(pid, _decode_wait_status(status))

    def _record_exit(self, pid, info):
        """登记退出结果；同一 pid 只记第一次，先退出的进程不会被后续强杀覆盖。"""
        job = self.pid_owner.get(pid)
        if job is not None:
            job.exit_status.setdefault(pid, info)
        else:
            # workers.json 还没读到：先暂存，读到清单后按 pid 归到对应作业
            self.pending_status[pid] = info

    def _prune_pending(self):
        cutoff = time.monotonic() - 300
        for pid, info in list(self.pending_status.items()):
            if info.get("reaped_mono", 0) < cutoff:
                self.pending_status.pop(pid, None)

    def _ensure_manifest(self, job):
        """读取样例主进程写下的 worker 清单（序号/PID/负责的编号段）。"""
        if job.manifest_loaded or job.pgid is None:
            return
        path = os.path.join(job.out_dir, _MANIFEST_NAME)
        try:
            with open(path, "r") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        workers = data.get("workers") if isinstance(data, dict) else None
        if not isinstance(workers, list):
            job.manifest_loaded = True
            job.manifest_error = "workers.json 格式不正确"
            return
        clean = []
        for i, item in enumerate(workers):
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("pid"))
            except (TypeError, ValueError):
                continue
            try:
                worker = int(item.get("worker", i))
                start = int(item.get("start", worker))
                step = int(item.get("step", job.workers))
            except (TypeError, ValueError):
                continue
            if step <= 0:
                step = max(1, job.workers)
            clean.append({"worker": worker, "pid": pid, "start": start, "step": step})
        job.manifest = {"workers": clean}
        job.manifest_loaded = True
        for item in clean:
            pid = item["pid"]
            self.pid_owner[pid] = job
            info = self.pending_status.pop(pid, None)
            if info is not None:
                job.exit_status.setdefault(pid, info)

    def _observe_group(self, job):
        """运行中顺带把组内 worker pid 登记到作业，作为清单读取前的兜底。"""
        if not job.pgid:
            return
        for pid, _state in group_processes(job.pgid):
            if pid != job.pgid:
                self.pid_owner.setdefault(pid, job)

    def _note_group_exit(self, job):
        """记录"整组已无存活进程"的首次时刻（僵尸不算存活）。"""
        if job.group_exited_at is not None or not job.pgid:
            return
        if not live_processes(job.pgid):
            job.group_exited_at = time.monotonic()

    def _tick(self, job):
        now = time.monotonic()
        self._ensure_manifest(job)
        self._observe_group(job)
        # 运行中或等待确认暂停时，时限一到就结束整组并报超时
        if job.state in (STATE_RUNNING, STATE_PAUSING):
            if job.deadline is not None and now >= job.deadline:
                self._timeout(job)
                return
        if job.state == STATE_RUNNING:
            if not live_processes(job.pgid):
                self._finalize_natural(job)
        elif job.state == STATE_PAUSING:
            live = live_processes(job.pgid)
            if not live:
                # 暂停确认期间进程组自己退出了，按自然结束处理
                self._finalize_natural(job)
                return
            all_stopped = all(st in ("T", "t") for _, st in live)
            if all_stopped and now >= (job.pause_confirm_after or 0):
                # 全部存活进程都停住了：置已暂停并停止计时
                job.remaining = max(0.0, job.deadline - now)
                job.deadline = None
                job.run_accum += now - job.run_started
                job.run_started = None
                job.state = STATE_PAUSED
                job.pause_count += 1
                job.message = "全部存活进程已停住，计时已暂停（剩余 %.1fs）" % job.remaining
        if job.ended:
            # 终态后继续收集退出结果，页面才能从"待确认"转为可查看
            self._note_group_exit(job)

    def _timeout(self, job):
        # 先记下强杀时仍存活的进程：它们的结果标记为"作业台超时终止"；
        # 此前已经退出的进程保留自己的退出码/信号，不被覆盖。
        targets = set()
        if job.pgid:
            targets = {pid for pid, _st in live_processes(job.pgid)}
        job.kill_targets = targets
        job.kill_sent_mono = time.monotonic()
        job.console_terminated = True
        job.console_terminated_at = time.time()
        try:
            os.killpg(job.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self._close(job, STATE_TIMEOUT,
                    "运行时限 %.0fs 已到，已强杀整个进程组" % job.limit)
        self._note_group_exit(job)

    def _finalize_natural(self, job):
        self._note_group_exit(job)
        done = count_outputs(job.out_dir)
        if done >= job.total:
            self._close(job, STATE_COMPLETED, "全部 %d 张缩略图已生成" % done)
        else:
            self._close(job, STATE_FAILED,
                        "进程组提前退出，仅完成 %d/%d" % (done, job.total))

    def _close(self, job, state, message):
        if job.run_started is not None:
            job.run_accum += time.monotonic() - job.run_started
            job.run_started = None
        job.deadline = None
        job.state = state
        job.message = message
        job.ended_at = time.time()

    # ---------------- 诊断快照 ----------------
    def _build_diagnostics(self, job):
        now = time.monotonic()
        workers = self._worker_descriptors(job)
        try:
            names = set(os.listdir(job.out_dir))
        except OSError:
            names = set()

        group_exited = job.pgid is None or job.group_exited_at is not None
        within_grace = (
            job.group_exited_at is not None
            and now - job.group_exited_at <= self.diag_grace
        )

        rows = []
        for item in workers:
            assigned = list(range(max(0, item["start"]), job.total, item["step"]))
            missing = [i for i in assigned if _thumb_name(i) not in names]
            pid = item["pid"]
            info = job.exit_status.get(pid) if pid is not None else None
            row = {
                "worker": item["worker"],
                "pid": pid,
                "assigned": assigned,
                "assigned_count": len(assigned),
                "done": len(assigned) - len(missing),
                "missing": missing,
                "missing_count": len(missing),
                "exit": None,
                "status": "pending",
                "status_label": "待确认",
                "console_killed": False,
                "abnormal": False,
                "note": "",
            }
            if info is None:
                if not job.ended:
                    row.update({"status": "running", "status_label": "作业未结束"})
                elif group_exited and not within_grace:
                    row.update({"status": "unknown", "status_label": "未能确认退出结果",
                                "note": "退出结果未收齐（未取得该进程的等待状态）"})
                else:
                    row.update({"status": "pending", "status_label": "待确认"})
            elif info["kind"] == "exited":
                code = info["code"]
                row["exit"] = {"kind": "exited", "code": code}
                row["abnormal"] = code != 0
                row["status"] = "exited"
                row["status_label"] = "退出码 %d%s" % (
                    code, "（异常）" if code != 0 else "（正常）")
                if code != 0:
                    row["note"] = "异常退出，保留自身退出码"
            elif info["kind"] == "signaled":
                sig = info["signal"]
                # 只有强杀时刻仍在跑、且退出结果出现在强杀之后，才算作业台终止；
                # 先自行退出的进程保留自己的退出码/信号。
                console_killed = (
                    job.console_terminated
                    and pid in job.kill_targets
                    and sig == signal.SIGKILL
                    and job.kill_sent_mono is not None
                    and info.get("reaped_mono", 0) >= job.kill_sent_mono
                )
                row["exit"] = {"kind": "signaled", "signal": sig,
                               "signal_name": info.get("signal_name") or _signal_name(sig)}
                row["console_killed"] = console_killed
                row["abnormal"] = True
                row["status"] = "signaled"
                if console_killed:
                    row["status_label"] = "作业台超时终止（%s %d）" % (
                        row["exit"]["signal_name"], sig)
                    row["note"] = "被作业台超时 SIGKILL 终止"
                else:
                    row["status_label"] = "终止信号 %s (%d)" % (
                        row["exit"]["signal_name"], sig)
                    row["note"] = "被外部信号终止，保留自身结果"
            else:
                row.update({"status": "unknown", "status_label": "未能确认退出结果"})
            rows.append(row)

        pending = any(r["status"] == "pending" for r in rows)
        if not job.ended:
            phase = DIAG_NOT_EXITED
        elif not group_exited:
            phase = DIAG_TERMINATING
        elif pending:
            phase = DIAG_COLLECTING if within_grace else DIAG_READY
        else:
            phase = DIAG_READY

        # 先查哪个进程：优先非作业台强杀的异常退出，其次被作业台强杀的进程
        first = None
        candidates = [r for r in rows
                      if r["exit"] is not None and r["abnormal"] and not r["console_killed"]]
        if not candidates:
            candidates = [r for r in rows if r["console_killed"]]
        if candidates:
            r = candidates[0]
            first = {
                "worker": r["worker"],
                "pid": r["pid"],
                "reason": "%s，未落盘 %d 张" % (r["status_label"], r["missing_count"]),
                "console_killed": r["console_killed"],
            }

        missing_total = sorted({i for r in rows for i in r["missing"]})
        return {
            "job_id": job.id,
            "state": job.state,
            "state_label": STATE_LABELS[job.state],
            "phase": phase,
            "phase_label": DIAG_PHASE_LABELS[phase],
            "ended": job.ended,
            "group_exited": group_exited,
            "collecting": phase in (DIAG_TERMINATING, DIAG_COLLECTING),
            "console_terminated": job.console_terminated,
            "console_terminated_at": job.console_terminated_at,
            "subreaper": self.subreaper,
            "diag_grace": self.diag_grace,
            "first_to_check": first,
            "missing_total": missing_total,
            "missing_count": len(missing_total),
            "workers": rows,
            "manifest_error": job.manifest_error,
            "out_dir": job.out_dir,
        }

    def _worker_descriptors(self, job):
        """worker 清单：优先用样例写的 workers.json，缺失时按作业参数推断编号段。"""
        if job.manifest and job.manifest.get("workers"):
            return job.manifest["workers"]
        return [{"worker": w, "pid": None, "start": w, "step": max(1, job.workers)}
                for w in range(job.workers)]


def snapshot(job):
    """给 API/页面用的作业状态快照。"""
    if job.state in (STATE_RUNNING, STATE_PAUSING) and job.deadline is not None:
        remaining = max(0.0, job.deadline - time.monotonic())
    elif job.state == STATE_PAUSED:
        remaining = job.remaining
    else:
        remaining = None
    # 终态作业不再扫 /proc，避免 pid 复用后误报"存活进程"
    procs = [] if job.ended or not job.pgid else group_processes(job.pgid)
    return {
        "id": job.id,
        "state": job.state,
        "state_label": STATE_LABELS[job.state],
        "ended": job.ended,
        "done": count_outputs(job.out_dir),
        "total": job.total,
        "limit": job.limit,
        "remaining": remaining,
        "elapsed_active": round(job.elapsed_active(), 2),
        "workers": job.workers,
        "delay": job.delay,
        "fault": job.fault,
        "pgid": job.pgid,
        "processes": [{"pid": p, "state": s} for p, s in sorted(procs)],
        "message": job.message,
        "created_at": job.created_at,
        "ended_at": job.ended_at,
        "pause_count": job.pause_count,
        "resume_count": job.resume_count,
        "out_dir": job.out_dir,
    }
