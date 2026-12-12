"""环境自检：换电脑/首次运行前执行 `python main.py --doctor`。

逐项检查并给出修复提示，重点校验"渲染分辨率必须是 1600x900"——
本脚本所有坐标与模板都基于该分辨率，不一致会整体错位。
"""

from __future__ import annotations

import struct
import subprocess
import sys
from pathlib import Path


def _run(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def main(config_path: str = "config.yaml") -> int:
    ok = True

    def line(flag: bool, name: str, detail: str = "", fix: str = "") -> None:
        nonlocal ok
        mark = "OK  " if flag else "FAIL"
        if not flag:
            ok = False
        print(f"[{mark}] {name}" + (f"：{detail}" if detail else ""))
        if not flag and fix:
            print(f"        -> {fix}")

    # 1. Python 版本（代码用了 list[int] / str | None，需要 3.10+）
    v = sys.version_info
    line(v >= (3, 10), "Python 版本", f"{v.major}.{v.minor}.{v.micro}", "需要 Python 3.10 及以上")

    # 2. PyYAML（唯一必需第三方库）
    try:
        import yaml  # noqa: F401
        line(True, "PyYAML", "已安装")
    except ImportError:
        line(False, "PyYAML", "未安装", "pip install pyyaml")
        return 1

    # 3. numpy（可选，装了模板匹配快数倍）
    try:
        import numpy

        print(f"[OK  ] numpy {numpy.__version__}（可选加速已启用）")
    except ImportError:
        print("[--  ] numpy 未安装（可选，装了模板匹配会快很多）：pip install numpy")

    # 4. 配置加载
    import yaml

    cfg_file = Path(config_path)
    if not cfg_file.exists():
        line(False, "config.yaml", "找不到", "请在 game_bot 目录下运行")
        return 1
    cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    dev = cfg["device"]
    line(True, "config.yaml", "已加载")

    # 5. adb 路径
    adb = Path(dev["adb_path"])
    line(
        adb.exists(),
        "adb 路径",
        str(adb),
        "改 config.yaml 的 device.adb_path，指向本机 MuMu 的 adb.exe（见 README 适配说明）",
    )
    if not adb.exists():
        return 1

    # 6. adb 可执行
    try:
        r = _run([str(adb), "version"])
        first = (r.stdout or "").splitlines()[0] if r.stdout else ""
        line(r.returncode == 0, "adb 可执行", first)
        if r.returncode != 0:
            return 1
    except Exception as e:  # noqa: BLE001
        line(False, "adb 可执行", str(e), "检查路径是否精确指向 adb.exe")
        return 1

    # 7. 设备连接
    serial = dev["serial"]
    _run([str(adb), "connect", serial], timeout=15)
    r = _run([str(adb), "-s", serial, "shell", "echo", "ping"], timeout=15)
    connected = "ping" in (r.stdout or "")
    line(
        connected,
        "设备连接",
        serial,
        "确认 MuMu 已启动，且开启 ADB 调试；端口需与 device.serial 一致",
    )
    if not connected:
        return 1

    # 8. 渲染分辨率（最关键：所有坐标/模板都基于 1600x900）
    shot = subprocess.run(
        [str(adb), "-s", serial, "exec-out", "screencap", "-p"], capture_output=True, timeout=40
    ).stdout
    w = h = 0
    if shot[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", shot[16:24])
    want_w, want_h = int(dev["width"]), int(dev["height"])
    line(
        (w, h) == (want_w, want_h),
        "渲染分辨率",
        f"当前 {w}x{h}，要求 {want_w}x{want_h}",
        f"把 MuMu 的显示分辨率改成 {want_w}x{want_h}（横屏），否则所有坐标会整体错位",
    )

    # 9. 游戏包名
    r = _run([str(adb), "-s", serial, "shell", "pm", "list", "packages", dev["package"]], timeout=20)
    line(
        dev["package"] in (r.stdout or ""),
        "游戏已安装",
        dev["package"],
        "MuMu 中需先安装该游戏（渠道服包名不同时改 device.package）",
    )

    # 10. 模板文件完整
    tpl_dir = Path("templates")
    n = len(list(tpl_dir.glob("*.png"))) if tpl_dir.exists() else 0
    line(n >= 20, "模板文件", f"{n} 个", "templates 目录必须随项目一起复制（>20 个 png）")

    print()
    if ok:
        print("全部通过 ✅  可以直接运行：python main.py")
    else:
        print("存在未通过项，请按上面的 -> 提示逐项修复后重试")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
