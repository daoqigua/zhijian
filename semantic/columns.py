"""Infer native Word sections from repeated, overlapping PDF text columns."""
from collections import defaultdict
from dataclasses import dataclass
from statistics import median

from docx.enum.section import WD_SECTION_START
from docx.oxml.ns import qn
from docx.shared import Pt


@dataclass
class ColumnPlan:
    width: float
    height: float
    margin: float
    gap: float
    columns: list[int]
    panels: dict[int, int]

    def available(self, count):
        return (self.width - 2 * self.margin - (count - 1) * self.gap) / count

    def configure(self, doc):
        # Only confirmed papers use compact typography. Do not change the
        # default academic template, or force exact heights on inline math.
        section = doc.sections[0]
        section.page_width, section.page_height = Pt(self.width), Pt(self.height)
        section.left_margin = section.right_margin = Pt(self.margin)
        section.top_margin = section.bottom_margin = Pt(self.height * .08)
        for name, size in [('Normal', 10), ('Caption', 9), ('Display Equation', 10),
                           *[(f'Heading {level}', 12 if level == 1 else 11) for level in range(1, 10)]]:
            style = doc.styles[name]
            style.font.size = Pt(size)
            fmt = style.paragraph_format
            fmt.line_spacing = 1.0
            fmt.space_before = Pt(5 if name.startswith('Heading') else 0)
            fmt.space_after = Pt(2)

    def switch(self, doc, count):
        section = doc.add_section(WD_SECTION_START.CONTINUOUS)
        # python-docx creates an empty paragraph for each section boundary.
        boundary = doc.paragraphs[-1].paragraph_format
        boundary.space_before = boundary.space_after = Pt(0)
        boundary.line_spacing = Pt(1)
        cols = section._sectPr.find(qn('w:cols'))
        cols.set(qn('w:num'), str(count))
        cols.set(qn('w:space'), str(round(self.gap * 20)))
        cols.set(qn('w:equalWidth'), '1')


def _panels(blocks, boxes):
    """Group consecutive same-row figures only, never cross a page or caption."""
    groups = {}
    for i, block in enumerate(blocks):
        if block.get('type') != 'figure' or i == 0 or blocks[i-1].get('type') != 'figure':
            continue
        previous = blocks[i-1]
        if previous.get('caption') or previous.get('page') != block.get('page'):
            continue
        a, b = boxes[i-1], boxes[i]
        if (a[2] <= b[0] and abs(a[1] - b[1]) <= 5 and abs(a[3] - b[3]) <= 5):
            groups[i] = groups.get(i-1, i-1)
    return groups


def detect_columns(blocks):
    """Require two pages with substantial parallel body text and a clear gutter."""
    pages = defaultdict(lambda: ([], []))
    boxes = []
    size = None
    for i, block in enumerate(blocks):
        points = (block.get('provenance') or {}).get('pdf_points')
        box = block.get('bbox')
        if (not isinstance(points, (list, tuple)) or len(points) != 2
                or not isinstance(box, (list, tuple)) or len(box) != 4
                or not isinstance(block.get('page'), int)
                or not all(isinstance(v, (int, float)) for v in (*points, *box))):
            return None
        w, h = points
        if not (400 <= w <= 900 and w < h <= 1300) or (size and size != (w, h)):
            return None
        size = w, h
        x, y, right, bottom = box
        if not (0 <= x < right <= w and 0 <= y < bottom <= h):
            return None
        boxes.append(box)
        if (block.get('type') != 'paragraph' or len(block.get('text') or '') < 80
                or not .29 * w <= right - x <= .45 * w or bottom - y < 24):
            continue
        if right <= .51 * w and x < .19 * w:
            pages[block['page']][0].append(i)
        elif x >= .48 * w and right > .81 * w:
            pages[block['page']][1].append(i)
    paired = []
    for left, right in pages.values():
        if min(len(left), len(right)) < 2:
            continue
        if any(min(boxes[a][3], boxes[b][3]) - max(boxes[a][1], boxes[b][1]) >= 20
               and boxes[b][0] - boxes[a][2] >= 6 for a in left for b in right):
            paired.append((left, right))
    if len(paired) < 2 or len(paired) * 2 < len({b['page'] for b in blocks}):
        return None
    left = [boxes[i] for pair in paired for i in pair[0]]
    right = [boxes[i] for pair in paired for i in pair[1]]
    gap = median(b[0] for b in right) - median(b[2] for b in left)
    if not 6 <= gap <= .09 * w:
        return None
    margin = max(30, min(median(b[0] for b in left), w - median(b[2] for b in right)))
    plan = ColumnPlan(w, h, margin, gap, [1] * len(blocks), _panels(blocks, boxes))
    # Leave front matter full-width; pull the first column heading into the body.
    start = min(paired[0][0] + paired[0][1])
    while start and blocks[start-1].get('type') == 'heading' and boxes[start-1][2] <= w * .51:
        start -= 1
    for i in range(start, len(blocks)):
        first = plan.panels.get(i, i)
        width = boxes[i][2] - boxes[first][0]
        if width <= plan.available(2) + 5 and blocks[i].get('type') != 'code':
            plan.columns[i] = 2
        else:
            plan.columns[first:i+1] = [1] * (i + 1 - first)
    return plan
