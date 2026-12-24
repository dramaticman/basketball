#!/usr/bin/env python3
"""黑子的篮球：街头对决 - 每日任务自动脚本

单实例用法：
  python main.py                 # 运行全部任务
  python main.py --only T1       # 只跑指定任务（调试用）
  python main.py --reset         # 清空当日断点重新跑
  python main.py --switch acc07  # 只切换账号，不跑任务
  python main.py --rotate        # 切到下一个号再跑全量
  python main.py --capture-id    # 打开个人中心读 ID（并截图存档）

多开用法（由 run_all.py 编排，一般不直接调）：
  python main.py --instance inst0 --worker           # 常驻取号，队列空则退出
  python main.py --instance inst0 --account acc07    # 指定实例跑指定号
"""

from __future__ import annotations

import argparse
import json
import logging
import struct
import sys
import time
from pathlib import Path

import yaml

from core.adb import ADB, ADBError
from core.engine import Engine, GameAborted

BASE_DIR = Path(__file__).resolve().parent


def setup_logging(verbose: bool, file: Path | None = None) -> None:
    fmt = "%(asctime)s | %(levelname)-5s | %(message)s"
    level = logging.DEBUG if verbose else logging.INFO
    target = file or (BASE_DIR / "logs" / "run.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(target, encoding="utf-8", mode="a"),
    ]
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)


def load_config() -> dict:
    path = BASE_DIR / "config.yaml"
    if not path.exists():
        raise SystemExit(f"配置文件不存在: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_accounts() -> dict:
    path = BASE_DIR / "accounts.yaml"
    if not path.exists():
        raise SystemExit(f"账号表不存在: {path}（可从 accounts.example.yaml 复制）")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def accounts_index() -> dict[str, dict]:
    return {str(a["key"]): a for a in (load_accounts().get("accounts") or []) if a.get("key")}


def with_account(cfg: dict, account: str) -> dict:
    """Engine 用 cfg.device.account 决定断点/守卫/日志目录，必须按号复制一份配置。"""
    c = dict(cfg)
    c["device"] = dict(cfg["device"])
    c["device"]["account"] = account
    return c


def resolve_serial(cfg: dict, instance_id: str | None, log: logging.Logger) -> str:
    """实例 id -> ADB 串口。

    多开时必须实时发现端口：MuMu 不同版本端口规则不同（本机 0 号实例是 16384，
    配置文件里的历史值是 7555），写死端口会连到不存在的设备上。
    """
    if not instance_id:
        return cfg["device"]["serial"]
    from core.instance import MuMuManager, find_instance

    inst = find_instance(cfg, instance_id)
    if inst.muum_index < 0:
        return inst.serial or cfg["device"]["serial"]
    mumu_path = cfg["device"].get("muum_manager")
    if not mumu_path:
        raise SystemExit("config.device.muum_manager 未配置，无法自动发现实例端口")
    mumu = MuMuManager(mumu_path, cfg["device"]["adb_path"])
    port = mumu.port_of(inst.muum_index)
    serial = f"127.0.0.1:{port}"
    log.info("实例 %s -> MuMu#%d -> %s", inst.id, inst.muum_index, serial)
    return serial


def preflight(adb: ADB, cfg: dict, log: logging.Logger) -> None:
    """连接 + 分辨率校验 + 前台确认。"""
    dev = cfg["device"]
    adb.connect()
    adb.check_online()
    shot = adb.screenshot()
    w, h = struct.unpack(">II", shot[16:24])
    log.info("设备: %s | 物理: %s | 渲染分辨率: %dx%d",
             dev["serial"], adb.get_size(), w, h)
    if (w, h) != (dev["width"], dev["height"]):
        raise GameAborted(f"渲染分辨率不符: 期望 {dev['width']}x{dev['height']}，实际 {w}x{h}")
    adb.check_foreground(dev["package"])


def run_task_list(engine: Engine, tasks: list[dict], log: logging.Logger,
                  reset: bool = False) -> tuple[list[str], list[str], list[str]]:
    """执行任务列表，返回 (done, skipped, failed)。单任务失败不影响其他任务。"""
    if reset and engine.state_path.exists():
        engine.state_path.unlink()
        log.info("已清空当日断点")

    progress = engine.load_progress()
    done = set(progress.get("done", []))
    if done:
        log.info("今日已完成: %s", ", ".join(sorted(done)))

    failed: list[str] = []
    skipped: list[str] = []
    for task in tasks:
        tid = task["id"]
        if tid in done:
            log.info("[%s] 今日已完成，跳过", tid)
            continue
        try:
            # 每个任务开始前强制回主界面，避免上一个任务的残留状态污染
            if not task.get("skip_ensure_main", False):
                engine.ensure_main()
            if engine.run_task(task):
                engine.save_progress(tid)
                done.add(tid)
            else:
                skipped.append(tid)
        except GameAborted as exc:
            log.error("%s", exc)
            failed.append(tid)

    log.info("执行结果: 完成 %d | 跳过 %d | 失败 %d", len(done), len(skipped), len(failed))
    if skipped:
        log.info("跳过任务: %s", ", ".join(skipped))
    if failed:
        log.error("失败任务: %s", ", ".join(failed))
    return sorted(done), skipped, failed


def attach_account_log(account: str) -> logging.Handler:
    """日志同时写 logs/<account>/run.log，多开时各号互不覆盖。"""
    d = BASE_DIR / "logs" / account
    d.mkdir(parents=True, exist_ok=True)
    h = logging.FileHandler(d / "run.log", encoding="utf-8", mode="a")
    h.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s"))
    logging.getLogger().addHandler(h)
    return h


# ---------- 单号执行 ----------

def run_one_account(adb: ADB, cfg: dict, tasks: list[dict], account: str, rec: dict,
                    log: logging.Logger, *, force_switch: bool = False,
                    reset: bool = False) -> dict:
    """切号（如需要）+ 跑任务，返回结果字典。"""
    from core.account import AccountSwitcher

    probe = Engine(adb, with_account(cfg, account), BASE_DIR)
    switcher = AccountSwitcher(adb, probe)

    login_id = str(rec.get("login_id") or "")
    password = str(rec.get("password") or "")
    if not login_id or not password:
        raise GameAborted(f"账号 {account} 缺少 login_id/password")

    switched = False
    if force_switch:
        need = True
    else:
        cur = switcher.current_id()
        need = cur != login_id
        if not need:
            log.info("当前已是目标号 %s，跳过切号（省约 1.5 分钟）", account)

    if need:
        log.info("切换到 %s (%s)", account, login_id)
        switcher.switch(login_id, password)
        switched = True

    engine = Engine(adb, with_account(cfg, account), BASE_DIR)
    t0 = time.time()
    done, skipped, failed = run_task_list(engine, tasks, log, reset=reset)
    return {
        "result": "ok" if not failed else "partial",
        "failed": failed,
        "skipped": skipped,
        "done": done,
        "duration": time.time() - t0,
        "switched": switched,
    }


# ---------- 队列 worker ----------

def run_worker(adb: ADB, cfg: dict, tasks: list[dict], inst_id: str,
               log: logging.Logger, *, reset: bool = False) -> int:
    """常驻取号：取一个号 -> 切号 -> 跑任务 -> 记账 -> 下一个。"""
    from core.scheduler import RESULT_ENV_ERROR, RESULT_LOGIN_FAILED, RunStore

    store = RunStore(BASE_DIR)
    index = accounts_index()
    while True:
        account = store.take(inst_id)
        if not account:
            log.info("[%s] 队列已空，退出", inst_id)
            break
        rec = index.get(account)
        if not rec:
            log.error("[%s] accounts.yaml 里找不到 key=%s", inst_id, account)
            store.mark(account, RESULT_LOGIN_FAILED, reason="账号表里没有这个 key",
                       inst=inst_id, needs_human=True)
            store.finish(account, False)
            continue

        handler = attach_account_log(account)
        try:
            log.info("[%s] ===== 开始账号 %s (%s) =====", inst_id, account, rec.get("name", ""))
            out = run_one_account(adb, cfg, tasks, account, rec, log, reset=reset)
            failed = out["failed"]
            store.mark(account, out["result"], failed=failed, duration=out["duration"],
                       inst=inst_id, needs_human=bool(failed),
                       reason=("任务失败: " + ",".join(failed)) if failed else "")
            store.finish(account, ok=not failed)
            log.info("[%s] 账号 %s 结束: %s，耗时 %.0fs%s", inst_id, account, out["result"],
                     out["duration"], f"，失败任务 {failed}" if failed else "")
        except ADBError as exc:
            log.error("[%s] 账号 %s 设备异常: %s", inst_id, account, exc)
            store.mark(account, RESULT_ENV_ERROR, reason=str(exc)[:200], inst=inst_id)
            store.finish(account, False)
            raise   # 设备级故障：worker 退出，由编排器决定是否重启
        except GameAborted as exc:
            log.error("[%s] 账号 %s 中止: %s", inst_id, account, exc)
            store.mark(account, RESULT_LOGIN_FAILED, reason=str(exc)[:200],
                       inst=inst_id, needs_human=True)
            store.finish(account, False)
        finally:
            logging.getLogger().removeHandler(handler)
            handler.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="黑子的篮球：街头对决每日任务脚本")
    ap.add_argument("--only", help="只运行指定任务ID，逗号分隔，如 T1,T3")
    ap.add_argument("--reset", action="store_true", help="清空当日断点")
    ap.add_argument("--dry-run", action="store_true", help="只打印执行计划")
    ap.add_argument("--doctor", action="store_true", help="环境自检")
    ap.add_argument("--setup", action="store_true", help="把分辨率/DPI 统一到脚本基准值")
    ap.add_argument("--account", help="账号标识（覆盖 config.device.account）")
    ap.add_argument("--switch", metavar="KEY", help="只切换账号（不跑任务）")
    ap.add_argument("--rotate", action="store_true", help="按 rotation.order 切下一个号再跑全量")
    ap.add_argument("--instance", help="多开实例 id（config.instances 里的 id）")
    ap.add_argument("--worker", action="store_true", help="队列模式：从 state/queue 取号循环执行")
    ap.add_argument("--capture-id", action="store_true", help="打开个人中心读 ID 并截图存档")
    ap.add_argument("--dry-run-task", action="store_true",
                    help="干跑：走到花钱步骤就停（不点+号/不点确定），用于验证定位与判定")
    ap.add_argument("-v", "--verbose", action="store_true", help="详细日志")
    args = ap.parse_args()

    if args.doctor:
        from tools.doctor import main as doctor_main

        return doctor_main(str(BASE_DIR / "config.yaml"))

    if args.setup:
        from tools.setup_device import main as setup_main

        return setup_main(str(BASE_DIR / "config.yaml"))

    (BASE_DIR / "logs").mkdir(exist_ok=True)
    setup_logging(args.verbose)
    log = logging.getLogger("main")

    cfg = load_config()
    tasks = cfg["tasks"]

    if args.dry_run:
        print("\n执行计划：")
        for t in tasks:
            print(f"  [{t['id']}] {t['name']} ({len(t['steps'])} 步)")
        return 0

    only = {s.strip() for s in args.only.split(",")} if args.only else None
    if only:
        tasks = [t for t in tasks if t["id"] in only]
        if not tasks:
            raise SystemExit(f"未知任务ID: {only}")

    if getattr(args, "dry_run_task", False):
        cfg["_dry_run"] = True          # Engine 构造时读取，所有实例生效
        log.info("DRY-RUN 模式：花钱步骤只记录不点击")

    dev = cfg["device"]
    dev["serial"] = resolve_serial(cfg, args.instance, log)
    if args.instance:
        dev["instance_id"] = args.instance
    adb = ADB(dev["serial"], dev["adb_path"])

    log.info("=" * 56)
    log.info("黑子的篮球：街头对决 - 每日任务脚本启动")
    log.info("=" * 56)

    try:
        preflight(adb, cfg, log)
    except (ADBError, GameAborted) as exc:
        log.error("设备连接失败: %s", exc)
        return 1

    if args.account:
        dev["account"] = args.account
        log.info("账号标识: %s（来自命令行）", args.account)

    # ---------- 只读 ID（调试 / 采集模板） ----------
    if args.capture_id:
        from core.account import AccountSwitcher
        from core.digitocr import DigitReader
        from core.image import save_png

        engine = Engine(adb, cfg, BASE_DIR)
        switcher = AccountSwitcher(adb, engine)
        out_dir = BASE_DIR / "logs" / "capture"
        out_dir.mkdir(parents=True, exist_ok=True)

        # 只读采集：不走清场（清场会真实点游戏按钮，可能签到/领奖）
        if not switcher._at_main_quiet():
            switcher._back_out_quiet()
        switcher._open_mumu_panel()
        time.sleep(1.2)
        img = engine.shot()
        shot_path = out_dir / f"id_{int(time.time())}.png"
        save_png(img, shot_path)
        try:
            res = DigitReader(BASE_DIR / "templates" / "digits",
                              threshold=float(cfg.get("vision", {}).get("digit_threshold", 0.72))
                              ).read(img)
        finally:
            switcher._close_mumu_panel()
        log.info("ID 截图: %s", shot_path)
        print(f"ID: {res.text if res else '识别失败'}")
        if res:
            print(f"置信度: {res.confidence:.3f}")
        return 0

    engine = Engine(adb, cfg, BASE_DIR)
    removed = engine.collector.cleanup()
    if removed:
        log.info("已清理 %d 个过期复盘素材目录", removed)

    # ---------- 队列 worker 模式 ----------
    if args.worker:
        if not args.instance:
            raise SystemExit("--worker 必须配合 --instance 使用")
        return run_worker(adb, cfg, tasks, args.instance, log, reset=args.reset)

    # ---------- 账号切换（单实例模式） ----------
    if args.switch or args.rotate:
        from core.account import AccountSwitcher

        acc_data = load_accounts()
        acc_list = acc_data.get("accounts") or []

        if args.switch:
            target = next((a for a in acc_list if a.get("key") == args.switch), None)
            if not target:
                raise SystemExit(f"accounts.yaml 中没有 key={args.switch}")
            if not target.get("login_id") or not target.get("password"):
                raise SystemExit(f"账号 {args.switch} 缺少 login_id/password")
            log.info("切换账号: %s (%s)", target.get("name") or target["key"], target["login_id"])
            # 切换过程中 ensure_main 可能顺手完成签到（close_popup 会记 T2 完成），
            # 必须先把账号标识改成目标号，否则 T2 进度会写到默认账号(acc01)名下。
            cfg["device"]["account"] = target["key"]
            engine = Engine(adb, cfg, BASE_DIR)
            AccountSwitcher(adb, engine).switch(target["login_id"], target["password"])
            log.info("账号切换完成。如需继续跑任务，不带 --switch 再执行一次")
            return 0

        order = [k for k in (acc_data.get("rotation") or {}).get("order", []) if k]
        if not order:
            order = [a["key"] for a in acc_list if a.get("enabled", True)]
        rot_file = BASE_DIR / "state" / "rotation.json"
        idx = 0
        if rot_file.exists():
            try:
                idx = int(json.loads(rot_file.read_text(encoding="utf-8")).get("next_index", 0))
            except Exception:
                idx = 0
        target_key = order[idx % len(order)]
        target = next((a for a in acc_list if a.get("key") == target_key), None)
        if not target or not target.get("login_id") or not target.get("password"):
            raise SystemExit(f"账号 {target_key} 缺少 login_id/password，请先补全 accounts.yaml")

        log.info("[轮换] 目标账号 %s (%s)", target.get("name") or target_key, target["login_id"])
        # 同上：先切到目标号标识，切换过程中触发的签到/进度都记在目标号名下
        cfg["device"]["account"] = target_key
        engine = Engine(adb, cfg, BASE_DIR)
        AccountSwitcher(adb, engine).switch(target["login_id"], target["password"])
        (BASE_DIR / "state").mkdir(exist_ok=True)
        rot_file.write_text(json.dumps({"next_index": (idx + 1) % len(order)}, ensure_ascii=False),
                            encoding="utf-8")
        log.info("[轮换] 下次将切到 %s", order[(idx + 1) % len(order)])
        engine = Engine(adb, cfg, BASE_DIR)

    # ---------- 单号全量 ----------
    handler = attach_account_log(cfg["device"].get("account") or "default")
    try:
        done, skipped, failed = run_task_list(engine, tasks, log, reset=args.reset)
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()

    if failed:
        log.error("请查看 logs/error_*.png 定位问题")
        return 2
    log.info("全部完成 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
