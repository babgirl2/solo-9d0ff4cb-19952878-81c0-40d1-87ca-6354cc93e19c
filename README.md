# 缩略图批作业台

Flask 实现的 Linux 作业台：网页设置运行时限、启动内置缩略图转换样例、查看进度、暂停/继续。
样例中**主进程拉起 worker 子进程后立即退出，子进程留在原进程组里继续生成缩略图**，
作业台按**进程组**管控，因此主进程先退也不影响暂停、续跑和超时强杀。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

本地直跑（开发/排障）：

```bash
pip install -r requirements.txt
JOB_OUT_DIR=/tmp/jobdata python app/app.py
```

端到端实测（需服务已启动，仅依赖标准库）：

```bash
python3 tests/e2e.py --base http://127.0.0.1:8000
```

## 值班操作流程

1. 网页填「运行时限」等参数，启动转换样例（可勾选「样例故障」复现异常退出）；
2. 需要核对时先点「暂停」——作业台向整个进程组发 `SIGSTOP` 停住写盘，
   **等全部存活进程都进入停止态后才显示「已暂停」并冻结剩余时限**；
3. 核对进度（进度条 / `GET /api/jobs/<id>`）；
4. 点「继续」——向进程组发 `SIGCONT`，**原进程（PID 不变）按冻结的剩余时限接着跑**；
5. 整组退出后点作业行的「诊断」：按工作进程列出未落盘的图片编号和实际退出码/终止信号，
   `first_to_check` 指出该先查哪个进程。退出结果还在收集时显示「待确认」；
   作业台因超时发过 SIGKILL 的进程单独标注「作业台超时终止」，
   此前已自行退出的进程保留自己的退出码（不会被强杀结果覆盖）。

## 已实现

- **网页作业台**：设置运行时限（另有总数/工作进程数/单张耗时参数）、启动内置转换样例、
  每秒自动刷新进度（完成数/总数、剩余时限、已运行时长、组内进程列表）、暂停/继续按钮、
  「诊断」入口（整组退出后可点，未结束置灰）。
- **退出诊断**（`GET /api/jobs/<id>/diagnostics`，页面「诊断」面板）：
  - 按工作进程给出 `pid`、负责的图片编号段、已落盘数、**未落盘编号列表**、**实际退出码或终止信号**；
  - 作业级汇总 `missing_total` / `missing_count`，并给出 `first_to_check`（先查哪个进程：
    优先非作业台强杀的异常退出，其次被作业台强杀的进程）；
  - `phase` 状态机：`NOT_EXITED`（未结束）→ `TERMINATING`/`COLLECTING`（整组已退出、
    退出结果仍在收集中，页面显示「待确认」，每秒自动刷新）→ `READY`；
    超过 `JOB_DIAG_GRACE`（默认 2s）仍收不齐的进程标「未能确认退出结果」，不会永远卡在待确认；
  - 退出码来源：服务进程注册为 **child subreaper**，样例主进程先退后 worker 孤儿 reparent 到
    服务进程，`waitpid` 能拿到它们真实的 `WIFEXITED`/`WIFSIGNALED` 状态；
    样例主进程另写 `workers.json`（worker 序号/PID/编号段）供作业台归属，
    清单读取前已收到的退出结果先暂存、读到清单后再归到对应作业；
  - 作业台发过超时 SIGKILL 时，只把**强杀时仍存活**的进程标为「作业台超时终止」，
    先退出的进程保留自身退出码/信号；同一 pid 只记第一次退出结果。
- **内置转换样例**（`app/sample.py`）：主进程用 `subprocess` 拉起 K 个 worker 后**立即退出**；
  worker 用 Pillow 生成 512×512 源图并缩成 128×128 PNG，先写 `.tmp` 再 `rename`，
  进度只数完整落盘的 `.png`。
  - **样例故障注入**（页面勾选「样例故障」或 `POST /api/jobs` 传 `"fault": true`）：
    首个工作进程（编号段起点 0）出 1 张图后以退出码 3 退出，其余工作进程照常跑完；
    其他进程的退出码/终止信号/未落盘编号仍按原规则给出。
- **进程组级管控**（`app/jobs.py`）：
  - 样例整体 `start_new_session=True` 启动，自成会话/进程组（pgid = 主进程 pid），
    主进程退出后残留子进程仍在组内，信号按组投递；
  - 暂停：`SIGSTOP` 整组 → 轮询 `/proc` 确认全部存活进程（排除僵尸）为 `T/t` →
    才置「已暂停」并冻结剩余时限（停止计时）；
  - 继续：`SIGCONT` 整组，用冻结的剩余时限重设截止时间，原 PID 接着跑；
  - 超时：监控线程在**运行中**和**暂停确认中**都检查截止时间，到点 `SIGKILL` 整组并标记「已超时」；
    已暂停期间计时冻结，不判超时；
  - 终态保护：已完成/已超时/失败后，迟到的暂停/继续返回 `409`，不改动状态与产物；
  - 僵尸回收：监控线程 `waitpid(-1, WNOHANG)` 回收被 reparent 过来的孤儿并记录退出结果，
    Compose 侧 `init: true`（tini）双保险；
  - 自然结束判定：组内存活进程清零时按产物数判定「已完成」或「失败（提前退出）」。
- **API**：`POST /api/jobs`、`GET /api/jobs`、`GET /api/jobs/<id>`、
  `GET /api/jobs/<id>/diagnostics`、`POST /api/jobs/<id>/pause`、`POST /api/jobs/<id>/resume`。
- **Docker Compose 一键启动**（`Dockerfile` + `docker-compose.yml`，产物卷 `jobs-data`）。
- **测试钩子**：创建作业时可传 `pause_confirm_delay`（秒，默认 0，页面不展示），
  人为拉长停止确认窗口，用于复现「暂停确认期间超时」；`fault=true` 开启样例故障。

## 实测结果

环境说明：本开发机无 Docker，`docker compose up` 未能在本机执行；
已用与容器相同的入口命令（`python app/app.py`，Python 3.11 + Flask 3.1.3 + Pillow 13.0.0）实测，
`docker-compose.yml` 通过 YAML 解析校验。`tests/e2e.py` 共 53 项断言全部通过：

```
== A. 主进程先退、子进程继续、自然完成 ==
[PASS] A1 创建作业 | state=RUNNING pgid=269
[PASS] A2 主进程已退出但子进程仍在跑
[PASS] A3 作业自然完成 | state=COMPLETED
[PASS] A4 进度 9/9 | done=9
== B. 暂停→冻结→原进程续跑→按剩余时限超时 ==
[PASS] B0 暂停时主进程已退出、子进程仍在 | pgid=292 pids=[293, 294]
[PASS] B1 运行中请求继续被拒绝且不改动
[PASS] B2 暂停受理，进入暂停确认中
[PASS] B3 全部进程停住后显示已暂停
[PASS] B4 确认时组内进程均为停止态 | procs=[{'pid': 293, 'state': 'T'}, {'pid': 294, 'state': 'T'}]
[PASS] B5 已暂停时重复暂停不改动
[PASS] B6 暂停中计时停止 | remaining 4.81 -> 4.81
[PASS] B7 暂停中写盘停住 | done 6 -> 6
[PASS] B8 继续受理，恢复运行
[PASS] B9 原进程接着跑（PID 不变） | before=[293, 294] after=[293, 294]
[PASS] B10 按剩余时限超时 | state=TIMEOUT
[PASS] B11 超时时刻≈冻结的剩余时限 | resume->timeout 4.89s，冻结剩余 4.81s
[PASS] B12 超时后进程组清空
[PASS] B13 被时限打断，未完成全部 | done=16
== C. 运行中超时强杀整组 ==
[PASS] C1 超时终止 | state=TIMEOUT
[PASS] C2 超时时刻≈3s | 3.02s
[PASS] C3 进程组清空
[PASS] C4 超时作业诊断就绪且进程标为作业台终止
== D. 暂停确认期间超时 ==
[PASS] D1 暂停受理，进入暂停确认中
[PASS] D2 确认暂停期间时限到，按超时处理 | state=TIMEOUT
[PASS] D3 进程组清空
== E. 迟到操作不改动结果 ==
[PASS] E1 已完成作业拒绝暂停/继续 | pause=409 resume=409
[PASS] E2 已完成结果未被改动 | state=COMPLETED done=9
[PASS] E3 超时作业拒绝暂停/继续
[PASS] E4 超时结果未被改动
```

新增诊断相关用例（同一入口实测）：

```
== F. 样例故障 + 退出诊断 ==
[PASS] F1 创建带故障的作业
[PASS] F2 作业未结束时诊断不宣称已就绪 | phase=NOT_EXITED
[PASS] F3 作业按失败结束 | state=FAILED
[PASS] F4 诊断就绪 | phase=READY
[PASS] F5 首个工作进程退出码 3 | exit={'code': 3, 'kind': 'exited'}
[PASS] F6 首个工作进程只落盘 1 张，未落盘编号与编号段互斥 | done=1 missing=[3, 6]
[PASS] F7 其余工作进程正常退出码 0 且全部落盘
[PASS] F8 先查的进程指向首个工作进程 | reason=退出码 3（异常），未落盘 2 张
[PASS] F9 未落盘汇总为 2 张 | missing=[3, 6]
[PASS] F10 全部已落盘编号确实存在
== G. 先异常退出后超时 ==
[PASS] G1 作业按超时结束 | state=TIMEOUT
[PASS] G2 超时时刻≈4s | 4.04s
[PASS] G3 首个工作进程保留自身退出码 3（先退出）
[PASS] G4 首个工作进程未被标成作业台终止
[PASS] G5 其余工作进程标为作业台超时终止 | exit=SIGKILL(9)
[PASS] G6 作业级标记发过超时终止
[PASS] G7 先查异常退出的进程而非被强杀的
[PASS] G8 各进程未落盘编号无重叠，合并后与作业级汇总一致
== H. 正常作业诊断 ==
[PASS] H1 已完成作业诊断就绪 | phase=READY
[PASS] H2 各工作进程都退出码 0
[PASS] H3 无未落盘编号
[PASS] H4 没有作业台终止标记
[PASS] H5 没有先查的异常进程
[PASS] H6 不存在的作业返回 404
==================================================
全部通过
```

「待确认」窗口另用进程内脚本验证（人为扣掉一个已收齐的退出结果）：
`COLLECTING / 退出结果待确认`，该进程行为「待确认」；超过 `diag_grace` 后转为
`READY` 并标「未能确认退出结果」，页面不会永远停在待确认。

佐证（作业 A 产物目录）：`sample.log` 记录 `[main 269] spawned workers [271, 272, 273];
main exits now, workers keep converting`，主进程退出后 3 个 worker 继续产出，
最终 9 张 `thumb-*.png` 齐全，`file` 确认为合法 128×128 PNG；
测试结束后系统僵尸进程数为 0，服务日志无异常。

## 遗留事项

- 本机无 Docker，`docker compose up` 未实际执行过；镜像构建与容器内运行建议在有
  Docker 的环境复核一次（入口命令与本地实测一致，风险低）。
- 退出码依赖 Linux child subreaper；若容器安全策略禁止 `prctl(PR_SET_CHILD_SUBREAPER)`
  （或非 Linux 宿主），接口会返回 `subreaper: false`，个体退出结果可能显示
  「未能确认」，但未落盘编号、作业状态和作业台强杀标记仍然准确。
- 极端情况下 worker 在 `fork` 后、样例写 `workers.json` 前就退出，该进程的退出结果
  可能等清单读到时才归属；若始终读不到清单，则按作业参数推断编号段，该进程退出结果
  grace 后标「未能确认」。
- 暂停确认依赖轮询 `/proc`（默认 0.2s 一档），停止确认存在亚秒级延迟；
  超时判定精度同为监控周期量级。
- 作业表在内存中，服务重启后历史作业状态丢失（产物文件仍在）；仅支持单进程部署，
  多副本/多 worker 部署需要外置状态存储。
- 未做鉴权与操作审计，仅限内网值班使用；暂停/继续/启动接口无幂等键，依赖状态机拒绝非法操作。
- 暂停期间若进程被外部 `kill -9`，继续时会按「进程组已退出」自然收尾（按产物数判完成/失败），
  不会误报为暂停成功。
- 进度按产物文件数统计，未校验图片内容完整性；失败作业的产物目录保留，需人工清理。
