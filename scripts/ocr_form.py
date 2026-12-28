# -*- coding: utf-8 -*-
"""
ocr_form.py — 扫描件/手机拍照的**表格表单** → 真 Word 表格（可编辑可填写）。

与 ocr_scan.py 的分工：
  ocr_scan text    纯文字重排——表单的竖排标签逐字拆行、表格结构全丢；
  ocr_scan overlay 版式 1:1 但内容不可编辑；
  ocr_form（本文件）格线检测→单元格切分→逐格放字→重建真表格——
          WPS/商业 OCR 对表单类扫描件的做法，产物是带格线的可编辑表格。

管线（每一步都是为了下一步能成立）：
  1. 找纸：最大亮色四边形 → 粗透视矫正（去掉大部分桌面/倾斜）
  2. 投影摆正：粗矫正残留 1~3° 倾斜会让整条横线的外接框过高被滤掉
     （实测 13x6 网格的根因），按行投影能量峰值再转正
  3. 去实心色块：桌面残条/阴影是大面积实心连通域，填充率高，按
     「填充率×bbox 占比」剔除（细线网络 bbox 大但填充率极低，不受误伤）
  4. 边框精矫正：纸四边形只能保粗平——残余梯形仍会拖斜横线（照片 2 实测
     4x4 网格的根因）。Hough 找长直线 → 挑构成合理矩形的四条边框 →
     按边框做第二次透视变换。表格自身边框是比纸边更准的基准。
  5. 提线：自适应二值化 + 长核形态学开运算分别提横/竖线；长核是关键——
     透印幽灵笔画不成线，天然被滤掉
  6. 网格：线段 y/x 聚类成 row/col，逐格判断分隔线是否存在（覆盖 ≥60%），
     并查集合并无分隔的相邻格 → 真实单元格（gridSpan/vMerge 语义）
  7. 放字：整页 OCR 一次，框中心落格；框内墨色明显偏浅（>中位数+25）判为
     透印幽灵字丢弃——透印比正文浅是物理事实，这是唯一不用看图的判据
  8. 出件：A4 版心，按几何比例设行高列宽，全部实线边框，格内文字垂直居中

用法：
  python ocr_form.py --pdf 表单.pdf --out 表单.docx [--dpi 200] [--engine rapidocr]
  可选 --debug-dir D:\dir  落盘矫正图/网格叠加图（调参时用）
"""
from __future__ import annotations

import argparse
import bisect
import os
import statistics
import sys

import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道


# ------------------------------------------------------------- 小工具

def _imwrite(path, img):
    """cv2.imwrite 在 Windows 上遇中文路径静默失败，改 encode+tofile。"""
    import cv2
    ext = os.path.splitext(path)[1] or ".png"
    ok, buf = cv2.imencode(ext, img)
    if not ok:
        return False
    buf.tofile(path)
    return True


def _order_quad(pts):
    """四点归一化为 [左上, 右上, 右下, 左下]——approxPolyDP/boxPoints 的点序是
    任意的，不归一化就会把整页转 90°（实测踩过：OCR 对转置图只剩 51 行）。"""
    import numpy as np
    pts = np.asarray(pts, dtype=np.float32)
    c = pts.mean(axis=0)
    pts = pts[np.argsort(np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0]))]
    pts = np.roll(pts, -int(np.argmin(pts[:, 0] + pts[:, 1])), axis=0)
    if np.linalg.norm(pts[0] - pts[3]) < np.linalg.norm(pts[0] - pts[1]):
        pts[[1, 3]] = pts[[3, 1]]
    return pts


# ------------------------------------------------------------- 1. 找纸（粗矫正）

def find_paper(img):
    """最大亮色四边形 → 透视矫正。返回 (矫正图|None, quad|None)。
    纸四边形只能保粗平：角点不准/纸出画时，残余梯形交给边框精矫正。"""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    masks = []
    _, m = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    masks.append(m)
    k = (min(img.shape[:2]) // 4) * 2 + 1
    bg = cv2.medianBlur(gray, min(k, 99))
    norm = cv2.divide(blur, bg, scale=255)
    _, m = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    masks.append(m)
    for bright in masks:
        bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE,
                                  np.ones((15, 15), np.uint8))
        cnts, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            continue
        cnt = max(cnts, key=cv2.contourArea)
        if cv2.contourArea(cnt) < 0.30 * img.shape[0] * img.shape[1]:
            continue
        peri = cv2.arcLength(cnt, True)
        quad = None
        for eps in (0.02, 0.04, 0.07):
            ap = cv2.approxPolyDP(cnt, eps * peri, True)
            if len(ap) == 4:
                quad = ap.reshape(4, 2).astype(np.float32)
                break
        if quad is None:
            quad = cv2.boxPoints(cv2.minAreaRect(cnt)).astype(np.float32)
        quad = _order_quad(quad)
        c = quad.mean(axis=0)
        quad = c + (quad - c) * 0.99   # 向内收 1%：轮廓 overshoot 会包进桌面
        w = int(round(np.linalg.norm(quad[1] - quad[0])))
        h = int(round(np.linalg.norm(quad[3] - quad[0])))
        if w < 300 or h < 300:
            continue
        dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]],
                       dtype=np.float32)
        M = cv2.getPerspectiveTransform(quad, dst)
        return cv2.warpPerspective(img, M, (w, h)), quad
    return None, None


# ------------------------------------------------------------- 2. 投影摆正

def deskew(warped):
    """透视矫正后常有 1~3° 残余倾斜。按二值图行投影的能量峰值扫角转正。"""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(warped, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, None, fx=0.25, fy=0.25)
    bin_ = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                 cv2.THRESH_BINARY_INV, 35, 18)
    best, best_score = 0.0, -1.0
    h, w = small.shape
    for ang in np.arange(-4.0, 4.01, 0.25):
        M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, 1)
        rot = cv2.warpAffine(bin_, M, (w, h), flags=cv2.INTER_NEAREST,
                             borderValue=0)
        proj = rot.sum(axis=1, dtype=np.float64)
        score = float(((proj[1:] - proj[:-1]) ** 2).sum())
        if score > best_score:
            best_score, best = score, float(ang)
    if abs(best) >= 0.125:
        M = cv2.getRotationMatrix2D((warped.shape[1] / 2, warped.shape[0] / 2),
                                    best, 1)
        warped = cv2.warpAffine(warped, M, (warped.shape[1], warped.shape[0]),
                                flags=cv2.INTER_CUBIC,
                                borderValue=(255, 255, 255))
    return warped


# ------------------------------------------------------------- 3. 去实心色块

def drop_solid_blobs(bin_img, img_area):
    """桌面残条/大面积阴影 = 厚实墨区。按「厚度」过滤而非按连通域整体删除——
    阴影带会和贴着它的表格边框线连成一个连通域，按域删会把边框一起删掉
    （实测照片 2 底边框 thus 消失）。厚=开运算 25x25 还能留下来的；细线/文字天然保留。"""
    import cv2
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25))
    thick = cv2.morphologyEx(bin_img, cv2.MORPH_OPEN, k)
    return cv2.bitwise_and(bin_img, cv2.bitwise_not(thick))


# ------------------------------------------------------------- 4. 边框精矫正

def _hough_lines(bin_img, W, H, horizontal: bool):
    import cv2
    import numpy as np
    min_len = (W // 4) if horizontal else (H // 5)
    lines = cv2.HoughLinesP(bin_img, 1, np.pi / 720, threshold=min_len // 3,
                            minLineLength=min_len, maxLineGap=40)
    if lines is None:
        return []
    out = []
    for l in lines.reshape(-1, 4):
        x1, y1, x2, y2 = map(float, l)
        ang = abs(np.degrees(np.arctan2(y2 - y1, x2 - x1)))
        ang = min(ang, 180 - ang)
        if horizontal and ang <= 10:
            out.append((x1, y1, x2, y2))
        if not horizontal and ang >= 80:
            out.append((x1, y1, x2, y2))
    return out


def _merge_collinear_hough(segs, ang_tol=2.0, rho_tol=20.0):
    """Hough 把一条断线拆成多条 → 按方向角+法向距离合并，端点取投影极值。
    近竖线的 ±90° 环绕要按同向处理（rho 取负号对齐）。"""
    import numpy as np

    def same_dir(a, b):
        d = abs(a - b)
        d = min(d, 180.0 - d)
        return d <= ang_tol, d

    groups = []
    for s in segs:
        x1, y1, x2, y2 = s
        a = np.degrees(np.arctan2(y2 - y1, x2 - x1))
        a = (a + 90) % 180 - 90                     # 归一到 [-90, 90)
        ar = np.radians(a)
        rho = -x1 * np.sin(ar) + y1 * np.cos(ar)
        for g in groups:
            ok, d = same_dir(g["a"], a)
            if ok:
                rho_ok = (abs(g["rho"] - rho) <= rho_tol
                          if d <= 90 else abs(g["rho"] + rho) <= rho_tol)
                if rho_ok:
                    g["pts"].extend([(x1, y1), (x2, y2)])
                    break
        else:
            groups.append({"a": a, "rho": rho, "pts": [(x1, y1), (x2, y2)]})
    merged = []
    for g in groups:
        ar = np.radians(g["a"])
        d = np.array([np.cos(ar), np.sin(ar)])
        pts = sorted(g["pts"], key=lambda p: p[0] * d[0] + p[1] * d[1])
        merged.append((pts[0][0], pts[0][1], pts[-1][0], pts[-1][1]))
    return merged


def _intersect(l1, l2):
    """两条直线（由两点确定）的交点；近平行返回 None。"""
    import numpy as np
    (x1, y1, x2, y2), (x3, y3, x4, y4) = l1, l2
    d = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(d) < 1e-6:
        return None
    px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / d
    py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / d
    return float(px), float(py)


def _side_coverage(segs, c1, c2):
    """一条边（角点 c1→c2）被实际墨线段支持的比例：投影区间重叠 + 垂距 ≤20px。
    角点可以在图外（照片切掉角）——只看线段对这条边的支持。"""
    import numpy as np
    c1 = np.array(c1, dtype=np.float64)
    c2 = np.array(c2, dtype=np.float64)
    d = c2 - c1
    L = float(np.hypot(*d))
    if L < 1:
        return 0.0
    u = d / L
    intervals = []
    for (x1, y1, x2, y2) in segs:
        p1 = np.array([x1, y1]) - c1
        p2 = np.array([x2, y2]) - c1
        mid = (p1 + p2) / 2
        perp = abs(float(mid[0] * u[1] - mid[1] * u[0]))
        if perp > 20:
            continue
        t1, t2 = float(np.dot(p1, u)), float(np.dot(p2, u))
        lo, hi = max(0.0, min(t1, t2)), min(L, max(t1, t2))
        if hi > lo:
            intervals.append((lo, hi))
    if not intervals:
        return 0.0
    intervals.sort()
    cov, cur_lo, cur_hi = 0.0, intervals[0][0], intervals[0][1]
    for lo, hi in intervals[1:]:
        if lo <= cur_hi:
            cur_hi = max(cur_hi, hi)
        else:
            cov += cur_hi - cur_lo
            cur_lo, cur_hi = lo, hi
    cov += cur_hi - cur_lo
    return cov / L


def rectify_to_border(warped, bin_img):
    """Hough 长直线 → 四条边框围成的最大矩形 → 第二次透视变换。
    表格自身边框是比纸边更准的基准（纸角可出画/带阴影）。
    选框=过门槛（每边墨线覆盖 ≥0.45）后取面积最大——覆盖率乘积会偏爱
    「边线又长又完整的内框」，把两侧栏切掉（照片 2 实测）。
    角点允许在图外（照片会切角）。贴图像边缘的线段是矫正残留杂条，先剔除。"""
    import cv2
    import numpy as np

    H, W = bin_img.shape
    raw_h = _merge_collinear_hough(_hough_lines(bin_img, W, H, True))
    raw_v = _merge_collinear_hough(_hough_lines(bin_img, W, H, False))

    def touching_edge(s):
        """整条线都趴在图像边缘（矫正残留杂条）才剔除；只是端点靠近边缘的
        真边框不能删——粗矫正≈全图时表格边框本来就在图像边缘 1px 处（实测）。"""
        return max(s[0], s[2]) < 8 or max(s[1], s[3]) < 8 \
            or W - min(s[0], s[2]) < 8 or H - min(s[1], s[3]) < 8

    raw_h = [s for s in raw_h if not touching_edge(s)]
    raw_v = [s for s in raw_v if not touching_edge(s)]

    def length(s):
        return float(np.hypot(s[2] - s[0], s[3] - s[1]))

    hs = [s for s in raw_h if length(s) >= W * 0.5]
    vs = [s for s in raw_v if length(s) >= H * 0.35]
    if len(hs) < 2 or len(vs) < 2:
        return None
    hs = sorted(hs, key=lambda s: (s[1] + s[3]) / 2)
    vs = sorted(vs, key=lambda s: (s[0] + s[2]) / 2)
    cands_h = list({id(s): s for s in hs[:3] + hs[-3:]}.values())
    cands_v = list({id(s): s for s in vs[:3] + vs[-3:]}.values())
    best, best_area = None, 0.0
    for top in cands_h:
        for bot in cands_h:
            tmy, bmy = (top[1] + top[3]) / 2, (bot[1] + bot[3]) / 2
            if bmy - tmy < H * 0.45:
                continue
            for left in cands_v:
                for right in cands_v:
                    lmx, rmx = (left[0] + left[2]) / 2, (right[0] + right[2]) / 2
                    if rmx - lmx < W * 0.55:
                        continue
                    corners = [_intersect(top, left), _intersect(top, right),
                               _intersect(bot, right), _intersect(bot, left)]
                    if any(c is None for c in corners):
                        continue
                    covs = [
                        _side_coverage(hs, corners[0], corners[1]),
                        _side_coverage(vs, corners[1], corners[2]),
                        _side_coverage(hs, corners[2], corners[3]),
                        _side_coverage(vs, corners[3], corners[0]),
                    ]
                    if min(covs) < 0.45:
                        continue
                    area = (bmy - tmy) * (rmx - lmx)
                    if area > best_area:
                        best_area = area
                        best = corners
    if best is None:
        return None
    q = np.array(best, dtype=np.float32)
    w = int(round(max(np.linalg.norm(q[1] - q[0]), np.linalg.norm(q[2] - q[3]))))
    h = int(round(max(np.linalg.norm(q[2] - q[1]), np.linalg.norm(q[3] - q[0]))))
    if min(w, h) < 400:
        return None
    dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]],
                   dtype=np.float32)
    M = cv2.getPerspectiveTransform(q, dst)
    # 边框矩形只负责「摆正」，不负责「裁剪」——画布扩到装下整幅粗矫正图，
    # 边框外的内容（照片切掉边框时）映射成负坐标再平移回来，一行都不丢
    H2, W2 = warped.shape[:2]
    img_corners = np.array([[[0, 0]], [[W2, 0]], [[W2, H2]], [[0, H2]]],
                           dtype=np.float32)
    mapped = cv2.perspectiveTransform(img_corners, M).reshape(-1, 2)
    minx, miny = float(mapped[:, 0].min()), float(mapped[:, 1].min())
    # 画布必须罩住「整幅粗矫正图」的映射范围，而不是只到边框矩形——
    # 边框外的内容（领导小组块被切实测）也一并不丢
    out_w = int(max(w, float(mapped[:, 0].max())) - minx) + 2
    out_h = int(max(h, float(mapped[:, 1].max())) - miny) + 2
    M[0, 2] -= minx
    M[1, 2] -= miny
    return cv2.warpPerspective(warped, M, (out_w, out_h),
                               borderValue=(255, 255, 255))


# ------------------------------------------------------------- 5-6. 提线与网格

def _binarize(gray):
    import cv2
    return cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                 cv2.THRESH_BINARY_INV, 35, 18)


def _extract_segs(bin_img, W, H):
    """长核形态学开运算提横/竖线段。返回 (h_segs, v_segs)。"""
    import cv2
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(20, W // 20), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(20, H // 45)))
    h_mask = cv2.morphologyEx(bin_img, cv2.MORPH_OPEN, hk)
    v_mask = cv2.morphologyEx(bin_img, cv2.MORPH_OPEN, vk)

    def segs_of(mask, min_len, thick_max, horizontal):
        out = []
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if horizontal:
                if w >= min_len and h <= thick_max:
                    out.append((float(x), float(x + w), float(y) + h / 2.0))
            else:
                if h >= min_len and w <= thick_max:
                    out.append((float(y), float(y + h), float(x) + w / 2.0))
        return out

    # 竖线最短长度放宽到 H//80：表头区列边界只有一格高（~100px），
    # H//45 会漏检 → 表头整片塌并（实测）。幻影由 keep_axis 判据兜底。
    h_segs = segs_of(h_mask, max(30, W // 25), max(8, H // 60), True)
    v_segs = segs_of(v_mask, max(30, H // 80), max(8, W // 120), False)
    return h_segs, v_segs


def _merge_collinear(segs, pos_tol, gap):
    """同一坐标（pos 相差 pos_tol 内）的线段按区间合并（断线 <gap 接上）。"""
    if not segs:
        return []
    segs = sorted(segs, key=lambda s: (s[2], s[0]))
    rows, cur = [], [segs[0]]
    for s in segs[1:]:
        if abs(s[2] - cur[-1][2]) <= pos_tol:
            cur.append(s)
        else:
            rows.append(cur)
            cur = [s]
    rows.append(cur)
    out = []
    for row in rows:
        pos = sum(s[2] for s in row) / len(row)
        row = sorted(row, key=lambda s: s[0])
        a0, a1 = row[0][0], row[0][1]
        for s in row[1:]:
            if s[0] <= a1 + gap:
                a1 = max(a1, s[1])
            else:
                out.append((a0, a1, pos))
                a0, a1 = s[0], s[1]
        out.append((a0, a1, pos))
    return out


def _cluster(vals, tol):
    if not vals:
        return []
    vals = sorted(vals)
    groups = [[vals[0]]]
    for v in vals[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _covered(segs, a0, a1):
    tot = 0.0
    for s0, s1, _ in segs:
        lo, hi = max(s0, a0), min(s1, a1)
        if hi > lo:
            tot += hi - lo
    return tot >= 0.6 * (a1 - a0)


class Grid:
    def __init__(self, xs, ys, cells, rect):
        self.xs, self.ys, self.cells, self.rect = xs, ys, cells, rect

    def locate(self, px, py):
        c = bisect.bisect_right(self.xs, px) - 1
        r = bisect.bisect_right(self.ys, py) - 1
        if not (0 <= r < len(self.ys) - 1 and 0 <= c < len(self.xs) - 1):
            return None
        for i, (r0, r1, c0, c1) in enumerate(self.cells):
            if r0 <= r <= r1 and c0 <= c <= c1:
                return i
        return None


def build_grid(h_segs, v_segs, W, H):
    """线段 → Grid。主表外框 = 覆盖最长的上下横线+左右竖线围出的最大矩形。"""
    pos_tol = max(6.0, H / 220.0)
    # 边界聚类容差：残余倾斜会让同一条竖线漂移几十 px（照片 2 实测 44px），
    # 容差不足就裂成多条边界，逐带覆盖全不合格、行列全焊死。
    # x/y 分开且 y 从紧：y 容差 77px 会把相距 54px 的顶边框和首行线链式合并
    # （照片 1 实测，行锚没了→表头边界全被删）；x 需要容忍漂移但不能并掉
    # 表头密列（列距 ~100px）
    clus_tol_y = max(pos_tol, H / 110.0)
    clus_tol_x = max(pos_tol, W / 70.0)
    gap = max(14.0, W / 70.0)
    h_segs = _merge_collinear(h_segs, pos_tol, gap)
    v_segs = _merge_collinear(v_segs, pos_tol, gap)
    if not h_segs or not v_segs:
        return None

    # 外框只用长线定界：标题大字的横笔画（长 145px+）会把网格上边界拉到
    # 标题里，整个标题区被吞进表格（照片 1 实测）——短线不参与定界
    long_h = [s for s in h_segs if s[1] - s[0] >= 0.25 * W]
    long_v = [s for s in v_segs if s[1] - s[0] >= 0.30 * H]
    if long_h and long_v:
        top = min(s[2] for s in long_h)
        bottom = max(s[2] for s in long_h)
        left = min(s[2] for s in long_v)
        right = max(s[2] for s in long_v)
    else:
        top = min(h_segs, key=lambda s: s[2])[2]
        bottom = max(h_segs, key=lambda s: s[2])[2]
        left = min(v_segs, key=lambda s: s[2])[2]
        right = max(v_segs, key=lambda s: s[2])[2]
    tol = pos_tol * 2
    h_in = [s for s in h_segs if top - tol <= s[2] <= bottom + tol
            and s[0] < right - gap and s[1] > left + gap]
    v_in = [s for s in v_segs if left - tol <= s[2] <= right + tol
            and s[0] < bottom - gap and s[1] > top + gap]
    ys = [top] + [y for y in _cluster([s[2] for s in h_in], clus_tol_y)
                  if top + tol < y < bottom - tol] + [bottom]
    xs = [left] + [x for x in _cluster([s[2] for s in v_in], clus_tol_x)
                   if left + tol < x < right - tol] + [right]
    if len(ys) < 2 or len(xs) < 2:
        return None

    def bucket(segs, axis):
        arr = ys if axis == "h" else xs
        by = {}
        for s in segs:
            k = min(range(len(arr)), key=lambda i: abs(arr[i] - s[2]))
            if abs(arr[k] - s[2]) <= tol:
                by.setdefault(k, []).append(s)
        return by

    h_by, v_by = bucket(h_in, "h"), bucket(v_in, "v")

    # 边界判据：长线（支撑 ≥50% 跨度）或「两端搭在正交网格线上」。
    # 只看支撑率会误杀短跨距的真列（成员表列边界只占页高 25%，实测被杀导致
    # 「性别民族」并格）；幽灵竖笔画（透印杂条、文字笔画）两头不搭线，必删。
    def ends_anchored(segs, ortho_vals, edge_lo, edge_hi):
        for s in segs:
            a, b = s[0], s[1]
            near = [min(abs(a - v), abs(b - v)) for v in ortho_vals]
            ok_a = min(near) < 20 or abs(a - edge_lo) < 20
            ok_b = min(near) < 20 or abs(b - edge_hi) < 20
            if ok_a and ok_b:
                return True
        return False

    def keep_axis(by, arr, ortho, lo, hi, get_span):
        out = []
        for i, v in enumerate(arr):
            if i in (0, len(arr) - 1):
                out.append(v)
                continue
            segs = by.get(i, [])
            tot = sum(min(s[1], hi) - max(s[0], lo) for s in segs
                      if s[1] > s[0])
            # 最低支撑 12%：透印杂条的碎片也能「两端搭线」，纯锚定会放行
            if tot >= 0.5 * (hi - lo) or (tot >= 0.12 * (hi - lo)
                                          and ends_anchored(segs, ortho, lo, hi)):
                out.append(v)
        return out

    ys = keep_axis(h_by, ys, xs, left, right, None)
    xs = keep_axis(v_by, xs, ys, top, bottom, None)
    if len(ys) < 2 or len(xs) < 2:
        return None
    # 过滤后坐标变了，重新 bucket
    h_by, v_by = bucket(h_in, "h"), bucket(v_in, "v")
    R, C = len(ys) - 1, len(xs) - 1
    h_sep = [[_covered(h_by.get(r, []), xs[c], xs[c + 1]) or c in (0, C - 1)
              for c in range(C)] for r in range(R + 1)]
    v_sep = [[_covered(v_by.get(c, []), ys[r], ys[r + 1]) or r in (0, R - 1)
              for c in range(C + 1)] for r in range(R)]

    parent = list(range(R * C))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for r in range(R):
        for c in range(C):
            if c + 1 < C and not v_sep[r][c + 1]:
                parent[find(r * C + c)] = find(r * C + c + 1)
            if r + 1 < R and not h_sep[r + 1][c]:
                parent[find(r * C + c)] = find((r + 1) * C + c)
    groups = {}
    for r in range(R):
        for c in range(C):
            groups.setdefault(find(r * C + c), []).append((r, c))
    cells = []
    for members in groups.values():
        rs = [m[0] for m in members]
        cs = [m[1] for m in members]
        cells.append((min(rs), max(rs), min(cs), max(cs)))
    cells.sort()
    return Grid(xs, ys, cells, (left, top, right, bottom))


# ------------------------------------------------------------- 7. 放字

def _rescue_empty_bands(grid: Grid, rough, bin_, engine, workdir, kept,
                        dbg, min_score: float = 0.80):
    """整行抢救：矫正重采样会让个别行整段漏检（实测「特殊群体 1-3 条」在
    矫正图上 OCR 颗粒无收，原照片上却认得好），且缺字行常与已识别行同格
    （它的行线没检出），被落字框的覆盖阴影挡住。
    改按「墨迹横条」判定：网格内所有有墨的横条（y 投影连绵段，一行文字高），
    凡没有已落字框盖住的 → 裁出该横条放大 1.6 倍重 OCR，坐标映射回网格。
    跨 ≥3 行的大格（陈述理由/承诺）跳过——那是透印幽灵的栖息地，防止复活。"""
    import cv2

    rescued = 0
    x0, x1 = int(grid.rect[0]), int(grid.rect[2])
    y0g, y1g = int(grid.rect[1]), int(grid.rect[3])
    # 墨迹判定用宽松二值化（C=8）而非主二值图（C=18）——矫正插值会模糊
    # 部分行，主二值图对这些行几乎不出墨，漏检行永远判成「无墨可不救」
    # （实测「特殊群体 1-3 条」因此救不回来）；也不能直接用灰度阈值——
    # 灰照片的阴影会全部超阈，行段粘成巨段
    import cv2 as _cv
    bin_loose = _cv.adaptiveThreshold(gray_of(rough), 255,
                                      _cv.ADAPTIVE_THRESH_MEAN_C,
                                      _cv.THRESH_BINARY_INV, 35, 8)
    g_all = bin_loose[y0g:y1g, x0:x1] > 0
    row_ink = g_all.sum(axis=1)
    thr = max(3.0, (x1 - x0) * 0.02)
    y_runs = []
    i, n = 0, len(row_ink)
    while i < n:
        if row_ink[i] > thr:
            j = i
            while j < n and row_ink[j] > thr:
                j += 1
            if 20 <= j - i <= 140:
                y_runs.append((i + y0g, j + y0g))
            i = j
        else:
            i += 1
    g = gray_of(rough)

    def cell_rows_span(ya, yb):
        """该横条所在格的行跨度；大格（≥3 行）是幽灵栖息地，跳过。"""
        r = bisect.bisect_right(grid.ys, (ya + yb) / 2.0) - 1
        c = bisect.bisect_right(grid.xs, (x0 + x1) / 2.0) - 1
        for (r0, r1, c0, c1) in grid.cells:
            if r0 <= r <= r1 and c0 <= c <= c1:
                return r1 - r0 + 1
        return 99

    for (ya, yb) in y_runs:
        if cell_rows_span(ya, yb) >= 3:
            continue
        overlapping = [l for l in kept
                       if l["y0"] < yb + 10 and l["y1"] > ya - 10]
        strip = g_all[ya - y0g:yb - y0g, :] > 0
        col_ink = strip.sum(axis=0) > max(2.0, (yb - ya) * 0.04)
        # 贯穿整条高度的竖线列是格线不是文字——留着会让裁剪带一条通天竖线，
        # 检测模型被干扰到整行只读出一个字（实测）
        col_ink &= strip.sum(axis=0) < (yb - ya) * 0.92
        if not col_ink.any():
            continue
        covered = np_zeros(len(col_ink))
        for l in overlapping:
            a = int(max(0, l["x0"] - 40 - x0))
            b2 = int(min(len(col_ink), l["x1"] + 40 - x0))
            if b2 > a:
                covered[a:b2] = True
        # 判「未覆盖墨量」而不是「连续未覆盖段」——文字的列墨是逐字的
        # 短段（30~60px），字间空隙把连续段打碎，按段找永远凑不够 250
        import numpy as _np
        free = _np.where(col_ink & ~covered)[0]
        if len(free) < 300:
            continue
        # 自由墨量占比：未覆盖墨须占全带墨量的一半以上——「整行漏检」的自由墨
        # 就是带的主体；有主文字的带（标签行）里剩下的只是透印残迹，不救
        # （实测「认定」标签行被救出重复认定）
        if int(strip[:, free].sum()) < 0.5 * int(strip.sum()):
            continue
        ca, cb = max(0, x0 + int(free[0]) - 8), min(x1, x0 + int(free[-1]) + 8)
        if cb - ca < 60 or yb - ya < 12:
            continue
        crop = rough[ya:yb, ca:cb]
        crop = cv2.resize(crop, None, fx=1.6, fy=1.6,
                          interpolation=cv2.INTER_CUBIC)
        crop_png = os.path.join(workdir, f"rescue_{ya}.png")
        _imwrite(crop_png, crop)
        added = 0
        try:
            reads = engine.recognize(crop_png)
        except Exception:
            reads = []
        for l in reads:
            if l.get("score", 1.0) < min_score or not l["text"].strip():
                continue
            l2 = dict(l)
            l2["x0"] = l["x0"] / 1.6 + ca
            l2["x1"] = l["x1"] / 1.6 + ca
            l2["y0"] = l["y0"] / 1.6 + ya
            l2["y1"] = l["y1"] / 1.6 + ya
            # 抢救的使命是找回丢失的「整行」；窄读数是碎片（实测「认定」标签
            # 被重复收录），不收
            if l2["x1"] - l2["x0"] < 500:
                continue
            dn, dark = _ink_stats(g, l2)
            if dark > 165:
                continue
            idx = grid.locate((l2["x0"] + l2["x1"]) / 2.0,
                              (l2["y0"] + l2["y1"]) / 2.0)
            if idx is None:
                continue
            # 去重：只拦「窄框挨着窄框」的重复（实测「认定」标签被抢救读重
            # 复，且抢救框因含字距比原框宽 1.5~2 倍，宽度因子须放宽）；
            # 抢救出的整行很长，不会被此判据误杀
            dup = any(abs(k["x0"] + k["x1"] - l2["x0"] - l2["x1"]) / 2 < 60
                      and abs(k["y0"] + k["y1"] - l2["y0"] - l2["y1"]) / 2 < 25
                      and (l2["x1"] - l2["x0"]) <= (k["x1"] - k["x0"]) * 2.5
                      for k in kept)
            if dup:
                continue
            _cell_texts.setdefault(idx, []).append(l2)
            added += 1
        if added:
            rescued += added
            dbg.setdefault("rescued", []).append((ya, ca, cb))
    return rescued


def refine_lines(rough, kept, engine, workdir, dbg, gain: float = 0.02):
    """二次意见：分数 <0.95 的行，裁框放大 2 倍重读一次，分数更高才换文本。
    整页 OCR 对个别字会认错（实测「负责人」→「免责人」），局部高清重读
    是最小的纠错手段；位置不相洽的读数（中心不在原框内）不采纳。"""
    import cv2

    H, W = rough.shape[:2]
    changed = 0
    for l in kept:
        if l.get("score", 1.0) >= 0.99:
            continue
        x0 = max(0, int(l["x0"]) - 8)
        x1 = min(W, int(l["x1"]) + 8)
        y0 = max(0, int(l["y0"]) - 6)
        y1 = min(H, int(l["y1"]) + 6)
        if x1 - x0 < 20 or y1 - y0 < 10:
            continue
        crop = rough[y0:y1, x0:x1]
        crop = cv2.resize(crop, None, fx=2.0, fy=2.0,
                          interpolation=cv2.INTER_CUBIC)
        png = os.path.join(workdir, "refine.png")
        _imwrite(png, crop)
        try:
            reads = engine.recognize(png)
        except Exception:
            continue
        best = None
        for r in reads:
            if r.get("score", 0.0) < l.get("score", 0.0) + gain:
                continue
            cx = (r["x0"] + r["x1"]) / 4.0 + x0
            cy = (r["y0"] + r["y1"]) / 4.0 + y0
            if not (l["x0"] - 12 <= cx <= l["x1"] + 12
                    and l["y0"] - 12 <= cy <= l["y1"] + 12):
                continue
            if best is None or r.get("score", 0) > best.get("score", 0):
                best = r
        if best is not None and best["text"].strip() \
                and best["text"] != l["text"]:
            dbg.setdefault("refined", []).append(
                (l["text"], best["text"], l.get("score"), best.get("score")))
            l["text"] = best["text"]
            l["score"] = best.get("score", l.get("score"))
            changed += 1
    return changed


def np_zeros(n):
    import numpy as np
    return np.zeros(n, dtype=bool)


def gray_of(img):
    import cv2
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def _ink_stats(gray, box):
    """框内墨迹：density=深色像素占比，dark=深色像素平均灰度（透印偏浅）。"""
    import numpy as np
    x0, y0 = max(0, int(box["x0"])), max(0, int(box["y0"]))
    x1, y1 = int(box["x1"]), int(box["y1"])
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return 0.0, 255.0
    ink = roi < 150
    if not ink.any():
        return 0.0, 255.0
    return float(ink.mean()), float(roi[ink].mean())


_cell_texts = {}


def _join_band(band):
    """同一视觉行的多个 OCR 框接成一行：CJK 直接接，拉丁文之间补空格。"""
    band = sorted(band, key=lambda l: l["x0"])
    out = ""
    for l in band:
        t = l["text"]
        if not out:
            out = t
        elif out[-1].isascii() and out[-1].isalnum() \
                and t[0].isascii() and t[0].isalnum():
            out += " " + t
        else:
            out += t
    return out


def cell_paragraphs(box_list):
    """格内 OCR 框 → 段落：同视觉行合并，行间按 y 排序。"""
    if not box_list:
        return []
    hs = [l["y1"] - l["y0"] for l in box_list]
    band_tol = max(6.0, statistics.median(hs) * 0.6)
    box_list = sorted(box_list, key=lambda l: (l["y0"] + l["y1"]) / 2)
    bands, cur = [], [box_list[0]]
    for l in box_list[1:]:
        cy = (l["y0"] + l["y1"]) / 2
        pc = (cur[-1]["y0"] + cur[-1]["y1"]) / 2
        if abs(cy - pc) <= band_tol:
            cur.append(l)
        else:
            bands.append(cur)
            cur = [l]
    bands.append(cur)
    return [_join_band(b) for b in bands]


def assign_text(grid: Grid, lines, gray, debug=None, min_score: float = 0.80):
    """OCR 框中心落格。两道幽灵字闸：
    - 置信度 < min_score 丢弃——实测透印乱码 0.61~0.73、真文字 ≥0.83，
      分数是干净分离器（墨色深浅重叠，滤不动）；
    - 墨色明显偏浅（>中位数+25）兜底（系统 OCR 无分数时用）。
    返回 (框外文字, 落格文字)。"""
    _cell_texts.clear()
    stats = [(_ink_stats(gray, l), l) for l in lines]
    darks = [d for (dn, d), _ in stats if dn > 0.02]
    ref = statistics.median(darks) if darks else 255.0
    kept, dropped, outside = [], [], []
    for (density, dark), l in stats:
        if density < 0.02:
            continue
        if l.get("score", 1.0) < min_score or dark > ref + 25:
            dropped.append(l["text"])
            continue
        kept.append(l)
    if debug is not None:
        debug["ghost"] = dropped
        debug["ink_ref"] = ref
    for l in kept:
        cy, cx = (l["y0"] + l["y1"]) / 2.0, (l["x0"] + l["x1"]) / 2.0
        idx = grid.locate(cx, cy) if grid else None
        if idx is None:
            outside.append(l)
        else:
            _cell_texts.setdefault(idx, []).append(l)
    return outside, kept


# ------------------------------------------------------------- 8. 出件

def _set_font(run, size_pt=10.5, bold=False):
    from docx.shared import Pt
    from docx.oxml.ns import qn
    run.font.name = "Times New Roman"
    run.font.size = Pt(size_pt)
    run.font.bold = bold
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")


def _text_units(s: str) -> float:
    """CJK 记 1、ASCII 记 0.55 的宽度单位。"""
    return sum(1.0 if "\u4e00" <= ch <= "\u9fff" or ch in "（）□、。，：；"
               else 0.55 for ch in s)


def emit_docx(pages_data, out_path):
    from docx import Document
    from docx.shared import Cm, Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.table import WD_ALIGN_VERTICAL, WD_ROW_HEIGHT_RULE
    from docx.enum.section import WD_SECTION
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls, qn

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    for pi, pd in enumerate(pages_data):
        if pi:
            doc.add_section(WD_SECTION.NEW_PAGE)
        sec = doc.sections[-1]
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        sec.left_margin = sec.right_margin = Cm(1.2)
        sec.top_margin = sec.bottom_margin = Cm(1.2)
        content_w_pt = Cm(18.6).pt

        for text, big in pd["title_lines"]:
            p = doc.add_paragraph()
            p.alignment = (WD_ALIGN_PARAGRAPH.CENTER if big
                           else WD_ALIGN_PARAGRAPH.LEFT)
            r = p.add_run(text)
            _set_font(r, 16 if big else 10.5, bold=big)
            p.paragraph_format.space_after = Pt(6 if big else 0)

        g: Grid = pd["grid"]
        R, C = len(g.ys) - 1, len(g.xs) - 1
        scale = content_w_pt / (g.xs[-1] - g.xs[0])
        col_w = [max(12.0, (g.xs[i + 1] - g.xs[i]) * scale) for i in range(C)]
        k = content_w_pt / sum(col_w)
        col_w = [w * k for w in col_w]

        table = doc.add_table(rows=R, cols=C)
        table.autofit = False
        # OOXML 顺序：tblBorders 必须在 tblLayout 之前（v4.6 教训）
        table._tbl.tblPr.append(parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            + "".join(f'<w:{s} w:val="single" w:sz="6" w:color="000000"/>'
                      for s in ("top", "left", "bottom", "right",
                                "insideH", "insideV"))
            + "</w:tblBorders>"))
        for i in range(C):
            table.columns[i].width = Pt(col_w[i])
        for ri, row in enumerate(table.rows):
            h = (g.ys[ri + 1] - g.ys[ri]) * scale
            row.height = Pt(max(14.0, h * 0.92))
            row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST

        for (r0, r1, c0, c1) in g.cells:
            if (r1, c1) != (r0, c0):
                table.cell(r0, c0).merge(table.cell(r1, c1))
        for (r0, r1, c0, c1) in g.cells:
            paras = pd["texts"].get((r0, r1, c0, c1), [])
            cell = table.cell(r0, c0)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            # 字号按列宽缩放：窄列配大字必然「一行折成多行」（用户实测反馈），
            # 原表这些格子本来就是小字。按格内最长段的宽度单位算字号，下限 6pt
            cell_w = sum(col_w[c0:c1 + 1]) - 8.0
            need = max((_text_units(t) for t in (paras or [""])), default=1.0)
            font_pt = max(6.0, min(10.5, cell_w / max(1.0, need) * 0.98))
            first = True
            for txt in (paras or [""]):
                p = cell.paragraphs[0] if first else cell.add_paragraph()
                first = False
                p.paragraph_format.space_after = Pt(0)
                _set_font(p.add_run(txt), size_pt=font_pt)
    doc.save(out_path)


# ------------------------------------------------------------- 主流程

def convert(pdf_path, out_path, dpi=200, engine_name="rapidocr",
            debug_dir=None):
    import cv2
    from ocr_scan import make_engine, render_pages

    import tempfile
    workdir = tempfile.mkdtemp(prefix="ocr_form_")
    pages = render_pages(pdf_path, dpi, workdir)
    engine = make_engine(engine_name)
    pages_data = []
    for pg in pages:
        img = cv2.imread(pg["png"])
        warped, quad = find_paper(img)
        dbg = {}
        rough = warped if warped is not None else img
        rough = deskew(rough)
        gray = cv2.cvtColor(rough, cv2.COLOR_BGR2GRAY)
        H, W = gray.shape
        bin_ = drop_solid_blobs(_binarize(gray), H * W)
        # 边框精矫正：表格自身边框比纸边更准
        rect_img = rectify_to_border(rough, bin_)
        if rect_img is not None:
            # 矫正基于稀疏的 Hough 线，会留 1° 上下残余倾斜——再摆正一次
            #（实测：残余 1.4° 让整条横线外接框高 41~84px，全被厚阈值拒掉）
            rect_img = deskew(rect_img)
            rough, gray = rect_img, cv2.cvtColor(rect_img, cv2.COLOR_BGR2GRAY)
            H, W = gray.shape
            bin_ = drop_solid_blobs(_binarize(gray), H * W)
        h_segs, v_segs = _extract_segs(bin_, W, H)
        grid = build_grid(h_segs, v_segs, W, H)
        # OCR 跑在与网格同一张最终矫正图上，坐标才一致
        ocr_png = os.path.join(workdir, "final.png")
        _imwrite(ocr_png, rough)
        lines = engine.recognize(ocr_png)
        outside, kept = assign_text(grid, lines, gray, dbg)
        rescued = 0
        refined = 0
        if grid:
            rescued = _rescue_empty_bands(grid, rough, bin_, engine,
                                          workdir, kept, dbg)
            refined = refine_lines(rough, kept, engine, workdir, dbg)
        title_lines, texts = [], {}
        if grid:
            med_h = statistics.median([l["y1"] - l["y0"] for l in lines]) \
                if lines else 20.0
            ol = sorted(outside, key=lambda l: (l["y0"], l["x0"]))
            bands, cur = [], []
            for l in ol:
                if cur and abs((l["y0"] + l["y1"]) / 2
                               - (cur[-1]["y0"] + cur[-1]["y1"]) / 2) \
                        > max(l["y1"] - l["y0"], med_h):
                    bands.append(cur)
                    cur = [l]
                else:
                    cur.append(l)
            if cur:
                bands.append(cur)
            for band in bands:
                txt = _join_band(band)
                big = (band[0]["y1"] - band[0]["y0"]) > med_h * 1.6
                title_lines.append((txt, big))
            for i, (r0, r1, c0, c1) in enumerate(grid.cells):
                lst = _cell_texts.get(i)
                if lst:
                    texts[(r0, r1, c0, c1)] = cell_paragraphs(lst)
        else:
            title_lines = [(l["text"], False)
                           for l in sorted(lines, key=lambda l: (l["y0"], l["x0"]))]
        pages_data.append({"title_lines": title_lines, "grid": grid,
                           "texts": texts})
        print(f"page {pg['png'][-8:-4]}: paper={'ok' if warped is not None else 'raw'} "
              f"border_fix={'yes' if rect_img is not None else 'no'} "
              f"grid={len(grid.ys) - 1 if grid else 0}x{len(grid.xs) - 1 if grid else 0} "
              f"cells={len(grid.cells) if grid else 0} ocr={len(lines)} "
              f"outside={len(outside)} ghost={len(dbg.get('ghost', []))} "
              f"rescued={rescued} refined={refined}",
              file=sys.stderr)
        if debug_dir:
            os.makedirs(debug_dir, exist_ok=True)
            stem = os.path.basename(pg["png"])[:-4]
            _imwrite(os.path.join(debug_dir, stem + "_warp.png"), rough)
            if quad is not None:
                qimg = img.copy()
                pts = quad.astype(int).reshape(-1, 1, 2)
                cv2.polylines(qimg, [pts], True, (0, 0, 255), 6)
                _imwrite(os.path.join(debug_dir, stem + "_quad.png"), qimg)
            ov = rough.copy()
            if grid:
                for x in grid.xs:
                    cv2.line(ov, (int(x), int(grid.rect[1])),
                             (int(x), int(grid.rect[3])), (0, 0, 255), 2)
                for y in grid.ys:
                    cv2.line(ov, (int(grid.rect[0]), int(y)),
                             (int(grid.rect[2]), int(y)), (0, 0, 255), 2)
            _imwrite(os.path.join(debug_dir, stem + "_grid.png"), ov)
    emit_docx(pages_data, out_path)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="扫描/拍照表单 → 真 Word 表格")
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dpi", type=int, default=200)
    ap.add_argument("--engine", default="rapidocr",
                    choices=("rapidocr", "winrt"))
    ap.add_argument("--debug-dir", default=None)
    args = ap.parse_args()
    print(convert(args.pdf, args.out, args.dpi, args.engine, args.debug_dir))


if __name__ == "__main__":
    main()
