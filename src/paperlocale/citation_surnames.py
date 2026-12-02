"""依据同篇参考文献辨认作者姓氏的排印断词，保留两个源行的嵌入字形。"""
import re

import pymupdf as fitz


def reference_surnames(blocks):
    # 只采纳参考文献中完整的「姓, 名首字母.」，逐片段取证，绝不拼接换行。
    author = re.compile(r"(?<![\w'’‐‑–-])([A-ZÀ-ÖØ-Þ][^\W\d_]*(?:[-‐‑][^\W\d_]+)*),\s*[A-Z]\.")
    return {name.replace('‐', '-').replace('‑', '-') for block in blocks if block['kind'] == 'reference'
            for part in block['parts'] for name in author.findall(part['text'])}


def join_citation_surnames(parts, names):
    """同栏相邻原行、作者年份格式、合写有佐证且真复姓无相反证据才去掉断字符。"""
    result = []
    for part in parts:
        left = result[-1] if result else None
        if (left and left['fixed'] and part['fixed'] and left['page'] == part['page']
                and not left.get('citation_fragments') and not left.get('strokes') and not part.get('strokes')
                and abs(left['size'] - part['size']) < .1
                and .8 * part['size'] < part['baseline'] - left['baseline'] < 1.8 * part['size']
                and part['rect'][0] < left['rect'][2]
                and (head := re.search(r'(?:^|[(;]\s*)([A-ZÀ-ÖØ-Þ][^\W\d_]*)-$', left['text']))
                and (tail := re.match(r'([a-zà-öø-ÿ][^\W\d_]*)(?=\s+(?:et\s+al\.|and\b)|,\s*(?:18|19|20)\d\d)', part['text']))
                and head[1] + tail[1] in names and head[1] + '-' + tail[1] not in names):
            result[-1] = {**left, 'text': left['text'][:-1] + part['text'],
                          'rect': list(fitz.Rect(left['rect']) | fitz.Rect(part['rect'])),
                          'chars': left['chars'] + part['chars'], 'surname_halves': [head[1], tail[1]],
                          'citation_fragments': [left, part]}
        else:
            result.append(part)
    return result


def physical_fragments(anchor):
    """删除与原字体绑定始终遍历两个原行，包括需要从源页删除的断字符。"""
    return anchor.get('citation_fragments') or anchor.get('url_fragments') or [anchor]


def _piece(anchor, glyphs):
    ink = fitz.Rect(glyphs[0]['rect'])
    for glyph in glyphs[1:]:
        ink |= fitz.Rect(glyph['rect'])
    return {**anchor, 'glyphs': glyphs, 'ink': list(ink), 'body_baseline': anchor['baseline'],
            'text': ''.join(g['text'] for g in glyphs)}


def surname_tokens(anchor, anchors):
    """姓氏是一个不可换行词元。保留字形源坐标，最终分别平移两半，以便逐字及链接复核。"""
    left, right = anchor['citation_fragments']
    head, tail = anchor['surname_halves']
    a, b = left['glyphs'], right['glyphs']
    if (''.join(g['text'] for g in a[-len(head)-1:]) != head + '-'
            or ''.join(g['text'] for g in b[:len(tail)]) != tail):
        raise ValueError('跨行引文姓氏与原字体字形无法逐字对应')
    pieces = []
    def add(value):
        pieces.append('{v' + str(len(anchors)) + '}')
        anchors.append(value)

    prefix = a[:-len(head)-1]
    if prefix:
        add(_piece(left, prefix))
        if left['text'][:-len(head)-1].endswith(' '):
            pieces.append(' ')

    first = _piece(left, a[-len(head)-1:-1])
    second = _piece(right, b[:len(tail)])
    # 原行断字符起点就是下一字的进宽位置。将右半姓移到该点，两半仍引用原字体。
    dx = a[-1]['origin'][0] - b[0]['origin'][0]
    dy = left['baseline'] - right['baseline']
    shifted = fitz.Rect(second['ink']) + (dx, dy, dx, dy)
    add({'text': head + tail, 'ink': list(fitz.Rect(first['ink']) | shifted),
         'size': left['size'], 'baseline': left['baseline'], 'body_baseline': left['baseline'],
         'surname_pieces': [(first, 0, 0), (second, dx, dy)]})
    if b[len(tail):]:
        if right['text'][len(tail):].startswith(' '):
            pieces.append(' ')
        add(_piece(right, b[len(tail):]))
    return pieces


def physical_placements(placed):
    """排妥合写姓氏后恢复两项实际绘制指令，点击区及核验均使用各自的源页坐标。"""
    for item in placed:
        pieces = item.get('inline_anchor', {}).get('surname_pieces')
        if not pieces:
            yield item
            continue
        x, y = item['shift']
        for anchor, dx, dy in pieces:
            shift = [x+dx, y+dy]
            box = fitz.Rect(anchor['ink']) + (shift[0], shift[1], shift[0], shift[1])
            yield {**item, 'inline_anchor': anchor, 'rect': list(box), 'shift': shift}
