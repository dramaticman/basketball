"""验证期截图流水：固定间隔截图，用于事后复盘所有出现过的弹窗与异常画面。

用法：
  python tools/shot_daemon.py <输出目录> [间隔秒] [最大张数]

按序号+时间戳落盘，例如 0001_010203.png。达到最大张数或收到 stop 文件即退出。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from core.adb import ADB  # noqa: E402

ADB_PATH = r"C:\MyApp\MuMuPlayer\nx_device\15.0\shell\adb.exe"
SERIAL = "127.0.0.1:7555"


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else BASE / "logs" / "verify"
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 3.0
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 1200
    out.mkdir(parents=True, exist_ok=True)
    stop_file = out / "STOP"

    adb = ADB(SERIAL, ADB_PATH)
    adb.connect()
    i = 0
    while i < limit:
        if stop_file.exists():
            print("stop file found, exit")
            break
        try:
            data = adb.screenshot()
            name = f"{i:04d}_{int(time.time())}.png"
            (out / name).write_bytes(data)
        except Exception as exc:  # noqa: BLE001
            print("shot error:", exc)
        i += 1
        time.sleep(interval)
    print(f"done, {i} shots in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
