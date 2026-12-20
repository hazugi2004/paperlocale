"""为已确证的原生图表字形补检索文本，不触碰绘制指令。"""
from hashlib import sha256

import pymupdf as fitz
from fontTools import t1Lib

from .font_geometry import _native_font_evidence, _source_anchor_glyphs, open_source_pdf


# HESS 原文（10.5194/hess-25-1569-2021）MTMI 字库内的 0x31 绘制 Delta1。
# 该程序和其内置单字节编码已逐字核验。真正的数字 1 来自其他资源，不能按
# 抽取字符、字体名或页码全局替换。出现新程序或 PDF 级编码时保留原保护路径。
_REVIEWED_DELTA_PROGRAM = 'a19fc62706776eb39a1a0815449a00d72c28dc56234ead41df0a3af47de2842c'
_DELTA_CMAP = b'''/CIDInit /ProcSet findresource begin 12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /PLReviewedDelta def /CMapType 2 def
1 begincodespacerange <00> <ff> endcodespacerange
1 beginbfchar <31> <0394> endbfchar
endcmap CMapName currentdict /CMap defineresource pop end end'''


def _program(page, ref):
    document = page.parent
    if (document.xref_get_key(ref, 'Subtype')[1] != '/Type1'
            or document.xref_get_key(ref, 'Encoding')[0] != 'null'):
        return None
    _, extension, _, data = document.extract_font(ref)
    return data if extension == 'pfa' and sha256(data).hexdigest() == _REVIEWED_DELTA_PROGRAM else None


def _verified_encoding(data):
    # PDF 字体没有 Encoding 覆盖时，嵌入程序是唯一的原生字节到字形映射。
    font = t1Lib.T1Font.__new__(t1Lib.T1Font)
    font.data, font.encoding = data, 'ascii'
    font.parse()
    encoding = font['Encoding']
    return (len(encoding) == 256 and encoding[0x31] == 'Delta1'
            and encoding.count('Delta1') == 1 and 'one' not in encoding)


def reviewed_type1_delta_width(page, glyph, cache):
    """为已核验的行内重放字形保留 PDF 原生进宽，单位为千分之一 em。"""
    if (glyph['name'], glyph['text']) != ('Delta1', 'Δ'):
        return None
    xref = glyph['xref']
    key = ('reviewed-type1-delta-width', xref, glyph['glyph_id'])
    if key not in cache:
        data = _program(page, xref)
        width = None
        if data is not None and _verified_encoding(data):
            font = _native_font_evidence(page.parent, xref, cache)
            if font and font['bytes'] == 1 and font['codes'].get(glyph['glyph_id']) == [0x31]:
                width = font['widths'][0x31]
        cache[key] = width if width and width > 0 else None
    return cache[key]


def _pixels(page, rect):
    image = page.get_pixmap(clip=rect, matrix=fitz.Matrix(4, 4), alpha=False)
    return image.width, image.height, sha256(image.samples).digest()


def _read_delta(page, origin, glyph_id):
    # 同一原点同时核对绘制字形和面向搜索、复制的 Unicode；只检查前者会漏掉本问题。
    def at_origin(point):
        return abs(point[0] - origin[0]) < .002 and abs(point[1] - origin[1]) < .002

    painted = [(c[0], c[1]) for span in page.get_texttrace() for c in span['chars'] if at_origin(c[2])]
    raw = page.get_text('rawdict', flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
    readable = [c['c'] for block in raw['blocks'] for line in block.get('lines', [])
                for span in line['spans'] for c in span['chars'] if at_origin(c['origin'])]
    return painted == [(ord('Δ'), glyph_id)] and readable == ['Δ']


def restore_protected_type1_unicode(source, candidate, plan):
    """在候选 PDF 增量补一条 ToUnicode，并核对保护表区墨迹和实际文本层。"""
    if plan.get('symbol_revision', 0) < 11:
        return []
    targets = [(block['page'], fitz.Rect(block['rect']), char)
               for block in plan['blocks'] if block['kind'] == 'table'
               for part in block['parts'] for char in part.get('chars', [])
               if char['text'] == '1' and char.get('semantic_text') == 'Δ']
    if not targets:
        return []
    verified, mappings, source_cache, candidate_cache = [], {}, {}, {}
    with open_source_pdf(source) as original, fitz.open(candidate) as output:
        for number, box, char in targets:
            before, after = original[number - 1], output[number - 1]
            native = _source_anchor_glyphs(before, [char], source_cache)
            if not native or len(native) != 1 or native[0]['name'] != 'Delta1':
                continue
            data = _program(before, native[0]['xref'])
            if data is None:
                continue
            source_mapping = original.xref_get_key(native[0]['xref'], 'ToUnicode')[0]
            if source_mapping != 'null' or not _verified_encoding(data):
                raise ValueError(f'第{number}页已审定的 Type1 三角字形没有匹配的原生编码')
            # 重排会为同一字库新增 PLInline 字体，其对象号可能小于原字体。
            # 用原页的唯一直接资源名称追踪原生字库，避免误更新复制用的字体字典。
            resources = {f[4] for f in before.get_fonts(full=True) if f[0] == native[0]['xref'] and f[6] == 0}
            refs = {f[0] for f in after.get_fonts(full=True) if f[4] in resources and f[6] == 0}
            written = _source_anchor_glyphs(after, [char], candidate_cache)
            if (len(resources) != 1 or len(refs) != 1 or not written or len(written) != 1
                    or written[0]['name'] != 'Delta1' or written[0]['glyph_id'] != native[0]['glyph_id']
                    or written[0]['origin'] != native[0]['origin']):
                raise ValueError(f'第{number}页保护表格的原生 Type1 字形已改变')
            [ref] = refs
            if _program(after, ref) != data:
                raise ValueError(f'第{number}页没有保留原生 Type1 字体程序及编码')
            kind, mapping = output.xref_get_key(ref, 'ToUnicode')
            if kind != 'null' and (kind != 'xref' or output.xref_stream(int(mapping.split()[0])) != _DELTA_CMAP):
                raise ValueError(f'第{number}页保护表格的 Type1 字体已有不同的检索映射')
            mappings[ref] = kind
            verified.append((number, box, char['origin'], native[0]['glyph_id'], _pixels(after, box)))
        for ref, kind in mappings.items():
            if kind == 'null':
                mapping = output.get_new_xref()
                output.update_object(mapping, '<<>>')
                output.update_stream(mapping, _DELTA_CMAP)
                output.xref_set_key(ref, 'ToUnicode', f'{mapping} 0 R')
        if 'null' in mappings.values():
            output.saveIncr()
    if not verified:
        return []
    with fitz.open(candidate) as output:
        for number, box, origin, glyph_id, pixels in verified:
            page = output[number - 1]
            if _pixels(page, box) != pixels or not _read_delta(page, origin, glyph_id):
                raise ValueError(f'第{number}页 Type1 检索映射或表区墨迹回读不一致')
    return [{'page': number, 'origin': origin, 'text': 'Δ', 'source_code': '31', 'pixels_equal': True}
            for number, _, origin, _, _ in verified]
