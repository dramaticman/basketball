"""多开实例管理：端口发现、启动/关闭、性能与机型指纹下发。

为什么端口要"发现"而不是写死：
  MuMu 不同版本给实例分配 adb 端口的规则不一样（本机 MuMu 15 的 0 号实例是 16384，
  而 config 里历史值 7555 是旧版规则）。写死端口在换版本、加实例后必然连错设备。
  `MuMuManager info -v all` 会直接给出每个实例的 adb_port，是唯一可靠来源。

指纹差异化：
  所有实例默认是同一个品牌/机型/IMEI。同时登录多个账号时，服务端看到的
  是"N 台一模一样的设备"，很容易判定为同人多开。给每个实例下发不同的
  品牌/机型/IMEI，能把"明显同机多开"降级为"可能不同用户"。
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class MuMuError(RuntimeError):
    pass


@dataclass
class Instance:
    id: str
    muum_index: int
    enabled: bool = True
    accounts: list[str] = field(default_factory=list)
    # 运行期填充
    serial: str = ""
    adb_port: int = 0
    state: str = ""


class MuMuManager:
    def __init__(self, manager_path: str, adb_path: str, timeout: int = 60):
        self.path = manager_path
        self.adb_path = adb_path
        self.timeout = timeout
        self.log = logging.getLogger("mumu")

    def _run(self, args: list[str], timeout: int | None = None) -> str:
        cmd = [self.path, *args]
        try:
            r = subprocess.run(
                cmd, capture_output=True, timeout=timeout or self.timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise MuMuError(f"MuMuManager 超时: {' '.join(args)}") from exc
        out = (r.stdout or b"").decode("utf-8", "ignore").strip()
        err = (r.stderr or b"").decode("utf-8", "ignore").strip()
        if r.returncode != 0 and not out:
            raise MuMuError(f"MuMuManager 失败({r.returncode}): {' '.join(args)} {err}")
        return out

    # ---------- 发现 ----------

    def info_all(self) -> dict[int, dict]:
        raw = self._run(["info", "-v", "all"])
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MuMuError(f"无法解析 MuMuManager info 输出: {raw[:200]}") from exc
        out: dict[int, dict] = {}
        for k, v in data.items():
            try:
                out[int(k)] = v
            except (TypeError, ValueError):
                continue
        return out

    def port_of(self, index: int) -> int:
        info = self.info_all()
        item = info.get(index)
        if not item:
            raise MuMuError(f"MuMu 实例 {index} 不存在（当前: {sorted(info)}）")
        port = int(item.get("adb_port") or 0)
        if port <= 0:
            raise MuMuError(f"MuMu 实例 {index} 没有 adb 端口信息: {item}")
        return port

    def serial_of(self, index: int) -> str:
        return f"127.0.0.1:{self.port_of(index)}"

    def is_running(self, index: int) -> bool:
        item = self.info_all().get(index) or {}
        return bool(item.get("is_process_started")) and item.get("player_state") in (
            "start_finished", "starting", "start"
        )

    # ---------- 启动 / 关闭 ----------

    def launch(self, index: int, wait: float = 90.0) -> None:
        """启动实例并等到 adb 可用。"""
        import time

        if not self.is_running(index):
            self.log.info("启动 MuMu 实例 %d", index)
            self._run(["control", "-v", str(index), "launch"], timeout=120)
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                port = self.port_of(index)
                self._adb_connect(port)
                if self._adb_online(port):
                    self.log.info("实例 %d 已就绪: 127.0.0.1:%d", index, port)
                    return
            except MuMuError:
                pass
            time.sleep(3)
        raise MuMuError(f"实例 {index} 在 {wait:.0f}s 内未就绪")

    def shutdown(self, index: int) -> None:
        self.log.info("关闭 MuMu 实例 %d", index)
        self._run(["control", "-v", str(index), "shutdown"], timeout=120)

    # ---------- adb 辅助 ----------

    def _adb_connect(self, port: int) -> None:
        subprocess.run(
            [self.adb_path, "connect", f"127.0.0.1:{port}"],
            capture_output=True, timeout=30, check=False,
        )

    def _adb_online(self, port: int) -> bool:
        r = subprocess.run(
            [self.adb_path, "-s", f"127.0.0.1:{port}", "get-state"],
            capture_output=True, timeout=20, check=False,
        )
        return r.stdout.decode("utf-8", "ignore").strip() == "device"

    def launch_package(self, serial: str, package: str) -> None:
        """拉起游戏（等价于点桌面图标）。"""
        subprocess.run(
            [self.adb_path, "-s", serial, "shell", "monkey", "-p", package,
             "-c", "android.intent.category.LAUNCHER", "1"],
            capture_output=True, timeout=40, check=False,
        )

    # ---------- 配置下发 ----------

    def set_setting(self, index: int, values: dict[str, str]) -> None:
        """逐项下发实例设置（分辨率/DPI/性能/指纹等）。"""
        for key, val in values.items():
            self._run(["setting", "-v", str(index), "-k", key, "-val", str(val)])
            self.log.debug("实例 %d 设置 %s=%s", index, key, val)

    def apply_profile(self, index: int, cpu: int, mem_gb: float, fps: int) -> None:
        """多开资源配额。默认实例是 4 核 / 4GB / 60fps，多开时必须下调。"""
        self.set_setting(index, {
            "performance_mode": "custom",
            "performance_cpu.custom": str(cpu),
            "performance_mem.custom": f"{mem_gb:.6f}",
            "max_frame_rate": str(fps),
        })

    def apply_screen(self, index: int, width: int, height: int, dpi: int) -> None:
        """统一分辨率/DPI——这是所有坐标与模板的基准，任何实例都不能例外。"""
        self.set_setting(index, {
            "resolution_mode": "custom",
            "resolution_width.custom": f"{width:.6f}",
            "resolution_height.custom": f"{height:.6f}",
            "resolution_dpi.custom": f"{dpi:.6f}",
        })

    def apply_fingerprint(self, index: int, brand: str, model: str, imei: str) -> None:
        self.set_setting(index, {
            "phone_brand": brand,
            "phone_model": model,
            "phone_imei": imei,
        })


def load_instances(cfg: dict) -> list[Instance]:
    """把 config.instances 解析成 Instance 列表（端口在 connect 时再发现）。"""
    out: list[Instance] = []
    for i, item in enumerate(cfg.get("instances") or []):
        if not isinstance(item, dict):
            continue
        out.append(Instance(
            id=str(item.get("id") or f"inst{i}"),
            muum_index=int(item.get("muum_index", i)),
            enabled=bool(item.get("enabled", True)),
            accounts=[str(a) for a in (item.get("accounts") or [])],
        ))
    if not out:
        # 没配 instances 时退化为单实例（兼容老用法）
        dev = cfg["device"]
        port = str(dev["serial"]).split(":")[-1]
        out.append(Instance(id="inst0", muum_index=-1, serial=str(dev["serial"])))
        out[-1].adb_port = int(port) if port.isdigit() else 0
    return out


def find_instance(cfg: dict, instance_id: str) -> Instance:
    for inst in load_instances(cfg):
        if inst.id == instance_id:
            return inst
    raise MuMuError(f"config.instances 里没有 id={instance_id}")
