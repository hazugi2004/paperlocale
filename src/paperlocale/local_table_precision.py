"""严格恢复竖排表格的原生绘制操作及进入时的矩阵精度。"""
from collections import Counter, defaultdict
from io import BytesIO

import pymupdf as fitz
from PIL import Image, ImageChops
from pypdf import PdfReader
from pypdf.generic import DictionaryObject

from .diagnostics import LocatedError
from .source_watermarks import set_page_stream
from .vector_precision import _float32_step, _indexed_glyphs, _operations, _same_resource


_SCOPE_OPERATIONS = {
    b'q', b'Q', b'cm', b'g', b'G', b'rg', b'RG', b'k', b'K',
    b'BT', b'ET', b'Tf', b'Tm', b'Td', b'TD', b'T*', b'Tc', b'Tw', b'Tz',
    b'Ts', b'TL', b'TJ', b'Tj', b'd', b'J', b'j', b'M', b'w', b'm', b'l', b'S',
}


def _native_scopes(data):
    """以连续的字节码、字体及表线数辨认 q/Q，拒绝 Form、裁切和标记内容。"""
    scopes = defaultdict(list)
    stack, operations = [], []
    transforms, font, unsupported = (), None, 0
    for operands, operation, start, end, _ in _operations(data, include_all=True):
        if operation not in _SCOPE_OPERATIONS:
            unsupported += 1
        if operation == b'q':
            stack.append((start, transforms, font, len(operations), unsupported))
        elif operation == b'Q':
            opening, transforms, font, first, old_unsupported = stack.pop()
            if old_unsupported == unsupported:
                signature = tuple(operations[first:])
                if signature.count((b'S', None)) >= 3 and any(name != b'S' for name, _ in signature):
                    scopes[signature].append((opening, end, transforms))
        elif operation == b'cm':
            transforms += (data[start:end],)
        elif operation == b'BT':
            font = None
        elif operation == b'Tf':
            font = operands[0]
        elif operation == b'S':
            operations.append((b'S', None))
        elif operation in {b'TJ', b'Tj'}:
            values = operands[0] if operation == b'TJ' else operands
            codes = b''.join(value.original_bytes for value in values if hasattr(value, 'original_bytes'))
            if font is None or not codes:
                unsupported += 1
            else:
                operations.append((font, codes))
    return scopes


def _replacement(source, target, source_fonts, target_fonts):
    originals, candidates = _native_scopes(source), _native_scopes(target)
    matched = []
    for signature, entries in candidates.items():
        sources = originals.get(signature, [])
        if len(sources) != 1 or len(entries) != 1:
            continue
        begin, finish, inherited = entries[0]
        if inherited:
            continue
        fonts = {name for name, _ in signature if name != b'S'}
        if any(name not in source_fonts or name not in target_fonts or
               source_fonts[name].get('/Subtype') != '/Type1' or
               not _same_resource(source_fonts[name], target_fonts[name]) for name in fonts):
            continue
        start, end, matrices = sources[0]
        # 逐条回放原矩阵，保留浮点乘加顺序；合成矩阵会再次造成像素差。
        restored = b'\nq\n' + b'\n'.join(matrices) + b'\n' + source[start:end] + b'\nQ\n'
        matched.append(target[:begin] + restored + target[finish:])
    return matched[0] if len(matched) == 1 else None


def _glyphs_match(original, before, after, table):
    source = Counter(_indexed_glyphs(original)[0])
    candidates = _indexed_glyphs(after)[0]
    if len(before) != len(candidates):
        return False
    for previous, current in zip(before, candidates):
        if previous == current:
            continue
        old, style = previous
        new, new_style = current
        if (style != new_style or style[2] not in {(0., 1.), (0., -1.)}
                or old[:2] != new[:2] or source[current] != 1
                or not table.contains(fitz.Point(new[2]))
                or old[2][0] != new[2][0]
                or abs(old[2][1] - new[2][1]) > min(.001, 4 * _float32_step(new[2][1]))):
            return False
    return True


def _drawings(page):
    return [{key: value for key, value in drawing.items() if key != 'seqno'}
            for drawing in page.get_drawings()]


def _drawings_match(original, before, after, table):
    if len(before) != len(after):
        return False
    for previous, current in zip(before, after):
        if previous == current:
            continue
        if (current['type'] != 's' or len(current['items']) != 1
                or current['items'][0][0] != 'l' or original.count(current) != 1):
            return False
        old, new = previous['items'], current['items']
        if (len(old) != 1 or old[0][0] != 'l' or
                any(not table.contains(point) or abs(point - old_point) > .001
                    for point, old_point in zip(new[0][1:], old[0][1:])) or
                any(previous[key] != current[key] for key in current if key not in {'rect', 'items'})):
            return False
    return True


def _pixels(page, scale):
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    return Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples)


def _pixel_box(table, scale):
    return tuple((table * scale).irect)


def restore_local_table_precision(original, erased, tables, exclusions):
    """只回放唯一的表体子流。源表像素、框外像素和提取文本必须同时吻合。"""
    readers = None
    for number, bounds in tables.items():
        table = fitz.Rect(bounds)
        a, b = original[number - 1], erased[number - 1]
        left, right = _pixels(a, 2), _pixels(b, 2)
        box = _pixel_box(table, 2)
        if left.crop(box).tobytes() == right.crop(box).tobytes():
            continue
        restored = False
        if (a.rect == b.rect and a.transformation_matrix == b.transformation_matrix
                and a.rotation == b.rotation and not any(table.intersects(fitz.Rect(edit['rect']))
                    for edit in exclusions if edit['page'] == number)):
            if readers is None:
                readers = [PdfReader(BytesIO(doc.tobytes(garbage=0))) for doc in (original, erased)]
            fonts = [reader.pages[number - 1].get('/Resources', DictionaryObject()).get_object()
                     .get('/Font', DictionaryObject()).get_object() for reader in readers]
            data = _replacement(a.read_contents(), b.read_contents(), *fonts)
            if data is not None:
                previous = erased.xref_get_key(b.xref, 'Contents')[1]
                previous_text, glyphs, drawings = b.get_text(), _indexed_glyphs(b)[0], _drawings(b)
                previous_pixels = ((2, left, right), (4, _pixels(a, 4), _pixels(b, 4)))
                set_page_stream(b, data)
                try:
                    restored = (b.get_text() == previous_text and _glyphs_match(a, glyphs, b, table)
                                and _drawings_match(_drawings(a), drawings, _drawings(b), table))
                    for scale, source_image, erased_image in previous_pixels:
                        if not restored:
                            break
                        current = _pixels(b, scale)
                        crop = _pixel_box(table, scale)
                        changed = ImageChops.difference(erased_image, current).getbbox()
                        restored = (source_image.crop(crop).tobytes() == current.crop(crop).tobytes()
                                    and (changed is None or fitz.Rect(crop).contains(fitz.Rect(changed))))
                finally:
                    if not restored:
                        erased.xref_set_key(b.xref, 'Contents', previous)
        if not restored:
            raise LocatedError(f'第{number}页局部旋转表体的源像素无法精确保留',
                               [{'pages': [number], 'regions': [{'page': number, 'rect': list(table)}],
                                 'errors': ['preservation.pixels 局部旋转表体出现可见差异。']}], 'preservation')
