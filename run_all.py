#!/usr/bin/env python3
"""多开编排器：把账号队列分给多个模拟器实例并行跑。

日常只用这一条命令：
  python run_all.py

内部流程：
  1. 发现实例（MuMuManager info 拿真实 adb 端口）
  2. 生成当日队列（按账号状态过滤掉今天已完成的号）
  3. 每 N 秒拉起一个 worker（main.py --instance X --worker），并发受 max_parallel 限制
  4. 全部结束后写 logs/summary_<date>.json 并打印每号结果

其它用法：
  python run_all.py --status              # 看今天跑到哪了
  python run_all.py --instance inst0      # 只跑某个实例
  python run_all.py --parallel 2          # 临时限制并发
  python run_all.py --rerun-done          # 今天已完成的号也重跑
  python run_all.py --no-launch           # 不自动开模拟器（假定已开好）
  python run_all.py --only T4             # 只跑指定任务（调试）
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import yaml

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from core.instance import Instance, MuMuManager, load_instances  # noqa: E402
from core.scheduler import RunStore  # noqa: E402


def setup_logging(verbose: bool) -> logging.Logger:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s | %(levelname)-5s | %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / "orchestrator.log", encoding="utf-8", mode="a"),
        ],
        force=True,
    )
    return logging.getLogger("run_all")


def load_cfg() -> dict:
    return yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8"))


def enabled_accounts() -> list[str]:
    path = BASE_DIR / "accounts.yaml"
    if not path.exists():
        raise SystemExit(f"账号表不存在: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [str(a["key"]) for a in (data.get("accounts") or [])
            if a.get("key") and a.get("enabled", True)]


def ensure_instances(cfg: dict, insts: list[Instance], log: logging.Logger,
                     no_launch: bool) -> list[Instance]:
    """确认实例可用：发现端口，必要时启动模拟器并拉起游戏。"""
    mumu = MuMuManager(cfg["device"]["muum_manager"], cfg["device"]["adb_path"])
    ready: list[Instance] = []
    for inst in insts:
        try:
            if inst.muum_index >= 0:
                if no_launch:
                    inst.adb_port = mumu.port_of(inst.muum_index)
                else:
                    mumu.launch(inst.muum_index)
                    inst.adb_port = mumu.port_of(inst.muum_index)
                inst.serial = f"127.0.0.1:{inst.adb_port}"
            else:
                inst.serial = inst.serial or cfg["device"]["serial"]
                inst.adb_port = int(inst.serial.split(":")[-1] or 0)
            log.info("[%s] 就绪: %s", inst.id, inst.serial)
            ready.append(inst)
        except Exception as exc:  # noqa: BLE001 单个实例坏掉不能拖垮整批
            log.error("[%s] 不可用: %s", inst.id, exc)
    return ready


def launch_workers(cfg: dict, insts: list[Instance], parallel: int, log: logging.Logger,
                   *, stagger: float, timeout: float, only: str | None,
                   rerun_done: bool, reset: bool, verbose: bool) -> int:
    """按并发上限与错峰间隔拉起 worker 子进程，并看门狗超时。"""
    py = sys.executable
    queue = list(insts)
    running: dict[str, tuple[subprocess.Popen, float]] = {}
    exit_codes: dict[str, int] = {}

    def start(inst: Instance) -> None:
        cmd = [py, str(BASE_DIR / "main.py"), "--instance", inst.id, "--worker"]
        if only:
            cmd += ["--only", only]
        if reset:
            cmd += ["--reset"]
        if verbose:
            cmd += ["-v"]
        logp = BASE_DIR / "logs" / f"{inst.id}.log"
        fh = open(logp, "a", encoding="utf-8")   # noqa: SIM115 子进程存活期间持有
        proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=fh, stderr=subprocess.STDOUT)
        running[inst.id] = (proc, time.time())
        log.info("拉起 worker [%s] pid=%d -> %s", inst.id, proc.pid, logp.name)
        time.sleep(stagger)     # 错峰：避免 N 个号同时登录同一游戏触发风控

    try:
        while queue or running:
            while queue and len(running) < parallel:
                start(queue.pop(0))
            time.sleep(2)
            for iid, (proc, started) in list(running.items()):
                code = proc.poll()
                if code is not None:
                    exit_codes[iid] = code
                    del running[iid]
                    log.info("worker [%s] 结束，退出码 %d", iid, code)
                    continue
                if timeout and time.time() - started > timeout:
                    log.error("worker [%s] 超时 %.0f 分钟，强制终止", iid, timeout / 60)
                    proc.kill()
                    exit_codes[iid] = -9
                    del running[iid]
    except KeyboardInterrupt:
        log.warning("收到中断，终止所有 worker")
        for iid, (proc, _) in running.items():
            proc.kill()
        raise
    return 0 if all(c == 0 for c in exit_codes.values()) else 2


def print_summary(store: RunStore, log: logging.Logger) -> None:
    status = store.status_all()
    today = date.today().isoformat()
    rows = [(a, v) for a, v in sorted(status.items()) if v.get("date") == today]
    if not rows:
        log.info("今天还没有任何账号记录")
        return
    ok = sum(1 for _, v in rows if v.get("result") == "ok")
    partial = sum(1 for _, v in rows if v.get("result") == "partial")
    bad = len(rows) - ok - partial
    log.info("=" * 62)
    log.info("今日汇总: 完成 %d | 部分失败 %d | 失败 %d | 共 %d 个号", ok, partial, bad, len(rows))
    for acc, v in rows:
        if v.get("result") != "ok":
            log.warning("  %s: %s%s  %s", acc, v.get("result"),
                        f" 失败任务 {v.get('failed_tasks')}" if v.get("failed_tasks") else "",
                        v.get("reason", ""))
    human = store.needs_human()
    if human:
        log.warning("需人工处理 %d 个: %s", len(human), ", ".join(sorted(human)))
    prog = store.progress()
    log.info("队列: 待跑 %d | 进行中 %d | 完成 %d | 失败 %d",
             prog["pending"], prog["running"], prog["done"], prog["failed"])
    out = BASE_DIR / "logs" / f"summary_{today}.json"
    out.write_text(json.dumps({"status": status, "queue": prog}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    log.info("汇总已写入 %s", out)


def main() -> int:
    ap = argparse.ArgumentParser(description="多开编排器")
    ap.add_argument("--status", action="store_true", help="只看今日进度，不启动")
    ap.add_argument("--instance", help="只跑指定实例")
    ap.add_argument("--parallel", type=int, help="并发实例数（覆盖 config.max_parallel）")
    ap.add_argument("--stagger", type=float, default=10.0, help="worker 启动间隔秒数（默认 10）")
    ap.add_argument("--timeout", type=float, default=60.0, help="单实例超时分钟数")
    ap.add_argument("--only", help="只跑指定任务ID，透传给 worker")
    ap.add_argument("--reset", action="store_true", help="每个号清空当日断点重跑")
    ap.add_argument("--rerun-done", action="store_true", help="今天已完成的号也重跑")
    ap.add_argument("--no-launch", action="store_true", help="不自动启动模拟器（假定已开好）")
    ap.add_argument("--clean", action="store_true", help="重新生成今日队列（丢弃旧队列）")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    log = setup_logging(args.verbose)
    cfg = load_cfg()
    store = RunStore(BASE_DIR)

    if args.status:
        print_summary(store, log)
        return 0

    insts = [i for i in load_instances(cfg) if i.enabled]
    if args.instance:
        insts = [i for i in insts if i.id == args.instance]
        if not insts:
            raise SystemExit(f"没有实例 {args.instance}")
    if not insts:
        raise SystemExit("config.instances 里没有启用的实例")

    parallel = args.parallel or int(cfg.get("max_parallel") or len(insts))
    parallel = max(1, min(parallel, len(insts)))

    if args.clean:
        store.queue_path.unlink(missing_ok=True)
        log.info("已丢弃旧队列")

    log.info("=" * 62)
    log.info("多开编排启动: %d 实例, 并发 %d, 错峰 %.0fs", len(insts), parallel, args.stagger)
    log.info("=" * 62)

    insts = ensure_instances(cfg, insts, log, args.no_launch)
    if not insts:
        log.error("没有可用实例，退出")
        return 1

    store.recover()
    accounts = enabled_accounts()
    q, skipped = store.create_queue(accounts, rerun_done=args.rerun_done)
    if skipped:
        log.info("跳过 %d 个号（今天已跑过）: %s", len(skipped),
                 ", ".join(f"{a}({r})" for a, r in skipped[:8]) + (" ..." if len(skipped) > 8 else ""))
    log.info("今日队列: %d 个号待跑", len(q.get("pending") or []))
    if not q.get("pending"):
        log.info("没有待跑的号，结束")
        print_summary(store, log)
        return 0

    code = launch_workers(cfg, insts, parallel, log,
                          stagger=args.stagger, timeout=args.timeout * 60,
                          only=args.only, rerun_done=args.rerun_done,
                          reset=args.reset, verbose=args.verbose)
    print_summary(store, log)
    return code


if __name__ == "__main__":
    sys.exit(main())
