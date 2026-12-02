"""将正文删除范围和排字范围分离，保留原始引用/公式字符。"""
from .font_geometry import open_source_pdf

import pymupdf as fitz
import math
import re
from PIL import Image, ImageChops


def page_pixels(page):
    """统一在整页 144 dpi 渲染后取样，避免逐块重渲染改变图片插值相位。"""
    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
    return Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples)


def _separate_panel_title_ink(page, box, captions):
    """用原显示列表判断紧邻图框上沿的抗锯齿像素是否仅来自待译子图标题。"""
    titles = [block for block in captions if block['kind'] == 'caption'
              and 0 <= box.y0 - block['rect'][3] < .5
              and min(box.x1, block['rect'][2]) > max(box.x0, block['rect'][0])]
    if not titles:
        return box
    # 原点与字符共同标识源字形；同一个绘制操作含有其他文字时整项保留。
    origins = {(ord(char['text']), tuple(char['origin'])) for block in titles
               for part in block.get('parts', ()) for char in part.get('chars', ())
               if len(char['text']) == 1}
    if not origins:
        return box
    paints = page.get_bboxlog()
    spans = {}
    for span in page.get_texttrace():
        spans.setdefault(span['seqno'], set()).update(
            (char[0], tuple(char[2])) for char in span['chars'])
    title_ink = {seq for seq, chars in spans.items() if chars and chars <= origins
                 and paints[seq][0] in {'fill-text', 'stroke-text'}
                 and fitz.Rect(paints[seq][1]).intersects(box)}
    if not title_ink:
        return box
    edge = max(paints[seq][1][3] for seq in title_ink)
    strip = fitz.Rect(box.x0, box.y0, box.x1, edge)
    # 拟调整的整条边带如有任意其他绘制（包括图线、图片或另一段文字），
    # 原检测框整体保留。整页与剩余图框仍按相同分辨率、零色差检查。
    if edge >= box.y1 or any(i not in title_ink and fitz.Rect(bounds).intersects(strip)
                             for i, (_, bounds) in enumerate(paints)):
        return box
    return fitz.Rect(box.x0, edge, box.x1, box.y1)


def separate_caption_edges(source, protected, blocks, *, journal_family=None):
    """收紧误罩住图注或续表标记的检测框，不更改源对象或持久版面计划。

    处理覆盖了下方图注、续表标记、上方表注或 CSIRO Box 通讯作者说明的检测边界。
    移出的条带必须没有图形或这些已识别文本以外的字符。证据不足时保留原框。
    """
    result = []
    with open_source_pdf(source) as document:
        for region in protected:
            box = fitz.Rect(region['rect'])
            kind = region.get('kind')
            if kind not in {'figure', 'table'}:
                result.append(region)
                continue
            page_blocks = [b for b in blocks if b['page'] == region['page']]
            if kind == 'figure':
                actual = _separate_panel_title_ink(document[region['page'] - 1], box, page_blocks)
                if actual != box:
                    region = {**region, 'rect': list(actual), 'caption_edge_original_rect': list(box)}
                    box = actual
            captions, continuations, box_leadins = [], [], []
            for block in page_blocks:
                label = fitz.Rect(block['rect'])
                if not box.intersects(label):
                    continue
                if block['kind'] == 'caption':
                    captions.append(label)
                elif kind == 'table' and block['kind'] == 'body' and block.get('text') == '(Continues)':
                    continuations.append(label)
                elif (journal_family == 'csiro' and kind == 'figure' and block['kind'] == 'body'
                      and label.y0 < box.y0 < label.y1 < box.y1
                      and block.get('text', '').startswith('The corresponding authors (and email addresses)')
                      and re.search(r'\{[A-Z]{1,4}\}[^@;]*\([\w.+-]+@[\w.-]+\)', block['text'])
                      and any(title['page'] == block['page'] and title['kind'] == 'caption'
                              and re.match(r'Box\s+\d+\.', title.get('text', ''))
                              and 0 <= label.y0-title['rect'][3] <= 3*label.height
                              and min(label.x1, title['rect'][2]) - max(label.x0, title['rect'][0]) > .5*label.width
                              for title in blocks)):
                    # 编号 Box 和原生邮箱确认是框首说明；后续姓名与邮箱仍在保护区。
                    box_leadins.append(label)
            above = [r for r in captions if kind == 'table' and r.y0 <= box.y0 < r.y1 < box.y1]
            above.extend(box_leadins)
            below = [r for r in captions + continuations if box.y0 < r.y0 < box.y1 <= r.y1]
            if not above and not below:
                result.append(region)
                continue
            top = max((r.y1 for r in above), default=box.y0)
            bottom = min((r.y0 for r in below), default=box.y1)
            page = document[region['page'] - 1]
            graphics = [fitz.Rect(rect) for paint, rect in page.get_bboxlog()
                        if paint in {'fill-image', 'fill-path', 'stroke-path', 'fill-shade'}]
            chars = [fitz.Rect(c['bbox'])
                     for b in page.get_text('rawdict', flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']
                     for line in b.get('lines', []) for span in line['spans'] for c in span['chars']]
            # 分别核实上下条带。一侧有真实表线或单元格文字，不妨碍另一侧独立核验。
            for labels, strip in ((above, fitz.Rect(box.x0, box.y0, box.x1, top)),
                                  (below, fitz.Rect(box.x0, bottom, box.x1, box.y1))):
                if not labels:
                    continue
                blocked = any(r.intersects(strip) for r in graphics) or any(
                    r.intersects(strip) and not any(label.contains(r) for label in labels) for r in chars)
                if blocked and labels is above:
                    top = box.y0
                elif blocked:
                    bottom = box.y1
            if top < bottom and (top, bottom) != (box.y0, box.y1):
                region = {**region, 'rect': [box.x0, top, box.x1, bottom],
                          'caption_edge_original_rect': region.get('caption_edge_original_rect', list(box))}
            result.append(region)
    return result


def restore_default_color_spaces(page, source_page):
    """删除引擎会清理隐式使用的默认色彩空间；恢复源定义而非重配颜色。

    DeviceCMYK/RGB/Gray 绘制命令并不显式引用 Default* 名称，但仍受它们
    控制。恢复页面定义和已核实来源的直接 Form 私有定义。源对象编号在
    当前工作流中保持不变；调用后须重新加载页面读取恢复的资源。
    """
    source, target = source_page.parent, page.parent
    names = ('DefaultGray', 'DefaultRGB', 'DefaultCMYK')
    prefix = 'Resources/ColorSpace/'

    def restore(ref, source_ref):
        changed = False
        for name in names:
            key = prefix + name
            expected = source.xref_get_key(source_ref, key)
            if expected[0] != 'null' and target.xref_get_key(ref, key) != expected:
                # xref_set_key 不能穿过间接字典；沿现有引用定位后再写定义。
                owner, path = ref, ''
                for part in ('Resources', 'ColorSpace'):
                    kind, value = target.xref_get_key(owner, path + part)
                    if kind == 'xref':
                        owner, path = int(value.split()[0]), ''
                    else:
                        path += part + '/'
                target.xref_set_key(owner, path + name, expected[1])
                changed = True
        return changed

    changed = restore(page.xref, source_page.xref)
    source_forms = {f'/{name}': ref for ref, name, owner, _ in source_page.get_xobjects() if not owner}
    if not any(source.xref_get_key(ref, prefix + name)[0] != 'null'
               for ref in source_forms.values() for name in names):
        return changed
    target_forms = {f'/{name}': ref for ref, name, owner, _ in page.get_xobjects() if not owner}
    if not target_forms:
        return changed

    from .vector_precision import _operations

    def placements(form_page, forms):
        geometry = {ref: tuple(form_page.parent.xref_get_key(ref, field) for field in ('BBox', 'Matrix'))
                    for ref in forms.values()}
        for args, op, _, _, ctm in _operations(form_page.read_contents()):
            if op == b'Do' and args[0] in forms:
                ref = forms[args[0]]
                yield ref, (ctm, geometry[ref])

    # 删除能重命名或复制 Form，名称与编号不能作为身份。候选的每一处
    # 调用都须以实际 CTM、BBox 及 Matrix 指向同一个唯一的原 Form。
    originals = {}
    for ref, key in placements(source_page, source_forms):
        originals.setdefault(key, set()).add(ref)
    matches = {}
    for ref, key in placements(page, target_forms):
        old = originals.get(key, set())
        matches.setdefault(ref, set()).add(next(iter(old)) if len(old) == 1 else None)
    for ref, candidates in matches.items():
        if len(candidates) == 1 and None not in candidates:
            changed |= restore(ref, next(iter(candidates)))
    return changed


def verify_fixed_ink(source, written, reference_bytes, protected, editable):
    """逐像素核验原字体字形；正文与上标混合像素使用删除正文后的基准。

    基准在逐字符确认安全删除、恢复原字体和默认色彩空间后、插入任何
    译文前保存。只有原正文墨迹与固定字形墨迹实际重叠的像素才使用该
    基准；其他固定像素直接与原 PDF 比较。不忽略差异、不放宽颜色容差。
    """
    from .font_geometry import source_anchor_masks
    fixed_masks, supported = source_anchor_masks(source, protected)
    # 已证实为空轮廓的换行软连字符不应使同一正文行的真实墨迹丢失。
    body_masks, _ = source_anchor_masks(source, editable, allow_blank_soft_hyphen=True)
    evidence = []
    with open_source_pdf(source) as original, fitz.open(written) as output, \
            fitz.open(stream=reference_bytes, filetype='pdf') as reference:
        for number, mask in fixed_masks.items():
            def pixels(document):
                pix = document[number - 1].get_pixmap(matrix=fitz.Matrix(4, 4), alpha=False)
                return Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
            fixed = mask.point(lambda value: 255 if value else 0)
            body = body_masks.get(number, Image.new('L', mask.size)).point(lambda value: 255 if value else 0)
            overlap = ImageChops.multiply(fixed, body)
            expected = Image.composite(pixels(reference), pixels(original), overlap)
            difference = ImageChops.multiply(ImageChops.difference(expected, pixels(output)), fixed.convert('RGB'))
            if difference.getbbox():
                raise ValueError(f'第{number}页固定字形墨迹像素改变，拒绝发布候选')
            evidence.append({'page': number, 'fixed_ink_pixels': fixed.histogram()[255],
                             'body_overlap_pixels': overlap.histogram()[255]})
    return supported, evidence


def region_pixels(image, rect):
    # 整页144dpi取样中，用像素中心确定归属；向外取整会把保护框外
    # 紧邻图注的首行像素纳入图组，误触发整图重放。此处不允许色差，
    # 只排除中心确实位于矩形之外的像素；全页差异另由正文区域门禁检查。
    box = fitz.Rect(rect) * 2
    bounds = tuple(math.ceil(value - .5) for value in box)
    return image.crop(bounds).tobytes()


def fixed_characters(part):
    """公式块与行内锚点使用同一批原字符；图表等整区保护不拆分。"""
    if 'chars' in part:
        return part['chars']
    if part.get('kind') == 'formula' or part.get('preserve_reason') == '用户选择跳过，保留原文':
        # 明确跳过的原文块也按真实字符保护；其多行外接框可能罩住
        # 同行的独立小标题，不能把框内空白一起当作不可触及的文字。
        return [char for child in part.get('parts', []) for char in child.get('chars', [])]
    return []


def fixed_text_rectangles(part):
    """保护每个完整原字框，仅合并相邻且上下边界相同的矩形。

    同一基线的括号、竖线和普通符号高度可能不同。把它们按基线合成
    一个大外框，会把高符号两侧的空白及下一行正文也误判成公式。
    这里保留字框的精确并集，不缩小任何原字符保护范围。
    """
    rectangles = []
    for char in fixed_characters(part):
        # 空白字符没有可见墨迹，其字体外框可能伸入下一行；不能让空格
        # 的空框将待翻译正文误算成公式。非空字形仍保留完整原字框。
        if 'text' in char and not char['text'].strip():
            continue
        rect = fitz.Rect(char['rect'])
        if not rect.is_empty:
            rectangles.append(rect)
    merged = []
    for rect in sorted(rectangles, key=lambda r: (r.y0, r.y1, r.x0)):
        if (merged and rect.y0 == merged[-1].y0 and rect.y1 == merged[-1].y1
                and rect.x0 <= merged[-1].x1):
            merged[-1] |= rect
        else:
            merged.append(rect)
    return merged or [fitz.Rect(part['rect'])]


def subtract_rectangles(rect, obstacles):
    """从矩形扣除障碍物，返回互不相交的剩余矩形，不舍弃可见细缝。"""
    pieces = [fitz.Rect(rect)]
    for obstacle in obstacles:
        remaining = []
        for piece in pieces:
            cut = piece & fitz.Rect(obstacle)
            if cut.is_empty:
                remaining.append(piece)
                continue
            remaining.extend(r for r in (
                fitz.Rect(piece.x0, piece.y0, piece.x1, cut.y0),
                fitz.Rect(piece.x0, cut.y1, piece.x1, piece.y1),
                fitz.Rect(piece.x0, cut.y0, cut.x0, cut.y1),
                fitz.Rect(cut.x1, cut.y0, piece.x1, cut.y1)) if not r.is_empty)
        pieces = remaining
    return pieces


def writing_rectangles(rect, obstacles):
    """枚举障碍物边缘确定的可写矩形，允许候选之间重叠。

    删除用的不相交小片不能直接当排字区域：侧边上标会把右侧整行人为切成
    上下两片。此处按候选 x 区间合并可用 y 范围，找回完整行高；最终每个
    原文字行只选一个候选，不能利用相互重叠的候选重复填字。
    """
    outer = fitz.Rect(rect)
    cuts = [outer & fitz.Rect(o) for o in obstacles if outer.intersects(fitz.Rect(o))]
    xs = sorted({outer.x0, outer.x1, *(x for c in cuts for x in (c.x0, c.x1))})
    result = []
    for i, x0 in enumerate(xs):
        for x1 in xs[i + 1:]:
            spans = [(outer.y0, outer.y1)]
            for cut in cuts:
                if cut.x0 >= x1 or cut.x1 <= x0:
                    continue
                spans = [(a, b) for lo, hi in spans
                         for a, b in ((lo, min(hi, cut.y0)), (max(lo, cut.y1), hi)) if b > a]
            result.extend(fitz.Rect(x0, lo, x1, hi) for lo, hi in spans)
    return result


def safe_erase_rectangles(editable, protected, source=None):
    """每个删除框仅触及正文；每个待译非空字符必须至少被一个框触及。

    MuPDF 会删除与框相交的整字，所以无需覆盖整字外框。相邻引用的字框
    可以与正文重叠，只要正文还有不触碰引用的局部区域即可。无法证明安全
    时明确失败，不把未删除原文留在译文下面。这里不移动或重绘任何固定字符。
    """
    result, ligatures, zero_ink = [], {}, {}
    if source is not None:
        from .font_geometry import open_source_for_editing
        document, _ = open_source_for_editing(source)
        metrics = {}
        with document:
            for number, page in enumerate(document, 1):
                # 零 advance 的组合重音仍有墨迹，不能与合字续字符混同。
                # 只有原字体绑定成功、确有非空轮廓时才建立可删除字框；
                # 最终实际删除检查继续核验该字符确已消失。
                from .font_geometry import _source_anchor_glyphs
                glyph_cache = {}
                for part in editable:
                    if part['page'] != number:
                        continue
                    for c in part['chars']:
                        if not fitz.Rect(c['rect']).is_empty:
                            continue
                        import unicodedata
                        if not unicodedata.combining(c['text']):
                            continue
                        glyphs = _source_anchor_glyphs(page, [c], glyph_cache)
                        if glyphs and len(glyphs) == 1 and not fitz.Rect(glyphs[0]['rect']).is_empty:
                            ink = fitz.Rect(glyphs[0]['rect'])
                            # MuPDF 删除测试还需覆盖零宽原点；与原墨迹一起
                            # 构成范围，并照常扣除所有固定对象。
                            ink |= fitz.Rect(c['origin'][0]-.02, c['rect'][1],
                                             c['origin'][0]+.02, c['rect'][3])
                            zero_ink[(number, c['text'], tuple(c['origin']))] = ink
                for block in page.get_text('rawdict')['blocks']:
                    for line in block.get('lines', []):
                        for span in line['spans']:
                            for c in span['chars']:
                                metrics.setdefault((number, c['c'], tuple(c['origin'])), []).append(c['bbox'])
                parts = []
                for span in page.get_texttrace():
                    leader = None
                    for item in span['chars']:
                        if item[1] >= 0:
                            leader = item
                            # rawdict 会把 Unicode ﬁ/ﬂ 等拆成零宽续字符，
                            # trace 却仍是单个合字（没有 gid=-1）。只采用
                            # Unicode 标准合字分解且原主字符/原点唯一的证据。
                            if 0xFB00 <= item[0] <= 0xFB06:
                                import unicodedata
                                text = unicodedata.normalize('NFKD', chr(item[0]))
                                boxes = metrics.get((number, text[0], tuple(item[2])), [])
                                if len(boxes) == 1:
                                    parts.extend((c, boxes[0][2], item[2][1], boxes[0])
                                                 for c in text[1:])
                        elif leader is not None:
                            # MuPDF 用 glyph_id=-1 明确表示合字的续字符。
                            # rawdict 的续字符位于主字形右边界，且没有独立宽度；
                            # 删除主字形即可删除整个合字，不能把零宽字当漏译跳过。
                            # TrueType 的 PDF /Widths 可对字宽取整，trace 使用
                            # 字体内部宽度，两者会相差约 0.002 pt。续字符原点
                            # 来自 rawdict 的主字形右边界，因此用唯一对应的
                            # 原主字框定位；不扩大容差，也不把邻字当作合字。
                            boxes = metrics.get((number, chr(leader[0]), tuple(leader[2])), [])
                            box = boxes[0] if len(boxes) == 1 else leader[3]
                            parts.append((chr(item[0]), box[2], item[2][1], box))
                ligatures[number] = parts
        # 删除计划与实际删除必须使用同一临时字体指标。只采纳原字符和
        # 原点唯一匹配的新框，包括扩大后的框：CFF 求和号的临时字框可
        # 向下伸入下一行，仍用旧框会误删公式。此改动仅影响删除避让，
        # 不修改持久化计划或最终字形/像素核验；字体归一化已验证画面不变。
        protected = [{**p, 'chars': [
            {**c, 'rect': list(matches[0])} if len(matches := metrics.get(
                (p['page'], c['text'], tuple(c['origin'])), [])) == 1 else c
            for c in fixed_characters(p)]} if fixed_characters(p) else p for p in protected]
    for part in editable:
        obstacles = [rect for p in protected if p['page'] == part['page']
                     for rect in fixed_text_rectangles(p)]
        bounds = fitz.Rect(part['rect'])
        for c in part['chars']:
            ink = zero_ink.get((part['page'], c['text'], tuple(c['origin'])))
            if ink is not None:
                bounds |= ink
        pieces = subtract_rectangles(bounds, obstacles)
        # 内缩只为避开 PDF 浮点边界；完整触字证明使用实际内缩结果。
        patches = [fitz.Rect(r.x0 + .01, r.y0 + .01, r.x1 - .01, r.y1 - .01)
                   for r in pieces if r.width > .02 and r.height > .02]
        for char in part['chars']:
            footprint = fitz.Rect(zero_ink.get(
                (part['page'], char['text'], tuple(char['origin'])), char['rect']))
            if footprint.is_empty:
                matches = [box for text, x, y, box in ligatures.get(part['page'], [])
                           if text == char['text'] and abs(x - char['origin'][0]) < .001
                           and abs(y - char['origin'][1]) < .001
                           and any(abs(c['rect'][0]-box[0]) < .001
                                   and abs(c['rect'][2]-x) < .001
                                   and abs(c['origin'][1]-y) < .001
                                   and c['rect'][2] > c['rect'][0] for c in part['chars'])]
                if not matches:
                    # 与原字形绑定采用相同证据：不同 ToUnicode 可使续字符
                    # 文本不一致，但 gid=-1 的右边界和基线仍确定其主字形。
                    # 同一待删片段必须确实包含该非零宽主字形，不能把孤立的
                    # 零宽字符当成已删除，也不因此扩大实际删除矩形。
                    matches = [box for _, x, y, box in ligatures.get(part['page'], [])
                               if abs(x-char['origin'][0]) < .001
                               and abs(y-char['origin'][1]) < .001
                               and any(abs(c['rect'][0]-box[0]) < .001
                                       and abs(c['rect'][2]-x) < .001
                                       and abs(c['origin'][1]-y) < .001
                                       and c['rect'][2] > c['rect'][0] for c in part['chars'])]
                if len(matches) == 1:
                    footprint = fitz.Rect(matches[0])
            if char['text'].strip() and not any(footprint.intersects(r) for r in patches):
                from .diagnostics import LocatedError
                raise LocatedError(f'第{part["page"]}页正文字符没有安全删除范围：{char["text"]!r}',
                    [{'source': part.get('text', char['text']), 'pages': [part['page']],
                      **({'source_block': part['source_block']} if 'source_block' in part else {}),
                      'character': char['text'], 'origin': char['origin'],
                      'regions': [{'page': part['page'], 'rect': char['rect']}]}], 'preservation')
        result.extend({'page': part['page'], 'rect': list(r)} for r in patches)
    return result


def verify_text_erased(page, editable, protected):
    """插入中文前核验：原正文已删除，固定字符仍位于原坐标。

    坐标容差仅覆盖 PDF 数值序列化误差；最终另有原保护区域严格像素核验。
    此检查也覆盖没有分配到中文的原文行，避免短译文掩盖残留英文。
    """
    from .diagnostics import LocatedError
    chars = [c for block in page.get_text('rawdict')['blocks'] for line in block.get('lines', [])
             for span in line['spans'] for c in span['chars']]
    # 毫磅网格只用于索引加速；边界相邻格也检索，最终仍用原来的
    # <0.001 pt 精确容差。大页不再为每个字符遍历全页所有字符。
    cells = {}
    for c in chars:
        x, y = (math.floor(v * 1000) for v in c['origin'])
        cells.setdefault((c['c'], x, y), []).append(c)
    def present(char):
        x, y = (math.floor(v * 1000) for v in char['origin'])
        return any(max(abs(a - b) for a, b in zip(c['origin'], char['origin'])) < .001
                   for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                   for c in cells.get((char['text'], x + dx, y + dy), []))
    def evidence(part, char):
        return {'id': part.get('id'), 'source': part.get('text', char['text']),
                'pages': [page.number + 1], 'character': char['text'],
                'origin': char['origin'],
                'regions': [{'page': page.number + 1, 'rect': char['rect']}]}
    remaining = [{**evidence(p, c), 'source_block': p.get('source_block')} for p in editable for c in p['chars']
                 if c['text'].strip() and present(c)]
    if remaining:
        raise LocatedError(f'第{page.number + 1}页仍有未删除的待译原文', remaining, 'preservation')
    missing = [evidence(p, c) for p in protected for c in fixed_characters(p)
               if c['text'].strip() and not present(c)]
    if missing:
        raise LocatedError(f"第{page.number + 1}页固定字符缺失或位置改变：{missing[0]['character']!r}",
                           missing, 'preservation')


def prepare_source_layer(source, editable, protected, erase_regions):
    """在模型调用前实际删除一次正文，验证固定字符，并返回可直接写入的源层。

    只在内存副本操作；恢复原字体程序后返回 PDF 字节，不改原 PDF。
    后续写入复用这一已验证源层，不重复删除，也不能把预检通过当成最终
    像素核验或完整译文通过。任何异常都在调用翻译服务之前向上传播。
    """
    from .font_geometry import open_source_for_editing, restore_source_fonts
    from .text_filter import apply_text_redactions
    document, original_fonts = open_source_for_editing(source)
    with document, open_source_pdf(source) as original:
        from .source_watermarks import background_layers, set_page_stream, restore_background, verify_backgrounds
        layers = background_layers(original)
        for number, page in enumerate(document, 1):
            edits = [p for p in editable if p['page'] == number]
            if number in layers:
                set_page_stream(page, layers[number]['foreground'])
                page = document.reload_page(page)
            if not edits and number not in layers:
                continue
            for part in (p for p in erase_regions if p['page'] == number):
                page.add_redact_annot(fitz.Rect(part['rect']), fill=False, cross_out=False)
            # 文字清除同时处理密集图片与嵌套插图，随后按源位置核验每个固定字符。
            apply_text_redactions(page)
            verify_text_erased(page, edits, [p for p in protected if p['page'] == number])
            restore_default_color_spaces(page, original[number - 1])
            if number in layers:
                restore_background(page, original[number-1], layers[number])
        restore_source_fonts(document, original_fonts)
        verify_backgrounds(original, document)
        return document.tobytes(garbage=0, deflate=True)


def restore_changed_isolated_regions(page, source_page, editable, protected):
    """修复 MuPDF 删除时重编码无关文字产生的字距变化，使用原 PDF 原生片段。

    实测出版社页眉在删除远处正文后也会出现字距变化。只处理与所有正文框
    完全分离的保护区；重放源向量/文字，绝不重新排字或用截图替代。原区域
    的旧文字先删除，避免白底覆盖后仍能提取到重复文字。最终全页像素检查
    仍负责验证修复及其边界，引用/正文交叠区域不能用此方法绕过保护。
    """
    regions = []
    before, after = page_pixels(source_page), page_pixels(page)
    writing = [fitz.Rect(e.get('writing_rect', e['rect'])) for e in editable]
    for part in protected:
        rect = fitz.Rect(part['rect'])
        if any(rect.intersects(r) for r in writing):
            continue
        if region_pixels(before, rect) != region_pixels(after, rect):
            # 透明组的浮点裁剪边界会改变 MuPDF 离屏合成的像素起点，
            # 即使变换矩阵严格为单位矩阵也会出现插值色差。与整页核验
            # 使用同一 144 dpi 网格向外对齐，且不得碰到任何译文可写区。
            # 这改变重放裁剪范围，不改变源对象位置或核验容差。
            aligned = fitz.Rect((rect * 2).irect) / 2
            # f 等字形的墨迹可略超出 PDF 的前进宽度；重放时额外保留
            # 一个像素的出血，避免裁掉末笔。只扩大复制范围，不放宽 QA；
            # 必须与正文可写区域分离，且最终逐像素比较仍要求完全相同。
            aligned = fitz.Rect(aligned.x0 - .5, aligned.y0 - .5,
                                aligned.x1 + .5, aligned.y1 + .5) & page.rect
            if not any(aligned.intersects(r) for r in writing):
                rect = aligned
            # 版面区和文字框可能指向同一个页脚。合并能安全覆盖的重叠范围，
            # 避免同一字形被重放两次。合并后的空角也须避开正文可写区。
            while True:
                for existing in regions:
                    if not rect.intersects(existing):
                        continue
                    combined = rect | existing
                    if any(combined.intersects(r) for r in writing):
                        continue
                    rect = combined
                    regions.remove(existing)
                    break
                else:
                    break
            regions.append(rect)
    if not regions:
        return False
    for rect in regions:
        page.add_redact_annot(rect, fill=False, cross_out=False)
    from .text_filter import apply_text_redactions
    apply_text_redactions(page)
    for rect in regions:
        # 删除后若裁剪区没有页面墨迹，直接重放原片段。白色填充会把透明
        # 底变成不透明像素，实测会改变普通黑字抗锯齿边缘的灰度。
        remaining = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=rect, alpha=True, annots=False)
        if any(remaining.samples[3::4]):
            page.draw_rect(rect, color=None, fill=(1, 1, 1), width=0)
        form = page.show_pdf_page(rect, source_page.parent, source_page.number, clip=rect, keep_proportion=False)
        group_type, group = source_page.parent.xref_get_key(source_page.xref, 'Group')
        if group_type != 'null':
            # 真实透明插图在普通 Form 中重放会把底色参与混合两次，产生
            # 细小但真实的色值变化。沿用源页的色彩空间并隔离透明组，使
            # 原片段先独立合成，再覆盖白底。调用方始终保留源 xref 编号
            # （garbage=0），所以原 Group 内的色彩空间引用仍指向原对象。
            if group_type == 'xref':
                group = source_page.parent.xref_object(int(group.split()[0]))
            page.parent.xref_set_key(form, 'Group', group)
            page.parent.xref_set_key(form, 'Group/I', 'true')
    # 本函数也调用了删除引擎，可能再次清理 Default* 资源。
    restore_default_color_spaces(page, source_page)
    return True
