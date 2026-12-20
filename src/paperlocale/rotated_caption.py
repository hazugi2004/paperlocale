"""只在原生文字和绘制记录共同证实的独立竖排图注中使用临时水平坐标。"""
from __future__ import annotations

import math
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageChops, ImageDraw
from .font_geometry import open_pdf_without_review_annotations


# 图注标题可以由每字之间带空格的字母组成。要求有完整的 Figure/Fig.
# 标记与编号，且图注和图的形状、相邻关系另外由检测框和原生文字证实。
_FIGURE_TITLE = re.compile(r'^\s*(?:F\s*I\s*G(?:\s*U\s*R\s*E)?)\.?\s+[A-Z]?\d+\b', re.I)


@dataclass
class CaptionPage:
    page: int
    angle: int
    original_rect: fitz.Rect
    to_upright: fitz.Matrix
    detection: dict

    @property
    def upright_rect(self):
        return self.original_rect * self.to_upright

    def to_original(self, coordinates):
        return list(fitz.Rect(coordinates) * ~self.to_upright)

    def record(self):
        return {'page': self.page, 'angle': self.angle, 'original_rect': list(self.original_rect),
                'to_upright': list(self.to_upright), 'detection': self.detection}


@dataclass
class CaptionSpace:
    path: Path
    pages: dict[int, CaptionPage]

    def records(self):
        return [page.record() for page in self.pages.values()]

    def upright_detections(self, detections):
        result = []
        for region in detections or ():
            page = self.pages.get(region['page'])
            if page is None:
                result.append(region)
            elif region == page.detection:
                # 原模型可能将竖排图注标为表尾。原生标题及绘制证据通过后，
                # 将同一图注带交给水平图注逻辑，归并全部续行。
                result.append({**region, 'kind': 'figure_caption', 'rect': list(page.upright_rect)})
            else:
                result.append({**region, 'rect': list(fitz.Rect(region['rect']) * page.to_upright)})
        return result

    def original_region(self, region):
        page = self.pages.get(region['page'])
        if page is None:
            return region
        return {**region, **{key: page.to_original(region[key]) for key in ('rect', 'writing_rect')
                             if key in region}}

    def original_item(self, item):
        # UI 和人工修订的定位、修订身份始终使用实际交付 PDF 的坐标。
        if 'regions' not in item:
            return item
        result = {**item, 'regions': [self.original_region(r) for r in item['regions']]}
        if 'anchor_region' in item:
            result['anchor_region'] = self.original_region(item['anchor_region'])
        if 'origin' in item and result['regions']:
            page = self.pages.get(result['regions'][0]['page'])
            if page:
                # 旧修复台仍按工作版面计划精确匹配字框；只给内部字符匹配保留原工作值。
                result['layout_character_position'] = {'origin': item['origin'], 'rect': item['regions'][0]['rect']}
                result['origin'] = list(fitz.Point(item['origin']) * ~page.to_upright)
        return result

    @contextmanager
    def display_coordinates(self):
        from .diagnostics import LocatedError
        try:
            yield
        except LocatedError as error:
            if not getattr(error, 'original_page_coordinates', False):
                error.items = [self.original_item(item) for item in error.items]
            raise

    def check_plan_scope(self, blocks, groups):
        from .diagnostics import LocatedError
        for number, page in self.pages.items():
            editable = [b for b in blocks if b['page'] == number and b['kind'] in {'body', 'caption'}]
            ids = {b['id'] for b in editable}
            caption_groups = [set(group) for group in groups if ids.intersection(group)]
            if not ids or caption_groups != [ids] or any(b['kind'] != 'caption' for b in editable) or any(
                    not page.upright_rect.contains(fitz.Rect(part['rect']))
                    for block in editable for part in block['parts']):
                raise LocatedError(f'第{number}页竖排文字未能合并为一处已证实图注', [{
                    'pages': [number], 'regions': [{'page': number, 'rect': list(page.upright_rect)}],
                }], 'extraction')


def _chars(line):
    return [char for span in line['spans'] for char in span['chars']]


def _origin_key(origin):
    return tuple(round(value, 3) for value in origin)


def _caption_on_page(page, region, figures):
    band = fitz.Rect(region['rect'])
    if band.is_empty or not page.rect.contains(band):
        return None
    selection = fitz.Rect(band.x0 - 1, band.y0 - 1, band.x1 + 1, band.y1 + 1)
    lines = [line for block in page.get_text('rawdict',
             flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']
             for line in block.get('lines', []) if band.intersects(fitz.Rect(line['bbox']))]
    if len(lines) < 2:
        return None
    direction = tuple(lines[0]['dir'])
    if direction not in {(0, -1), (0, 1)} or any(
            tuple(line['dir']) != direction or not selection.contains(fitz.Rect(line['bbox']))
            for line in lines):
        return None
    angle = 90 if direction == (0, -1) else 270
    width, height = page.rect.width, page.rect.height
    rotation = (fitz.Matrix(0, 1, -1, 0, height, 0) if angle == 90
                else fitz.Matrix(0, -1, 1, 0, 0, width))
    for line in lines:
        band |= fitz.Rect(line['bbox'])
    writing = band * rotation
    # 粗体标题与同一行的正文可能有不同上边界。按基线排序才能保留首行顺序。
    baseline = lambda line: (fitz.Point(line['spans'][0]['origin']) * rotation).y
    if len({round(baseline(line), 1) for line in lines}) < 2:
        return None
    lines.sort(key=lambda line: (round(baseline(line), 1),
                                 (fitz.Rect(line['bbox']) * rotation).x0))
    if not _FIGURE_TITLE.match(''.join(c['c'] for c in _chars(lines[0]))):
        return None
    if not any(0 <= writing.y0 - figure.y1 <= writing.height
               and min(figure.x1, writing.x1) - max(figure.x0, writing.x0) >= .5 * writing.width
               for figure in (fitz.Rect(item['rect']) * rotation for item in figures)):
        return None

    # 检测框只用于定位。绘制日志中的每个相交对象都必须是图注字符，
    # 并且其全部墨迹落在带内；同页的图、白底、矢量或其他文字一律不得借框放行。
    origins = Counter(_origin_key(c['origin']) for line in lines for c in _chars(line)
                      if not c['c'].isspace())
    traces = {}
    for span in page.get_texttrace():
        for code, _, origin, _ in span['chars']:
            if not chr(code).isspace():
                traces.setdefault(span['seqno'], []).append(_origin_key(origin))
    painted = Counter()
    for index, (kind, bounds) in enumerate(page.get_bboxlog()):
        rect = fitz.Rect(bounds)
        if not band.intersects(rect):
            continue
        if kind not in {'fill-text', 'stroke-text'} or not band.contains(rect) or index not in traces:
            return None
        painted.update(traces[index])
    if not painted or painted - origins or origins - painted:
        return None
    return CaptionPage(page.number + 1, angle, band, rotation, region)


def prepare_caption_space(source, detections, scratch):
    """筛选零旋转、紧邻图形、无注释链接的页，用 PDF 原始流创建水平工作副本。"""
    kinds = {'figure_caption', 'table_footnote'}
    localization = {}
    for region in detections or ():
        if region['kind'] in kinds:
            localization.setdefault(region['page'], []).append(region)
    if not localization:
        return None
    pages = {}
    with open_pdf_without_review_annotations(source) as document:
        for number, regions in localization.items():
            page = document[number - 1]
            if page.rotation or page.cropbox != page.mediabox or page.cropbox_position != fitz.Point(0, 0):
                continue
            if document.xref_get_key(page.xref, 'Annots')[0] != 'null':
                continue
            figures = [r for r in detections if r['page'] == number and r['kind'] == 'figure']
            candidates = [found for r in regions if (found := _caption_on_page(page, r, figures))]
            if len(candidates) == 1:
                pages[number] = candidates[0]
        if not pages:
            return None
        # 现有链接定位以实际页框为准：有其他页面直接指向该页时，继续原来的待确认路径。
        for page in document:
            for link in page.get_links():
                if link['kind'] == fitz.LINK_GOTO and link.get('page', -1) >= 0:
                    pages.pop(link['page'] + 1, None)
        if not pages:
            return None
        pages = dict(sorted(pages.items()))
        for number, candidate in pages.items():
            _turn(document[number - 1], candidate.angle)
        path = scratch / 'upright.pdf'
        document.save(path, garbage=0, deflate=True)

    # 向模型送出正文前，证明正反变换与序列化没有改变原图、图注或其他墨迹。
    with open_pdf_without_review_annotations(source) as original, fitz.open(path) as working:
        for number, candidate in pages.items():
            _turn(working[number - 1], -candidate.angle % 360)
        serialized = working.tobytes(garbage=0, deflate=True)
        with fitz.open(stream=serialized, filetype='pdf') as roundtrip:
            for number in pages:
                _check_original_page(original[number - 1], roundtrip[number - 1], None, scale=2)
    return CaptionSpace(path, pages)


def _turn(page, angle):
    page.set_rotation(angle)
    page.remove_rotation()


def _check_original_page(original, written, allowed, *, scale):
    from .diagnostics import LocatedError
    if (original.rect, original.mediabox, original.cropbox, original.rotation) != (
            written.rect, written.mediabox, written.cropbox, written.rotation):
        raise ValueError(f'第{original.number + 1}页竖排图注还原后页面几何发生变化')
    matrix = fitz.Matrix(scale, scale)
    a, b = original.get_pixmap(matrix=matrix, alpha=False), written.get_pixmap(matrix=matrix, alpha=False)
    diff = ImageChops.difference(Image.frombytes('RGB', (a.width, a.height), a.samples),
                                 Image.frombytes('RGB', (b.width, b.height), b.samples))
    if allowed is not None:
        r = allowed * scale
        # 核验严格限制在有独立源绘制证据的图注带，图注带外不提供正文边缘像素容差。
        ImageDraw.Draw(diff).rectangle((math.ceil(r.x0), math.ceil(r.y0),
                                        math.floor(r.x1) - 1, math.floor(r.y1) - 1), fill=(0, 0, 0))
    if delta := diff.getbbox():
        number = original.number + 1
        error = LocatedError(f'第{number}页竖排图注还原后原页保护像素发生变化', [{
            'pages': [number], 'regions': [{'page': number, 'rect': [value / scale for value in delta]}],
        }], 'preservation')
        error.original_page_coordinates = True
        raise error


def _caption_trace(page, band, matrix):
    """提取工作图注或还原图注的真实绘制字符，用同一原页坐标逐字复核。"""
    items = []
    for span in page.get_texttrace():
        direction = fitz.Point(span['dir']) * matrix - fitz.Point(0, 0) * matrix
        for code, gid, point, _ in span['chars']:
            if chr(code).isspace() or not band.contains(fitz.Point(point)):
                continue
            items.append(((code, gid, span['font'], span['type'], span['color'], tuple(direction)),
                          tuple(fitz.Point(point) * matrix), span['size']))
    return items


def restore_caption_pages(candidate, space):
    """将译后页面恢复到原方向并记录可回读的原页字形位置。"""
    expected = {}
    with fitz.open(candidate) as written:
        for number, page in space.pages.items():
            old = written[number - 1]
            expected[number] = _caption_trace(old, page.upright_rect, ~page.to_upright)
            _turn(old, -page.angle % 360)
        data = written.tobytes(garbage=0, deflate=True)
    candidate.write_bytes(data)
    return expected


def verify_caption_pages(source, candidate, space, expected, edited_pages):
    evidence = []
    with open_pdf_without_review_annotations(source) as original, fitz.open(candidate) as written:
        for number, page in space.pages.items():
            allowed = page.original_rect if number in edited_pages else None
            a, b = original[number - 1], written[number - 1]
            actual = _caption_trace(b, page.original_rect, fitz.Matrix(1, 1))
            if len(actual) != len(expected[number]) or any(
                    before[0] != after[0] or abs(before[2] - after[2]) > .01
                    or any(abs(x - y) > .01 for x, y in zip(before[1], after[1]))
                    for before, after in zip(expected[number], actual)):
                raise ValueError(f'第{number}页竖排图注还原后字形、方向或原点发生变化')
            _check_original_page(a, b, allowed, scale=4)
            evidence.append({**page.record(), 'dpi': 288, 'outside_pixels_equal': True,
                             'glyph_positions_verified': len(actual)})
    return evidence


_TABLE_TITLE = re.compile(r'^Table\s+[A-Z]?\d+\s*[.:]', re.I)
_TABLE_NUMBER = re.compile(r'Table\s+[A-Z]?\d+', re.I)
_TABLE_NOTE = re.compile(r'^(?:[a-h]\s+[A-Z]|Note\s*[.:])')
_TURNS = {(0, -1): 90, (0, 1): 270}


def _upright_matrix(page, angle):
    if angle == 90:
        return fitz.Matrix(0, 1, -1, 0, page.rect.height, 0)
    return fitz.Matrix(0, -1, 1, 0, 0, page.rect.width)


def _ruled_table(page, detected, matrix, drawings):
    """用至少三条共端点细线核对检测表的原生边界，排除边栏分隔线。"""
    outline = detected * matrix
    rules = []
    for drawing in drawings:
        if (drawing['type'] != 's' or not 0 < drawing['width'] <= 1
                or len(drawing['items']) != 1 or drawing['items'][0][0] != 'l'):
            continue
        line = fitz.Rect(drawing['rect']) * matrix
        if (line.height > .01 or line.width < .85 * outline.width
                or abs(line.x0 - outline.x0) > 12 or abs(line.x1 - outline.x1) > 12
                or not outline.y0 - 6 <= line.y0 <= outline.y1 + 6):
            continue
        rules.append((line, drawing['seqno']))
    rules.sort(key=lambda rule: rule[0].y0)
    if len(rules) < 3:
        return None
    top, bottom = rules[0][0], rules[-1][0]
    if (bottom.y0 - top.y0 < 20 or abs(top.y0 - outline.y0) > 6
            or abs(bottom.y0 - outline.y1) > 6
            or max(line.x0 for line, _ in rules) - min(line.x0 for line, _ in rules) > 2
            or max(line.x1 for line, _ in rules) - min(line.x1 for line, _ in rules) > 2):
        return None
    return fitz.Rect(top.x0, top.y0, bottom.x1, bottom.y0), [seq for _, seq in rules]


def _table_caption_band(page, candidates, first, table_limit, matrix, angle, rule_paints, *, title):
    """仅纳入同向、同左端点的相邻续行，并核对带内绘制记录与链接。"""
    size = max(span['size'] for span in first[1]['spans'])
    selected = [first]
    for candidate in sorted(candidates, key=lambda member: member[0].y0):
        current, previous = candidate[0], selected[-1][0]
        if (current.y0 > previous.y0 and -.35 * size <= current.y0 - previous.y1 <= size
                and abs(current.x0 - first[0].x0) <= size
                and abs(max(span['size'] for span in candidate[1]['spans']) - size) <= .3):
            previous_text = ''.join(c['c'] for c in _chars(selected[-1][1])).rstrip()
            next_text = ''.join(c['c'] for c in _chars(candidate[1])).lstrip()
            if previous_text.endswith(('.', '!', '?')) or _TABLE_TITLE.match(next_text):
                break
            selected.append(candidate)
    raw = fitz.Rect(selected[0][0])
    for rect, _ in selected[1:]:
        raw |= rect
    writing = fitz.Rect(raw)
    if title:
        writing.y1 = min(writing.y1, table_limit - .5)
    else:
        writing.y0 = max(writing.y0, table_limit + .5)
    if writing.is_empty:
        return None
    source_band = raw * ~matrix
    source_writing = writing * ~matrix
    if any(source_band.intersects(link['from']) for link in page.get_links()):
        return None

    allowed = Counter(_origin_key(c['origin']) for _, line in selected for c in _chars(line)
                      if not c['c'].isspace())
    actual = Counter()
    for span in page.get_texttrace():
        if not fitz.Rect(span['bbox']).intersects(source_band):
            continue
        actual.update(_origin_key(origin) for code, _, origin, box in span['chars']
                      if not chr(code).isspace() and fitz.Rect(box).intersects(source_band))
    if actual != allowed:
        return None
    for seq, (kind, bounds) in enumerate(page.get_bboxlog()):
        if kind in {'fill-text', 'stroke-text'}:
            continue
        band = source_writing if seq in rule_paints else source_band
        if fitz.Rect(bounds).intersects(band):
            return None
    return {'angle': angle, 'to_upright': list(matrix), 'writing_rect': list(source_writing),
            'lines': [tuple(line['bbox']) for _, line in selected]}


def _filled_rectangle(drawing):
    """确认填充路径确实覆盖整个轴对齐矩形，而非仅外接框相同。"""
    if (drawing['type'] != 'f' or drawing['fill_opacity'] != 1
            or drawing.get('layer') or fitz.Rect(drawing['rect']).is_empty):
        return False
    items = drawing['items']
    if len(items) == 1:
        return items[0][0] == 're'
    if len(items) not in {3, 4} or any(item[0] != 'l' for item in items):
        return False
    r = drawing['rect']
    corners = {(r.x0, r.y0), (r.x0, r.y1), (r.x1, r.y0), (r.x1, r.y1)}
    start, end = [tuple(item[1]) for item in items], [tuple(item[2]) for item in items]
    edges = list(zip(start, end))
    if len(items) == 3:
        edges.append((end[-1], start[0]))
    return (set(start) | set(end) == corners and len(set(start)) == len(start)
            and end[:-1] == start[1:] and (len(items) == 3 or end[-1] == start[0])
            and all((a[0] == b[0]) != (a[1] == b[1]) for a, b in edges))


def _opaque_table_rectangles(page):
    """接受页级填充，或等同普通绘制的整页不透明隔离组中的填充。"""
    scopes = []
    for drawing in page.get_drawings(extended=True):
        level = drawing['level']
        while scopes and scopes[-1]['level'] >= level:
            scopes.pop()
        if drawing['type'] in {'clip', 'group'}:
            scopes.append(drawing)
            continue
        if scopes and not (len(scopes) == 1 and scopes[0]['level'] == 0
                           and scopes[0]['type'] == 'group' and scopes[0]['rect'] == page.rect
                           and scopes[0]['opacity'] == 1 and scopes[0]['blendmode'] == 'Normal'
                           and scopes[0]['isolated'] and not scopes[0]['knockout']
                           and not scopes[0].get('layer')):
            continue
        if level == len(scopes) and _filled_rectangle(drawing):
            yield drawing


def _title_apertures(page, rows, background):
    """两个写入范围内必须只有已确认的字形和同一原生底色。"""
    trace = page.get_texttrace()
    paints = page.get_bboxlog()
    by_paint = {}
    for span in trace:
        by_paint.setdefault(span['seqno'], Counter()).update(
            (code, _origin_key(origin)) for code, _, origin, _ in span['chars'] if not chr(code).isspace())
    apertures, allowed = [], Counter()
    for rect, line in rows:
        glyphs = Counter((ord(c['c']), _origin_key(c['origin']))
                         for c in _chars(line) if not c['c'].isspace())
        aperture = rect + (-.5, -.5, .5, .5)
        # 斜体末字可能超过原进宽。只有绘制操作独属于本行时，沿竖排
        # 阅读方向纳入其实际墨迹外框。共享绘制操作不能扩大掩膜。
        for seq, members in by_paint.items():
            if members and members <= glyphs and paints[seq][0] == 'fill-text':
                bbox = fitz.Rect(paints[seq][1])
                aperture.y0 = min(aperture.y0, bbox.y0)
                aperture.y1 = max(aperture.y1, bbox.y1)
        apertures.append(aperture)
        allowed.update(glyphs)
    if (apertures[0].intersects(apertures[1])
            or any(not background['rect'].contains(r) for r in apertures)
            or any(r.intersects(link['from']) for r in apertures for link in page.get_links())):
        return ()
    actual = Counter((code, _origin_key(origin)) for span in trace
                     for code, _, origin, box in span['chars'] if not chr(code).isspace()
                     and any(r.intersects(box) for r in apertures))
    intruding = any(
        seq != background['seqno'] and kind not in {'fill-text', 'stroke-text'}
        and any(r.intersects(bounds) for r in apertures)
        for seq, (kind, bounds) in enumerate(paints))
    return apertures if actual == allowed and not intruding else ()


def _split_filled_titles(page, tables, native):
    """实心底色中的独立表号及下一行题名，须由两道原生表线和同向表头共同确认。"""
    fills = list(_opaque_table_rectangles(page))
    # 用高对比的浅色底和深色表线缩小候选范围，颜色不参与正文分类。
    backgrounds = [d for d in fills if min(d['fill']) >= .8
                   and any((box & d['rect']).get_area() >= .85 * box.get_area()
                           and box.get_area() > 0 for box in tables)]
    rules = [d for d in fills if max(d['fill']) <= .2]
    matches = []
    for angle in _TURNS.values():
        matrix = _upright_matrix(page, angle)
        members = [(fitz.Rect(line['bbox']) * matrix, line,
                    ''.join(c['c'] for c in _chars(line)).strip())
                   for line in native if _TURNS[tuple(line['dir'])] == angle]
        for background in backgrounds:
            panel = background['rect'] * matrix
            top_rows = [(r, line, text) for r, line, text in members if panel.contains(r)
                        and r.y0 - panel.y0 <= 3 * line['spans'][0]['size']]
            labels = [(r, line) for r, line, text in top_rows if _TABLE_NUMBER.fullmatch(text)
                      and all(s['flags'] & fitz.TEXT_FONT_BOLD for s in line['spans'])]
            if len(labels) != 1:
                continue
            label, label_line = labels[0]
            size = label_line['spans'][0]['size']
            if max(label.x0 - panel.x0, label.y0 - panel.y0) > size:
                continue
            descriptions = [(r, line) for r, line, text in top_rows
                            if .5 <= r.y0 - label.y1 <= .65 * size
                            and abs(r.x0 - label.x0) <= .5
                            and all(s['flags'] & fitz.TEXT_FONT_ITALIC
                                    and abs(s['size'] - size) <= .3 for s in line['spans'])
                            and not re.match(r'Table\b', text, re.I)
                            and (text == 'Continued' or len(re.findall(r'[A-Za-z]+', text)) >= 4)]
            if len(descriptions) != 1:
                continue
            description, description_line = descriptions[0]
            thin = [d['rect'] * matrix for d in rules if d['seqno'] > background['seqno']]
            thin = [r for r in thin if 0 < r.height <= 1 and r.y1 <= panel.y1 + 1
                    and r.x0 >= panel.x0 - .5 and r.x1 <= panel.x1 + .5]
            main_rules = [r for r in thin if max(abs(r.x0 - panel.x0), abs(r.x1 - panel.x1)) <= .5]
            header_rules = [r for r in main_rules if .5 <= r.y0 - description.y1 <= size]
            if len(header_rules) != 1:
                continue
            header_rule = header_rules[0]
            # 表头下方允许一条整线，也允许多条共线色条；须存在至少四个
            # 横向分离的原生表头词组和下方单独的数据行。
            lower_edges = {r.y0 for r in thin if r.width >= .4 * panel.width
                           and size <= r.y0 - header_rule.y1 <= 4 * size}
            if len(lower_edges) != 1:
                continue
            edge = lower_edges.pop()
            columns = {}
            for r, line, text in members:
                if (header_rule.y1 <= r.y0 and r.y1 <= edge and panel.contains(r)
                        and any(ch.isalpha() for ch in text)):
                    baseline = (fitz.Point(line['spans'][0]['origin']) * matrix).y
                    columns.setdefault(round(baseline * 4), set()).add(round(r.x0 / size))
            if (not any(len(row) >= 4 for row in columns.values())
                    or sum(panel.contains(r) and r.y0 > edge for r, _, _ in members) < 4):
                continue
            rows = [(fitz.Rect(line['bbox']), line) for line in (label_line, description_line)]
            apertures = _title_apertures(page, rows, background)
            if not apertures:
                continue
            preserved_table = fitz.Rect(panel.x0, header_rule.y0, panel.x1,
                                        max([panel.y1, *(r.y1 for r in main_rules)])) * ~matrix
            matches.append(({tuple(r): {'angle': angle, 'to_upright': list(matrix),
                                        'writing_rect': list(r), 'table_rect': list(preserved_table),
                                        'background_rect': list(background['rect']),
                                        'aperture_rect': list(aperture)}
                             for (r, _), aperture in zip(rows, apertures)},
                            [preserved_table]))
    return matches[0] if len(matches) == 1 else ({}, [])


def fill_table_title_apertures(boxes, rotations):
    """仅在同一已取证表框上移除两行题注的原字框及栅格抗锯齿边缘。"""
    from .safe_text import subtract_rectangles

    bands = [rotation for rotation in rotations.values() if 'background_rect' in rotation]
    if not bands:
        return boxes
    background = fitz.Rect(bands[0]['background_rect'])
    apertures = [fitz.Rect(band['aperture_rect']) for band in bands]
    protected = []
    for box in boxes:
        rect = fitz.Rect(box['rect'])
        if (box['kind'] == 'table' and not rect.is_empty
                and (rect & background).get_area() >= .85 * rect.get_area()):
            protected.extend({**box, 'rect': list(part)} for part in subtract_rectangles(rect, apertures))
        else:
            protected.append(box)
    return protected


def verify_filled_table_captions(original, written, units):
    """原样保护底色绘制和表体，并在两个分辨率核对两条题注行框之外的像素。"""
    from .diagnostics import LocatedError

    scopes = {}
    for unit in units:
        band = unit.get('local_rotation', {})
        if 'background_rect' in band:
            scopes.setdefault(unit['frames'][0]['page'], []).append(band)

    for number, bands in scopes.items():
        a, b = original[number - 1], written[number - 1]
        background = fitz.Rect(bands[0]['background_rect'])
        table = fitz.Rect(bands[0]['table_rect'])
        apertures = [fitz.Rect(band['aperture_rect']) for band in bands]
        signatures = []
        for page in (a, b):
            paints = {seq for seq, (kind, rect) in enumerate(page.get_bboxlog())
                      if kind not in {'fill-text', 'stroke-text'}
                      and any(r.intersects(rect) for r in apertures)}
            matches = [{k: v for k, v in d.items() if k != 'seqno'} for d in _opaque_table_rectangles(page)
                       if d['rect'] == background and paints == {d['seqno']}]
            signatures.append(matches[0] if len(matches) == 1 else None)
        if signatures[0] is None or signatures[0] != signatures[1]:
            raise LocatedError(f'第{number}页竖排表题底色绘制发生变化', [{
                'pages': [number], 'regions': [{'page': number, 'rect': list(background)}],
            }], 'preservation')

        for scale in (2, 4):
            # 先整页渲染再按像素中心取样，避免裁切使透明组的光栅起点变化。
            bounds = tuple(math.ceil(value * scale - .5) for value in background | table)
            images = []
            for page in (a, b):
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                images.append(Image.frombytes('RGB', (pix.width, pix.height), pix.samples).crop(bounds))
            diff = ImageChops.difference(*images)
            mask = ImageDraw.Draw(diff)
            for aperture in apertures:
                l, t, r, d = (math.ceil(v * scale - .5) for v in aperture)
                mask.rectangle((l - bounds[0], t - bounds[1], r - bounds[0] - 1, d - bounds[1] - 1),
                               fill=(0, 0, 0))
            if changed := diff.getbbox():
                x0, y0, x1, y1 = changed
                rect = [(bounds[0] + x0) / scale, (bounds[1] + y0) / scale,
                        (bounds[0] + x1) / scale, (bounds[1] + y1) / scale]
                raise LocatedError(f'第{number}页竖排表体或底色保护像素发生变化', [{
                    'pages': [number], 'regions': [{'page': number, 'rect': rect}],
                }], 'preservation')
    return sorted(scopes)


def rotated_table_bands(page, boxes, *, filled=False):
    """输出可单独重排的表题/表注行和必须独立保护的原生表线。"""
    tables = [fitz.Rect(box['rect']) for box in boxes if box['kind'] == 'table']
    if not tables:
        return {}, []
    native = [line for block in page.get_text('rawdict',
              flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']
              for line in block.get('lines', []) if tuple(line['dir']) in _TURNS]
    if not native:
        return {}, []
    drawings = page.get_drawings()
    proposed = {}
    for angle in _TURNS.values():
        matrix = _upright_matrix(page, angle)
        members = [(fitz.Rect(line['bbox']) * matrix, line) for line in native
                   if _TURNS[tuple(line['dir'])] == angle]
        for detected in tables:
            evidence = _ruled_table(page, detected, matrix, drawings)
            if evidence is None:
                continue
            table, rules = evidence
            centers = [(r, l) for r, l in members if (r.tl + r.br) * .5 in table]
            if len(centers) < 8 or len({round(r.y0) for r, _ in centers}) < 3:
                continue
            aligned = [(r, l) for r, l in members if abs(r.x0 - table.x0) <= 12
                       and r.x1 <= table.x1 + .65 * max(s['size'] for s in l['spans'])]
            text = lambda line: ''.join(c['c'] for c in _chars(line)).strip()
            tops = [(r, l) for r, l in aligned if r.y1 <= table.y0 and
                    table.y0 - r.y1 <= 3 * max(s['size'] for s in l['spans'])]
            titles = [item for item in tops if _TABLE_TITLE.match(text(item[1]))]
            if len(titles) != 1:
                continue
            paints = {i: fitz.Rect(bounds) for i, (_, bounds) in enumerate(page.get_bboxlog())
                      if i in rules}
            top_edge = min((r * matrix).y0 for r in paints.values())
            title = _table_caption_band(page, tops, titles[0], top_edge, matrix, angle, paints,
                                        title=True)
            if title is None:
                continue
            bottoms = [(r, l) for r, l in aligned if r.y0 >= table.y1 - .25 and
                       r.y0 - table.y1 <= 3 * max(s['size'] for s in l['spans'])]
            footnotes = [item for item in bottoms if _TABLE_NOTE.match(text(item[1]))]
            bands = [title]
            if len(footnotes) == 1:
                bottom_edge = max((r * matrix).y1 for r in paints.values())
                note = _table_caption_band(page, bottoms, footnotes[0], bottom_edge, matrix, angle, paints,
                                           title=False)
                if note is not None:
                    bands.append(note)
            proposed[angle, tuple(rules)] = bands, list(paints.values())
    # 同一标题/脚注可能靠近多组线；证据归属不唯一时不选较近候选。
    if not proposed and filled:
        return _split_filled_titles(page, tables, native)
    if len(proposed) != 1:
        return {}, []
    bands, strokes = next(iter(proposed.values()))
    native_table = fitz.Rect(strokes[0])
    for stroke in strokes[1:]:
        native_table |= stroke
    return {line: {**{key: value for key, value in band.items() if key != 'lines'},
                   'table_rect': list(native_table)}
            for band in bands for line in band['lines']}, strokes


def group_rotated_captions(blocks, groups):
    """同一局部坐标带仅产生一个段落，标题与表下说明各自独立。"""
    by_block, members = {}, {}
    for block in blocks:
        if 'local_rotation' not in block:
            continue
        rotation = block['local_rotation']
        key = block['page'], tuple(rotation['writing_rect'])
        by_block[block['id']] = key
        members.setdefault(key, []).append(block)
    if not members:
        return groups

    ordered = {}
    for key, seq in members.items():
        matrix = fitz.Matrix(*seq[0]['local_rotation']['to_upright'])
        ordered[key] = [b['id'] for b in sorted(seq, key=lambda b: (
            (fitz.Rect(b['rect']) * matrix).y0, (fitz.Rect(b['rect']) * matrix).x0))]
    result, seen = [], set()
    for group in groups:
        remainder = []
        for sid in group:
            key = by_block.get(sid)
            if key is None:
                remainder.append(sid)
                continue
            if remainder:
                result.append(remainder)
                remainder = []
            if key not in seen:
                result.append(ordered[key])
                seen.add(key)
        if remainder:
            result.append(remainder)
    return result


def upright_unit(unit):
    """复制局部排版需要的几何，源段落始终使用实际 PDF 坐标核验和擦除。"""
    from statistics import median

    rotation = unit['local_rotation']
    matrix = fitz.Matrix(*rotation['to_upright'])
    rect = lambda box: list(fitz.Rect(box) * matrix)

    def part_in_frame(part):
        if any(key in part for key in ('strokes', 'url_fragments', 'citation_fragments', 'source_url')):
            raise ValueError('竖排表注含尚无法核验的复合绘制或链接')
        chars = [{**char, 'origin': list(fitz.Point(char['origin']) * matrix),
                  'rect': rect(char['rect'])} for char in part['chars']]
        baseline = median(char['origin'][1] for char in chars)
        return {**part, 'chars': chars, 'rect': rect(part['rect']), 'baseline': baseline}

    slots = [[part_in_frame(part) for part in slot] for slot in unit['slots']]
    anchors = unit.get('_upright_bound_anchors')
    if anchors is None:
        anchors = [part_in_frame(anchor) for anchor in unit['anchors']]
    frames = unit['frames']
    bounds = fitz.Rect(rotation['writing_rect'])
    obstacles = {tuple(v) for frame in frames for v in frame.get('obstacles', [])}
    frame = {**frames[0], 'rect': rect(bounds), 'indent': 0,
             'weight': sum(f['weight'] for f in frames),
             'obstacles': [rect(box) for box in sorted(obstacles)]}
    if len(frames) > 1:
        frame['leading'] = min(f['size'] for f in frames) * 1.13
    return {**unit, 'slots': slots, 'anchors': anchors, 'frames': [frame]}


def local_caption_placements(unit, target, font, minimum, bold):
    """文字方向只用于局部带内排版，输出定位框仍在原 PDF 坐标内。"""
    from .paragraph_layout import fit_paragraph

    working = upright_unit(unit)
    rotation = unit['local_rotation']
    transform = ~fitz.Matrix(*rotation['to_upright'])
    return [{**item, 'rect': list(fitz.Rect(item['rect']) * transform),
             'from_upright': list(transform)}
            for item in fit_paragraph(working, target, font, minimum, bold)]
