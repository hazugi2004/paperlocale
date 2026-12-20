"""Retain source numeric precision after MuPDF's float32 PDF rewrite.

Rectangle widths, page boxes and shading coordinates can lose precision in
MuPDF rewrites. Native TJ spacing can also change despite identical glyph
geometry. These changes can alter a second renderer's pixels. Apply this
once after the final MuPDF save, before preservation checks; never rasterize.
"""
from collections import defaultdict
from decimal import Decimal
from io import BytesIO
from inspect import signature
import math
import struct

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, ContentStream, DictionaryObject,
                           FloatObject, IndirectObject, NameObject, StreamObject)

from .pdf_streams import content_parsing_budget, parse_positioned_content


def _float32(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Non-finite PDF graphics operand')
    return struct.unpack('f', struct.pack('f', value))[0]


def _rectangle_key(args):
    x, y, width, height = map(_float32, args)
    return x, y, _float32(x + width), _float32(y + height)


def _multiply(a, b):
    # MuPDF composes float matrices with a rounding step after each product
    # and sum. A double-precision dot product rounded once is a different key.
    def dot(x, y, u, v):
        return _float32(_float32(x*y) + _float32(u*v))
    return (dot(a[0], b[0], a[1], b[2]), dot(a[0], b[1], a[1], b[3]),
            dot(a[2], b[0], a[3], b[2]), dot(a[2], b[1], a[3], b[3]),
            _float32(dot(a[4], b[0], a[5], b[2]) + b[4]),
            _float32(dot(a[4], b[1], a[5], b[3]) + b[5]))


def _operations(data, extra=(), *, include_all=False):
    """Use pypdf's parser, including strings/comments/inline images, with offsets.

    Its parser appends each complete operation after consuming it. Recording
    those boundaries preserves original bytes instead of reserializing all text
    and graphics numbers. Inline image data is never searched with a regex.
    """
    stream = BytesIO(data)
    ends = []
    starts = []
    # 仍由同一个原生语法解析器读完全部指令；路径画点/着色等不改变
    # 下列几何及文字状态，无须把数百万个无关操作数长驻在Python列表。
    # 每个原始操作都推进边界，防止替换re/TJ时误吞此前未保留的图形字节。
    retained = {b'q', b'Q', b'cm', b're', b'Do', b'gs', b'BT', b'ET', b'Tf',
                b'Tc', b'Tw', b'Tz', b'Ts', b'Tr', b'TL', b'Tm', b'Td', b'TD',
                b'T*', b'TJ', b'Tj', b"'", b'"'}
    retained.update(extra)

    class Operations(list):
        previous_end = 0

        def append(self, operation):
            end = stream.tell()
            if not self.previous_end < end <= len(data):
                raise ValueError('Cannot bind PDF operation to its original byte range')
            operator = operation[1]
            if include_all or operator in retained:
                if operator != b'INLINE IMAGE' and not data.endswith(operator, self.previous_end, end):
                    raise ValueError('Cannot bind PDF operation to its original byte range')
                super().append(operation)
                starts.append(self.previous_end)
                ends.append(end)
            self.previous_end = end

    parsed = ContentStream(None, None)
    parsed._operations = Operations()
    with content_parsing_budget(data):
        parse_positioned_content(parsed, stream)
    ctm = (1, 0, 0, 1, 0, 0)
    stack = []
    for (args, op), start, end in zip(parsed._operations, starts, ends):
        if op == b'q':
            stack.append(ctm)
        elif op == b'Q':
            if not stack:
                raise ValueError('Unbalanced graphics state while preserving precision')
            ctm = stack.pop()
        elif op == b'cm':
            ctm = _multiply(tuple(map(_float32, args)), ctm)
        yield args, op, start, end, ctm
    if stack:
        raise ValueError('Unbalanced graphics state while preserving precision')


def _rectangles(data):
    for args, op, start, end, ctm in _operations(data):
        if op == b're':
            yield (ctm, _rectangle_key(args)), tuple(map(float, args)), start, end


def _form_calls(data, objects):
    result = defaultdict(set)
    for args, op, _, _, ctm in _operations(data):
        if op == b'Do' and args[0] in objects and objects[args[0]].get_object().get('/Subtype') == '/Form':
            result[ctm].add(args[0])
    return result


def restore_rectangles(source, target):
    """Replace only uniquely identified original rectangle operations.

    Matching includes the effective CTM, not page coordinates or article names.
    q/Q, clipping, paint operators, colors and text remain target bytes. Different
    exact rectangles collapsing to one float32 key are ambiguous: refuse an
    invented choice. Operations already equal to an original need no replacement.
    """
    if source == target:
        return target, 0
    originals = defaultdict(dict)
    for key, values, start, end in _rectangles(source):
        originals[key].setdefault(values, source[start:end])
    replacements = []
    for key, values, start, end in _rectangles(target):
        choices = originals.get(key, {})
        if not choices:
            continue
        if len(choices) != 1:
            raise ValueError('Ambiguous original rectangle precision; preservation stopped')
        if values in choices:
            continue
        replacements.append((start, end, b'\n' + next(iter(choices.values())) + b'\n'))
    chunks = []
    cursor = 0
    for start, end, data in replacements:
        chunks.extend((target[cursor:start], data))
        cursor = end
    chunks.append(target[cursor:])
    return b''.join(chunks), len(replacements)


class _SourceFloat(FloatObject):
    def myrepr(self):
        # pypdf's ordinary float writer also rounds. Keep the source double's
        # shortest round-tripping value, expanded to PDF's non-exponent syntax.
        return format(Decimal(repr(float(self))), 'f')


def _precise_floats(obj, visited):
    if isinstance(obj, IndirectObject):
        if isinstance(obj.get_object(), FloatObject):
            return _SourceFloat(obj.get_object())
        if obj.idnum not in visited:
            visited.add(obj.idnum)
            _precise_floats(obj.get_object(), visited)
    elif isinstance(obj, FloatObject):
        return _SourceFloat(obj)
    elif isinstance(obj, DictionaryObject):
        for key, value in list(obj.items()):
            obj[key] = _precise_floats(value, visited)
    elif isinstance(obj, ArrayObject):
        for index, value in enumerate(obj):
            obj[index] = _precise_floats(value, visited)
    return obj


def _same_resource(a, b, seen=None):
    """Allow only float32 serialization loss, not changed resource semantics."""
    seen = set() if seen is None else seen
    if isinstance(a, IndirectObject) and isinstance(b, IndirectObject):
        pair = (a.idnum, b.idnum)
        if pair in seen:
            return True
        seen.add(pair)
    a, b = a.get_object(), b.get_object()
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return _float32(a) == _float32(b)
    if isinstance(a, DictionaryObject) and isinstance(b, DictionaryObject):
        ignored = set()
        if hasattr(a, 'get_data') or hasattr(b, 'get_data'):
            if not (hasattr(a, 'get_data') and hasattr(b, 'get_data')) or a.get_data() != b.get_data():
                return False
            ignored = {'/Length', '/Filter', '/DecodeParms'}
        keys = set(a) - ignored
        return keys == set(b) - ignored and all(_same_resource(a[k], b[k], seen) for k in keys)
    if isinstance(a, ArrayObject) and isinstance(b, ArrayObject):
        return len(a) == len(b) and all(_same_resource(x, y, seen) for x, y in zip(a, b))
    return a == b


def _form_has_only_rectangle_precision(source, target, identity):
    if any(source.get(field, identity) != target.get(field, identity)
           for field in ('/BBox', '/Matrix')):
        return False
    resources = source.get('/Resources', {})
    resources = resources.get_object() if isinstance(resources, IndirectObject) else resources
    if '/Shading' in resources:
        return False
    objects = resources.get('/XObject', {})
    objects = objects.get_object() if isinstance(objects, IndirectObject) else objects
    return not any(ref.get_object().get('/Subtype') == '/Form' for ref in objects.values())


def _form_precision_unchanged(source, target, identity):
    """Prove this candidate needs no edits, without assigning Form identity."""
    return (_form_has_only_rectangle_precision(source, target, identity)
            and restore_rectangles(source.get_data(), target.get_data())[1] == 0)


def _form_properties(form):
    resources = form.get('/Resources')
    properties = resources.get_object().get('/Properties') if resources is not None else None
    properties = properties.get_object() if properties is not None else None
    return properties if isinstance(properties, DictionaryObject) else {}


def _placed_graphic_payload(item):
    item = item.get_object()
    if not isinstance(item, DictionaryObject) or set(item) != {'/Metadata', '/Private'}:
        return None
    metadata, private = item['/Metadata'], item['/Private']
    if (not isinstance(metadata, StreamObject) or metadata.get('/Type') != '/Metadata'
            or metadata.get('/Subtype') != '/XML' or not isinstance(private, NameObject)):
        return None
    decoded = metadata.get_data()
    return (private, decoded) if decoded else None


def _placed_graphic_clip(form):
    """Return exact asset provenance, native path program and clip operands."""
    properties = _form_properties(form)
    if not properties:
        return None
    path = []
    payload = clip = None
    closed = False
    arity = {b'q': 0, b'Q': 0, b'cm': 6, b're': 4, b'W': 0, b'n': 0,
             b'm': 2, b'l': 2, b'c': 6, b'h': 0, b'f': 0, b'f*': 0}
    for args, op, _, _, ctm in _operations(form.get_data(), include_all=True):
        if op in (b'BMC', b'BDC'):
            if (payload is not None or op != b'BDC' or len(args) != 2
                    or not all(isinstance(arg, NameObject) for arg in args)
                    or args[0] != '/PlacedGraphic' or args[1] not in properties):
                return None
            payload = _placed_graphic_payload(properties[args[1]])
            if payload is None:
                return None
        elif op == b'EMC':
            if payload is None or closed or args:
                return None
            closed = True
        elif payload is not None and not closed:
            # MuPDF 会提前设置色彩空间或延后设置填色。比对原生裁剪和路径操作作为来源证据。
            if ((op == b'cs' and len(args) == 1 and isinstance(args[0], NameObject))
                    or (op == b'scn' and args and all(isinstance(arg, (int, float)) for arg in args))):
                continue
            if arity.get(op) != len(args) or any(not isinstance(arg, (int, float)) for arg in args):
                return None
            if op == b're':
                clip = tuple(map(float, args))
                values = _rectangle_key(args)
            else:
                values = tuple(map(_float32, args))
            path.append((op, ctm, values))
    operators = [op for op, _, _ in path]
    if (closed and operators[:4] == [b'q', b're', b'W', b'n']
            and operators[-1:] == [b'Q']
            and operators.count(b're') == operators.count(b'W') == 1
            and any(op in (b'f', b'f*') for op in operators)
            and any(op in (b'l', b'c') for op in operators)):
        return payload, tuple(path), clip
    return None


def _resolve_placed_graphic_clip(originals, target, identity):
    target_proof = _placed_graphic_clip(target)
    if target_proof is None:
        return None
    # 相同资源负载如果被多个源 Form 使用，即使路径不同也不能排除其中一个被改写。
    matches = {ref: form for ref, form in originals.items()
               if any(_placed_graphic_payload(item) == target_proof[0]
                      for item in _form_properties(form).values())}
    if len(matches) != 1:
        return None
    ref, source = next(iter(matches.items()))
    source_proof = _placed_graphic_clip(source)
    if (source_proof is None or source_proof[:2] != target_proof[:2]
            or not _form_has_only_rectangle_precision(source, target, identity)
            or any(other_ref != ref and not _form_precision_unchanged(form, target, identity)
                   for other_ref, form in originals.items())):
        return None
    # 裁剪的匹配键相同而原始操作数不同，因此它必然需要修复。拒绝任何额外矩形改动。
    if source_proof[2] != target_proof[2] and restore_rectangles(source.get_data(), target.get_data())[1] == 1:
        return ref
    return None


def _text_arrays(data, *, native_codes=False):
    """Conservative identities for first TJ after explicit text positioning.

    Text matrices use MuPDF's float32 arithmetic. Unsupported showing operators
    invalidate the position until a new line/matrix is set; no widths are guessed.
    """
    identity = (1, 0, 0, 1, 0, 0)
    matrix = identity
    state = {'font': None, 'size': 0, 'Tc': 0, 'Tw': 0, 'Tz': 100,
             'Ts': 0, 'Tr': 0, 'TL': 0}
    stack = []
    ready = False
    operations = list(_operations(data))
    for index, (args, op, start, end, ctm) in enumerate(operations):
        if op == b'q':
            stack.append(state.copy())
        elif op == b'Q':
            state = stack.pop()
        elif op == b'gs':
            # ExtGState can replace the active font/widths without a Tf. Do not
            # infer resource identity until an explicit Tf establishes it again.
            state['font'] = None
        elif op == b'BT':
            matrix, ready = identity, not native_codes
        elif op == b'ET':
            ready = False
        elif op == b'Tf':
            state['font'], state['size'] = args[0], _float32(args[1])
        elif op in (b'Tc', b'Tw', b'Tz', b'Ts', b'Tr', b'TL'):
            state[op.decode()] = _float32(args[0])
        elif op == b'Tm':
            matrix, ready = tuple(map(_float32, args)), True
        elif op in (b'Td', b'TD', b'T*'):
            tx, ty = (0, -state['TL']) if op == b'T*' else map(_float32, args)
            if op == b'TD':
                state['TL'] = -ty
            matrix = _multiply((1, 0, 0, 1, tx, ty), matrix)
            ready = True
        elif op == b'TJ':
            values = args[0]
            strings = [v.original_bytes for v in values if hasattr(v, 'original_bytes')]
            numeric = [v for v in values if isinstance(v, (int, float))]
            reset_after = True
            for _, following, *_ in operations[index + 1:]:
                if following in (b'Tm', b'Td', b'TD', b'T*', b'ET', b'BT'):
                    break
                if following in (b'TJ', b'Tj', b"'", b'"'):
                    reset_after = False
                    break
            # 普通成品精度恢复仍只处理 ASCII。擦除后位置修复以原始字节证明身份，
            # 且调用方另行限制为同资源的单字节字体，避免把编码字节当作 Unicode。
            allowed = (values and hasattr(values[0], 'original_bytes') and values[0].original_bytes
                       if native_codes else all(all(32 <= c < 127 for c in value) for value in strings))
            if ready and reset_after and len(strings) + len(numeric) == len(values) and strings and allowed:
                structure = tuple(('text', v.original_bytes) if hasattr(v, 'original_bytes')
                                  else ('number',) for v in values)
                settings = tuple(state[k] for k in ('size', 'Tc', 'Tw', 'Tz', 'Ts', 'Tr'))
                codes = b''.join(strings)
                yield (ctm, matrix, settings, structure), state['font'], codes if native_codes else codes.decode('ascii'), tuple(map(float, numeric)), start, end
            ready = False
        elif op in (b"'", b'"'):
            if op == b'"':
                state['Tw'], state['Tc'] = map(_float32, args[:2])
            matrix = _multiply((1, 0, 0, 1, 0, -state['TL']), matrix)
            ready = False
        elif op == b'Tj':
            ready = False


def _protected_text_regions(source_page, target_page, regions):
    """Require whole-box glyph identity; coordinates are proven per complete TJ run."""
    import pymupdf as fitz

    # 每个区域仍独立核验完整字形与样式，不能用整页文本相似代替保护证据。
    # 但 get_texttrace 会重放整页绘制流：高密度矢量图中反复调用会让同一页
    # 被解析数百次。两页在本函数内都不修改，因此只读快照可安全各取一次；
    # 没有图表区域时不解析页面，也不改变后续 TJ 原位/唯一性验证条件。
    regions = [region for region in regions if region['kind'] in {'table', 'figure'}]
    if not regions:
        return []
    def page_glyphs(page):
        result = []
        for span in page.get_texttrace():
            style = tuple(span[k] for k in ('font', 'size', 'dir', 'wmode', 'color', 'opacity', 'type'))
            result.extend((char, style, char[3]) for char in span['chars'])
        return result

    source_trace, target_trace = page_glyphs(source_page), page_glyphs(target_page)

    def glyphs(trace, rect):
        result = []
        left, top, right, bottom = tuple(rect)
        for char, style, (x0, y0, x1, y1) in trace:
            # PyMuPDF Rect.__contains__ 对矩形正是以下六个非严格比较。
            # 字框来自原生trace的四个float，不归一化、不扩框，也不改浮点值；
            # 零面积、倒置框及NaN仍按原判据处理。避免每区每字反复分配
            # 两个Rect对象，密集图片页的数千万次包含判断不再反复建对象。
            if left <= x0 <= x1 <= right and top <= y0 <= y1 <= bottom:
                result.append((char, style))
        return result

    proven = []
    for region in regions:
        rect = fitz.Rect(region['rect'])
        before, after = glyphs(source_trace, rect), glyphs(target_trace, rect)
        if before and [(char[:2], style) for char, style in before] == [(char[:2], style) for char, style in after]:
            proven.append((before, after, tuple(source_page.transformation_matrix)))
    return proven


def _restore_protected_text(source, target, source_fonts, target_fonts, proven):
    """Restore only unique, same-position native TJ arrays inside protected objects."""
    originals = defaultdict(list)
    for key, font, text, values, start, end in _text_arrays(source):
        if font not in source_fonts:
            continue
        base = source_fonts[font].get('/BaseFont')
        originals[(key, base)].append((font, text, values, start, end))
    replacements = []
    for key, font, text, values, start, end in _text_arrays(target):
        if font not in target_fonts:
            continue
        choices = originals.get((key, target_fonts[font].get('/BaseFont')), [])
        if not choices or any(values == item[2] for item in choices):
            continue
        matches = [item for item in choices if _same_resource(source_fonts[item[0]], target_fonts[font])]
        if not matches:
            continue
        # The entire array's glyph run must occur once in a proven box, with the
        # same font. A changed/moved citation or body run cannot satisfy this.
        base = str(target_fonts[font].get('/BaseFont', '')).lstrip('/').split('+')[-1]
        supported = False
        for glyphs, after_glyphs, page_matrix in proven:
            content = ''.join(chr(char[0]) for char, _ in glyphs)
            offset = content.find(text)
            if offset < 0 or content.find(text, offset + 1) >= 0:
                continue
            run = glyphs[offset:offset + len(text)]
            import pymupdf as fitz
            effective = _multiply(key[1], key[0])
            origin = tuple(fitz.Point(effective[4], effective[5]) * fitz.Matrix(page_matrix))
            if (run == after_glyphs[offset:offset + len(text)]
                    and key[2][4] == 0 and run[0][0][2] == origin
                    and run[0][1][2] == (1., 0.)
                    and all(style[0] == base and style == run[0][1]
                            and char[2][1] == run[0][0][2][1] for char, style in run)):
                supported = True
                break
        if not supported:
            continue
        unique = {(item[2], source[item[3]:item[4]]) for item in matches}
        if len({item[0] for item in unique}) != 1:
            raise ValueError('Ambiguous original protected text precision')
        replacement = next(iter(unique))[1]
        replacements.append((start, end, b'\n' + replacement + b'\n'))
    chunks, cursor = [], 0
    for start, end, replacement in replacements:
        chunks.extend((target[cursor:start], replacement))
        cursor = end
    chunks.append(target[cursor:])
    return b''.join(chunks), len(replacements)


def _float32_step(value):
    return math.ldexp(1., math.frexp(max(abs(value), 1.))[1] - 24)


def _indexed_glyphs(page):
    glyphs = []
    origins = defaultdict(list)
    for span in page.get_texttrace():
        style = tuple(span[k] for k in ('font', 'size', 'dir', 'wmode', 'color', 'opacity', 'type'))
        for char in span['chars']:
            origins[char[2]].append(len(glyphs))
            glyphs.append((char, style))
    return glyphs, origins


def _line_run(trace, origin, length, font):
    glyphs, origins = trace
    indices = origins.get(origin, ())
    if len(indices) != 1:
        return None
    run = glyphs[indices[0]:indices[0] + length]
    if len(run) != length:
        return None
    style = run[0][1]
    if (style[0] != font or style[2:4] != ((1., 0.), 0) or style[-1] != 0
            or any(char[1] < 0 or char[2][1] != origin[1] or current != style for char, current in run)):
        return None
    return run


def _pdf_matrix(matrix):
    operands = ' '.join(format(Decimal(format(coordinate, '.9g')), 'f') for coordinate in matrix)
    return f'\n{operands} Tm\n'.encode('ascii')


def _position_repairs(source_page, target_page, source_fonts, target_fonts, tables, excluded, pixels):
    import pymupdf as fitz
    from .safe_text import region_pixels

    def font_name(font):
        return str(font.get('/BaseFont', '')).lstrip('/').split('+')[-1]

    def origin(matrix, ctm):
        x, y = _multiply(matrix, ctm)[4:]
        return tuple(fitz.Point(x, y) * source_page.transformation_matrix)

    def lines(data, fonts):
        for (ctm, matrix, settings, structure), name, codes, spacing, start, end in _text_arrays(
                data, native_codes=True):
            font = fonts.get(name)
            if font is None:
                continue
            font = font.get_object()
            if font.get('/Subtype') == '/Type1' and settings[4:] == (0., 0.):
                yield ((ctm, matrix[:4], settings, structure, font_name(font)),
                       matrix, spacing, font, len(codes), start, end)

    source_data, target_data = source_page.read_contents(), target_page.read_contents()
    originals = defaultdict(list)
    for key, matrix, spacing, font, count, start, end in lines(source_data, source_fonts):
        originals[key].append((matrix, spacing, font, start, end))
    source_trace, target_trace = _indexed_glyphs(source_page), _indexed_glyphs(target_page)
    for key, matrix, spacing, font, count, start, end in lines(target_data, target_fonts):
        ctm, _, _, _, name = key
        target_origin = origin(matrix, ctm)
        if not any(rect.contains(fitz.Point(target_origin)) for rect in tables):
            continue
        matches = []
        for ref, ref_spacing, ref_font, ref_start, ref_end in originals.get(key, ()):
            ref_origin = origin(ref, ctm)
            delta = target_origin[0] - ref_origin[0]
            # 只处理实测的横向单精度累积误差，保护像素核验仍是逐像素相等。
            if (ref_origin[1] == target_origin[1]
                    and abs(delta) <= min(.001, 4 * _float32_step(ref_origin[0]))
                    and all(abs(_float32(a) - _float32(b)) <= 2 * _float32_step(a)
                            for a, b in zip(ref_spacing, spacing))
                    and _same_resource(ref_font, font)):
                matches.append((ref, ref_origin, delta, ref_spacing, ref_start, ref_end))
        if len(matches) != 1:
            continue
        ref, ref_origin, delta, ref_spacing, ref_start, ref_end = matches[0]
        # MuPDF 清除也可能把一个 TJ 数值重写到相邻浮点值，首字坐标
        # 此时不变。只采用同一原生编码数组及同一字间距精度范围的变动。
        if not delta and ref_spacing == spacing:
            continue
        original = _line_run(source_trace, ref_origin, count, name)
        erased = _line_run(target_trace, target_origin, count, name)
        adjustment_steps = 2 if spacing != ref_spacing else 1
        if original is None or erased is None or any(
                a[:2] != b[:2] or sa != sb or a[2][1] != b[2][1]
                or abs(b[2][0] - a[2][0] - delta) > adjustment_steps * _float32_step(a[2][0])
                for (a, sa), (b, sb) in zip(original, erased)):
            continue
        bounds = fitz.Rect(original[0][0][3])
        for char, _ in original + erased:
            bounds |= fitz.Rect(char[3])
        bounds = fitz.Rect(bounds.x0 - .5, bounds.y0 - .5, bounds.x1 + .5, bounds.y1 + .5)
        if (any(rect.contains(bounds) for rect in tables)
                and not any(rect.intersects(bounds) for rect in excluded)
                and region_pixels(pixels[0], bounds) != region_pixels(pixels[1], bounds)):
            array = (b'\n' + source_data[ref_start:ref_end] + b'\n' if spacing != ref_spacing
                     else target_data[start:end])
            # 保留后续相对 TD/T* 的原行矩阵，只修复这一段已绑定的字形。
            replacement = _pdf_matrix(ref) + array + _pdf_matrix(matrix) if delta else array
            yield start, end, replacement, bounds, original, ref_origin, name



def _zero_leading_pairs(data):
    """Match one explicitly positioned glyph followed by one native show."""
    identity = (1, 0, 0, 1, 0, 0)
    matrix = identity
    font = None
    state = {'Tf': 0., 'Tc': 0., 'Tw': 0., 'Tz': 100., 'Ts': 0., 'Tr': 0., 'TL': 0.}
    marks, stack = [], []
    in_text = positioned = reset = False
    previous = pair = None
    positions = {b'Tm', b'Td', b'TD', b'T*', b'BT', b'ET'}

    def settings():
        return tuple(state[k] for k in ('Tf', 'Tc', 'Tw', 'Tz', 'Ts', 'Tr'))

    for args, op, start, _, ctm in _operations(data, include_all=True):
        if op in positions:
            if pair:
                yield pair
            pair = None
            if op == b'T*' and previous and not reset and not args and state['TL'] == 0:
                reset = True
                continue
            previous, reset, positioned = None, False, in_text
            if op == b'BT':
                matrix, in_text = identity, True
            elif op == b'ET':
                in_text = positioned = False
            elif op == b'Tm':
                matrix = tuple(map(_float32, args))
            else:
                tx, ty = (0, -state['TL']) if op == b'T*' else map(_float32, args)
                if op == b'TD':
                    state['TL'] = -ty
                matrix = _multiply((1, 0, 0, 1, tx, ty), matrix)
        elif op in (b'Tj', b'TJ'):
            operands = args if op == b'Tj' else args[0]
            values = tuple(v.original_bytes if hasattr(v, 'original_bytes') else _float32(v)
                           for v in operands)
            if (previous and values and isinstance(values[0], bytes) and values[0]
                    and previous[0] == font and previous[1] == ctm
                    and previous[2][-2:] == settings()[-2:] == (0., 0.)
                    and None not in marks and None not in previous[3]):
                pair = (reset, font, ctm, matrix, previous[2:], settings(), tuple(marks), values, start)
            else:
                pair = None
            previous = None
            if (positioned and in_text and font and op == b'Tj' and len(values) == 1
                    and isinstance(values[0], bytes) and len(values[0]) in (1, 2)):
                previous = (font, ctm, settings(), tuple(marks), values[0])
            positioned = reset = False
        elif op in (b'Tc', b'Tw'):
            state[op.decode()] = _float32(args[0])
        elif op in (b'BDC', b'BMC', b'EMC'):
            if op == b'EMC':
                if marks:
                    marks.pop()
                else:
                    previous = None
            else:
                # 行内 ActualText 空白仍保留其标记语义。命名属性和其他标记
                # 资源需要额外绑定，不能借用此处的源字节身份证据。
                inline = (op == b'BDC' and len(args) == 2 and args[0] == '/Span'
                          and isinstance(args[1], DictionaryObject) and set(args[1]) == {'/ActualText'})
                if previous:
                    previous = None
                marks.append(getattr(args[1]['/ActualText'], 'original_bytes', None) if inline else None)
        else:
            previous = None
            if op == b'q':
                stack.append((font, state.copy()))
            elif op == b'Q':
                font, state = stack.pop()
            elif op == b'gs':
                font = None
            elif op == b'Tf':
                font, state['Tf'] = args[0], _float32(args[1])
            elif op in (b'Tz', b'Ts', b'Tr', b'TL'):
                state[op.decode()] = _float32(args[0])
            elif op in (b"'", b'"'):
                positioned = False
                if op == b'"':
                    state['Tw'], state['Tc'] = map(_float32, args[:2])
                matrix = _multiply((1, 0, 0, 1, 0, -state['TL']), matrix)
            else:
                # 不把位置跨越未知绘制或状态指令。先前已完成的候选仍须
                # 等到下一次显式定位，才知道没有依赖旧游标的后续文字。
                positioned = False
                pair = None


def _reset_glyph_runs(trace, origin, count, name, *, reset):
    """Bind the preceding glyph and its next show, including ligature aliases."""
    glyphs, origins = trace
    for index in origins.get(origin, ()):
        if index + 1 >= len(glyphs):
            continue
        first, style = glyphs[index]
        following = glyphs[index + 1][0]
        if (style[0] != name or style[2:4] != ((1., 0.), 0) or style[-1] != 0 or first[1] < 0
                or following[2][1] != origin[1] or following[1] < 0
                or (following[2][0] != origin[0] if reset else following[2][0] <= origin[0])):
            continue
        end = index + 1
        remaining = count
        while end < len(glyphs):
            char, current = glyphs[end]
            if current != style or char[2][1] != origin[1]:
                break
            if char[1] >= 0:
                if remaining == 0:
                    break
                remaining -= 1
            elif (end == index + 1 or glyphs[end - 1][0][2] != char[2]
                  or char[3][0] != char[3][2]):
                break
            end += 1
        if remaining == 0:
            yield index, glyphs[index:end]


def _repair_zero_leading_positions(a, b, protected, excluded):
    """Repair a proven lost T* without introducing source text into the target."""
    import pymupdf as fitz
    from PIL import ImageChops, ImageDraw
    from .safe_text import page_pixels, region_pixels
    from .source_watermarks import set_page_stream

    source_data, target_data = a.read_contents(), b.read_contents()
    if not protected or b'T*' not in source_data:
        return False
    originals = [pair for pair in _zero_leading_pairs(source_data) if pair[0]]
    if (not originals or a.rect != b.rect or a.rotation != b.rotation
            or a.transformation_matrix != b.transformation_matrix):
        return False
    candidates = [pair for pair in _zero_leading_pairs(target_data) if not pair[0]]
    if not candidates:
        return False

    def fonts(page):
        reader = PdfReader(BytesIO(page.parent.tobytes(garbage=0)))
        return reader.pages[page.number].get('/Resources', DictionaryObject()).get_object().get(
            '/Font', DictionaryObject()).get_object()

    old_fonts, new_fonts = fonts(a), fonts(b)
    before, after = _indexed_glyphs(a), _indexed_glyphs(b)
    original_pixels, erased_pixels = page_pixels(a), page_pixels(b)
    repairs = {}
    for _, font, ctm, matrix, previous, settings, marks, values, _ in originals:
        if font not in old_fonts:
            continue
        old_font = old_fonts[font]
        subtype = old_font.get('/Subtype')
        width = 2 if subtype == '/Type0' and old_font.get('/Encoding') == '/Identity-H' else 1
        lengths = [len(value) for value in values if isinstance(value, bytes)]
        if (subtype not in {'/Type0', '/Type1'} or len(previous[-1]) != width
                or (subtype == '/Type0' and width != 2) or any(n % width for n in lengths)):
            continue
        glyph_count = sum(lengths) // width
        name = str(old_font.get('/BaseFont', '')).lstrip('/').split('+')[-1]
        origin = tuple(fitz.Point(*_multiply(matrix, ctm)[4:]) * a.transformation_matrix)
        source_runs = list(_reset_glyph_runs(before, origin, glyph_count, name, reset=True))
        if len(source_runs) != 1:
            continue
        _, source_run = source_runs[0]
        matches = []
        for _, target_font, transform, line, prior, options, scopes, operands, start in candidates:
            if ((transform, line, prior, options, scopes, operands)
                    != (ctm, matrix, previous, settings, marks, values) or target_font not in new_fonts
                    or not _same_resource(old_font, new_fonts[target_font])):
                continue
            matches.extend((start, index, run)
                           for index, run in _reset_glyph_runs(after, origin, glyph_count, name, reset=False))
        if len(matches) != 1:
            continue
        start, index, target_run = matches[0]
        delta = target_run[1][0][2][0] - origin[0]
        if (len(source_run) != len(target_run) or source_run[0] != target_run[0]
                or any(old[:2] != new[:2] or s != t
                       or abs(new[2][0] - old[2][0] - delta) > 4 * _float32_step(old[2][0])
                       for (old, s), (new, t) in zip(source_run[1:], target_run[1:]))):
            continue
        bounds = fitz.Rect(source_run[0][0][3])
        for char, _ in source_run + target_run:
            bounds |= fitz.Rect(char[3])
        bounds = fitz.Rect(bounds.x0 - .5, bounds.y0 - .5, bounds.x1 + .5, bounds.y1 + .5)
        if (any(rect.contains(bounds) for rect in protected)
                and not any(rect.intersects(bounds) for rect in excluded)
                and region_pixels(original_pixels, bounds) != region_pixels(erased_pixels, bounds)):
            if start in repairs:
                return False
            repairs[start] = (index, source_run, bounds)
    if not repairs:
        return False

    # 0 0 Td 将文字矩阵恢复至当前行矩阵，且不会改动清除后的 TL。
    # 只插入操作符，不复制任何原文字节或改变目标 TJ 的合法字距。
    data, previous_stream = target_data, b.parent.xref_get_key(b.xref, 'Contents')[1]
    for start in sorted(repairs, reverse=True):
        data = data[:start] + b'\n0 0 Td\n' + data[start:]
    set_page_stream(b, data)
    accepted = False
    try:
        expected_glyphs = after[0].copy()
        rendered = page_pixels(b)
        diff = ImageChops.difference(erased_pixels, rendered)
        for index, run, bounds in repairs.values():
            expected_glyphs[index:index + len(run)] = run
            x0, y0, x1, y1 = bounds * 2
            ImageDraw.Draw(diff).rectangle((math.floor(x0), math.floor(y0), math.ceil(x1), math.ceil(y1)),
                                           fill=(0, 0, 0))
        accepted = (not diff.getbbox() and _indexed_glyphs(b)[0] == expected_glyphs
                    and all(region_pixels(original_pixels, bounds) == region_pixels(rendered, bounds)
                            for _, _, bounds in repairs.values()))
    finally:
        if not accepted:
            b.parent.xref_set_key(b.xref, 'Contents', previous_stream)
    return accepted


def restore_redaction_text_positions(source, target, editable, protected, erase_regions, *,
                                     watermarks=(), captions=(), before_verify_page=None):
    """Recover proven native text positions just after erasure."""
    import pymupdf as fitz

    if before_verify_page is not None:
        number = before_verify_page
        regions = [fitz.Rect(p['rect']) for p in protected if p['page'] == number
                   and p.get('kind') in {'formula', 'header-footer'}]
        excluded = [fitz.Rect(p[key]) for p in (*editable, *erase_regions) if p['page'] == number
                    for key in ('rect', 'writing_rect') if key in p]
        if (number not in watermarks and erase_regions and regions
                and _repair_zero_leading_positions(source[number - 1], target[number - 1], regions, excluded)):
            return [number]
        return []

    from PIL import ImageChops, ImageDraw
    from .safe_text import page_pixels, region_pixels, verify_adjacent_text_erasure
    from .source_watermarks import set_page_stream

    erased_pages = {region['page'] for region in erase_regions} - set(watermarks)
    tables = defaultdict(list)
    for region in protected:
        if region['page'] in erased_pages and region.get('kind') == 'table':
            tables[region['page']].append(region)
    repaired = []
    readers = None
    for number, regions in tables.items():
        a, b = source[number - 1], target[number - 1]
        if a.rect != b.rect or a.transformation_matrix != b.transformation_matrix or a.rotation != b.rotation:
            continue
        pixels = page_pixels(a), page_pixels(b)
        changed = {
            tuple(r['rect']): r for r in regions
            if region_pixels(pixels[0], r['rect']) != region_pixels(pixels[1], r['rect'])
        }
        if not changed:
            continue
        if readers is None:
            readers = (PdfReader(BytesIO(source.tobytes(garbage=0))),
                       PdfReader(BytesIO(target.tobytes(garbage=0))))
        fonts = [reader.pages[number - 1].get('/Resources', DictionaryObject()).get_object()
                 .get('/Font', DictionaryObject()).get_object() for reader in readers]
        excluded = [fitz.Rect(p[key]) for p in (*editable, *erase_regions) if p['page'] == number
                    for key in ('rect', 'writing_rect') if key in p]
        repairs = list(_position_repairs(a, b, *fonts, list(map(fitz.Rect, changed)), excluded, pixels))
        if not repairs:
            continue
        previous_text = b.get_text()
        previous_stream = target.xref_get_key(b.xref, 'Contents')[1]
        data = b.read_contents()
        for start, end, replacement, *_ in reversed(repairs):
            data = data[:start] + replacement + data[end:]
        set_page_stream(b, data)
        accepted = False
        try:
            rendered = page_pixels(b)
            diff = ImageChops.difference(pixels[1], rendered)
            for _, _, _, bounds, *_ in repairs:
                x0, y0, x1, y1 = bounds * 2
                ImageDraw.Draw(diff).rectangle((math.floor(x0), math.floor(y0), math.ceil(x1), math.ceil(y1)),
                                               fill=(0, 0, 0))
            trace = _indexed_glyphs(b)
            accepted = (not diff.getbbox() and b.get_text() == previous_text
                        and all(_line_run(trace, origin, len(original), font) == original
                                for _, _, _, _, original, origin, font in repairs)
                        and all(region_pixels(pixels[0], r) == region_pixels(rendered, r)
                                or (captions and verify_adjacent_text_erasure(
                                    None, a, b, b, region, editable, captions=captions))
                                for r, region in changed.items()))
        finally:
            if not accepted:
                target.xref_set_key(b.xref, 'Contents', previous_stream)
        if accepted:
            repaired.append(number)
    return repaired


def restore_vector_precision(source, candidate, *, protected_regions=()):
    """Restore precise source geometry before losslessly writing the candidate.

    Shading resources (including functions/colorspaces) are native source PDF
    objects, cloned recursively. Whole text/Form streams are never copied from source.
    The caller must still run its final text, geometry and pixel checks.
    """
    original = PdfReader(source)
    written = PdfWriter(clone_from=candidate)
    if len(original.pages) != len(written.pages):
        raise ValueError('Page count changed before precision preservation')
    evidence = {'rectangles_restored': 0, 'shading_resource_sets_restored': 0,
                'form_geometry_restored': 0, 'ambiguous_forms_unchanged': 0, 'form_clip_identities_proven': 0,
                'page_geometry_restored': 0, 'protected_text_arrays_restored': 0}
    visited_forms = {}
    precise_seen = set()

    def resources(a, b, source_data, target_data):
        if '/Shading' in a:
            # Redaction may drop unused names; retain the original resource set,
            # but never silently overwrite a new/rebound shading under that name.
            old = a['/Shading']
            current = b.get('/Shading', {})
            current = current.get_object() if isinstance(current, IndirectObject) else current
            if set(current) - set(old):
                raise ValueError('Unexpected shading resources; precision preservation stopped')
            if any(not _same_resource(old[name], current[name]) for name in current):
                raise ValueError('Shading resource changed beyond numeric precision')
            cloned = old.clone(written)
            b[NameObject('/Shading')] = _precise_floats(cloned, precise_seen)
            evidence['shading_resource_sets_restored'] += 1
        a_forms = a.get('/XObject', {})
        b_forms = b.get('/XObject', {})
        a_forms = a_forms.get_object() if isinstance(a_forms, IndirectObject) else a_forms
        b_forms = b_forms.get_object() if isinstance(b_forms, IndirectObject) else b_forms
        source_calls = _form_calls(source_data, a_forms) if a_forms else {}
        target_calls = _form_calls(target_data, b_forms) if b_forms else {}
        for name, ref in b_forms.items():
            y = ref.get_object()
            if y.get('/Subtype') != '/Form':
                continue
            # Resource names are not identities: MuPDF may rename /A to /Fm1
            # even when a different original Form was already named /Fm1.
            names = {n for ctm, calls in target_calls.items() if name in calls
                     for n in source_calls.get(ctm, ())}
            identity = ArrayObject([FloatObject(v) for v in (1, 0, 0, 1, 0, 0)])
            names = {n for n in names
                     if _same_resource(a_forms[n]['/BBox'], y['/BBox'])
                     and _same_resource(a_forms[n].get('/Matrix', identity), y.get('/Matrix', identity))}
            if not names:
                continue  # A new native replay/translation Form has no source counterpart.
            originals = {a_forms.raw_get(n).idnum: a_forms[n] for n in names}
            if len(originals) == 1:
                source_ref = next(iter(originals))
            else:
                # Empty Forms and page rules can share CTM/BBox/Matrix. No
                # identity is needed if every candidate proves there is nothing
                # this pass would change. Any possible edit still needs identity.
                if all(_form_precision_unchanged(form, y, identity) for form in originals.values()):
                    evidence['ambiguous_forms_unchanged'] += 1
                    continue
                source_ref = _resolve_placed_graphic_clip(originals, y, identity)
                if source_ref is None:
                    raise ValueError('Ambiguous original Form calls; precision preservation stopped')
                evidence['form_clip_identities_proven'] += 1
            x = originals[source_ref]
            if x.get('/Subtype') != '/Form':
                raise ValueError('Original Form resource identity changed')
            pair = (source_ref, ref.idnum)
            if pair[1] in visited_forms:
                if visited_forms[pair[1]] != pair[0]:
                    raise ValueError('Ambiguous source Form identity')
                continue
            visited_forms[pair[1]] = pair[0]
            for field in ('/Matrix', '/BBox'):
                before = x.get(field, identity)
                after = y.get(field, identity)
                if before != after:
                    if not _same_resource(before, after):
                        raise ValueError('Form geometry changed beyond numeric precision')
                    y[NameObject(field)] = _precise_floats(before.clone(written), precise_seen)
                    evidence['form_geometry_restored'] += 1
            data, count = restore_rectangles(x.get_data(), y.get_data())
            if count:
                y.set_data(data)
                evidence['rectangles_restored'] += count
            if '/Resources' in x and '/Resources' in y:
                resources(x['/Resources'], y['/Resources'], x.get_data(), y.get_data())

    import pymupdf as fitz
    with fitz.open(source) as before, fitz.open(candidate) as after:
        text_proofs = {number: _protected_text_regions(before[number - 1], after[number - 1],
                          [r for r in protected_regions if r['page'] == number])
                       for number in range(1, len(original.pages) + 1)
                       if before[number - 1].rotation == after[number - 1].rotation}
    for number, (a, b) in enumerate(zip(original.pages, written.pages), 1):
        # Rotation normalization changes the coordinate system deliberately.
        # Restore exact page boxes only when their native float32 values agree.
        if a.rotation == b.rotation:
            for field in ('/MediaBox', '/CropBox', '/BleedBox', '/TrimBox', '/ArtBox'):
                if field in a and field in b and a[field] != b[field] and _same_resource(a[field], b[field]):
                    b[NameObject(field)] = _precise_floats(a[field].clone(written), precise_seen)
                    evidence['page_geometry_restored'] += 1
        src, dst = a.get_contents(), b.get_contents()
        if src is not None and dst is not None:
            data, count = restore_rectangles(src.get_data(), dst.get_data())
            data, text_count = _restore_protected_text(src.get_data(), data,
                a['/Resources'].get('/Font', {}), b['/Resources'].get('/Font', {}),
                text_proofs.get(number, [])) if text_proofs.get(number) else (data, 0)
            evidence['protected_text_arrays_restored'] += text_count
            if count or text_count:
                # 保留原生绘制指令的精确字节，只对新内容流做无损压缩。单独分配
                # 引用，避免覆盖其他页可能共用的旧内容流。
                dst.set_data(data)
                b[NameObject('/Contents')] = written._add_object(dst.flate_encode())
                evidence['rectangles_restored'] += count
        resources(a['/Resources'], b['/Resources'], src.get_data() if src is not None else b'',
                  dst.get_data() if dst is not None else b'')
    if any(evidence[key] for key in ('rectangles_restored', 'shading_resource_sets_restored',
                                     'form_geometry_restored', 'page_geometry_restored', 'protected_text_arrays_restored')):
        # 完整保存只写当前版本，避免增量更新为同一页留下新旧两套绘制流。
        # 保留所有可达对象的浮点精度，也保留内容相同但作为不同目标的页面和注释。
        _precise_floats(written.root_object, set())
        if 'remove_duplicates' in signature(written.compress_identical_objects).parameters:
            written.compress_identical_objects(remove_duplicates=False)
        else:
            # 早期 pypdf 6 的清理方法要求存在 Info 字典，即使源文件没有文档属性。
            if written.metadata is None:
                written.add_metadata({})
            written.compress_identical_objects(remove_identicals=False)
        output = BytesIO()
        written.write(output)
        candidate.write_bytes(output.getvalue())
    return evidence
