"""用原生末线与绘制证据校正外置横排表注上方的视觉表框。"""
from collections import Counter, defaultdict
import re

import pymupdf as fitz


_FOOTNOTE_MARK = re.compile(r'^\s*[*∗†‡]+\s*\w')
_TEXT_PAINT = {'fill-text', 'stroke-text'}


def trim_table_footnotes(page, raw, regions):
    """仅移除独立脚注所在尾带。表体、原生表框、末线墨迹均完整保留。"""
    notes = [fitz.Rect(region['rect']) for region in regions if region['kind'] == 'table_footnote']
    tables = [fitz.Rect(region['rect']) & page.rect for region in regions if region['kind'] == 'table']
    if not notes or not tables:
        return {}
    candidates = []
    for block in raw:
        lines = block.get('lines', ())
        if len(lines) != 1 or tuple(lines[0]['dir']) != (1, 0):
            continue
        line = lines[0]
        chars = [char for span in line['spans'] for char in span['chars']]
        if not _FOOTNOTE_MARK.match(''.join(char['c'] for char in chars)):
            continue
        bounds = fitz.Rect(line['bbox'])
        if bounds.get_area() and any((bounds & note).get_area() >= .8*bounds.get_area() for note in notes):
            origins = Counter(tuple(char['origin']) for char in chars if not char['c'].isspace())
            candidates.append((bounds, origins))
    if not candidates:
        return {}

    log = [(kind, fitz.Rect(bounds)) for kind, bounds in page.get_bboxlog()]
    drawings = [(fitz.Rect(path['rect']), log[path['seqno']][1], path['width'])
                for path in page.get_drawings() if
                path['type'] == 's' and 0 < path['width'] <= 1 and len(path['items']) == 1
                and path['items'][0][0] == 'l' and path['rect'].height < .01
                and log[path['seqno']][0] == 'stroke-path']
    text_ops = defaultdict(Counter)
    for span in page.get_texttrace():
        text_ops[span['seqno']].update(tuple(origin) for code, _, origin, _ in span['chars']
                                       if not chr(code).isspace())
    trimmed = {}
    for table in tables:
        matches = [(note, origins) for note, origins in candidates
                   if table.x0 <= note.x0 < note.x1 <= table.x1 and note.y0 < table.y1 < note.y1
                   and sum(t.intersects(note) for t in tables) == 1]
        if len(matches) != 1:
            continue
        note, origins = matches[0]
        rules = [(rule, ink, width) for rule, ink, width in drawings
                 if table.contains(ink) and 0 <= rule.x0-table.x0 <= note.height
                 and 0 <= table.x1-rule.x1 <= note.height and rule.width >= .8*table.width]
        # 末线必须与上方表体分隔线同端点、同线宽，并有真实的末行文字。
        closing = [(rule, ink, width) for rule, ink, width in rules
                   if 0 < note.y0-ink.y1 <= note.height]
        if len(closing) != 1:
            continue
        rule, ink, width = closing[0]
        earlier = [prior.y1 for line, prior, stroke in rules
                   if prior.y1 < ink.y0 and abs(line.x0-rule.x0) < .5
                   and abs(line.x1-rule.x1) < .5 and abs(stroke-width) < .01]
        if not earlier or not any(kind in _TEXT_PAINT and
                max(earlier) < bounds.y0 <= bounds.y1 < ink.y0 and
                rule.x0 <= bounds.x0 < bounds.x1 <= rule.x1 for kind, bounds in log):
            continue
        # 给末线留半点，再从绘制日志证明其下方的变化范围只有这行脚注。
        # 同一绘制操作混有表数据、额外路径、底色、图片或其他文字时一律保留粗框。
        boundary = ink.y1 + .5
        tail = fitz.Rect(table.x0, boundary, table.x1, table.y1)
        if not boundary < note.y0 or tail.is_empty:
            continue
        seen = Counter()
        for index, (kind, bounds) in enumerate(log):
            if not bounds.intersects(tail):
                continue
            if kind not in _TEXT_PAINT or index not in text_ops:
                break
            seen.update(text_ops[index])
        else:
            if seen == origins:
                trimmed[tuple(table)] = ([table.x0, table.y0, table.x1, boundary], tuple(note))
    return trimmed
