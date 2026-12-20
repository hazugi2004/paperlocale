"""将正文删除范围和排字范围分离，保留原始引用/公式字符。"""
from .font_geometry import open_source_pdf

import pymupdf as fitz
import math
import re
from PIL import Image, ImageChops, ImageDraw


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



def _table_caption_background(page, footprint):
    """以原生不透明单色矩形确认表头边带底色，同时保留相交图形的身份。"""
    paints = {seq for seq, (kind, box) in enumerate(page.get_bboxlog())
              if kind != 'fill-text' and footprint.intersects(box)}
    draws, clips = [], []
    for drawing in page.get_drawings(extended=True):
        level = drawing['level']
        while clips and clips[-1][0] >= level:
            clips.pop()
        if drawing['type'] == 'clip':
            clips.append((level, drawing['scissor']))
        if drawing.get('seqno') in paints:
            # 显示列表的路径框可能大于实际裁切。只有明确位于裁切外的
            # 原生绘制可排除，例如其他表格行的局部源对象恢复。
            if any(not footprint.intersects(scissor) for _, scissor in clips):
                paints.remove(drawing['seqno'])
            else:
                draws.append(drawing)
    # 必须覆盖整个差异框。容许同色底框接边，不吸收表线、图像、透明组或着色。
    if ({d['seqno'] for d in draws} != paints or not draws
            or any(d['type'] != 'f' or d['level'] != 0 or d['fill_opacity'] != 1
                   or d.get('layer') or len(d['items']) != 1 or d['items'][0][0] != 're'
                   for d in draws)
            or not any(d['rect'].contains(footprint) for d in draws)):
        return None
    colors = {d['fill'] for d in draws}
    if len(colors) != 1:
        return None
    [color] = colors
    return tuple(int(component * 255) for component in color), [
        (tuple(d['rect']), d['items'][0][2], d['even_odd'], d['fill']) for d in draws]


def verify_adjacent_text_erasure(source, original, reference, written, region, editable, *, captions=()):
    """核验保护区内，是否只有相邻待译原字形被安全删除。"""
    from .diagnostics import LocatedError
    from .font_geometry import source_anchor_ink_rectangles, source_anchor_masks

    table = region.get('kind') == 'table'
    if not table and (region.get('kind') != 'preserve'
                      or region.get('preserve_reason') or not region.get('parts')):
        return False
    number, rect = region['page'], fitz.Rect(region['rect'])
    caption_ids = {
        block['id'] for block in captions
        if block['page'] == number and block['kind'] == 'caption'
        and re.match(r'(?i)(?:Extended Data\s+)?Table\s+[A-Z]?\d+\b', block.get('text', ''))
        and block['rect'][1] < rect.y0 < block['rect'][3] < rect.y1
        and rect.intersects(block['rect'])
    } if table else set()
    if table and len(caption_ids) != 1:
        return False
    retained = {'page': number, 'chars': [
        char for part in region.get('parts', ()) for char in part.get('chars', ())]}
    neighbors = {'page': number, 'chars': [
        char for part in editable if part['page'] == number and rect.intersects(part['rect'])
        and (not table or part.get('source_block') in caption_ids)
        for char in part.get('chars', ())]}
    if (not table and not retained['chars']) or not neighbors['chars']:
        return False

    known_origins = {(ord(char['text']), tuple(char['origin']))
                     for part in (retained, neighbors) for char in part['chars']
                     if len(char['text']) == 1}
    source_paints = original.get_bboxlog()
    source_glyphs = [glyph for span in original.get_texttrace() for glyph in span['chars']
                     if not chr(glyph[0]).isspace()]
    caption_ink = source_anchor_ink_rectangles(original, neighbors['chars'], {}) if table else None
    if table and not caption_ink:
        return False

    for scale in (2, 4):
        bounds = tuple(math.ceil(value * scale - .5) for value in rect)

        def pixels(page):
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            return Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples).crop(bounds)

        source_pixels, erased_pixels, final_pixels = pixels(original), pixels(reference), pixels(written)
        # 表内其他像素逐值与原件比较。清除底稿可能随后恢复源图元的
        # 字距或数值精度，只在确认由表题覆盖过的像素上要求等于底稿。
        if not table and final_pixels.tobytes() != erased_pixels.tobytes():
            return False
        red, green, blue = ImageChops.difference(source_pixels, final_pixels).split()
        difference = ImageChops.lighter(red, ImageChops.lighter(green, blue))
        if not (changed := difference.getbbox()):
            continue

        # 每个变化像素都须属于相邻的待译字形。表题只允许覆盖已经逐页
        # 证明是同一组原生单色底框的位置，真实表线和表内字形始终得以保护。
        left, top, right, bottom = changed
        footprint = fitz.Rect((bounds[0] + left) / scale, (bounds[1] + top) / scale,
                              (bounds[0] + right) / scale, (bounds[1] + bottom) / scale)
        if any(footprint.intersects(glyph[3]) and (glyph[0], tuple(glyph[2])) not in known_origins
               for glyph in source_glyphs):
            return False

        if table:
            background = _table_caption_background(original, footprint)
            if (background is None or background != _table_caption_background(reference, footprint)
                    or background != _table_caption_background(written, footprint)):
                return False
            color, _ = background
        else:
            if any(kind != 'fill-text' and footprint.intersects(box) for kind, box in source_paints):
                return False
            fixed_masks, fixed_supported = source_anchor_masks(source, [retained], scale=scale)
            if fixed_supported != {0}:
                return False
            fixed_ink = fixed_masks[number].crop(bounds).point(lambda value: 255 if value else 0)
            if ImageChops.multiply(difference, fixed_ink).getbbox():
                return False
            color = (255, 255, 255)

        if table:
            # 独立回放的字体提示可能使轮廓边缘差一个采样值。表题路径
            # 用原轮廓逐字外接框的像素覆盖，并要求每个变化像素都精确
            # 还原为相同源底色。其他字形与图形已由原显示列表排除。
            editable_ink = Image.new('L', difference.size)
            mask = ImageDraw.Draw(editable_ink)
            for box in caption_ink:
                if box.is_empty:
                    continue
                x0, y0, x1, y1 = box * scale
                mask.rectangle((math.floor(x0) - bounds[0] - 1, math.floor(y0) - bounds[1] - 1,
                                math.ceil(x1) - bounds[0], math.ceil(y1) - bounds[1]), fill=255)
        else:
            edit_masks, edit_supported = source_anchor_masks(source, [neighbors], scale=scale)
            if edit_supported != {0}:
                return False
            editable_ink = edit_masks[number].crop(bounds).point(lambda value: 255 if value else 0)
        if ImageChops.multiply(difference, ImageChops.invert(editable_ink)).getbbox():
            return False
        changed_only = difference.point(lambda value: 255 if value else 0)
        backdrop = Image.new('RGB', erased_pixels.size, color)
        if any(Image.composite(img, backdrop, changed_only).tobytes() != backdrop.tobytes()
               for img in (erased_pixels, final_pixels)):
            return False

    # 双档光栅逐值比较后再读回固定字符，防止外观相同而文本层被替换。
    try:
        verify_text_erased(written, [neighbors] if table else [], [] if table else [retained])
    except LocatedError:
        return False
    return True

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
    drawn = None
    def present(char):
        nonlocal drawn
        x, y = (math.floor(v * 1000) for v in char['origin'])
        if evidence := char.get('source_trace'):
            # MuPDF 可能把独立绘制的数学帽符投影到前一正文词的尾点。
            # 删除此词后投影位置会变，故正反核验都使用原绘制字体、GID
            # 和真实坐标，普通字形仍用 rawdict。
            if drawn is None:
                drawn = {}
                for span in page.get_texttrace():
                    if span['type'] != 0 or not span['opacity']:
                        continue
                    for code, gid, origin, _ in span['chars']:
                        xx, yy = (math.floor(v * 1000) for v in origin)
                        drawn.setdefault((code, span['font'], gid, xx, yy), []).append(origin)
            key = (ord(char['text']), evidence['font'], evidence['gid'])
            return any(max(abs(a - b) for a, b in zip(origin, char['origin'])) < .001
                       for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                       for origin in drawn.get((*key, x + dx, y + dy), ()))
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


def prepare_source_layer(source, editable, protected, erase_regions, *, captions=(), local_tables=None):
    """在模型调用前实际删除一次正文，验证固定字符，并返回可直接写入的源层。

    只在内存副本操作；恢复原字体程序后返回 PDF 字节，不改原 PDF。
    后续写入复用这一已验证源层，不重复删除，也不能把预检通过当成最终
    像素核验或完整译文通过。任何异常都在调用翻译服务之前向上传播。
    """
    from .font_geometry import open_source_for_editing, restore_source_fonts
    from .text_filter import apply_text_redactions
    from .vector_precision import restore_redaction_text_positions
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
            page_erases = [p for p in erase_regions if p['page'] == number]
            fixed = [p for p in protected if p['page'] == number]
            for part in page_erases:
                page.add_redact_annot(fitz.Rect(part['rect']), fill=False, cross_out=False)
            # 修正可由原生内容流证明的游标重置丢失后，再按原坐标核验固定字。
            apply_text_redactions(page)
            restore_redaction_text_positions(original, document, edits, fixed, page_erases,
                                             watermarks=layers, before_verify_page=number)
            verify_text_erased(page, edits, fixed)
            restore_default_color_spaces(page, original[number - 1])
            if number in layers:
                restore_background(page, original[number-1], layers[number])
        restore_source_fonts(document, original_fonts)
        repaired = restore_redaction_text_positions(original, document, editable, protected, erase_regions,
                                                   watermarks=layers, captions=captions)
        for number in repaired:
            verify_text_erased(document[number - 1], [p for p in editable if p['page'] == number],
                               [p for p in protected if p['page'] == number])
        if local_tables:
            from .local_table_precision import restore_local_table_precision
            restore_local_table_precision(original, document, local_tables, erase_regions)
            for number in local_tables:
                verify_text_erased(document[number - 1], [p for p in editable if p['page'] == number],
                                   [p for p in protected if p['page'] == number])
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
        # 视觉裁剪只设置 Form 的 BBox。有些阅读器仍会从整页 Form 抽取
        # 正文或页边声明。写入前先物理裁剪独立的源页面，消除框外文字。
        with fitz.open() as clipped:
            _clip_native_source(clipped, source_page, rect)
            form = page.show_pdf_page(rect, clipped, 0, clip=rect, keep_proportion=False)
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


def _clip_native_source(document, source_page, rect):
    """生成独立的可抽取原生片段，保留裁框内的墨迹和源文字位置。"""
    def copy_page():
        document.insert_pdf(source_page.parent, from_page=source_page.number,
                            to_page=source_page.number, links=False, annots=False)
        page = document[0]
        if page.rect != source_page.rect or page.transformation_matrix != source_page.transformation_matrix:
            raise ValueError('原生重放无法核对源页面坐标系')
        return page

    page = copy_page()
    old = _clip_glyphs(source_page, rect)
    if not old and not any(paint in {'fill-text', 'stroke-text'} and fitz.Rect(bounds).intersects(rect)
                           for paint, bounds in source_page.get_bboxlog()):
        # 无文字的出版社图件不必重新编码原矢量路径、着色或透明组。
        # 只有绘制日志确认裁框不接触原文字时，才直接移除复制页的文字显示指令。
        _remove_source_text_paints(page)
        page = document.reload_page(page)
    elif hasattr(fitz.Page, 'clip_to_rect'):
        page.clip_to_rect(rect)
        page = document.reload_page(page)
        if not _clip_matches_source(source_page, page, rect, old):
            # 原生裁剪可能重写合法字距。重新复制未改动的源页，仅删除
            # 能按实际绘制轨迹确认在裁框以外的完整文字运算组。
            document.delete_page(0)
            page = copy_page()
            _remove_disjoint_source_text(page, rect)
            page = document.reload_page(page)
    else:
        _remove_disjoint_source_text(page, rect)
        page = document.reload_page(page)
    if not _clip_matches_source(source_page, page, rect, old):
        raise ValueError(f'第{source_page.number+1}页原生重放裁剪改变了源片段或仍含框外文字')


def _clip_matches_source(source_page, page, rect, old):
    new = _clip_glyphs(page, rect)
    if len(old) != len(new) or any(
        a[:3] != b[:3] or any(abs(x - y) > .002 for x, y in zip(a[3], b[3]))
        for a, b in zip(old, new)
    ):
        return False
    if any(fitz.Point(glyph[2]) not in rect and not fitz.Rect(glyph[3]).intersects(rect)
           for span in page.get_texttrace() for glyph in span['chars']):
        return False
    for scale in (2, 4):
        matrix = fitz.Matrix(scale, scale)
        a, b = (p.get_pixmap(matrix=matrix, clip=rect, annots=False) for p in (source_page, page))
        if a.irect != b.irect or a.samples != b.samples:
            return False
    return True


def _remove_source_text_paints(page):
    """按源 PDF 语法删除显示文字的指令，逐字节保留其他绘制语句。"""
    from .source_watermarks import set_page_stream
    from .vector_precision import _operations

    def filtered(data):
        cuts = []
        for operands, operation, start, end, _ in _operations(data):
            if operation in {b"'", b'"'} or (operation == b'Tr' and operands[0] >= 4):
                raise ValueError('原生重放无法安全删除影响裁剪状态的文字指令')
            if operation in {b'Tj', b'TJ'}:
                cuts.append((start, end))
        for start, end in reversed(cuts):
            data = data[:start] + b'\n' + data[end:]
        return data

    document = page.parent
    set_page_stream(page, filtered(page.read_contents()))
    for ref in {xref for xref, _, _, _ in page.get_xobjects()}:
        data = document.xref_stream(ref)
        if (trimmed := filtered(data)) != data:
            document.update_stream(ref, trimmed)


def _remove_disjoint_source_text(page, rect):
    """逐组绑定剪裁前的原生绘制字形，只删完全处于框外的显示指令。"""
    from collections import defaultdict
    from .source_watermarks import set_page_stream
    from .vector_precision import _operations

    data = page.read_contents()
    groups = []
    active, text_object = None, False
    for args, op, start, end, _ in _operations(data):
        if op in {b"'", b'"'} or (op == b'Tr' and args[0] >= 4):
            raise ValueError('原生重放无法确认文字移动或裁剪状态')
        if op in {b'BT', b'ET'}:
            text_object = op == b'BT'
        if op in {b'BT', b'ET', b'Tm', b'Td', b'TD', b'T*'}:
            # 相对换行也只依赖行矩阵。新的文字运算组不依赖上一组的字距。
            active = None
        if op in {b'Tj', b'TJ'}:
            if not text_object:
                raise ValueError('原生重放遇到文字对象以外的字形显示指令')
            if active is None:
                active = []
                groups.append(active)
            active.append((start, end, op))
        if op == b'Do':
            if text_object:
                raise ValueError('原生重放遇到内嵌在文字对象中的绘制资源')
            groups.append([(start, end, op)])
    prefix = 'PaperLocaleNativeCrop'
    # 仅在用于读取真实字形的临时 PDF 中为每组设置独立且可见的图层。
    # 不将图层、包装操作、重编码字符串或数字写入候选源片段。
    with fitz.open(stream=page.parent.tobytes(), filetype='pdf') as scratch:
        tagged = scratch[0]
        kind, value = scratch.xref_get_key(tagged.xref, 'Resources')
        owner, key = (int(value.split()[0]), '') if kind == 'xref' else (tagged.xref, 'Resources/')
        kind, value = scratch.xref_get_key(owner, key+'Properties')
        if kind == 'xref':
            owner, key = int(value.split()[0]), ''
        else:
            if kind == 'null':
                scratch.xref_set_key(owner, key+'Properties', '<<>>')
            key += 'Properties/'
        if any(layer['name'].startswith(prefix) for layer in scratch.get_ocgs().values()):
            raise ValueError('原生重放的临时图层名与源 PDF 冲突')
        operations = []
        named = {}
        for index, group in enumerate(groups):
            name = f'{prefix}{index}'
            if scratch.xref_get_key(owner, key+name)[0] != 'null':
                raise ValueError('原生重放的临时属性名与源 PDF 冲突')
            ref = scratch.add_ocg(name)
            scratch.xref_set_key(owner, key+name, f'{ref} 0 R')
            named[name] = group
            operations.extend((start, end, name) for start, end, _ in group)
        marked = data
        for start, end, name in sorted(operations, reverse=True):
            marked = (marked[:start] + f'\n/OC /{name} BDC\n'.encode('ascii') + marked[start:end]
                      + b'\nEMC\n' + marked[end:])
        set_page_stream(tagged, marked)
        tagged = scratch.reload_page(tagged)
        if _clip_glyphs(page, page.rect) != _clip_glyphs(tagged, tagged.rect):
            raise ValueError('原生重放无法稳定绑定源字形和 PDF 显示指令')
        painted = defaultdict(list)
        for span in tagged.get_texttrace():
            if span['layer'] not in named and span['chars']:
                raise ValueError('原生重放有未绑定到显示指令的源字形')
            painted[span['layer']].extend(span['chars'])
        draw_kinds = defaultdict(set)
        for draw, _, name in tagged.get_bboxlog(layers=True):
            draw_kinds[name].add(draw)
    removed = []
    for name, group in named.items():
        glyphs = painted[name]
        if glyphs and all(fitz.Point(c[2]) not in rect and not fitz.Rect(c[3]).intersects(rect) for c in glyphs):
            # 独立 Form 仅在本次调用只绘制文字时才能作为一个整体删掉。
            if group[0][2] == b'Do' and (
                not draw_kinds[name] or draw_kinds[name] - {'fill-text', 'stroke-text', 'ignore-text'}
            ):
                continue
            removed.extend((start, end) for start, end, _ in group)
    for start, end in sorted(removed, reverse=True):
        data = data[:start] + b'\n' + data[end:]
    set_page_stream(page, data)


def _clip_glyphs(page, rect):
    # 部分边缘字形的原点在框外，真正落入裁框的墨迹仍须由像素检查保护。
    return [(glyph[:2], span['font'], tuple(span['color']), (*glyph[2], *glyph[3]))
            for span in page.get_texttrace() for glyph in span['chars'] if fitz.Point(glyph[2]) in rect]
