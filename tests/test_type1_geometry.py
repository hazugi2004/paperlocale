"""用自造字体验证原 Type 1 程序重放，不依赖系统或受版权保护的论文字体。"""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz
from fontTools import t1Lib
from fontTools.fontBuilder import FontBuilder
from fontTools.misc.psCharStrings import T1CharString
from fontTools.pens.t2CharStringPen import T2CharStringPen

from paperlocale.font_geometry import _source_anchor_glyphs, _type1_outlines
from paperlocale.paragraph_layout import bind_inline_glyphs, write_inline, verify_inline


def program(kind, matrix, *, subrs=True, call_missing_subr=False):
    """P 使用独有方框轮廓；PFA 故意让字典次序与原生 GID 次序相反。"""
    if kind == 'pfa':
        font = t1Lib.T1Font.__new__(t1Lib.T1Font)
        font.encoding = 'ascii'
        font.font = {'FontName': 'FixturePFA', 'FontType': 1, 'PaintType': 0,
                     'FontMatrix': matrix, 'FontBBox': [0, 0, 500, 700],
                     'Encoding': ['.notdef'] * 256,
                     'Private': {'RD': t1Lib.RD_value, 'ND': t1Lib.ND_values[0],
                                 'NP': t1Lib.PD_values[0], 'lenIV': 4, 'Subrs': []},
                     'CharStrings': {
                         'P': T1CharString(program=[0, 500, 'hsbw', 50, 0, 'rmoveto',
                              400, 0, 'rlineto', 0, 700, 'rlineto', -400, 0, 'rlineto',
                              'closepath', 'endchar']),
                         '.notdef': T1CharString(program=[0, 500, 'hsbw', 'endchar'])}}
        font.font['Encoding'][80] = 'P'
        if call_missing_subr:
            font.font['CharStrings']['P'] = T1CharString(
                program=[0, 500, 'hsbw', 0, 'callsubr', 'endchar'])
        data = font.createData()
        if not subrs:
            # FontTools 写出空 Subrs 时会一起关闭 Private；仅删除合成
            # 字体的空数组声明，保留关闭字典的独立 put 操作。
            (_, head), (_, content), (_, tail) = t1Lib.findEncryptedChunks(data)
            decoded, _ = t1Lib.eexec.decrypt(content, 55665)
            declaration = b'/Subrs 0 array\ndef\n'
            if decoded.count(declaration) != 1:
                raise AssertionError('Expected one empty Subrs array in the fixture')
            section, _ = t1Lib.eexec.encrypt(decoded.replace(declaration, b''), 55665)
            data = head + section + tail
        return data
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder(['.notdef', 'P'])
    builder.setupCharacterMap({80: 'P'})
    strings = {}
    for name in ['.notdef', 'P']:
        pen = T2CharStringPen(500, None)
        if name == 'P':
            pen.moveTo((50, 0)); pen.lineTo((450, 0))
            pen.lineTo((450, 700)); pen.lineTo((50, 700)); pen.closePath()
        strings[name] = pen.getCharString()
    builder.setupCFF('FixtureCFF', {'FullName': 'FixtureCFF', 'FamilyName': 'Fixture',
                                  'Weight': 'Regular', 'FontMatrix': matrix}, strings, {})
    data = BytesIO()
    builder.font['CFF '].cff.compile(data, builder.font)
    return data.getvalue()


class Type1GeometryTests(unittest.TestCase):
    def replay(self, kind, matrix, *, mixed=False, subrs=True):
        data = program(kind, matrix, subrs=subrs)
        with tempfile.TemporaryDirectory() as folder, fitz.open() as doc:
            page = doc.new_page()
            def obj(value, stream=None):
                ref = doc.get_new_xref()
                doc.update_object(ref, value)
                if stream is not None:
                    doc.update_stream(ref, stream)
                return ref
            name = 'FixturePFA' if kind == 'pfa' else 'FixtureCFF'
            # 明确构造简单 Type 1；insert_font 会自动改用 CID 容器，无法
            # 覆盖真实论文的 /FontFile + /Type1 资源路径。
            if kind == 'pfa':
                length1 = data.index(b'eexec ') + len(b'eexec ')
                length2 = len(data) - length1 - len(data[data.index(b'\n' + b'0'*64):])
                stream = obj(f'<< /Length1 {length1} /Length2 {length2} /Length3 0 >>', data)
                file_key = 'FontFile'
            else:
                stream = obj('<< /Subtype /Type1C >>', data)
                file_key = 'FontFile3'
            descriptor = obj(f'<< /Type /FontDescriptor /FontName /{name} /Flags 4 '
                             f'/FontBBox [0 0 500 700] /ItalicAngle 0 /Ascent 700 /Descent 0 '
                             f'/CapHeight 700 /StemV 80 /{file_key} {stream} 0 R >>')
            ref = obj(f'<< /Type /Font /Subtype /Type1 /BaseFont /{name} '
                      f'/FirstChar 80 /LastChar 80 /Widths [{500*matrix[0]*1000}] '
                      f'/Encoding /WinAnsiEncoding /FontDescriptor {descriptor} 0 R >>')
            fonts = f'/F {ref} 0 R'
            baseline = page.rect.height - 100
            content = f'BT /F 20 Tf 1 0 0 1 100 {baseline} Tm <50> Tj ET'
            if mixed:
                # 模拟论文用嵌入字体排变量、用标准 PDF 字体排括号和下标。
                standard = obj('<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman '
                               '/Encoding /WinAnsiEncoding >>')
                fonts += f' /Standard {standard} 0 R'
                content = (f'BT /Standard 20 Tf 1 0 0 1 93 {baseline} Tm <28> Tj ET\n'
                           f'{content}\n'
                           f'BT /Standard 14 Tf 1 0 0 1 110 {baseline-3} Tm <6e6574> Tj ET\n'
                           f'BT /Standard 20 Tf 1 0 0 1 128 {baseline} Tm <29> Tj ET')
            doc.xref_set_key(page.xref, 'Resources', f'<< /Font << {fonts} >> >>')
            stream = obj('<<>>', content.encode())
            doc.xref_set_key(page.xref, 'Contents', f'{stream} 0 R')
            # 重开后再提取，避免对象缓存掩盖字体落盘后的资源差异。
            with fitz.open(stream=doc.tobytes(), filetype='pdf') as source:
                page = source[0]
                chars = [{'text': c['c'], 'rect': c['bbox'], 'origin': c['origin']}
                         for b in page.get_text('rawdict')['blocks'] for l in b['lines']
                         for s in l['spans'] for c in s['chars']]
                text = '(Pnet)' if mixed else 'P'
                if mixed:
                    original = Path(folder) / 'original.pdf'
                    original.write_bytes(doc.tobytes())
                    anchor = {'page': 1, 'text': text, 'chars': chars, 'baseline': 100,
                              'rect': (93, 75, 135, 110)}
                    bind_inline_glyphs(original, [{'anchors': [anchor], 'slots': [], 'frames': []}])
                    glyphs = anchor['glyphs']
                    self.assertEqual([g['xref'] for g in glyphs], [standard, ref] + [standard]*4)
                    self.assertEqual([g['origin'][1] for g in glyphs], [100, 100, 103, 103, 103, 100])
                else:
                    glyphs = _source_anchor_glyphs(page, chars, {})
                self.assertEqual(''.join(g['text'] for g in glyphs), text)
                variable = next(g for g in glyphs if g['text'] == 'P')
                self.assertEqual(variable['name'], 'P')
                expected = [100+50*20*matrix[0], 100-700*20*matrix[0],
                            100+450*20*matrix[0], 100]
                for actual, target in zip(variable['rect'], expected):
                    self.assertAlmostEqual(actual, target, places=4)
                before = page.get_pixmap(matrix=fitz.Matrix(3, 3)).samples
                original_program = source.extract_font(ref)[3]
                for content in page.get_contents():
                    source.update_stream(content, b'')
                item = {'page': 1, 'shift': [0, 0], 'inline_anchor':
                        {'page': 1, 'text': text, 'glyphs': glyphs}}
                write_inline(page, item, {})
                target = Path(folder) / 'replay.pdf'
                source.save(target)
                verify_inline(target, [item])
                with fitz.open(target) as result:
                    self.assertEqual(result[0].get_pixmap(matrix=fitz.Matrix(3, 3)).samples, before)
                    self.assertEqual(result.extract_font(ref)[3], original_program)
                    trace = result[0].get_texttrace()
                    self.assertEqual(''.join(chr(c[0]) for s in trace for c in s['chars']), text)

    def test_pfa_reuses_actual_gid_and_original_font_program(self):
        self.replay('pfa', [.001, 0, 0, .001, 0, 0])

    def test_pfa_without_subrs_reuses_original_font_program(self):
        self.replay('pfa', [.001, 0, 0, .001, 0, 0], mixed=True, subrs=False)

    def test_pfa_calling_missing_subrs_is_rejected(self):
        data = program('pfa', [.001, 0, 0, .001, 0, 0], subrs=False, call_missing_subr=True)
        with self.assertRaisesRegex(ValueError, 'missing local subroutine'):
            _type1_outlines(data)

    def test_cff_uses_original_nonstandard_units(self):
        self.replay('cff', [1/2048, 0, 0, 1/2048, 0, 0])

    def test_base14_subscript_replays_with_embedded_type1_variable(self):
        self.replay('pfa', [.001, 0, 0, .001, 0, 0], mixed=True)
