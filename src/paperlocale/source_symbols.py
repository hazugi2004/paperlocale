"""用已目视核验的字形轮廓修复文本层，不按字体名或乱码字符猜测。

部分出版社把 minus 命名为 two，ToUnicode 也写成 2。轮廓摘要不依赖
子集字体名、字形编号或论文文件；只有绘制指令完全相同才恢复语义。
这不是通用 OCR：未知轮廓不替换，原始字符与坐标始终保留供删除/重放核验。
"""
import hashlib
import math
import re
import unicodedata

from fontTools.pens.recordingPen import RecordingPen

from .font_geometry import _source_anchor_glyphs

# 来自已核验的出版社符号轮廓，含度、分角、比较、符号及乘号。
# 摘要对应标准 0.001 FontMatrix 下未缩放的 RecordingPen 指令序列。
REVIEWED_OUTLINES = {
    # Nature Communications 2026, DOI 10.1038/s41467-026-75130-5，第4页图2图注：
    # AdvMacMthSyN 的 01 -> C0 缺失 ToUnicode，rawdict 返回 U+0001。
    # 已核对完整概率差公式及源轮廓；仅精确轮廓匹配才恢复减号，不按控制码猜测。
    '26035219e9c7b476cd8fdd68c3497505e4c81f89236e2a37dbdf98f46ee84d9c': '−',
    'd0d47323e83727bb962f8383d9cdbbfa3cdde60d10a21533c23fd08935b5f596': '°',
    '5c24c11c5915d3aa2ee35890f86f6d47fef91e32b1029abd8a2aa489ac1867de': '′',
    '23fe3853f2e51be09c93eb4b683262f6414e864ffdcf03e7efd258f8ce1c6150': '<',
    '3013296ac23f327dfcf7d6141fb9384b79feeeb55a5663995eb665ae6ba2033c': '−',
    '289fde9e6ca31aeb3be347771f5f8a9cce8f0672c579a04c30616ebf2e787dc0': '≥',
    '5e94b86042fe5da503d7c6f34ebd7eaddf0c8679d7663d271b98b5fc0482d521': 'Δ',
    'b8429ad80ae9c8c316378c48e69d8a72cde8655489201fe77f9e2856088e800a': '>',
    '5e75abda713d7060a48ce00a8031b7ebb873c731549e80b0a1d70e881588f5bd': '=',
    'bc78ed0dd51ab859902fcb3bb7654b9b003de422970a308892d2c86e64da971c': '|',
    '53ac0545006225aa106a9a6842897cd0a26222782dc9a5ea110038b50a60a1d7': '≤',
    'da6a741932b36e8d0e84a85c93f5806fc221f60650f8c39eb357cb622de01716': '×',
}


def restore_source_symbols(page, raw, cache):
    """原地增加语义字符及原字符证据；保持数量、原点和字框完全不变。"""
    # 先按 span 绑定，复用已经严格校验的 CFF 字体/唯一绘制位置逻辑；
    # 未支持的字体不应阻止其普通文本读取，也不能套用其他字体的映射。
    by_font = {}
    for block in raw:
        for line in block.get('lines', []):
            for span in line['spans']:
                by_font.setdefault(span['font'], []).extend(
                    c for c in span['chars'] if c['c'] in '8023$D.5j#,\x01')
    for candidates in by_font.values():
        if not candidates:
            continue
        native = [{'text': c['c'], 'rect': c['bbox'], 'origin': c['origin']} for c in candidates]
        glyphs = _source_anchor_glyphs(page, native, cache)
        if not glyphs or len(glyphs) != len(candidates):
            continue
        for char, glyph in zip(candidates, glyphs):
            # 已核验语义表只包含 CFF 的 1000 em 轮廓；新支持的 TrueType
            # 可原样重放，但不能套用 CFF 的轮廓摘要来改变科学字符含义。
            if glyph.get('truetype') or 'source_code' in glyph:
                continue
            _, outlines, em_scale, extension = cache[glyph['xref']]
            # 原字形重放支持更广的字体，不意味着它们适用这张语义映射表。
            # PFA 或不同单位的 CFF 仍只保留原字，不推断科学符号含义。
            if extension != 'cff' or em_scale != .001:
                continue
            key = ('semantic', glyph['xref'], glyph['name'])
            if key not in cache:
                pen = RecordingPen()
                outlines[glyph['name']].draw(pen)
                signature = hashlib.sha256(repr(pen.value).encode()).hexdigest()
                cache[key] = REVIEWED_OUTLINES.get(signature)
            semantic = cache[key]
            if semantic and semantic != char['c']:
                char['native_text'] = char['c']
                char['c'] = semantic


# 2026-09 语料核验：Li 2021 补充、Sutanto 2024、Ridder 2020、
# Wang 2025、Hao 2019、Feng 2026 等原页截图与字形逐项对照。
# 键同时约束字体类型、em 单位和完整轮廓，原 PDF 字形从不替换。
CORPUS_REVIEWED_OUTLINES = {
    # Science Advances 2017, DOI 10.1126/sciadv.1700263 p8: source glyph
    # visibly theta, but ToUnicode is q. Exact CFF outline, never font-name guessing.
    ('cff', 1000, 'fa52c7bfd1455f0d35985b2ed79329ed45c72e3349e71925053e726623bf699d'): 'θ',
    # ASCE Swain 2024 第7页原页与轮廓核验：AdvP4C4E74 的可打印
    # ToUnicode ð/Þ/¼ 实际绘制括号/等号。只接受下列完整轮廓摘要，
    # 不能把其他字体中的正常拉丁字母或四分之一替换成数学符号。
    ('cff', 1000, '6a57c4966188f4b99005c9ac50f8b2e323b5246e60ac26df88165339d2f5a2f3'): '(',
    ('cff', 1000, '42412fd504944455c49cb6069544ae3c7de998a3f5ecce2c64592660da201a45'): ')',
    ('cff', 1000, '12a0dcdcc6b95615a4479200f021cc840b986cee1d7186f669d5b64d9fb3f2ec'): '=',

    ('cff', 1000, '009bf73f6cd5e6a4b9fad7ea090f889190737b331baf18c1215701cb2860c3c7'): '∑',
    ('cff', 1000, '41020f8e445e7438a3fcdcd376fa89b3a307a80736e95a6a3bf9a69d8ca855d2'): '=',
    ('cff', 1000, 'e7e216f90c92f695051d79db83522daca5ecbcb0f36897fb95ee05d35023a3e2'): '(',
    ('cff', 1000, 'e0c7c4fed2f8b18698c6fc2888a3a0f7097a73d7aeee4b802c2fd766b51d7b22'): ')',
    ('cff', 1000, '5c08202b0d7e64fedc0af06e0b1c2f3f71a819ad94b78b10572f6a8843379648'): '⏐',
    ('cff', 1000, 'f6f639476518630a7078db0865b979b359942beaa1b1b1ac5067dd71bf783744'): '(',
    ('cff', 1000, '42ecb0a1e9684ca4c98309a3c472d3011f14e77cd5006a8c927be97e861ef95c'): ')',
    ('cff', 1000, '14f9d6c42f2bbdfb7bb0014ec7a406bb36bd4e397943eedf89599b69dbbda2d2'): '√',
    ('ttf', 2048, 'b1ccb11f49a958bfd98944b4cc18579b540533bcd0a1c425af5eef7e6cfe99d6'): '⎛',
    ('ttf', 2048, '2ec2468ef8672179c298fc6eba9bd431f718e88cc3b658bc003fabb07d0a11f9'): '⎞',
    ('ttf', 2048, '9957be9a68ea5c04d28918810e4feb6e20e06396b893c89352b09172864383dd'): '⎜',
    ('ttf', 2048, '17253fb78d61e85bdd90ed4b0535c5719b7e9045027cad12807c421e261aae2f'): '⎟',
    ('ttf', 2048, '0d0cd94e1e309ece8b2597f72fff7f9827c454ed7f060f2b0ae5c38f9e4b0ed3'): '⎝',
    ('ttf', 2048, '19bd8302a7f21dac2996fb85f4e5e0ece7c8659c8e09b54b82f55523dd7b62df'): '⎠',
    ('ttf', 2048, '6419051da0bf5b3908e408445069ed0098908b2dc0a4ec3fe81f6da650f552e3'): '∑',
    ('ttf', 2048, '4298b98d839e3c6d7e744a2bcbadc61e23b190e8a123e1381194974037c10bfe'): '⎡',
    ('ttf', 2048, 'df05d3fb628dcd2172883acc963d16aae0ec8d0784e0adc9537be994c0104c07'): '⎤',
    ('ttf', 2048, '88e36f98dbcf44c1fd69f3c0da30994da16246e69f02359a592bf94821bc69cd'): '⎢',
    ('ttf', 2048, 'c58985fa72a30c8fe981e5360b448287f78695bd79c78e1ee624ec5788f4fc16'): '⎥',
    ('ttf', 2048, 'de457db4d17f6c484e186749493d16b0d58cf40c9869267e4b21068ff3370b35'): '⎣',
    ('ttf', 2048, '8e48365095eef7da3567e0ef04f57a084a1676adb7c15a82802d07ba1da9dd27'): '⎦',
    ('ttf', 2048, 'ed79de8cb014c1a6fd949e5b97a88881182ef2c78ab6af0f5f191b755343e2a6'): 'β',
    ('ttf', 2048, '4bf27e22441afe2932ef67e238a1cf58668461e0e45c9acf256cf113511e2148'): 'γ',
    ('ttf', 2048, '1c8cdb7b60d2b86c4f58bb7fdc1a4a147efaa98150e18f6d7f7b92ff6ac76dac'): 'α',
    ('ttf', 2048, 'a94eaf6a451b87d431d932f76cc8e360e21baa0301927bf40fed4caa469f0aa1'): '>',
    ('ttf', 2048, '0eb6fe07ebe2a079bb6657096f9503385fda16d0a9999277d6ff00f222d9d548'): '<',
    ('ttf', 2048, 'd023bd7584da6cec2eef11a76ae1c560fa0b500cc2c1d0a0dd0579c9642129dd'): '∞',
    ('cff', 1000, '3bb477f20dc8ce49361a67459e398e05a6da58759397ea066bb8367b467374a8'): '(',
    ('cff', 1000, '9fde6a664c07ba740e8632bb9ef55448f8040d1f77e63d6351f01477fc7cfae6'): ')',
    ('cff', 1000, '26035219e9c7b476cd8fdd68c3497505e4c81f89236e2a37dbdf98f46ee84d9c'): '−',
    ('cff', 1000, '785495dc9159c51c7b09e44a5a8787547200682cc58f9cf89b4000505cd452c3'): '̅',
    ('cff', 1000, 'd9bbc6408610b4288811bb06409fc82eab6e2a46311b868cb000a8f56ba47598'): '⏐',
    ('cff', 1000, '0a58c765145750118973e057ca014926ee09262497d0496470e0330c32960ebe'): 'σ',
    ('cff', 1000, '2b9cdb166f67a965e643d35ba2fc1d66ec5ca5a9cc69243f32c9245edce6a950'): ']',
    ('cff', 1000, '3974bdd14d7fae1bf21b64af844f7abca6e491d2a6038606b082600524adf828'): '∑',
    ('cff', 1000, '7e0be4a242d0da54c925b985e7e8c6459497d50f1b934cfac2d216d29176220e'): '{',
    ('cff', 1000, '6244b2d90a2e420c1f89c280561e79bcbbd44d8ea62f834f8fba81f452a08455'): ']',
    ('cff', 1000, '2d4214f05e2ac0bb6aca6a3fc7b5de33ccd975e05b2626eb1b9043d64f45efac'): '−',
    ('cff', 1000, '8c8cb8c6b71b7e344ef7957b174a1f14992ab06de59a589d8d893670854e76a6'): 'Ω',
    ('ttf', 1000, 'b5d5d0a5bc1430a373c84546ee8c672ed2e05a4d75cc192fc0d9bc8a7ebf2566'): '≤',
    ('cff', 1000, '968f26ab2aa4d354431347746f782fbba3cdd92a5c3f369e719ea0f074b3b7f6'): '≤',
    ('cff', 1000, 'c8859aef9c8ab66440994d068c13083bb66bf072b4ad7d5b3405a323cfed2c05'): '©',
    ('cff', 1000, 'a2169bfd1845d87e4a9ceb5e7e2935025401a57f64c8049feca20813d331fdff'): '(',
    ('cff', 1000, '6694f85c5299da7f47987ebb03c7aec5736c21c5d7c6539a2b097b6caeaa1b8b'): ')',
    ('cff', 1000, '9fc24a0b25f2ab347d69709480c6a4bff2a35fb0c28cec0f6853db2ea1639a6f'): '∑',
    ('cff', 1000, 'a15038662f48fa87e0655be0587d3d8d490056dbcab6ee8794b663a960b3720a'): '(',
    ('cff', 1000, '84d8d3a1d0be8190947e5c1f465e8e6f3d60842bf3fb3bf7e59da33ca81db3ea'): ')',
    ('cff', 1000, 'cb38dd84c3b564de0a3f750ad3ca068a43f77c722216e97ecc7f7556844d6501'): '*',
}


# Nature Communications 2026, DOI 10.1038/s41467-026-78045-3，第12页：
# 已对照原页6倍渲染和真实嵌入CFF轮廓。质心变量外侧的大圆括号来自
# AdvP4C4E46（原控制码01/03），C(k)内侧圆括号来自AdvMacMthSyN（ð/Þ）。
# 字体名/控制码只记作核查来源，匹配仍要求字体类型、em单位及完整轮廓。
# 独立表只在symbol_revision>=5的新计划启用，旧计划按旧表逐字复核。
REVIEWED_BRACKET_OUTLINES = {
    ('cff', 1000, 'd83a9ff306d8151a92a21ea6c245e4e7c525eb6959f495d2852254ba4d12acf2'): '(',
    ('cff', 1000, '55126c86ee75b559b4ea1920e8ab6c78e1d4e817d6c425d80d770e4d0b33f66c'): ')',
    ('cff', 1000, 'b38cbca7ffc159ec20793361d8082124f3ec2b812cf24a4e32f2016e8dee7f76'): '(',
    ('cff', 1000, '592f3c810e8944b06814bf87822af3c1bb05aecd92e07a0e12de4028ac79e434'): ')',
}


# Nature Communications 2026, DOI 10.1038/s41467-026-78045-3，第13页：
# 已实际查看原文4倍/6倍影像，R = 6.371 × 10⁶ m 中只有一个基线小数点；
# 原CFF却将GID 1命名为colon，ToUnicode也错误写成冒号。完整轮廓只有
# 一个闭合圆点（边界87,0,191,105），不能按字体名、冒号字符或数值常识替换。
# 独立表仅在symbol_revision>=6启用；旧0..5计划保持原有语义和续跑身份。
REVIEWED_DECIMAL_OUTLINES = {
    ('cff', 1000, 'ec06e4629f0944bbf2f97b7d5bead5409629361263ce74b794d06caa358c5079'): '.',
}


# Biogeosciences 21, 5639 第 3 页及 ACP 24, 6583 第 4 页的嵌入式
# Type 1 字形。经原页图像和实际绘图指令核对，保留原字形与坐标，仅恢复文本语义。
REVIEWED_TYPE1_OUTLINES = {
    ('pfa', 1000, '8c8cb8c6b71b7e344ef7957b174a1f14992ab06de59a589d8d893670854e76a6'): 'Ω',
    ('pfa', 1000, '093e5679a0877fa980b2ae78c5fb2bc409bad144a2421442e2131732e125b547'): '(',
    ('pfa', 1000, 'b54fecf2418779186935a5894984bd92ae1d7ed050710795b805dbe680cfa56b'): ')',
    ('pfa', 1000, '7699e92272e54726f41e4038c290834bc301e3509c918aefd529c13b19de090c'): '√',
}


# 已在 Madagascar’s grassy biomes 和 plant functional traits handbook 的原页
# 对照可见字形及嵌入字库。重音只识别为独立绘制部件，合成字母还需同一行的
# 基字和位置证据。第 8 版规则单独启用，以便逐字复核已保存的旧布局计划。
REVIEWED_OVERLAY_OUTLINES = {
    ('cff', 1000, '76f4926235c5981ff5f9e656f2366015a3ffcab2fb0d048aea9a7052f5e3dda4'): '\u0301',
    ('cff', 1000, '7a3a3c972f88566d8a69f496f9ab3ad77da067d0378206d0d70b6964064cb739'): '°',
    ('cff', 1000, 'cbe36c03b0179a88a1c9640f2c7478f0cb2cc681e5fcfbe178a66981155cb07a'): '×',
    ('cff', 1000, '786bdc62f32820e07a2cd66c9f62d700adb2f1de500b1601b46bb588356446d5'): '÷',
}


# Australian Journal of Botany 植物功能性状手册，第 14 页正文的微摩尔符号
# 与同页图轴一致。原 AdvP697C 的 0x6D/GID 6 写成 Latin m，但实际 CFF
# 绘出带下伸笔画的 µ。以原程序、真实 GID 和 1000 em 轮廓共同核对。
_CSIRO_MICRO_SIGN_FONT = 'b9d6ef35dc6e4462eec47d6792fdb18affc5982fc047f7024d86ea94e25505e1'
_CSIRO_MICRO_SIGN_OUTLINE = ('cff', 1000, 'd75eac9a1dde07756f23b7f8d4b1202d01db028b9c82d58faaefeb25608ccb6a')


# Hermann 等 2023 原文第 11、22、25 页。出版社用有字宽的短音符和锐音符
# 先绘重音、再退回绘制基字。独立间距符号即使轮廓相同，仍须保留原义。
REVIEWED_SPACING_ACCENTS = {
    ('pfa', 1000, '745197b23193d27d119e3d0b5308a6d8116d46c8b14d29e7c501305974545566', '˘'): '\u0306',
    ('pfa', 1000, 'e4d5739b6630f9c676ab999eed0211e49c3fff6f9788c952ec0c80a723ee5352', '´'): '\u0301',
}


def _compose_spacing_accents(page, line, cache):
    """核对同一原字体和字框中心，只合成确实覆在拉丁基字上的重音。"""
    chars = [(char, span) for span in line['spans'] for char in span['chars']]
    consumed = set()
    for (mark, left), (base, right) in zip(chars, chars[1:]):
        if (mark['c'] not in {'˘', '´'} or 'native_text' in mark or 'native_text' in base
                or not base['c'].isascii() or not base['c'].isalpha()):
            continue
        size = right['size']
        m, b = mark['bbox'], base['bbox']
        # 实测左右中心相差 <0.006 pt，基线相差 0.10 pt（字号 9.96 pt）。
        # 两端均在基字宽度内，拒绝贴着基字排版的普通间距符号。
        if (left['font'] != right['font'] or abs(left['size'] - size) > .02
                or abs(mark['origin'][1] - base['origin'][1]) > .03 * size
                or m[0] < b[0] - .01 or m[2] > b[2] + .01
                or abs((m[0] + m[2]) - (b[0] + b[2])) > .04 * size):
            continue
        pair = [{'text': c['c'], 'rect': c['bbox'], 'origin': c['origin']} for c in (mark, base)]
        glyphs = _source_anchor_glyphs(page, pair, cache)
        if not glyphs or len(glyphs) != 2 or glyphs[0]['xref'] != glyphs[1]['xref']:
            continue
        glyph = glyphs[0]
        if glyph.get('truetype') or 'source_code' in glyph:
            continue
        key = ('spacing-accent', glyph['xref'], glyph['name'], mark['c'])
        if key not in cache:
            _, outlines, scale, kind = cache[glyph['xref']]
            pen = RecordingPen()
            outlines[glyph['name']].draw(pen)
            signature = hashlib.sha256(repr(pen.value).encode()).hexdigest()
            cache[key] = REVIEWED_SPACING_ACCENTS.get((kind, 1 / scale, signature, mark['c']))
        combining = cache[key]
        if not combining:
            continue
        composed = unicodedata.normalize('NFC', base['c'] + combining)
        if len(composed) != 1:
            continue
        mark['native_text'], mark['c'] = mark['c'], combining
        base['native_text'], base['c'] = base['c'], composed
        base['native_prefix'] = mark
        consumed.add(id(mark))
    if consumed:
        for span in line['spans']:
            span['chars'] = [char for char in span['chars'] if id(char) not in consumed]
        line['spans'] = [span for span in line['spans'] if span['chars']]


def _compose_overlaid_acute(line):
    """将一个已验证的重音及其紧邻基字合成单个 NFC 字母。"""
    chars = [(char, span['size']) for span in line['spans'] for char in span['chars']]
    consumed = set()
    for (mark, mark_size), (base, size) in zip(chars, chars[1:]):
        if mark['c'] != '\u0301' or mark.get('native_text') != '\x01':
            continue
        # 两份源 PDF 最远一对相隔约 0.054 em。要求字级次序、字号和原点
        # 同时匹配，避免把独立的重音字形拼到别的单词或科学变量上。
        if (base['c'] not in {'a', 'o', 'c'} or 'native_text' in base
                or abs(mark_size - size) > .02 or math.dist(mark['origin'], base['origin']) > .06*size):
            continue
        base['native_text'] = base['c']
        base['c'] = unicodedata.normalize('NFC', base['c'] + mark['c'])
        base['native_prefix'] = mark
        consumed.add(id(mark))
    for char, _ in chars:
        if id(char) not in consumed and char['c'] == '\u0301' and char.get('native_text') == '\x01':
            # 未配对的原字符照常经过版面诊断，不向正文添加推断的字母。
            char['c'] = char.pop('native_text')
    if consumed:
        for span in line['spans']:
            span['chars'] = [char for char in span['chars'] if id(char) not in consumed]
        line['spans'] = [span for span in line['spans'] if span['chars']]


def restore_wide_math_hats(page, raw, cache):
    """将提取器误贴到左侧正文的数学帽符接回原生绘制的两字变量。"""
    mark = '\u0302'
    lines = [line for block in raw for line in block.get('lines', []) if tuple(line['dir']) == (1, 0)]
    if not any(c['c'] == mark for line in lines for s in line['spans'] for c in s['chars']):
        return
    traces = page.get_texttrace()
    candidates = []
    for accent, base in zip(traces, traces[1:]):
        if (accent['font'] != 'StixTwoMathExt' or len(accent['chars']) != 1
                or accent['dir'] != (1, 0) or accent['type'] != 0 or not accent['opacity']
                or base['dir'] != (1, 0) or base['type'] != 0 or not base['opacity']
                or not re.fullmatch(r'STIX-(?:Bold)?Italic', base['font'])):
            continue
        item, = accent['chars']
        letters = base['chars']
        if (item[0] != ord(mark) or item[1] not in {4, 5} or len(letters) != 2
                or not all(65 <= row[0] <= 90 and row[1] >= 0 for row in letters)):
            continue
        candidates.append((accent, item, base, letters))
    consumed = set()
    for line in lines:
        visible = [(span, c) for span in line['spans'] for c in span['chars'] if c['c'].strip()]
        for (span, old), (left, first), (right, second) in zip(visible, visible[1:], visible[2:]):
            if old['c'] != mark or span['font'] != 'StixTwoMathExt' or old['bbox'][2] != old['bbox'][0]:
                continue
            following = ((left, first), (right, second))
            matches = [(accent, item, base, letters) for accent, item, base, letters in candidates
                       if math.dist(old['origin'], item[2]) <= .7 * accent['size']
                       and all(raw_span['font'] == base['font'] and char['c'] == chr(letter[0])
                               and math.dist(char['origin'], letter[2]) < .002
                               for (raw_span, char), letter in zip(following, letters))]
            if len(matches) != 1 or any('_wide_hat_base' in c for _, c in following):
                continue
            accent, item, base, letters = matches[0]
            source = {'text': mark, 'origin': list(item[2]), 'rect': list(item[3])}
            glyphs = _source_anchor_glyphs(page, [source], cache)
            if not glyphs or len(glyphs) != 1 or glyphs[0]['glyph_id'] != item[1]:
                continue
            ink = glyphs[0]['rect']
            left_edge, right_edge = letters[0][3][0], letters[-1][3][2]
            if (ink.is_empty or ink.y1 >= min(letter[2][1] for letter in letters)
                    or not left_edge < (ink.x0 + ink.x1) / 2 < right_edge
                    or min(right_edge, ink.x1) - max(left_edge, ink.x0) < .6 * (right_edge - left_edge)
                    or not 0 < letters[0][2][1] - item[2][1] < .4 * base['size']):
                continue
            # 用真实墨迹和绘制字框的并集做删除/保护，保留字体、GID 和
            # 原生原点以便删除后直接比对 trace。前一正文词不再持有帽符。
            source['rect'] = [min(ink.x0, item[3][0]), min(ink.y0, item[3][1]),
                              max(ink.x1, item[3][2]), max(ink.y1, item[3][3])]
            source['source_trace'] = {'font': accent['font'], 'gid': item[1]}
            first['_wide_hat_prefix'] = source
            first['_wide_hat_base'] = second['_wide_hat_base'] = True
            second['_wide_hat_suffix'] = mark
            consumed.add(id(old))
    if consumed:
        for line in lines:
            for span in line['spans']:
                span['chars'] = [char for char in span['chars'] if id(char) not in consumed]
            line['spans'] = [span for span in line['spans'] if span['chars']]


# Journal of Hydrometeorology, DOI 10.1175/JHM-D-17-0130.1。已核对嵌入
# CFF 的实际轮廓及原页。控制码对应括号中的函数自变量占位点，分号
# 编码对应数值前的近似号。旧计划仍按产生时的符号修订核对。
_REVIEWED_INLINE_MATH_OUTLINES = {
    ('\x01', 'a89f819f9176e66a2968a05d0ddfaec11729e1bea6cbdf8f4a6f4e86d005c285'): '⋅',
    (';', '549ac06998da54dd051c353391c00a19471df8135e915294f46b71effb3bba9d'): '∼',
}

# HESS, DOI 10.5194/hess-25-1569-2021，原页中的 ΔR 与 ΔCP 都使用
# MTMI Type 1 的 Delta1；文本层错误编码为数字 1。字体名只缩小
# 查询范围，实际替换需要唯一绘制字形和完整轮廓吻合。
_REVIEWED_DELTA_OUTLINES = {
    ('pfa', 1000, 'cf41e7d38da680d1372e212b77f8929b0a17e7333948be0b701ccd4495c034bb'): 'Δ',
}


def _restore_reviewed_inline_math(page, line, cache):
    """同基线的相邻符号和唯一 CFF 字形共同限定语义，原字形用于保版。"""
    if tuple(line['dir']) != (1, 0):
        return
    visible = [char for span in line['spans'] for char in span['chars']
               if not char['c'].isspace()]
    for index, (char, right) in enumerate(zip(visible, visible[1:])):
        code = char['c']
        if code == '\x01' and index > 0 and right['c'] == ')' and visible[index - 1]['c'] == '(':
            neighbors = (visible[index - 1], right)
        elif code == ';' and right['c'] in '0123456789':
            neighbors = (right,)
        else:
            continue
        if any(abs(neighbor['origin'][1] - char['origin'][1]) > .05 for neighbor in neighbors):
            continue
        native = {'text': code, 'rect': char['bbox'], 'origin': char['origin']}
        glyphs = _source_anchor_glyphs(page, [native], cache)
        if not glyphs or len(glyphs) != 1 or glyphs[0].get('truetype') or 'source_code' in glyphs[0]:
            continue
        glyph, = glyphs
        _, outlines, scale, kind = cache[glyph['xref']]
        if kind != 'cff' or scale != .001:
            continue
        key = ('reviewed-inline-math', glyph['xref'], glyph['name'], code)
        if key not in cache:
            pen = RecordingPen()
            outlines[glyph['name']].draw(pen)
            digest = hashlib.sha256(repr(pen.value).encode()).hexdigest()
            cache[key] = _REVIEWED_INLINE_MATH_OUTLINES.get((code, digest))
        if cache[key]:
            char['native_text'], char['c'] = code, cache[key]


def restore_verified_symbols(page, raw, cache, *, printable_math=False, latin_math=False,
                             reviewed_brackets=False, reviewed_decimals=False, reviewed_type1=False,
                             reviewed_overlays=False, reviewed_micro_sign=False, reviewed_spacing_accents=False,
                             reviewed_inline_math=False):
    """新计划专用：已核验异常轮廓恢复语义；无墨迹字符恢复空白。

    不推断未知控制码，也不向模型传入乱码。空白要由实际原字形的空
    轮廓证明；非空字形的原字符、原坐标和程序仍用于后续删除与重放。
    """
    for block in raw:
        for line in block.get('lines', []):
            overlaid_acute = False
            for span in line['spans']:
                # MTEX 的原编码 p 可能绘制根号。字体名仅筛选候选，避免对普通
                # 正文的 p 重做字形查询。是否修复仍取决于完整轮廓。
                type1_math = reviewed_type1 and span['font'].startswith('MTEX')
                for char in span['chars']:
                    micro_candidate = reviewed_micro_sign and span['font'] == 'AdvP697C' and char['c'] == 'm'
                    delta_candidate = reviewed_inline_math and span['font'] == 'MTMI' and char['c'] == '1'
                    if (char['c'].isprintable() and not (printable_math and char['c'] in 'ðÞ¼' or latin_math and char['c'] == 'q'
                            or reviewed_decimals and char['c'] == ':' or type1_math and char['c'] == 'p'
                            or micro_candidate or delta_candidate)
                            or char['c'].isspace() or char['c'] == '\u00ad'):
                        continue
                    native = {'text': char['c'], 'rect': char['bbox'], 'origin': char['origin']}
                    glyphs = _source_anchor_glyphs(page, [native], cache, include_empty=True)
                    if not glyphs or len(glyphs) != 1:
                        continue
                    glyph = glyphs[0]
                    if glyph.get('empty'):
                        # 单独留存原编码证据；不能把空白提升为固定公式锚点。
                        char['source_blank'] = char['c']
                        char['c'] = ' '
                        continue
                    if 'source_code' in glyph:
                        continue
                    if glyph.get('truetype'):
                        table = cache[('truetype', glyph['xref'])]
                        kind, units, outlines = 'ttf', table['head'].unitsPerEm, table.getGlyphSet()
                    else:
                        _, outlines, scale, kind = cache[glyph['xref']]
                        units = 1 / scale
                    # 同一缓存先按旧修订核验、再显式生成新计划时，新表不能
                    # 被旧修订缓存的None遮住；旧修订也不能借用新表的语义。
                    # 小数点新表只审定原字符为冒号的候选。把开关和候选身份
                    # 一并纳入缓存，防止同一GID的其他Unicode别名借用该语义，
                    # 也防止新表命中/旧表None在不同修订间互相污染。
                    decimal_candidate = reviewed_decimals and char['c'] == ':'
                    key = ('corpus-semantic', glyph['xref'], glyph['name'], reviewed_brackets,
                           reviewed_decimals, decimal_candidate, reviewed_type1, reviewed_overlays,
                           micro_candidate, delta_candidate)
                    if key not in cache:
                        pen = RecordingPen()
                        outlines[glyph['name']].draw(pen)
                        signature = hashlib.sha256(repr(pen.value).encode()).hexdigest()
                        identity = (kind, units, signature)
                        semantic = CORPUS_REVIEWED_OUTLINES.get(identity)
                        if semantic is None and reviewed_brackets:
                            semantic = REVIEWED_BRACKET_OUTLINES.get(identity)
                        if semantic is None and decimal_candidate:
                            semantic = REVIEWED_DECIMAL_OUTLINES.get(identity)
                        if semantic is None and reviewed_type1:
                            semantic = REVIEWED_TYPE1_OUTLINES.get(identity)
                        if semantic is None and reviewed_overlays:
                            semantic = REVIEWED_OVERLAY_OUTLINES.get(identity)
                        if semantic is None and delta_candidate:
                            semantic = _REVIEWED_DELTA_OUTLINES.get(identity)
                        if (semantic is None and micro_candidate and glyph['glyph_id'] == 6 and glyph['name'] == 'm'
                                and identity == _CSIRO_MICRO_SIGN_OUTLINE):
                            _, _, _, program = page.parent.extract_font(glyph['xref'])
                            if hashlib.sha256(program).hexdigest() == _CSIRO_MICRO_SIGN_FONT:
                                semantic = 'µ'
                        cache[key] = semantic
                    semantic = cache[key]
                    if semantic and (semantic != '\u0301' or char['c'] == '\x01'):
                        char['native_text'], char['c'] = char['c'], semantic
                        overlaid_acute |= semantic == '\u0301'
            if overlaid_acute:
                _compose_overlaid_acute(line)
            if reviewed_spacing_accents and any(c['c'] in {'˘', '´'} for s in line['spans'] for c in s['chars']):
                _compose_spacing_accents(page, line, cache)
            if reviewed_inline_math:
                _restore_reviewed_inline_math(page, line, cache)
