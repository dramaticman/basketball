#!/usr/bin/env python3
"""黑子的篮球：街头对决 - 每日任务自动脚本

用法：
  python main.py                 # 运行全部任务
  python main.py --only T1       # 只跑指定任务（调试用）
  python main.py --reset         # 清空当日断点重新跑
  python main.py --dry-run       # 只打印执行计划，不操作设备
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import time
from datetime import date
from pathlib import Path

import yaml

from core.adb import ADB, ADBError
from core.engine import Engine, GameAborted

BASE_DIR = Path(__file__).resolve().parent


def setup_logging(verbose: bool) -> None:
    fmt = "%(asctime)s | %(levelname)-5s | %(message)s"
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(BASE_DIR / "logs" / "run.log", encoding="utf-8", mode="a"),
        ],
    )


def load_config() -> dict:
    path = BASE_DIR / "config.yaml"
    if not path.exists():
        raise SystemExit(f"配置文件不存在: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_accounts() -> dict:
    path = BASE_DIR / "accounts.yaml"
    if not path.exists():
        raise SystemExit(f"账号表不存在: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="黑子的篮球：街头对决每日任务脚本")
    ap.add_argument("--only", help="只运行指定任务ID，逗号分隔，如 T1,T3")
    ap.add_argument("--reset", action="store_true", help="清空当日断点")
    ap.add_argument("--dry-run", action="store_true", help="只打印执行计划")
    ap.add_argument("--doctor", action="store_true", help="环境自检（换电脑/首次运行前执行）")
    ap.add_argument("--setup", action="store_true", help="把模拟器分辨率/DPI 一键统一到脚本基准值")
    ap.add_argument("--account", help="账号标识（覆盖 config.device.account）；换号时用它隔离每日标记与复盘素材")
    ap.add_argument("--switch", metavar="KEY", help="只切换账号（不跑任务），KEY 为 accounts.yaml 中的 key")
    ap.add_argument("--rotate", action="store_true", help="按 rotation.order 切到下一个账号，再跑全量")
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

    dev = cfg["device"]
    adb = ADB(dev["serial"], dev["adb_path"])

    log.info("=" * 56)
    log.info("黑子的篮球：街头对决 - 每日任务脚本启动")
    log.info("=" * 56)

    try:
        adb.connect()
        adb.check_online()
        # 注意：wm size 返回物理竖屏 900x1600，游戏横屏渲染为 1600x900
        # 必须用截图的真实尺寸校验，不能用 wm size
        shot = adb.screenshot()
        import struct
        w, h = struct.unpack(">II", shot[16:24])
        log.info("设备: %s | 物理: %s | 渲染分辨率: %dx%d",
                 dev["serial"], adb.get_size(), w, h)
        if (w, h) != (dev["width"], dev["height"]):
            raise GameAborted(f"渲染分辨率不符: 期望 {dev['width']}x{dev['height']}，实际 {w}x{h}")
        adb.check_foreground(dev["package"])
    except ADBError as exc:
        log.error("设备连接失败: %s", exc)
        return 1

    if args.account:
        cfg["device"]["account"] = args.account
        log.info("账号标识: %s（来自命令行）", args.account)

    engine = Engine(adb, cfg, BASE_DIR)
    # 清理过期复盘素材（默认保留7天）
    removed = engine.collector.cleanup()
    if removed:
        log.info("已清理 %d 个过期复盘素材目录", removed)

    # ---------- 账号切换 ----------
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
            AccountSwitcher(adb, engine).switch(target["login_id"], target["password"])
            log.info("账号切换完成。如需继续跑任务，不带 --switch 再执行一次")
            return 0

        # --rotate：按顺序切到下一个账号，然后接着跑全量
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
        AccountSwitcher(adb, engine).switch(target["login_id"], target["password"])
        cfg["device"]["account"] = target_key
        (BASE_DIR / "state").mkdir(exist_ok=True)
        rot_file.write_text(json.dumps({"next_index": (idx + 1) % len(order)}, ensure_ascii=False), encoding="utf-8")
        log.info("[轮换] 下次将切到 %s", order[(idx + 1) % len(order)])
        # 切号后按新账号重新加载断点/守卫
        engine = Engine(adb, cfg, BASE_DIR)

    if args.reset and engine.state_path.exists():
        engine.state_path.unlink()
        log.info("已清空当日断点")

    progress = engine.load_progress()
    done = set(progress.get("done", []))
    if done:
        log.info("今日已完成: %s", ", ".join(sorted(done)))

    failed: list[str] = []
    skipped: list[str] = []

    for i, task in enumerate(tasks):
        tid = task["id"]
        if tid in done:
            log.info("[%s] 今日已完成，跳过", tid)
            continue

        try:
            # 每个任务开始前强制回主界面，避免上一个任务的残留状态污染
            # 例外：签到弹窗任务必须保留弹窗，不能先返回
            if not task.get("skip_ensure_main", False):
                engine.ensure_main()
            executed = engine.run_task(task)
            if executed:
                engine.save_progress(tid)
                done.add(tid)
            else:
                skipped.append(tid)
        except GameAborted as exc:
            log.error("%s", exc)
            failed.append(tid)

    log.info("=" * 56)
    log.info("执行结果: 完成 %d | 跳过 %d | 失败 %d", len(done), len(skipped), len(failed))
    if skipped:
        log.info("跳过任务: %s", ", ".join(skipped))
    if failed:
        log.error("失败任务: %s", ", ".join(failed))
        log.error("请查看 logs/error_*.png 定位问题")
        return 2
    log.info("全部完成 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
