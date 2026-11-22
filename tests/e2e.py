#!/usr/bin/env python3
"""端到端实测脚本：主进程先退后的完成 / 暂停 / 续跑 / 超时 / 迟到操作。

仅依赖标准库。用法：
  python3 tests/e2e.py --base http://127.0.0.1:8000
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

FAILURES = []


def api(base, method, path, payload=None):
    data = headers = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def check(name, cond, detail=""):
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name,
                         (" | " + detail) if detail else ""))
    if not cond:
        FAILURES.append(name)


def wait_for(base, jid, pred, timeout_s, interval=0.2):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        st, body = api(base, "GET", "/api/jobs/" + jid)
        assert st == 200, body
        last = body
        if pred(body):
            return body
        time.sleep(interval)
    return last


def test_a(base):
    """主进程先退、子进程继续、自然完成。"""
    print("== A. 主进程先退、子进程继续、自然完成 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 30, "total": 9, "workers": 3, "delay": 1.0})
    check("A1 创建作业", st == 201, "state=%s pgid=%s" % (j.get("state"), j.get("pgid")))
    jid, pgid = j["id"], j["pgid"]
    saw_main_gone_children_alive = False
    t0 = time.time()
    final = None
    while time.time() - t0 < 25:
        _, b = api(base, "GET", "/api/jobs/" + jid)
        pids = [p["pid"] for p in b["processes"]]
        if pids and pgid not in pids:
            saw_main_gone_children_alive = True
        if b["ended"]:
            final = b
            break
        time.sleep(0.2)
    check("A2 主进程已退出但子进程仍在跑", saw_main_gone_children_alive)
    check("A3 作业自然完成", bool(final) and final["state"] == "COMPLETED",
          "state=%s" % (final and final["state"]))
    check("A4 进度 9/9", bool(final) and final["done"] == 9,
          "done=%s" % (final and final["done"]))
    return jid


def test_b(base):
    """暂停 → 冻结计时 → 原进程续跑 → 按剩余时限超时。"""
    print("== B. 暂停→冻结→原进程续跑→按剩余时限超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 8, "total": 200, "workers": 2, "delay": 1.0})
    jid, pgid = j["id"], j["pgid"]
    time.sleep(3.0)

    _, run = api(base, "GET", "/api/jobs/" + jid)
    pids_now = [p["pid"] for p in run["processes"]]
    check("B0 暂停时主进程已退出、子进程仍在", pgid not in pids_now and len(pids_now) > 0,
          "pgid=%d pids=%s" % (pgid, pids_now))

    st, rj = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("B1 运行中请求继续被拒绝且不改动", st == 409 and rj["state"] == "RUNNING")

    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("B2 暂停受理，进入暂停确认中", st == 200 and pj["state"] == "PAUSING")

    paused = wait_for(base, jid, lambda b: b["state"] == "PAUSED", 6)
    check("B3 全部进程停住后显示已暂停", paused["state"] == "PAUSED")
    check("B4 确认时组内进程均为停止态",
          len(paused["processes"]) > 0
          and all(p["state"] in ("T", "t") for p in paused["processes"]),
          "procs=%s" % paused["processes"])
    r1, d1 = paused["remaining"], paused["done"]
    pids1 = sorted(p["pid"] for p in paused["processes"])

    st, again = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("B5 已暂停时重复暂停不改动", st == 409 and again["state"] == "PAUSED")

    time.sleep(2.5)
    _, p2 = api(base, "GET", "/api/jobs/" + jid)
    check("B6 暂停中计时停止", abs(p2["remaining"] - r1) < 0.3,
          "remaining %.2f -> %.2f" % (r1, p2["remaining"]))
    check("B7 暂停中写盘停住", p2["done"] == d1, "done %d -> %d" % (d1, p2["done"]))

    t_resume = time.time()
    st, rj2 = api(base, "POST", "/api/jobs/%s/resume" % jid)
    check("B8 继续受理，恢复运行", st == 200 and rj2["state"] == "RUNNING")
    _, run2 = api(base, "GET", "/api/jobs/" + jid)
    check("B9 原进程接着跑（PID 不变）",
          sorted(p["pid"] for p in run2["processes"]) == pids1,
          "before=%s after=%s" % (pids1, sorted(p["pid"] for p in run2["processes"])))

    final = wait_for(base, jid, lambda b: b["ended"], r1 + 8)
    dt = final["ended_at"] - t_resume
    check("B10 按剩余时限超时", final["state"] == "TIMEOUT", "state=%s" % final["state"])
    check("B11 超时时刻≈冻结的剩余时限", abs(dt - r1) < 1.2,
          "resume->timeout %.2fs，冻结剩余 %.2fs" % (dt, r1))
    check("B12 超时后进程组清空", len(final["processes"]) == 0)
    check("B13 被时限打断，未完成全部", final["done"] < 200, "done=%d" % final["done"])
    return jid


def test_c(base):
    """运行中时限到 → 强杀整组报超时。"""
    print("== C. 运行中超时强杀整组 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 3, "total": 200, "workers": 2, "delay": 1.0})
    jid = j["id"]
    t0 = time.time()
    final = wait_for(base, jid, lambda b: b["ended"], 10)
    dt = final["ended_at"] - t0
    check("C1 超时终止", final["state"] == "TIMEOUT", "state=%s" % final["state"])
    check("C2 超时时刻≈3s", abs(dt - 3) < 1.0, "%.2fs" % dt)
    check("C3 进程组清空", len(final["processes"]) == 0)
    d = wait_diag_ready(base, jid, 6)
    check("C4 超时作业诊断就绪且进程标为作业台终止",
          d["phase"] == "READY" and d["console_terminated"]
          and all(w["console_killed"] for w in d["workers"]),
          "killed=%s" % [w["console_killed"] for w in d["workers"]])
    return jid


def test_d(base):
    """暂停确认期间时限到 → 强杀整组报超时（用 pause_confirm_delay 拉开确认窗口）。"""
    print("== D. 暂停确认期间超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 2, "total": 200, "workers": 2, "delay": 1.0,
                 "pause_confirm_delay": 4})
    jid = j["id"]
    time.sleep(0.3)
    st, pj = api(base, "POST", "/api/jobs/%s/pause" % jid)
    check("D1 暂停受理，进入暂停确认中", st == 200 and pj["state"] == "PAUSING")
    final = wait_for(base, jid, lambda b: b["ended"], 8)
    check("D2 确认暂停期间时限到，按超时处理", final["state"] == "TIMEOUT",
          "state=%s" % final["state"])
    check("D3 进程组清空", len(final["processes"]) == 0)
    return jid


def test_e(base, completed_id, timeout_id):
    """作业结束后，迟到的暂停/继续不能改动结果。"""
    print("== E. 迟到操作不改动结果 ==")
    _, before = api(base, "GET", "/api/jobs/" + completed_id)
    st1, _ = api(base, "POST", "/api/jobs/%s/pause" % completed_id)
    st2, _ = api(base, "POST", "/api/jobs/%s/resume" % completed_id)
    _, after = api(base, "GET", "/api/jobs/" + completed_id)
    check("E1 已完成作业拒绝暂停/继续", st1 == 409 and st2 == 409,
          "pause=%s resume=%s" % (st1, st2))
    check("E2 已完成结果未被改动",
          after["state"] == before["state"] == "COMPLETED"
          and after["done"] == before["done"],
          "state=%s done=%s" % (after["state"], after["done"]))

    st3, _ = api(base, "POST", "/api/jobs/%s/pause" % timeout_id)
    st4, _ = api(base, "POST", "/api/jobs/%s/resume" % timeout_id)
    _, t_after = api(base, "GET", "/api/jobs/" + timeout_id)
    check("E3 超时作业拒绝暂停/继续", st3 == 409 and st4 == 409)
    check("E4 超时结果未被改动",
          t_after["state"] == "TIMEOUT" and len(t_after["processes"]) == 0)


def read_diagnostics(base, jid):
    st, body = api(base, "GET", "/api/jobs/%s/diagnostics" % jid)
    assert st == 200, body
    return body


def wait_diag_ready(base, jid, timeout_s):
    return wait_for_diag(base, jid, lambda d: d["phase"] == "READY", timeout_s)


def wait_for_diag(base, jid, pred, timeout_s, interval=0.2):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        last = read_diagnostics(base, jid)
        if pred(last):
            return last
        time.sleep(interval)
    return last


def test_f(base):
    """样例故障：首个工作进程出 1 张图后以非零码退出，其余照常，诊断能定位。"""
    print("== F. 样例故障 + 退出诊断 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 30, "total": 9, "workers": 3, "delay": 0.4, "fault": True})
    jid = j["id"]
    check("F1 创建带故障的作业", st == 201 and j["fault"] is True)
    not_ended = read_diagnostics(base, jid)
    check("F2 作业未结束时诊断不宣称已就绪",
          not_ended["phase"] == "NOT_EXITED", "phase=%s" % not_ended["phase"])
    final = wait_for(base, jid, lambda b: b["ended"], 25)
    check("F3 作业按失败结束", final["state"] == "FAILED", "state=%s" % final["state"])
    d = wait_diag_ready(base, jid, 8)
    check("F4 诊断就绪", d["phase"] == "READY", "phase=%s" % d["phase"])
    bad = [w for w in d["workers"] if w["worker"] == 0]
    others = [w for w in d["workers"] if w["worker"] != 0]
    ok_row = bool(bad) and bad[0]["exit"] == {"kind": "exited", "code": 3}
    check("F5 首个工作进程退出码 3", ok_row,
          "exit=%s" % (bad[0]["exit"] if bad else None))
    check("F6 首个工作进程只落盘 1 张，未落盘编号与编号段互斥",
          bool(bad) and bad[0]["done"] == 1 and bad[0]["missing"] == [3, 6],
          "done=%s missing=%s" % (bad and bad[0]["done"], bad and bad[0]["missing"]))
    check("F7 其余工作进程正常退出码 0 且全部落盘",
          len(others) == 2 and all(w["exit"] == {"kind": "exited", "code": 0}
                                   and w["missing"] == [] for w in others),
          "others=%s" % [(w["worker"], w["exit"], w["missing"]) for w in others])
    check("F8 先查的进程指向首个工作进程",
          d["first_to_check"] and d["first_to_check"]["worker"] == 0
          and not d["first_to_check"]["console_killed"],
          "first=%s" % d["first_to_check"])
    check("F9 未落盘汇总为 2 张", d["missing_count"] == 2 and d["missing_total"] == [3, 6],
          "missing=%s" % d["missing_total"])
    check("F10 全部已落盘编号确实存在",
          sorted(set(range(9)) - set(d["missing_total"])) == [0, 1, 2, 4, 5, 7, 8])
    return jid


def test_g(base):
    """同一批先异常退出、后超时：异常进程保留自身退出码，其余标为作业台超时终止。"""
    print("== G. 先异常退出后超时 ==")
    st, j = api(base, "POST", "/api/jobs",
                {"limit": 4, "total": 60, "workers": 3, "delay": 1.0, "fault": True})
    jid = j["id"]
    t0 = time.time()
    final = wait_for(base, jid, lambda b: b["ended"], 15)
    check("G1 作业按超时结束", final["state"] == "TIMEOUT", "state=%s" % final["state"])
    check("G2 超时时刻≈4s", abs((final["ended_at"] - t0) - 4) < 1.2,
          "%.2fs" % (final["ended_at"] - t0))
    d = wait_diag_ready(base, jid, 8)
    by_w = {w["worker"]: w for w in d["workers"]}
    w0 = by_w.get(0, {})
    check("G3 首个工作进程保留自身退出码 3（先退出）",
          w0.get("exit") == {"kind": "exited", "code": 3}, "exit=%s" % w0.get("exit"))
    check("G4 首个工作进程未被标成作业台终止", w0.get("console_killed") is False)
    killed = [w for w in d["workers"] if w["worker"] != 0]
    check("G5 其余工作进程标为作业台超时终止",
          len(killed) == 2 and all(w["console_killed"] for w in killed)
          and all(w["exit"] == {"kind": "signaled", "signal": 9,
                                "signal_name": "SIGKILL"} for w in killed),
          "others=%s" % [(w["worker"], w["exit"], w["console_killed"]) for w in killed])
    check("G6 作业级标记发过超时终止", d["console_terminated"] is True)
    check("G7 先查异常退出的进程而非被强杀的",
          d["first_to_check"] and d["first_to_check"]["worker"] == 0
          and not d["first_to_check"]["console_killed"],
          "first=%s" % d["first_to_check"])
    all_missing = [i for w in d["workers"] for i in w["missing"]]
    covered = sorted(set(all_missing))
    check("G8 各进程未落盘编号无重叠，合并后与作业级汇总一致",
          len(all_missing) == len(covered) and covered == d["missing_total"],
          "missing=%d unique=%d" % (len(all_missing), len(covered)))
    return jid


def test_h(base, normal_id):
    """正常作业的诊断：退出码 0、无异常、入口只读。"""
    print("== H. 正常作业诊断 ==")
    d = wait_diag_ready(base, normal_id, 8)
    check("H1 已完成作业诊断就绪", d["phase"] == "READY", "phase=%s" % d["phase"])
    check("H2 各工作进程都退出码 0",
          len(d["workers"]) == 3
          and all(w["exit"] == {"kind": "exited", "code": 0} for w in d["workers"]))
    check("H3 无未落盘编号", d["missing_count"] == 0 and d["missing_total"] == [])
    check("H4 没有作业台终止标记", d["console_terminated"] is False
          and not any(w["console_killed"] for w in d["workers"]))
    check("H5 没有先查的异常进程", d["first_to_check"] is None)
    st, body = api(base, "GET", "/api/jobs/doesnotexist/diagnostics")
    check("H6 不存在的作业返回 404", st == 404, "status=%s" % st)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base.rstrip("/")

    completed_id = test_a(base)
    test_b(base)
    timeout_id = test_c(base)
    test_d(base)
    test_e(base, completed_id, timeout_id)
    test_f(base)
    test_g(base)
    test_h(base, completed_id)

    print("=" * 50)
    if FAILURES:
        print("失败 %d 项：%s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
