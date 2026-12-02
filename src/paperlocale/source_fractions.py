"""从源页中的窄填充矩形和两行小字识别嵌在正文中的微分商。"""
import re

import pymupdf as fitz


def mark_inline_fractions(page, raw):
    """只给同时具有横线、两侧微分量及邻近正文的字形标记原路径位置。"""
    spans = [s for b in raw for line in b.get('lines', ()) for s in line['spans']]
    differentials = [(c, s['size']) for s in spans for c in s['chars'] if c['c'] in {'δ', '∂'}]
    if not differentials:
        return
    chars = [(c, s['size']) for s in spans for c in s['chars'] if c['c'].strip()]
    for drawing in page.get_drawings():
        box = fitz.Rect(drawing['rect'])
        if (drawing['type'] != 'f' or len(drawing['items']) != 1 or drawing['items'][0][0] != 're'
                or not 0 < box.height <= .8 or not 3 < box.width < 65):
            continue
        rows = [(c, size) for c, size in differentials if box.x0-.25 <= c['origin'][0] <= box.x0+.33*box.width
                and -.45*size < c['origin'][1]-box.y0 < 1.2*size]
        if len(rows) != 2:
            continue
        (upper, size), (lower, other_size) = sorted(rows, key=lambda e: e[0]['origin'][1])
        if (not upper['origin'][1] < box.y0 < box.y1 < lower['origin'][1]
                or abs(size-other_size) > .08*size):
            continue
        # 正文字号较大且基线位于分数线上下两组字间。排除独立方程中的分式。
        if not any(s['size'] > 1.15*size and upper['origin'][1] < s['origin'][1] < lower['origin'][1]
                   and max(box.x0-s['bbox'][2], s['bbox'][0]-box.x1, 0) <= 2*s['size']
                   and re.search(r'[a-z]{2}|i\.e\.', ''.join(c['c'] for c in s['chars'])) for s in spans):
            continue
        members = []
        for start in (upper, lower):
            row = sorted((c for c, fs in chars if abs(fs-size) < .08*size
                          and abs(c['origin'][1]-start['origin'][1]) < .09*size
                          and box.x0-.3 <= c['bbox'][0] and c['bbox'][2] <= box.x1+.3),
                         key=lambda c: c['origin'][0])
            value = ''.join(c['c'] for c in row)
            if not re.fullmatch(r'[δ∂][A-Za-zΑ-ω][A-Za-zΑ-ω0-9]*', value) or row[0] is not start:
                break
            members.extend(row)
        else:
            for char in members:
                char['_filled_fraction'] = tuple(box)
                char['_plain_math'] = True
