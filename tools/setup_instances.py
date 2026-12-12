"""一键准备多开实例：创建实例 + 统一分辨率/DPI + 下发资源配额与机型指纹。

为什么必须统一分辨率：
  全部坐标和 26 个模板都基于 1600x900 采集，任何实例分辨率不同都会整体错位。
  DPI 也必须一致，否则游戏内 UI 缩放不同，模板依然会错。

为什么下发指纹：
  MuMu 默认所有实例是同一品牌/机型/IMEI。多开同时登录时，服务端看到的是
  N 台一模一样的设备，很容易判定为同人多开。给每个实例不同机型能把这种
  "一眼可见的关联"降级为"可能是不同用户"。

用法：
  python tools/setup_instances.py --count 3            # 确保至少 3 个实例并配置好
  python tools/setup_instances.py --count 3 --dry-run  # 只打印将要做什么
  python tools/setup_instances.py --config-only        # 只对已有实例下发配置，不新建
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from core.instance import MuMuManager, MuMuError  # noqa: E402

# 机型池：轮流分配给实例，保证同机多开时指纹不重复
FINGERPRINTS = [
    ("vivo", "V2344A", "865146045592354"),
    ("Xiaomi", "23127PN0CC", "864237051238471"),
    ("OPPO", "PJZ110", "862095043781562"),
    ("HONOR", "BVL-AN00", "863617040129834"),
    ("samsung", "SM-S9180", "352981740029173"),
    ("OnePlus", "PJZ110", "861274049102883"),
]


def main() -> int:
    ap = argparse.ArgumentParser(description="准备多开实例")
    ap.add_argument("--count", type=int, default=0, help="目标实例总数（不足则新建）")
    ap.add_argument("--cpu", type=int, default=2, help="每实例 CPU 核数")
    ap.add_argument("--mem", type=float, default=2.0, help="每实例内存 GB")
    ap.add_argument("--fps", type=int, default=30, help="帧率上限")
    ap.add_argument("--config-only", action="store_true", help="不新建，只下发配置")
    ap.add_argument("--no-fingerprint", action="store_true", help="不下发机型指纹")
    ap.add_argument("--dry-run", action="store_true", help="只打印不执行")
    args = ap.parse_args()

    cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
    dev = cfg["device"]
    mumu = MuMuManager(dev["muum_manager"], dev["adb_path"])

    info = mumu.info_all()
    have = sorted(info.keys())
    print(f"当前实例: {have or '无'}")

    if args.count and len(have) < args.count and not args.config_only:
        need = args.count - len(have)
        print(f"需要新建 {need} 个实例")
        if not args.dry_run:
            mumu._run(["create", "-n", str(need)], timeout=600)
            time.sleep(5)
            have = sorted(mumu.info_all().keys())
            print(f"新建后实例: {have}")

    targets = have[: args.count] if args.count else have
    for idx in targets:
        fp = FINGERPRINTS[idx % len(FINGERPRINTS)]
        print(f"\n实例 {idx}:")
        print(f"  分辨率 {dev['width']}x{dev['height']} dpi={dev['density']}")
        print(f"  资源 {args.cpu} 核 / {args.mem} GB / {args.fps} fps")
        if not args.no_fingerprint:
            print(f"  指纹 {fp[0]} {fp[1]} imei={fp[2]}")
        if args.dry_run:
            continue
        try:
            mumu.apply_screen(idx, dev["width"], dev["height"], dev["density"])
            mumu.apply_profile(idx, args.cpu, args.mem, args.fps)
            if not args.no_fingerprint:
                mumu.apply_fingerprint(idx, *fp)
            port = mumu.port_of(idx)
            print(f"  完成，adb 端口 {port}")
        except MuMuError as exc:
            print(f"  [失败] {exc}")

    print("\n提示：改完配置需要重启实例才生效 —— python tools/setup_instances.py 后逐个重启模拟器")
    print("然后把 config.instances 补齐（id / muum_index），run_all.py 会自动发现端口")
    return 0


if __name__ == "__main__":
    sys.exit(main())
