"""ID 数字识别：读 MuMu 个人中心里的账号 ID（如 30790421）。

用途：切号前判断"当前登录的是哪个号"。命中目标号就跳过切号，省 1.5 分钟。

为什么不用等宽切格：
  实测游戏 ID 是比例字体——'1' 墨迹只有 4px 宽，'0' 有 10~11px。
  按固定宽度切格，第 5 位之后会整体错位，越往后越错。
  所以改成"每个数字模板按自己的宽度滑动搜索"，再按 x 排序拼接，天然适配变宽字形。

安全原则：
  识别不确定就返回 None，调用方降级为"强制切号"。
  宁可多切一次号，也绝不猜——猜错会跑在错误的账号上。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .image import Image, load_png

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


# ID 数字区域（1600x900 实测）：字形墨迹在 y 83~98，四周留边
ID_BOX = (190, 76, 480, 106)
GLYPH_TOP = 82      # 采集模板时的统一纵向裁切范围
GLYPH_BOTTOM = 100


class DigitRead:
    """识别结果。"""

    __slots__ = ("text", "scores")

    def __init__(self, text: str, scores: list[float]):
        self.text = text
        self.scores = scores

    @property
    def confidence(self) -> float:
        return min(self.scores) if self.scores else 0.0

    def __repr__(self) -> str:
        return f"DigitRead({self.text!r}, min={self.confidence:.3f})"


class DigitReader:
    def __init__(
        self,
        templates_dir: Path,
        search_box: tuple[int, int, int, int] = ID_BOX,
        threshold: float = 0.72,
        min_digits: int = 6,
        max_digits: int = 10,
    ):
        if np is None:
            raise RuntimeError("ID 数字识别需要 numpy：pip install numpy")
        self.dir = Path(templates_dir)
        self.search_box = search_box
        self.threshold = float(threshold)
        self.min_digits = int(min_digits)
        self.max_digits = int(max_digits)
        self.log = logging.getLogger("digitocr")
        self.templates: dict[str, "np.ndarray"] = {}
        self._load()

    # ---------- 模板 ----------

    @staticmethod
    def _gray_array(img: Image) -> "np.ndarray":
        """转灰度数组。单通道 PNG 直接读，避免 grayscale() 只认 3 通道。"""
        g = img if img.channels == 1 else img.grayscale()
        return np.frombuffer(g.pixels, dtype=np.uint8).reshape(g.height, g.width)

    def _load(self) -> None:
        for d in "0123456789":
            p = self.dir / f"{d}.png"
            if not p.exists():
                raise FileNotFoundError(f"缺少数字模板: {p}（先跑 tools/build_digit_templates.py）")
            arr = self._gray_array(load_png(p))
            self.templates[d] = arr.astype(np.float32)

    # ---------- 识别 ----------

    def _patch(self, img: Image) -> "np.ndarray":
        """只把 ID 那一小块转灰度（numpy 版）。

        不能用 Image.grayscale()：它是逐像素的 Python 循环，全屏 144 万像素要 500ms，
        而这里需要的是 290x30 的小区域。
        """
        x0, y0, x1, y1 = self.search_box
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(img.width, x1), min(img.height, y1)
        c = img.channels
        full = np.frombuffer(img.pixels, dtype=np.uint8).reshape(img.height, img.width, c)
        sub = full[y0:y1, x0:x1].astype(np.int32)   # int32：加权和最大 255000，uint16 会溢出
        if c == 1:
            gray = sub[..., 0]
        else:
            gray = (sub[..., 0] * 299 + sub[..., 1] * 587 + sub[..., 2] * 114) // 1000
        return gray.astype(np.float32)

    def _score_map(self, patch: "np.ndarray", tpl: "np.ndarray") -> tuple["np.ndarray", list[int]]:
        """归一化互相关得分图，形状 (纵向候选数, 横向位置数)。

        只扫基线附近 ±1px 的 3 个纵向位置：ID 行的 y 是固定的，
        全高度扫描纯属浪费（实测能把单次识别从 650ms 压到 ~10ms）。
        """
        th, tw = tpl.shape
        ph, pw = patch.shape
        nx = pw - tw + 1
        if nx <= 0 or th > ph:
            return np.empty((0, 0), dtype=np.float32), []

        # 模板顶部 = 墨迹顶 -1px 边；纵向只容 1px 偏差
        base = GLYPH_TOP - 1 - self.search_box[1]
        ys = [y for y in (base - 1, base, base + 1) if 0 <= y <= ph - th]
        if not ys:
            return np.empty((0, 0), dtype=np.float32), []

        t_flat = tpl.ravel().astype(np.float32)
        n = float(t_flat.size)
        t_sum = float(t_flat.sum())
        t_c = t_flat - t_sum / n
        t_norm = float(np.sqrt((t_c * t_c).sum())) or 1e-6

        from numpy.lib.stride_tricks import sliding_window_view

        out = np.empty((len(ys), nx), dtype=np.float32)
        for i, y in enumerate(ys):
            win = sliding_window_view(patch[y: y + th], tw, axis=1)   # (th, nx, tw)
            win = win.transpose(1, 0, 2).reshape(nx, th * tw)
            wsum = win.sum(axis=1)
            wsq = (win * win).sum(axis=1)
            num = win @ t_c
            den = np.sqrt(np.maximum(wsq - wsum * wsum / n, 0.0)) * t_norm
            out[i] = num / np.maximum(den, 1e-6)
        return out, ys

    def read(self, img: Image) -> DigitRead | None:
        """返回识别结果；不确定返回 None（调用方据此强制切号）。"""
        patch = self._patch(img)
        candidates: list[tuple[int, int, str, float]] = []   # (x中心, y中心, 数字, 分数)

        for digit, tpl in self.templates.items():
            th, tw = tpl.shape
            score, ys = self._score_map(patch, tpl)
            if score.size == 0:
                continue
            work = score.copy()
            # 同一数字可能在一串里重复出现（如 30790421 里 0 出现两次），逐个非极大抑制
            for _ in range(3):
                idx = int(np.argmax(work))
                best = float(work.flat[idx])
                if best < self.threshold:
                    break
                yi, xi = divmod(idx, work.shape[1])
                candidates.append((xi + tw // 2, ys[yi] + th // 2, digit, best))
                work[max(0, yi - 1): yi + 2, max(0, xi - 1): xi + tw] = -1.0

        if not candidates:
            return None

        # 同一横坐标上不同数字撞车时，保留分数高的（例如 0 和 8 都可能命中）
        candidates.sort(key=lambda c: c[3], reverse=True)
        kept: list[tuple[int, int, str, float]] = []
        for cx, cy, d, s in candidates:
            if any(abs(cx - kx) <= 3 for kx, _, _, _ in kept):
                continue
            kept.append((cx, cy, d, s))

        # 数字必须落在同一条基线上，否则是别的 UI 元素误命中
        if not kept:
            return None
        ys = sorted(k[1] for k in kept)
        base = ys[len(ys) // 2]
        kept = [k for k in kept if abs(k[1] - base) <= 4]
        if not kept:
            return None

        kept.sort(key=lambda k: k[0])
        # 相邻数字间距过大说明中间漏识别了，整串不可信
        for a, b in zip(kept, kept[1:]):
            if b[0] - a[0] > 26 or b[0] - a[0] < 4:
                return None

        if not (self.min_digits <= len(kept) <= self.max_digits):
            return None

        text = "".join(k[2] for k in kept)
        scores = [k[3] for k in kept]
        self.log.debug("ID 识别: %s 分数=%s", text, [round(s, 3) for s in scores])
        return DigitRead(text, scores)

    def verify(self, img: Image, expected: str) -> bool:
        """当前登录号是否等于 expected。任何不确定都返回 False。"""
        res = self.read(img)
        if res is None:
            return False
        ok = res.text == str(expected)
        if not ok:
            self.log.debug("ID 不匹配: 读到 %s，期望 %s", res.text, expected)
        return ok
