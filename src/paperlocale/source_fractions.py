"""用原生横线和字号、基线、字形边界区分短分式与邻近正文。"""
import re

import pymupdf as fitz


def indexed_fraction_members(entries, rule):
    """返回可确认原位保留的赋值标签、分子和分母的源字形。"""
    def value(row):
        return ''.join(e[2]['text'] for e in row)

    # entries 已通过原字体、glyph ID 和原点绑定。必须有真实墨迹位于
    # 横线两侧，且紧凑的小字号分母占满横线、分子居中。
    rows = []
    for above in (True, False):
        row = sorted((e for e in entries
                      if rule.x0-.5 <= e[3].x0 < e[3].x1 <= rule.x1+.5
                      and (-.55*e[4] < e[2]['origin'][1]-rule.y0 < 0 and e[3].y1 < rule.y0
                           if above else
                           0 < e[2]['origin'][1]-rule.y0 < .95*e[4] and e[3].y0 > rule.y0)),
                     key=lambda e: e[2]['origin'][0])
        if not row:
            return []
        size, baseline = row[0][4], row[0][2]['origin'][1]
        if (any(abs(e[4]-size) > .08*size or abs(e[2]['origin'][1]-baseline) > .08*size for e in row)
                or any(b[3].x0-a[3].x1 > .28*size for a, b in zip(row, row[1:]))):
            return []
        rows.append(row)
    upper, lower = rows
    size = upper[0][4]
    if (abs(lower[0][4]-size) > .08*size
            or abs((upper[0][3].x0+upper[-1][3].x1)-(rule.x0+rule.x1)) > .3*size
            or max(abs(lower[0][3].x0-rule.x0), abs(lower[-1][3].x1-rule.x1)) > .18*size):
        return []
    # 只确认两个同名不同编号变量之和为分母、其中一项为分子的形式。
    # 邻近小字、正文下划线、任意两个短行均不能单独作为分式证据。
    denominator = re.fullmatch(r'([A-Za-z]{1,8})([0-9]{1,3})\+\1([0-9]{1,3})', value(lower))
    if (not denominator or denominator[2] == denominator[3]
            or value(upper) not in {denominator[1]+denominator[2], denominator[1]+denominator[3]}):
        return []

    # 赋值标签必须已经由原生数学分析认出。用较大字号、同基线和紧邻
    # 横线左端的唯一等号确认归属，避免把上一条分式或普通词尾带走。
    labels = []
    for _, part, char, ink, label_size in entries:
        if (char['text'] != '=' or not part['fixed'] or label_size < 1.15*size
                or not 0 <= rule.x0-ink.x1 < .65*label_size
                or not upper[0][2]['origin'][1] < char['origin'][1] < lower[0][2]['origin'][1]
                or not re.fullmatch(r'\s*[,]?\s*[A-Za-z][0-9]{1,3}\s*=\s*', part['text'])):
            continue
        label = [e for e in entries if e[1] is part]
        if (len(label) == sum(not c.isspace() for c in part['text'])
                and all(abs(e[2]['origin'][1]-char['origin'][1]) < .08*label_size for e in label)):
            labels.append(label)
    return [*labels[0], *upper, *lower] if len(labels) == 1 else []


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
