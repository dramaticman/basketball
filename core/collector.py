"""未知/异常画面采集（复盘补素材）。

按【账号】维度隔离：logs/unknown/<账号>/<日期>/
每次采集同时写一张截图和一条 index.jsonl，方便批量筛。

触发场景（由 engine 调用）：
  unknown_popup  未登记的陌生弹窗
  task_failed    任务步骤失败
  low_score      信号分数"擦线"（0.60 ~ 阈值之间），最值得复盘

去重：同 任务/步骤/原因/信号 且画面感知哈希相近、10 分钟内只存一张，
避免一次卡死存 8 张一模一样的图。
清理：默认保留 7 天。
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import date, timedelta
from pathlib import Path

from .image import Image


class Collector:
    def __init__(self, root: Path, account: str, keep_days: int = 7, low_score: float = 0.6):
        self.root = root
        self.account = account
        self.keep_days = keep_days
        self.low_score = low_score
        self._seen: dict[str, tuple[int, float]] = {}

    # ---------- 工具 ----------
    def _day_dir(self) -> Path:
        d = self.root / self.account / date.today().isoformat()
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _phash(img: Image, size: int = 8) -> int:
        """8x8 灰度均值哈希，用于近似画面去重。"""
        vals = []
        for by in range(size):
            y = int((by + 0.5) * img.height / size)
            for bx in range(size):
                x = int((bx + 0.5) * img.width / size)
                i = (y * img.width + x) * img.channels
                r, g, b = img.pixels[i], img.pixels[i + 1], img.pixels[i + 2]
                vals.append((r * 299 + g * 587 + b * 114) // 1000)
        avg = sum(vals) / len(vals)
        bits = 0
        for v in vals:
            bits = (bits << 1) | (1 if v >= avg else 0)
        return bits

    def cleanup(self) -> int:
        """删除超过 keep_days 的日期目录，返回删除数量。"""
        base = self.root / self.account
        if not base.exists():
            return 0
        cutoff = date.today() - timedelta(days=self.keep_days)
        removed = 0
        for p in base.iterdir():
            if not p.is_dir():
                continue
            try:
                if date.fromisoformat(p.name) < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
            except ValueError:
                continue
        return removed

    # ---------- 采集 ----------
    def capture(
        self,
        img: Image,
        png_bytes: bytes | None = None,
        *,
        reason: str,
        task: str = "",
        step: str = "",
        signal: str = "",
        score: float | None = None,
        threshold: float | None = None,
    ) -> Path | None:
        """保存一张截图 + 一条索引。重复画面返回 None。"""
        key = f"{task}|{step}|{reason}|{signal}"
        h = self._phash(img)
        now = time.time()
        prev = self._seen.get(key)
        if prev:
            ph, ts = prev
            if bin(ph ^ h).count("1") <= 6 and now - ts < 600:
                return None
        self._seen[key] = (h, now)

        if png_bytes is None and img is None:
            return None

        try:
            d = self._day_dir()
            fname = f"{int(now)}_{task or 'NA'}_s{step or 'NA'}_{reason}.png"
            if png_bytes is not None:
                (d / fname).write_bytes(png_bytes)
            else:
                # raw 截图路径下没有 PNG 原文，就地编码（复盘场景少，编码开销可接受）
                from .image import save_png

                save_png(img, d / fname)
            rec = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "account": self.account,
                "task": task,
                "step": step,
                "reason": reason,
                "signal": signal,
                "score": round(score, 3) if score is not None else None,
                "threshold": threshold,
                "shot": fname,
            }
            with (d / "index.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return d / fname
        except Exception:  # noqa: BLE001 采集失败不能影响主流程
            return None
