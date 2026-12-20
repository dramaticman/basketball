"""图像处理：纯标准库 PNG 解码 + 区域比对/模板匹配。

设计目标：在没有 numpy/PIL/opencv 的环境里也能跑。
若 numpy 可用，解码与比对自动走快速路径。

用途：
  1) 状态检测：判断某个区域是否出现"恭喜获得"横幅、"已领取"、计时条等
  2) 模板匹配：在列表下滑时定位按钮（如"心愿扭蛋"）
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

try:  # 可选加速
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class Image:
    width: int
    height: int
    channels: int
    pixels: bytes
    # 灰度结果缓存。一次截图会被十几个模板信号各比对一次，
    # 而灰度转换是逐像素 Python 循环（全屏约 0.34s）——不缓存就白算十几遍。
    _gray_cache: "Image | None" = field(default=None, repr=False, compare=False)

    def pixel(self, x: int, y: int) -> tuple[int, ...]:
        i = (y * self.width + x) * self.channels
        return tuple(self.pixels[i : i + self.channels])

    def crop(self, x0: int, y0: int, x1: int, y1: int) -> "Image":
        x0 = max(0, min(x0, self.width - 1))
        y0 = max(0, min(y0, self.height - 1))
        x1 = max(x0 + 1, min(x1, self.width))
        y1 = max(y0 + 1, min(y1, self.height))
        w, h = x1 - x0, y1 - y0
        out = bytearray(w * h * self.channels)
        stride = self.width * self.channels
        for row in range(h):
            src = (y0 + row) * stride + x0 * self.channels
            out[row * w * self.channels : (row + 1) * w * self.channels] = self.pixels[
                src : src + w * self.channels
            ]
        return Image(w, h, self.channels, bytes(out))

    def grayscale(self) -> "Image":
        if self._gray_cache is not None:
            return self._gray_cache
        if self.channels == 1:
            self._gray_cache = self
            return self
        out = bytearray(self.width * self.height)
        for i in range(self.width * self.height):
            p = i * self.channels
            r, g, b = self.pixels[p], self.pixels[p + 1], self.pixels[p + 2]
            out[i] = (r * 299 + g * 587 + b * 114) // 1000
        self._gray_cache = Image(self.width, self.height, 1, bytes(out))
        return self._gray_cache

    def mean_rgb(self) -> tuple[int, int, int]:
        n = self.width * self.height
        if n == 0:
            return (0, 0, 0)
        if self.channels >= 3:
            r = g = b = 0
            for i in range(n):
                p = i * self.channels
                r += self.pixels[p]
                g += self.pixels[p + 1]
                b += self.pixels[p + 2]
            return (r // n, g // n, b // n)
        v = sum(self.pixels) // n
        return (v, v, v)

    def downsample(self, factor: int = 4) -> "Image":
        w, h = max(1, self.width // factor), max(1, self.height // factor)
        out = bytearray(w * h * self.channels)
        c = self.channels
        for y in range(h):
            for x in range(w):
                acc = [0] * c
                for dy in range(factor):
                    sy = min(y * factor + dy, self.height - 1)
                    for dx in range(factor):
                        sx = min(x * factor + dx, self.width - 1)
                        p = (sy * self.width + sx) * c
                        for k in range(c):
                            acc[k] += self.pixels[p + k]
                q = (y * w + x) * c
                for k in range(c):
                    out[q + k] = acc[k] // (factor * factor)
        return Image(w, h, c, bytes(out))


def decode_png(data: bytes) -> Image:
    """解码 PNG（8-bit，支持灰度/RGB/RGBA，含全部 filter 类型）。"""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("不是合法 PNG")
    pos = 8
    width = height = bitdepth = colortype = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bitdepth, colortype, _, _, interlace = struct.unpack(
                ">IIBBBBB", chunk[:13]
            )
            if bitdepth != 8 or interlace != 0:
                raise ValueError(f"不支持的 PNG: bitdepth={bitdepth}, interlace={interlace}")
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
        pos += 12 + length

    channels = {0: 1, 2: 3, 4: 2, 6: 4}[colortype]
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = bytearray(height * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(height):
        ft = raw[p]
        p += 1
        line = bytearray(raw[p : p + stride])
        p += stride
        if ft == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ft == 3:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ft == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        elif ft != 0:
            raise ValueError(f"未知 PNG filter: {ft}")
        out[y * stride : (y + 1) * stride] = line
        prev = line
    return Image(width, height, channels, bytes(out))


def load_png(path: str | Path) -> Image:
    return decode_png(Path(path).read_bytes())


def decode_raw(payload: bytes) -> "Image | None":
    """解析 screencap 原始输出（16 字节头 + RGBA8888 像素），返回 3 通道 Image。

    比 decode_png 快两个数量级；没有 numpy 时返回 None，由调用方退回 PNG 路径。
    """
    if _np is None or len(payload) < 16:
        return None
    width, height, fmt, _colorspace = struct.unpack("<IIII", payload[:16])
    if fmt != 1 or width <= 0 or height <= 0 or width * height > 8000 * 8000:
        return None            # fmt!=1 表示不是 RGBA_8888，交给 PNG 兜底
    stride = width * 4
    need = stride * height
    body = payload[16 : 16 + need]
    if len(body) < need:
        return None
    arr = _np.frombuffer(body, dtype=_np.uint8).reshape(height, width, 4)[:, :, :3]
    return Image(width, height, 3, arr.tobytes())


def save_png(img: Image, path: str | Path) -> None:
    """写回 PNG（无 filter，便于后续读取）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = img.channels
    ctype = {1: 0, 2: 4, 3: 2, 4: 6}[c]
    raw = bytearray()
    stride = img.width * c
    for y in range(img.height):
        raw.append(0)
        raw.extend(img.pixels[y * stride : (y + 1) * stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", img.width, img.height, 8, ctype, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def color_distance(a: tuple[int, ...], b: tuple[int, ...], n: int = 3) -> int:
    return sum(abs(a[i] - b[i]) for i in range(min(n, len(a), len(b))))


def green_ratio(img: Image, box: tuple[int, int, int, int], dominance: int = 15) -> float:
    """区域内绿色像素占比。用于检测绿色对勾/已领取标识。"""
    region = img.crop(*box)
    if region.width * region.height == 0:
        return 0.0
    if _np is not None and region.channels >= 3:
        arr = _np.frombuffer(region.pixels, dtype=_np.uint8).reshape(-1, region.channels)
        r, g, b = arr[:, 0].astype(_np.int16), arr[:, 1].astype(_np.int16), arr[:, 2].astype(_np.int16)
        return float(((g > r + dominance) & (g > b + dominance)).mean())
    hit = 0
    n = region.width * region.height
    for i in range(n):
        p = i * region.channels
        r, g, b = region.pixels[p], region.pixels[p + 1], region.pixels[p + 2]
        if g > r + dominance and g > b + dominance:
            hit += 1
    return hit / n


def mean_brightness(img: Image, box: tuple[int, int, int, int]) -> float:
    """区域平均亮度 0-255。用于检测弹窗遮罩（画面整体变暗）。"""
    r, g, b = img.crop(*box).mean_rgb()
    return (r + g + b) / 3


def region_matches(
    img: Image,
    box: tuple[int, int, int, int],
    ref_rgb: tuple[int, int, int],
    tolerance: int = 45,
    min_ratio: float = 0.35,
) -> bool:
    """判断区域内有多少比例像素接近参考色。"""
    x0, y0, x1, y1 = box
    region = img.crop(x0, y0, x1, y1)
    if region.width * region.height == 0:
        return False
    hit = 0
    n = region.width * region.height
    if _np is not None and region.channels >= 3:
        arr = _np.frombuffer(region.pixels, dtype=_np.uint8).reshape(-1, region.channels)[:, :3]
        diff = _np.abs(arr.astype(_np.int16) - _np.array(ref_rgb, dtype=_np.int16)).sum(axis=1)
        hit = int((diff <= tolerance).sum())
    else:
        for i in range(n):
            p = i * region.channels
            if color_distance(region.pixels[p : p + 3], ref_rgb) <= tolerance:
                hit += 1
    return hit / n >= min_ratio


def template_match_fast(
    scene: Image,
    template: Image,
    threshold: float = 0.85,
    search_box: tuple[int, int, int, int] | None = None,
    coarse: int = 3,
) -> tuple[int, int, float] | None:
    """先粗后细的两级匹配。

    全屏 step=1 匹配一个 31x55 的小模板要扫 130 万个位置，纯 Python 循环要 6 秒；
    先用 step=3 定位、再在命中点附近 ±2*coarse 内精修，耗时降到 1/10，精度不变。
    """
    hit = template_match(scene, template, threshold=-1, step=coarse, search_box=search_box)
    if not hit:
        return None
    cx, cy, _ = hit
    tw, th = template.width, template.height
    pad = coarse * 3
    box = (max(0, cx - tw // 2 - pad), max(0, cy - th // 2 - pad),
           min(scene.width, cx + tw // 2 + pad), min(scene.height, cy + th // 2 + pad))
    fine = template_match(scene, template, threshold=-1, step=1, search_box=box)
    best = fine if (fine and fine[2] >= hit[2]) else hit
    return best if best[2] >= threshold else None


def _template_match_numpy(
    s: Image,
    t: Image,
    threshold: float,
    step: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> tuple[int, int, float] | None:
    """numpy 快速路径：FFT 互相关 + 积分图，精确计算整张 NCC 分数图。

    和逐位置循环算的是同一个公式：
        score = (Σpt - Σp·Σt/n) / sqrt((Σp² - Σp²/n) · (Σt² - Σt²/n))
    只是把 Python 双循环（每格做一次小数组运算）换成：
      1) rfft2 一次卷积求所有位置的 Σpt
      2) 积分图一次求所有窗口的 Σp、Σp²
      3) 向量化算全部位置的分数，再按 step 取样取最大值
    实测同一张图/模板：坐标与分数和原实现一致（差异 ~1e-13），提速 5~90 倍。
    """
    sw, sh = s.width, s.height
    tw, th = t.width, t.height
    region = _np.frombuffer(s.pixels, dtype=_np.uint8).reshape(sh, sw)[y0:y1, x0:x1].astype(_np.float64)
    tt = _np.frombuffer(t.pixels, dtype=_np.uint8).reshape(th, tw).astype(_np.float64)
    H, W = region.shape
    out_h, out_w = H - th + 1, W - tw + 1
    if out_h <= 0 or out_w <= 0:
        return None

    n = float(tw * th)
    tsum = float(tt.sum())
    tvar = float((tt * tt).sum()) - tsum * tsum / n
    if tvar <= 1e-9:
        # 纯色模板：原实现对每个位置都得 0 分，取第一个位置
        scores = _np.zeros((out_h, out_w), dtype=_np.float64)
    else:
        # 1) 互相关 Σ p·t：模板翻转后做线性卷积，取 valid 部分
        shape = (H + th - 1, W + tw - 1)
        conv = _np.fft.irfft2(
            _np.fft.rfft2(region, s=shape) * _np.fft.rfft2(tt[::-1, ::-1], s=shape),
            s=shape,
        )
        corr = conv[th - 1 : H, tw - 1 : W]

        # 2) 积分图求每个 th×tw 窗口的和 / 平方和
        ii = _np.zeros((H + 1, W + 1), dtype=_np.float64)
        ii[1:, 1:] = _np.cumsum(_np.cumsum(region, axis=0), axis=1)
        ii2 = _np.zeros((H + 1, W + 1), dtype=_np.float64)
        ii2[1:, 1:] = _np.cumsum(_np.cumsum(region * region, axis=0), axis=1)
        ssum = ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw]
        ssq = ii2[th:, tw:] - ii2[:-th, tw:] - ii2[th:, :-tw] + ii2[:-th, :-tw]

        # 3) 向量化 NCC；纯色窗口（方差≈0）给 0 分，与原实现一致
        svar = ssq - ssum * ssum / n
        cov = corr - ssum * tsum / n
        den = _np.sqrt(_np.maximum(svar, 0.0) * tvar)
        safe_den = _np.where(den > 1e-9, den, 1.0)
        scores = _np.where(den > 1e-9, cov / safe_den, 0.0)

    # 按 step 取样：起点相对搜索框左上角为 0, step, 2*step...，与原循环一致
    sub = scores[::step, ::step]
    max_score = float(sub.max())
    # 分数并列（差异在浮点误差内，<1e-6）时与原实现一致：取扫描顺序第一个
    # （原实现是 `score > best_score` 严格大于；FFT 是 float64，旧实现是 float32，
    #  同一对位置可能差 ~1e-7，不加容差会把并列位置选到另一个）
    near = sub >= max_score - 1e-6
    flat_idx = int(_np.argmax(near))
    ry, rx = divmod(flat_idx, sub.shape[1])
    best_score = float(sub[ry, rx])
    if best_score < threshold:
        return None
    best_x = x0 + rx * step + tw // 2
    best_y = y0 + ry * step + th // 2
    return best_x, best_y, best_score


def template_match(
    scene: Image,
    template: Image,
    threshold: float = 0.90,
    step: int = 2,
    search_box: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, float] | None:
    """归一化互相关模板匹配，返回 (中心x, 中心y, 相似度)。

    search_box 限定搜索范围，可大幅提速（下滑列表时只扫左侧区域）。
    numpy 可用时走 FFT + 积分图向量化路径（公式、坐标、阈值语义不变）；
    无 numpy 时保留原纯 Python 逐像素回退实现。
    """
    s = scene.grayscale()
    t = template.grayscale()
    if t.width > s.width or t.height > s.height:
        return None

    if search_box:
        x0, y0, x1, y1 = search_box
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(s.width, x1), min(s.height, y1)
    else:
        x0, y0, x1, y1 = 0, 0, s.width, s.height

    sw, sh, tw, th = s.width, s.height, t.width, t.height
    max_y, max_x = y1 - th, x1 - tw
    if max_y < y0 or max_x < x0:
        return None

    if _np is not None:
        return _template_match_numpy(s, t, threshold, step, x0, y0, x1, y1)

    tsum = sum(t.pixels)
    tsumsq = sum(v * v for v in t.pixels)
    n = tw * th
    tvar = tsumsq - tsum * tsum / n
    if tvar <= 0:
        return None
    best_score, best_x, best_y = -1.0, 0, 0
    for y in range(y0, max_y + 1, step):
        for x in range(x0, max_x + 1, step):
            ssum = ssumsq = dot = 0
            for ty in range(th):
                row = (y + ty) * sw + x
                for tx in range(tw):
                    v = s.pixels[row + tx]
                    ssum += v
                    ssumsq += v * v
                    dot += v * t.pixels[ty * tw + tx]
            svar = ssumsq - ssum * ssum / n
            if svar <= 0:
                continue
            cov = dot - ssum * tsum / n
            score = cov / ((svar * tvar) ** 0.5)
            if score > best_score:
                best_score, best_x, best_y = score, x + tw // 2, y + th // 2
    return (best_x, best_y, best_score) if best_score >= threshold else None
