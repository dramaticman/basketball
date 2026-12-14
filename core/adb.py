"""ADB 通信层：截图、点击、滑动、输入。

真机环境（探测所得）：
  设备  : 127.0.0.1:7555
  系统  : Android 15
  包名  : com.dyyfgame.kuroko.yofun.mumu
  分辨率: 1600x900（横屏）
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path


class ADBError(RuntimeError):
    """ADB 命令执行失败。"""


class ADB:
    def __init__(self, serial: str, adb_path: str, timeout: int = 15):
        self.serial = serial
        self.adb_path = adb_path
        self.timeout = timeout
        self.log = logging.getLogger("adb")

    def _run(self, args: list[str], *, capture: bool = False) -> subprocess.CompletedProcess:
        cmd = [self.adb_path, "-s", self.serial, *args]
        # 杀毒软件实时扫描会短暂锁定 adb.exe，导致 CreateProcess 抛
        # PermissionError( WinError 5 )。这是瞬时问题，稍等重试即可恢复，
        # 不能因为一次被锁就整天任务崩掉。
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                return subprocess.run(
                    cmd,
                    capture_output=capture,
                    timeout=self.timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ADBError(f"ADB 命令超时: {' '.join(cmd)}") from exc
            except PermissionError as exc:  # WinError 5：文件被临时占用/拒绝访问
                last_exc = exc
                if attempt < 3:
                    time.sleep(0.8 * attempt)
                    continue
        raise ADBError(f"ADB 可执行文件被拒绝访问（多为杀软瞬时锁定）: {self.adb_path}") from last_exc

    # ---------- 基础 ----------

    def connect(self) -> None:
        cmd = [self.adb_path, "connect", self.serial]
        r = None
        for attempt in range(1, 4):
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=self.timeout, check=False)
                break
            except subprocess.TimeoutExpired as exc:
                raise ADBError(f"ADB 连接超时: {self.serial}") from exc
            except PermissionError:  # WinError 5：杀软瞬时锁定 adb.exe
                if attempt < 3:
                    time.sleep(0.8 * attempt)
                    continue
                raise ADBError(f"ADB 可执行文件被拒绝访问: {self.adb_path}")
        out = (r.stdout + r.stderr).decode("utf-8", "ignore")
        if "connected" not in out.lower() or "cannot connect" in out.lower():
            raise ADBError(f"ADB 连接失败: {out.strip()}")

    def check_online(self) -> None:
        r = self._run(["get-state"], capture=True)
        state = r.stdout.decode("utf-8", "ignore").strip()
        if state != "device":
            raise ADBError(f"设备不在线: {self.serial} -> {state}")

    def check_foreground(self, package: str) -> None:
        """确认目标游戏在前台，否则抛异常（视为掉线/被切走）。"""
        r = self._run(["shell", "dumpsys", "window"], capture=True)
        text = r.stdout.decode("utf-8", "ignore")
        if package not in text:
            raise ADBError(f"目标游戏不在前台 (期望 {package})")

    def get_size(self) -> tuple[int, int]:
        r = self._run(["shell", "wm", "size"], capture=True)
        text = r.stdout.decode("utf-8", "ignore")
        for line in text.splitlines():
            if "Physical size:" in line:
                w, h = line.split(":", 1)[1].strip().split("x")
                return int(w), int(h)
        raise ADBError(f"无法读取分辨率: {text.strip()}")

    def screenshot(self) -> bytes:
        """返回 PNG 字节流。必须用 capture_output 避免 PowerShell 破坏二进制。"""
        r = self._run(["exec-out", "screencap", "-p"], capture=True)
        if r.returncode != 0 or len(r.stdout) < 1000 or not r.stdout.startswith(b"\x89PNG"):
            raise ADBError(f"截图失败: returncode={r.returncode}, bytes={len(r.stdout)}")
        return r.stdout

    def screenshot_raw(self) -> bytes:
        """返回 screencap 原始字节（16 字节头 + RGBA 像素）。

        为什么不用 PNG：PNG 解码在本项目是纯 Python 实现，实测一张 1600x900 要 1.8 秒，
        而原始像素只需 numpy 切片，几乎零成本。全量任务每号约 150 张截图，
        这一项直接决定单号是 15 分钟还是 6 分钟。
        """
        r = self._run(["exec-out", "screencap"], capture=True)
        if r.returncode == 0 and len(r.stdout) >= 1024:
            return r.stdout
        # adb 服务偶发掉线（MuMu 重启/端口占用），自动重连一次再试。
        # 生产里多开跑几小时，这个自愈能救掉整批任务。
        self.log.warning("截图失败(rc=%s, %d 字节)，尝试重连 %s", r.returncode, len(r.stdout), self.serial)
        try:
            self._run(["connect", str(self.serial)], capture=True)
            time.sleep(0.5)
        except Exception:  # noqa: BLE001 重连失败就按原错误抛
            pass
        r = self._run(["exec-out", "screencap"], capture=True)
        if r.returncode != 0 or len(r.stdout) < 1024:
            raise ADBError(f"raw 截图失败: returncode={r.returncode}, bytes={len(r.stdout)}")
        return r.stdout

    def screenshot_to(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.screenshot())

    # ---------- 操作 ----------

    def tap(self, x: int, y: int) -> None:
        self._run(["shell", "input", "tap", str(int(x)), str(int(y))])

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> None:
        self._run(
            [
                "shell", "input", "swipe",
                str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(duration_ms)),
            ]
        )

    def input_text(self, text: str) -> None:
        self._run(["shell", "input", "text", text])

    def keyevent(self, key: int | str) -> None:
        self._run(["shell", "input", "keyevent", str(key)])

    # ---------- 复合动作 ----------

    def tap_with_delay(self, x: int, y: int, delay: float = 0.6) -> None:
        self.tap(x, y)
        time.sleep(delay)

    def swipe_vertical(self, cx: int, y_from: int, y_to: int, duration_ms: int = 400) -> None:
        self.swipe(cx, y_from, cx, y_to, duration_ms)
