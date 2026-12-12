"""一键把模拟器分辨率/DPI 统一到脚本基准值（跨电脑适配用）。

执行 `python main.py --setup`：
  1. 读取 config.device 的 width/height/density 作为标准
  2. 通过 adb 把设备设成"竖屏 (height x width)" —— 游戏横屏后截图正好是 width x height
  3. 同时设置 DPI（DPI 不同会让游戏内 UI 缩放不同，模板和坐标都会错位）

为什么不靠模拟器设置界面：不同版本 MuMu 菜单位置不一样，有的还没有自定义分辨率；
adb 的 `wm size / wm density` 是 Android 层标准命令，任何模拟器都能用。

注意：`wm size` 属于"覆盖值"，重启模拟器可能失效，属于正常现象，重跑本命令即可。
恢复默认：adb shell wm size reset && adb shell wm density reset
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml


def _adb(adb: str, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run([adb, *args], capture_output=True, text=True, timeout=timeout)


def main(config_path: str = "config.yaml") -> int:
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    dev = cfg["device"]
    adb = dev["adb_path"]
    serial = dev["serial"]
    w, h = int(dev["width"]), int(dev["height"])
    density = int(dev.get("density", 240))

    if not Path(adb).exists():
        print(f"[FAIL] 找不到 adb：{adb}\n       请先改 config.yaml 的 device.adb_path")
        return 1

    r = _adb(adb, ["connect", serial], timeout=15)
    print(f"连接设备：{(r.stdout or r.stderr or '').strip()}")

    # 竖屏尺寸 = (height, width)，游戏横屏后截图即 (width, height)
    pw, ph = h, w
    print(f"设置显示分辨率：{pw}x{ph}（游戏横屏后截图 {w}x{h}）")
    out = _adb(adb, ["-s", serial, "shell", "wm", "size", f"{pw}x{ph}"])
    print("  " + (out.stdout or out.stderr).strip())

    print(f"设置 DPI：{density}")
    out = _adb(adb, ["-s", serial, "shell", "wm", "density", str(density)])
    print("  " + (out.stdout or out.stderr).strip())

    print()
    print("完成。请【重启游戏】让新分辨率生效，然后执行：")
    print("  python main.py --doctor    # 确认渲染分辨率 1600x900")
    print()
    print("恢复模拟器默认值：")
    print(f'  "{adb}" -s {serial} shell wm size reset')
    print(f'  "{adb}" -s {serial} shell wm density reset')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
