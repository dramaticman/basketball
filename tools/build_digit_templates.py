"""生成 ID 数字模板（templates/digits/0.png … 9.png）。

原理：
  游戏 ID 用的是固定字体，同一个数字的字形像素恒定。所以每个数字只需一张样本，
  之后靠滑动匹配识别任意账号的 ID，新增账号零采集。

输入：若干"个人中心 ID 可见"的原生 1600x900 截图 + 该截图里显示的 ID 字符串。
  多个账号的截图合起来覆盖 0-9 即可（例如 acc07=30790421、acc08=7187965 正好覆盖全部）。

用法：
  python tools/build_digit_templates.py \
      --shot logs/capture/acc07_panel.png:30790421 \
      --shot logs/capture/panel.png:7187965

切分方式：按列投影找墨迹块，块数必须等于 ID 位数；不等就报错，绝不硬切。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np  # noqa: E402

from core.digitocr import GLYPH_BOTTOM, GLYPH_TOP, ID_BOX  # noqa: E402
from core.image import Image, load_png, save_png  # noqa: E402

INK_THRESHOLD = 200     # 数字是白色，背景是深色面板，200 能干净分离
MIN_GAP = 1             # 间隔 <=1px 视为同一字形内部空隙，不切


def segment_glyphs(path: Path, id_text: str) -> list[tuple[int, int]]:
    """返回每个字形的 (x0, x1) 闭区间。"""
    img = load_png(path).grayscale()
    arr = np.frombuffer(img.pixels, dtype=np.uint8).reshape(img.height, img.width)

    x0, _, x1, y1 = ID_BOX
    top, bottom = GLYPH_TOP, GLYPH_BOTTOM
    sub = arr[top:bottom, x0:x1] > INK_THRESHOLD

    cols = sub.any(axis=0)
    runs: list[list[int]] = []
    start = None
    for i, ink in enumerate(cols):
        if ink and start is None:
            start = i
        elif not ink and start is not None:
            runs.append([start, i - 1])
            start = None
    if start is not None:
        runs.append([start, len(cols) - 1])

    # 合并被 1px 空隙拆开的字形（抗锯齿造成）
    merged: list[list[int]] = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= MIN_GAP:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    # 去掉噪声（宽度 <2 的零星墨点）
    merged = [r for r in merged if r[1] - r[0] + 1 >= 2]

    if len(merged) != len(id_text):
        raise SystemExit(
            f"{path.name}: 切出 {len(merged)} 个字形，但 ID {id_text} 有 {len(id_text)} 位\n"
            f"  块位置: {[(x0 + a, x0 + b) for a, b in merged]}\n"
            f"  检查截图是否是原生 1600x900、ID 是否完整可见"
        )
    return [(x0 + a, x0 + b) for a, b in merged]


def main() -> int:
    ap = argparse.ArgumentParser(description="从截图生成 0-9 数字模板")
    ap.add_argument("--shot", action="append", required=True,
                    metavar="PATH:ID", help="截图路径:该图显示的ID，可重复")
    ap.add_argument("--out", default=str(BASE / "templates" / "digits"))
    args = ap.parse_args()

    samples: dict[str, list[Image]] = {d: [] for d in "0123456789"}
    for spec in args.shot:
        if ":" not in spec:
            raise SystemExit(f"--shot 需要 PATH:ID 格式，收到 {spec!r}")
        # Windows 盘符里有冒号，按最后一个冒号切
        path_str, id_text = spec.rsplit(":", 1)
        path = Path(path_str)
        if not path.exists():
            raise SystemExit(f"截图不存在: {path}")
        spans = segment_glyphs(path, id_text)
        img = load_png(path)
        for ch, (gx0, gx1) in zip(id_text, spans):
            # 左右各留 1px 边，纵向统一取 GLYPH_TOP..GLYPH_BOTTOM，保证所有模板同高同基线
            glyph = img.crop(gx0 - 1, GLYPH_TOP, gx1 + 2, GLYPH_BOTTOM)
            samples[ch].append(glyph)
            print(f"  {path.name}: '{ch}' @ x={gx0}..{gx1} 尺寸 {glyph.width}x{glyph.height}")

    missing = [d for d, v in samples.items() if not v]
    if missing:
        raise SystemExit(f"缺少数字样本: {' '.join(missing)}，再补一张包含这些数字的截图")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for d, imgs in samples.items():
        first = imgs[0]
        if len(imgs) > 1:
            same = all(i.width == first.width and i.height == first.height for i in imgs)
            if same:
                arrs = [np.frombuffer(i.grayscale().pixels, dtype=np.uint8) for i in imgs]
                merged = np.median(np.stack(arrs), axis=0).astype(np.uint8)
                img = Image(first.width, first.height, 1, merged.tobytes())
            else:
                # 尺寸不一致说明字体或截图有问题，取第一张并告警
                print(f"  [警告] 数字 {d} 的 {len(imgs)} 个样本尺寸不一致，取第一张")
                img = first.grayscale()
        else:
            img = first.grayscale()
        save_png(img, out_dir / f"{d}.png")
        print(f"  写入 {d}.png  {img.width}x{img.height}  样本数={len(imgs)}")

    print(f"\n模板已生成: {out_dir}（10 个文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
