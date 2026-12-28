#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
make_scan_sample.py — 把数字原生 PDF 降质成「扫描件」样本（纯图片 PDF）。

用途
----
1. **造办公场景集的 B 类（扫描件）样本**：手边没有真扫描件时，用它把任意
   PDF 转成无文本层的图片版。
2. **给 OCR 建立标准答案**：源 PDF 的文本层就是 ground truth，因此可以
   精确测量 OCR 的字符准确率——真扫描件做不到这一点（没人手打标准答案）。

为什么要有「真实退化」档
------------------------
只用「栅格化 + JPEG 压缩」造出的样本太干净，OCR 在上面表现会虚高。
真实扫描件的难点在于**几何与光照**：纸张放歪、装订阴影、折痕、传感器噪声。
`--preset realistic / harsh` 把这些补上，用来测 OCR 的**鲁棒性**（而不是最好情况）。

退化手段
--------
  --dpi        栅格化分辨率（扫描仪上限，细节在此丢失）
  --skew       倾斜角度（纸张放歪 / 手机没拿正）
  --shadow     光照不均强度（扫描仪边缘暗角 / 手机阴影）
  --binding    装订侧暗带宽度（占总宽比例，模拟书脊/装订线）
  --fold       折痕条数（对折过的纸）
  --noise      传感器噪声幅度
  --quality    JPEG 质量（扫描件普遍以 JPEG 存储）
  --rounds     JPEG 压缩轮数（模拟「扫描→再转存」的累积损耗）
  --stamp      盖几枚红色公章（压在文字上 → OCR 掉字，中文办公文档最典型失败源）
  --showthrough 背面透印强度（薄纸透光 → 混入镜像幽灵文字）

用法
----
  python make_scan_sample.py --pdf 原件.pdf --out 扫描件.pdf
  python make_scan_sample.py --pdf x.pdf --out x_scan.pdf --preset realistic
  python make_scan_sample.py --pdf x.pdf --out x_scan.pdf --preset harsh --dpi 150
  python make_scan_sample.py --pdf x.pdf --out x_scan.pdf --preset office    # 带章
  python make_scan_sample.py --pdf x.pdf --out x.pdf --stamp 2 --stamp-text 财务专用章
"""

from __future__ import annotations

import argparse
import os
import sys

import _mupdf_quiet  # noqa: F401  保持 stdout 干净

# 预设：覆盖「干净 / 像真扫描件 / 恶劣 / 办公盖章件」四档
PRESETS = {
    "clean":     dict(skew=0.0, shadow=0.0,  binding=0.0,   fold=0, noise=0,
                      quality=55, dpi=200, stamp=0, showthrough=0.0),
    "realistic": dict(skew=1.2, shadow=0.28, binding=0.025, fold=1, noise=4,
                      quality=55, dpi=200, stamp=0, showthrough=0.0),
    "harsh":     dict(skew=2.5, shadow=0.45, binding=0.05,  fold=2, noise=9,
                      quality=35, dpi=150, stamp=0, showthrough=0.0),
    # 办公盖章件：真实退化 + 红章遮挡 + 背面透印
    # 印章遮挡与透印是中文办公文档最典型、也最容易让 OCR 崩掉的两样，
    # 合成样本若缺了它们，测出来的准确率会明显偏乐观。
    "office":    dict(skew=1.2, shadow=0.28, binding=0.025, fold=1, noise=4,
                      quality=55, dpi=200, stamp=1, showthrough=0.07),
}


def _find_cjk_font(size: int):
    """找一个可用的中文字体（印章文字用）。找不到就退回 PIL 默认字体。"""
    from PIL import ImageFont

    for p in (r"C:\Windows\Fonts\simhei.ttf",
              r"C:\Windows\Fonts\msyh.ttc",
              r"C:\Windows\Fonts\simsun.ttc",
              r"C:\Windows\Fonts\Deng.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _star(draw, cx: float, cy: float, r: float, fill, width: int = 0):
    """五角星（印章中心）。"""
    import math

    pts = []
    for i in range(10):
        ang = -math.pi / 2 + i * math.pi / 5
        rad = r if i % 2 == 0 else r * 0.382
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(pts, fill=fill)


def _seal(img, count: int = 1, radius_frac: float = 0.15,
          alpha: float = 0.72, text: str = "", seed: int = 0):
    """
    盖红色公章：双圈 + 五角星 + 中间两行文字，按 alpha 半透明叠加。

    为什么要造印章：印章是中文办公文档最典型、也最容易让 OCR 崩掉的东西——
    红色笔画压在文字上会改变字形轮廓，二值化时底下的字可能整段丢失。
    合成样本若没有印章，测出来的准确率会明显偏乐观。
    """
    if count <= 0:
        return img
    import random
    from PIL import Image, ImageDraw

    w, h = img.size
    rnd = random.Random(seed)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    red = (196, 30, 30, int(255 * alpha))

    for i in range(count):
        r = int(min(w, h) * radius_frac * (0.9 + 0.2 * rnd.random()))
        # 常见落章位置：右下角（合同）、中部（骑缝），随机取一个
        if i % 2 == 0:
            cx = int(w * (0.72 + 0.10 * rnd.random()))
            cy = int(h * (0.82 + 0.08 * rnd.random()))
        else:
            cx = int(w * (0.30 + 0.40 * rnd.random()))
            cy = int(h * (0.35 + 0.30 * rnd.random()))
        lw = max(2, r // 22)

        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=red, width=lw)
        r2 = int(r * 0.86)
        d.ellipse([cx - r2, cy - r2, cx + r2, cy + r2], outline=red, width=max(1, lw // 2))
        _star(d, cx, cy - int(r * 0.22), r * 0.26, red)

        # 中间文字（两行），字体大小随章半径缩放
        body = text or "合同专用章"
        fs = max(10, int(r * 0.30))
        font = _find_cjk_font(fs)
        line1, line2 = body[:4], body[4:8]
        for k, s in enumerate([line1, line2]):
            if not s:
                continue
            bb = d.textbbox((0, 0), s, font=font)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            d.text((cx - tw / 2, cy + int(r * 0.30) + k * int(fs * 1.15)),
                   s, font=font, fill=red)

    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


def _showthrough(img, strength: float = 0.07, seed: int = 0):
    """
    背面透印：把当前页上下镜像后以低不透明度叠回，模拟纸张透光。

    真实薄纸扫描件普遍有透印，它会在正文里混入**镜像的、淡的**另一面文字，
    是 OCR 产生「幽灵字符」的常见来源。合成件若不含它，就测不出这类失败。
    """
    if strength <= 0:
        return img
    from PIL import Image

    ghost = img.transpose(Image.FLIP_TOP_BOTTOM)
    return Image.blend(img, ghost, strength)


# ---------------------------------------------------------------- 退化算子

def _skew(img, degrees: float, bg: int = 255):
    """旋转（不扩画布，边角被裁掉——真实扫描就是这样）。"""
    if abs(degrees) < 0.01:
        return img
    from PIL import Image
    return img.rotate(degrees, resample=Image.BICUBIC, expand=False, fillcolor=bg)


def _shadow(img, strength: float):
    """
    光照不均：沿对角方向乘一个线性渐变。
    真实扫描/拍照几乎不可能是均匀光照，这是 OCR 失分的主因之一。
    """
    if strength <= 0:
        return img
    import numpy as np
    from PIL import Image

    a = np.asarray(img).astype(np.float32)
    h, w = a.shape[:2]
    gx = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    gy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    g = (gx + gy) / 2.0                 # 对角渐变，归一化到 [1-strength, 1]
    g = 1.0 - strength * g
    if a.ndim == 3:
        g = g[:, :, None]
    return Image.fromarray(np.clip(a * g, 0, 255).astype(np.uint8))


def _binding(img, frac: float, darkness: float = 0.55):
    """装订侧暗带（左侧），模拟书脊/装订线压出来的阴影。"""
    if frac <= 0:
        return img
    import numpy as np
    from PIL import Image

    a = np.asarray(img).astype(np.float32)
    h, w = a.shape[:2]
    band = max(1, int(w * frac))
    ramp = np.linspace(darkness, 1.0, band, dtype=np.float32)[None, :]
    g = np.ones((h, w), dtype=np.float32)
    g[:, :band] = ramp
    if a.ndim == 3:
        g = g[:, :, None]
    return Image.fromarray(np.clip(a * g, 0, 255).astype(np.uint8))


def _fold(img, count: int, darkness: float = 0.82):
    """折痕：横向细暗线，模拟对折过的纸。"""
    if count <= 0:
        return img
    import numpy as np
    from PIL import Image

    a = np.asarray(img).astype(np.float32)
    h, w = a.shape[:2]
    for k in range(1, count + 1):
        y = int(h * k / (count + 1))
        for dy, factor in ((-1, darkness), (0, darkness * 0.92), (1, darkness)):
            yy = y + dy
            if 0 <= yy < h:
                a[yy, :] = a[yy, :] * factor
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def _noise(img, sigma: float, seed: int = 0):
    """传感器噪声（高斯）。"""
    if sigma <= 0:
        return img
    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(seed)
    a = np.asarray(img).astype(np.float32)
    n = rng.normal(0.0, sigma, a.shape)
    return Image.fromarray(np.clip(a + n, 0, 255).astype(np.uint8))


def _jpeg_bytes(img, quality: int, rounds: int = 1) -> bytes:
    """JPEG 编码；rounds>1 时反复解码再编码，累积压缩损失。"""
    import io as _io
    from PIL import Image

    buf = _io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    data = buf.getvalue()
    for _ in range(max(0, rounds - 1)):
        img2 = Image.open(_io.BytesIO(data)).convert("RGB")
        buf = _io.BytesIO()
        img2.save(buf, format="JPEG", quality=quality)
        data = buf.getvalue()
    return data


# ---------------------------------------------------------------- 主流程

def degrade(src: str, out: str, dpi: int = 200, quality: int = 55, rounds: int = 1,
            skew: float = 0.0, shadow: float = 0.0, binding: float = 0.0,
            fold: int = 0, noise: float = 0.0, stamp: int = 0,
            showthrough: float = 0.0, stamp_text: str = "", seed: int = 0) -> dict:
    """返回统计信息；产物为纯图片 PDF（无文本层）。"""
    import fitz
    from PIL import Image

    src_doc = fitz.open(src)
    dst = fitz.open()
    try:
        zoom = dpi / 72.0
        n = 0
        for page in src_doc:
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

            # 顺序有讲究：先纸面几何/光照，再纸张透印，最后才盖印章
            # （印章是「后盖上去的」，必须压在透印与文字之上）
            img = _skew(img, skew)
            img = _shadow(img, shadow)
            img = _binding(img, binding)
            img = _fold(img, fold)
            img = _noise(img, noise, seed + n)
            img = _showthrough(img, showthrough, seed + n)
            img = _seal(img, stamp, text=stamp_text, seed=seed + n)
            jpg = _jpeg_bytes(img, quality, rounds)

            new_page = dst.new_page(width=page.rect.width, height=page.rect.height)
            new_page.insert_image(new_page.rect, stream=jpg)
            n += 1
        dst.save(out, deflate=True, garbage=3)
        return {"src": src, "out": out, "pages": n, "dpi": dpi, "quality": quality,
                "rounds": rounds, "skew": skew, "shadow": shadow,
                "binding": binding, "fold": fold, "noise": noise,
                "stamp": stamp, "showthrough": showthrough}
    finally:
        src_doc.close()
        dst.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="把 PDF 降质成扫描件样本（纯图片，无文本层）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="预设：\n" + "\n".join(f"  {k:10s} {v}" for k, v in PRESETS.items()))
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="clean",
                    help="退化档位预设，默认 clean；单独参数可覆盖预设")
    ap.add_argument("--dpi", type=int, default=None)
    ap.add_argument("--quality", type=int, default=None, help="JPEG 质量")
    ap.add_argument("--rounds", type=int, default=1, help="JPEG 压缩轮数")
    ap.add_argument("--skew", type=float, default=None, help="倾斜角度（度）")
    ap.add_argument("--shadow", type=float, default=None, help="光照不均强度 0~1")
    ap.add_argument("--binding", type=float, default=None, help="装订暗带宽度占比 0~0.1")
    ap.add_argument("--fold", type=int, default=None, help="折痕条数")
    ap.add_argument("--noise", type=float, default=None, help="噪声幅度（灰度级）")
    ap.add_argument("--stamp", type=int, default=None,
                    help="盖几枚红色公章（0=不盖）。印章压在文字上会让 OCR 掉字，"
                         "是中文办公文档最典型的失败来源")
    ap.add_argument("--stamp-text", default="", help="章面文字，默认「合同专用章」")
    ap.add_argument("--showthrough", type=float, default=None,
                    help="背面透印强度 0~0.2（模拟薄纸透光，会混入镜像幽灵文字）")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)

    cfg = dict(PRESETS[args.preset])
    for k in ("dpi", "quality", "skew", "shadow", "binding", "fold", "noise",
              "stamp", "showthrough"):
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v

    if not os.path.exists(args.pdf):
        print(f"[错误] 文件不存在: {args.pdf}", file=sys.stderr)
        return 2
    try:
        r = degrade(args.pdf, args.out, rounds=args.rounds,
                    stamp_text=args.stamp_text, seed=args.seed, **cfg)
    except Exception as e:
        print(f"[错误] {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    print(f"{os.path.basename(r['src'])} -> {os.path.basename(r['out'])}  "
          f"[{args.preset}]  {r['pages']} 页  {r['dpi']}dpi  q={r['quality']}  "
          f"skew={r['skew']}°  shadow={r['shadow']}  binding={r['binding']}  "
          f"fold={r['fold']}  noise={r['noise']}  "
          f"stamp={r['stamp']}  showthrough={r['showthrough']}")

    # 自检：产物必须真的没有文本层，否则不算扫描件样本
    import fitz
    d = fitz.open(r["out"])
    chars = sum(len(p.get_text() or "") for p in d)
    d.close()
    if chars:
        print(f"  ⚠ 警告：产物仍有 {chars} 个字符的文本层，不是纯扫描件样本",
              file=sys.stderr)
        return 1
    print("  ✓ 已确认无文本层（纯图片）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
