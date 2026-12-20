"""源页保版计划：将逻辑阅读顺序与物理位置分离。

同一逻辑段落可以有任意多个跨页、跨栏或绕图的文本块。公式/引用以占位符
参加语序校验，但其原始 PDF 字符从不删除或重写。整张表格、图像、书目等
保护区域不进入翻译。自动识别是启发式，不能据此宣称任意 PDF 的语义完备。
计划仅作为自动阶段的可审计断点；源文本和坐标由原 PDF 重新核对。
"""
from __future__ import annotations

from .font_geometry import open_source_pdf, remove_review_annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path
from statistics import median

import pymupdf as fitz
from PIL import Image, ImageChops, ImageDraw

from .contracts import DATA_FIELD_RE, FORMULA_RE, URL_RE, segment_id, scientific_literal_spans
from .references import _reference_geometry
from .image_geometry import visible_image_regions
from .safe_text import writing_rectangles, fixed_text_rectangles, subtract_rectangles
from .font_geometry import line_ink, open_source_for_editing
from .quantities import find_quantities, standalone_units
from .source_word_boundaries import has_word_gap, protect_duration_subscripts, protect_greek_variable_subscripts, protect_subscript_labels, protect_terminal_unit, split_at_word_gaps, wrapped_binomial_tails
from .journals import JOURNAL_RULES_VERSION

CITATION = re.compile(r'\[\s*\d+(?:\s*[,;–−-]\s*\d+)*\s*\]|'
                      r'\(\s*refs?\.?\s*\d+(?:\s*[,;–−-]\s*\d+)*\s*\)|'
                      r'\((?!January\b|February\b|March\b|April\b|May\b|June\b|July\b|'
                      r'August\b|September\b|October\b|November\b|December\b)'
                      r"[A-Z][A-Za-z'’−–-]+(?:\s+(?:[A-Z][A-Za-z'’−–-]+|et|al\.?|and|&))*"
                      r',?\s+(?:18|19|20)\d{2}[a-z]?(?:[,;][^()]*)?\)')
# 拉丁扩展姓名仍是源引文，保留原字形而不猜测重音拼写或依赖中文字体。
LEGACY_CITATION = CITATION
CITATION = re.compile(CITATION.pattern.replace('[A-Z]', '[A-ZÀ-ÖØ-ÞĀ-ž]').replace('[A-Za-z', '[A-Za-zÀ-ÖØ-öø-ž'))
MATH_FONT = re.compile(r'math|mth|symbol|cmsy|cmmi|cmex|msam|msbm', re.I)
SCIENTIFIC_VERSION = re.compile(
    r'(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*[A-Z][A-Z0-9]*[-‐‑]\d+(?:\.\d+)*'
    r'(?:[-‐‑][A-Z][A-Za-z0-9]*)*(?![A-Za-z0-9_])'
)
# 图注编号后须有标点，或以大写词开启图注正文；正文中的“Figure 5
# displays”和“Figure 2a”不是图注。罗马数字表号同样构成独立标题，
# 防止连续的 Table III/IV/V 被合并为一个段落。无标点且小写开头的
# 非标准图注仍依靠视觉检测器分类，不能只凭正文中的图号引用推断。
LEGACY_CAPTION = re.compile(r'^(?:(?:Extended Data|Supplementary)\s+)?(?:Fig(?:ure)?\.?|Table)\s*\d', re.I)
CAPTION = re.compile(
    r'^(?i:(?:(?:Extended Data|Supplementary)\s+)?(?:Fig(?:ure)?\.?|Table))'
    r'\s*(?:\d+|[IVXLCDM]+)(?:\s*[.|:]|\s+(?=[A-Z]))')
APPENDIX_CAPTION = re.compile(CAPTION.pattern.replace(r'\d+|', r'[A-Z]?\d+|'))
METADATA = re.compile(r'^(?:Received:|Accepted:|Published online:|Check for updates$)', re.I)
NO_LINE_START = set('，。、；：？！）》」』】％‰,.;:!?%)]}')
NO_LINE_END = set('（《「『【([{')
# PDF /URI 可直接使用普通域名，如 www.example.org 或 data.example.org。
SCHEMELESS_HOST = re.compile(r'(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*(?=[:/?#]|$)', re.I)


def _citation_spans(text, revision):
    """返回作者与年份的锁定范围，第三项标明数据限定句需释放左括号。"""
    pattern = CITATION if revision else LEGACY_CITATION
    for match in pattern.finditer(text):
        citation = match.group()
        explanation = re.search(r';\s*i\.e\.(?=[,\s])', citation, re.I) if revision >= 3 else None
        # 这两类限定说明数据实际覆盖的变量，交由译文描述。
        qualifier = (re.search(r',\s+only\s+(?:precipitation|TXx)\s*(?=\)$)', citation, re.I)
                     if explanation is None and revision >= 5 else None)
        prose = explanation or qualifier
        if prose:
            yield match.start() + 1, match.start() + prose.start(), bool(qualifier)
        else:
            yield match.start(), match.end(), False


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(path: Path, value: dict) -> None:
    from .recovery import _save
    _save(path, value)


def _plain(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


def _numbered_appendix_title(text: str) -> bool:
    """附录编号、分隔符和题名须在同一短行内，正文中的附录引用不构成标题。"""
    return len(text.split()) <= 18 and bool(re.fullmatch(r'Appendix\s+[A-Z0-9]+[:.]\s+[A-Z].+', text))


def _rect_union(chars: list) -> list[float]:
    rect = fitz.Rect(chars[0]['bbox'])
    for char in chars[1:]:
        rect |= fitz.Rect(char['bbox'])
    return list(rect)


def _bold(span, *, paragraph=False):
    """出版社子集字体有时遗漏 PDF 粗体 flag，但保留明确的字重名称。"""
    suffix = r'(?:\+[A-Za-z0-9]+)?' if paragraph else ''
    return bool(span['flags'] & 16 or re.search(r'(?:[.-]B|Bold(?:Italic|Oblique)?)'+suffix+'$', span['font']))


# 断点版本 1 只接纳已核验的完整词。翻译合同的词表后续可以独立扩充。
_RUN_IN_HEADING_WORDS_V1 = frozenset({'SPECIFICATIONS'})


def _split_wrapped_run_in_heading(native):
    """把原生块起始的断词标题和同行正文拆开，保留各行的原文字框。"""
    lines = native.get('lines', [])
    if len(lines) < 2:
        return [native]
    first, continuation = lines[:2]
    if (tuple(first['dir']) != (1, 0) or tuple(continuation['dir']) != (1, 0)
            or len(first['spans']) != 1 or len(continuation['spans']) < 2):
        return [native]
    opening, = first['spans']
    ending, *body = continuation['spans']
    title = ''.join(c['c'] for c in opening['chars']).strip()
    suffix = ''.join(c['c'] for c in ending['chars']).strip()
    prose = ''.join(c['c'] for c in body[0]['chars'])
    left = re.fullmatch(r'(?:[A-Z]+\s+){2,}([A-Z]{3,})-', title)
    right = re.fullmatch(r'([A-Z]{3,})\.', suffix)
    if (not left or not right or left[1] + right[1] not in _RUN_IN_HEADING_WORDS_V1
            or not re.match(r'^\s+[A-Z][a-z]+\s', prose)):
        return [native]
    size = opening['size']
    if (not _bold(opening, paragraph=True) or not _bold(ending, paragraph=True)
            or _bold(body[0], paragraph=True) or opening['font'] != ending['font']
            or abs(size - ending['size']) >= .1 or abs(size - body[0]['size']) >= .25
            or abs(ending['origin'][0] - opening['origin'][0]) >= .25 * size
            or not .8 * size <= ending['origin'][1] - opening['origin'][1] <= 1.6 * size
            or abs(ending['origin'][1] - body[0]['origin'][1]) >= .1
            or not -.05 * size <= body[0]['bbox'][0] - ending['bbox'][2] < .5 * size):
        return [native]
    # 第一行原生短横留在字形记录中。词表只校验标题续词是否成立；
    # 缩写、运算符和其他未明确断词的词没有这项证据，继续走原路径。
    title_lines = [{**first, '_heading_wrap': True},
                   {**continuation, 'spans': [ending], 'bbox': list(ending['bbox']),
                    '_heading_wrap': True}]
    body_box = fitz.Rect(body[0]['bbox'])
    for span in body[1:]:
        body_box |= fitz.Rect(span['bbox'])
    body_lines = [{**continuation, 'spans': body, 'bbox': list(body_box)}, *lines[2:]]
    body_bounds = fitz.Rect(body_box)
    for line in lines[2:]:
        body_bounds |= fitz.Rect(line['bbox'])
    return [{**native, 'lines': title_lines, 'bbox': list(fitz.Rect(first['bbox']) | fitz.Rect(ending['bbox']))},
            {**native, 'lines': body_lines, 'bbox': list(body_bounds)}]


def _superscript(span, line, *, paragraph=False):
    """段落模式用字号及基线复核上标flag，避免低位下标使整行正文被误标。

    PyMuPDF在同一行先读到公式下标时，可把其后正常基线的正文标为上标。
    以该行常规字号字符的多数基线作参照；真正小字号或抬高基线仍保护。
    旧引擎保持原flag解释，避免更改已有保护计划。
    """
    if not span['flags'] & 1 or not paragraph:
        return bool(span['flags'] & 1)
    if any(abs(s['size']-span['size']) < .05*span['size']
           and abs(s['origin'][1]-span['origin'][1]) < .1*span['size']
           and any(c.get('_stack_base') for c in s['chars']) for s in line['spans']):
        return False
    chars = [(s['size'], c['origin'][1]) for s in line['spans']
             for c in s['chars'] if not c['c'].isspace()]
    # Springer PDF 可把纯空格单独标成上标；没有可见字时不能估计基线。
    if not chars:
        return bool(span['flags'] & 1)
    size = median(c[0] for c in chars)
    baseline = median(c[1] for c in chars if c[0] >= .95*size)
    return span['size'] < .95*size or span['origin'][1] < baseline-.2*size


def _join_stacked_scripts(previous, following, *, compound=False, qualified_upper=False,
                          primed_duration=False, relative_duration=False, indexed_labels=False):
    """同一变量的上、下标可在两个原生行中从同一 x 起笔，后一个行还可带正文。

    以基字的真实基线和字号判断：上下两组小字一高一低，且都紧贴该基字右侧。
    仅标记变量及两组脚本的原字形。正文标点、下一个变量和后续正常字号文字分别处理。
    """
    if (not previous or tuple(previous['dir']) != (1, 0) or tuple(following['dir']) != (1, 0)
            or len(previous['spans']) < 2):
        return False
    upper, lower = previous['spans'][-1], following['spans'][0]

    def label(span):
        return [c for c in span['chars'] if not c['c'].isspace()]

    top, bottom = label(upper), label(lower)
    # 同一小字号上标中的时段或情景标签可用逗号分隔（如 v, fut）。
    # 只接受两侧均为字母的内部分隔符，仍由下方的双基线和基字位置确认归属。
    qualifiers = False
    if qualified_upper:
        left, _, right = ''.join(c['c'] for c in upper['chars']).partition(',')
        qualifiers = left.strip().isalpha() and right.strip().isalpha()
    # 异常变量的撇号与时段下标可从同一 x 起笔，如 P′ 的 90 d。
    # 只接受单个原生撇号及完整的小字号时段标签；普通正文里的 90 d
    # 没有同一基字、上下两条基线及横向重合，仍由正文排版。
    duration = primed_duration and re.fullmatch(
        r'\d+\s*(?:s|min|h|d)', ''.join(c['c'] for c in lower['chars']).strip())
    prime = duration and len(top) == 1 and top[0]['c'] == '′'
    # 行内变量的下标可为同一数学 span 中的索引序列，如 j,t,n 或 J,n。
    # 小字号下标与短上标同字号、同起笔 x，逗号仅在两个索引之间。
    # 恢复常规基线的标点和正文（如「, i.e.」）仍单独排字。
    top_text = ''.join(c['c'] for c in top)
    indexed = (indexed_labels and bool(top and bottom)
               and (lower.get('flags', 0) & 2 or re.match(r'^MT(?:MI|SY)', lower['font']))
               and re.fullmatch(r'[A-Za-z](?:,[A-Za-z]){0,2}', ''.join(c['c'] for c in lower['chars']).strip())
               and (top_text == '′' or re.fullmatch(r'[A-Za-z]{1,3}', top_text))
               and abs(upper['size'] - lower['size']) <= .05*upper['size']
               and abs(top[0]['origin'][0] - bottom[0]['origin'][0]) <= .1*upper['size'])
    script_chars = bottom if qualifiers or prime else top + bottom
    if indexed:
        script_chars = ([] if top_text == '′' else top) + [c for c in bottom if c['c'] != ',']
    if not top or not bottom or any(c.get('_filled_fraction') for c in top + bottom) or not all(
            c['c'].isalnum() or compound and c['c'] in '+−-' for c in script_chars):
        return False
    spans = previous['spans']
    start = len(spans) - 1
    if compound:
        # t−Ta 可因出版社切换数学字体分成三个 span。沿上标基线向左收集
        # 连续的字母与运算符，直到基字的字号/基线；原始字符和位置均保留。
        while start:
            other = spans[start-1]
            letters = label(other)
            if (not letters or abs(other['size'] - upper['size']) > .05*upper['size']
                    or abs(letters[-1]['origin'][1] - top[0]['origin'][1]) > .1*upper['size']
                    or not -.2*upper['size'] <= top[0]['origin'][0]-letters[-1]['bbox'][2] <= .35*upper['size']
                    or not all(c['c'].isalnum() or c['c'] in '+−-' for c in letters)):
                break
            top = letters + top
            start -= 1
    base_attachment_x = top[0]['origin'][0]
    # 相对异常 f′ 的 rel 上标与时段下标纵向对齐，左侧另一个字体的
    # 原生撇号贴近基字。分开核对两处水平距离，保留各字形自己的原始基线。
    if ((relative_duration and duration and top_text == 'rel' or indexed and top_text.isalpha())
            and start == len(spans)-1 and start > 0
            and abs(top[0]['origin'][0] - bottom[0]['origin'][0]) <= .1*upper['size']):
        preceding = spans[start-1]
        marks = label(preceding)
        if (len(marks) == 1 and marks[0]['c'] == '′'
                and abs(preceding['size'] - upper['size']) <= .05*upper['size']
                and abs(marks[0]['origin'][1] - top[0]['origin'][1]) < .2*upper['size']
                and -.15*upper['size'] <= top[0]['origin'][0] - marks[0]['bbox'][2] <= .2*upper['size']):
            start -= 1
            base_attachment_x = marks[0]['origin'][0]
    if abs(top[0]['origin'][0] - bottom[0]['origin'][0]) > .4 * upper['size']:
        return False
    base_index = next((i for i in range(start-1, -1, -1) if label(spans[i])), None)
    if base_index is None:
        return False
    base = spans[base_index]
    last = label(base)[-1]
    size = base['size']
    if (not last['c'].isalnum() or max(upper['size'],lower['size']) >= .85*size
            or not -.25*size <= base_attachment_x-last['bbox'][2] <= .4*size
            or not .08*size < last['origin'][1]-top[0]['origin'][1] < .8*size
            or not .08*size < bottom[0]['origin'][1]-last['origin'][1] < .8*size):
        return False
    if compound:
        # 用已证实的基字恢复所在行的常规字号与基线。数学字数占多数时，
        # 行中位数会落在低位下标上，误把 and 等同基线正文当作上标。
        last['_stack_base'] = True
    # 真实基字可能是 EVI 等多字母标识符。只追溯同一连续词尾，不冻结相邻正文。
    word = re.search(r'[^\W_]+\s*$', ''.join(c['c'] for c in base['chars']))
    lower_spans = [lower]
    if compound:
        # 下标也可能以另一数学字体绘制减号（cur−Tr、cur−α）。在字号、
        # 基线及左右位置都连续时延伸到最后一个脚本字形，遇正文即停。
        for other in following['spans'][1:]:
            letters = label(other)
            if (not letters or abs(other['size']-lower['size']) > .05*lower['size']
                    or abs(letters[0]['origin'][1]-bottom[-1]['origin'][1]) > .1*lower['size']
                    or not -.2*lower['size'] <= letters[0]['origin'][0]-bottom[-1]['bbox'][2] <= .35*lower['size']
                    or not all(c['c'].isalnum() or c['c'] in '+−-' for c in letters)):
                break
            bottom = letters
            lower_spans.append(other)
    glyphs = base['chars'][word.start():] + [
        c for span in [*spans[base_index+1:], *lower_spans] for c in span['chars']]
    for char in glyphs:
        char['_plain_math'] = True
        if compound:
            char['_stack_script'] = True
    return True


def _join_scripted_prose_blocks(blocks, protected):
    """按基字、抬高的字母及其后同基线正文接回被拆开的原生行。"""
    merged = []
    for block in blocks:
        previous = merged[-1] if merged else {}
        left_lines, right_lines = previous.get('lines'), block.get('lines')
        if (not left_lines or not right_lines
                or '_definition_row' in previous or '_definition_row' in block):
            merged.append(block)
            continue
        left, right = left_lines[-1], right_lines[0]
        if (tuple(left['dir']) != (1, 0) or tuple(right['dir']) != (1, 0)
                or left.get('_heading_wrap') or right.get('_heading_wrap')
                or len(left['spans']) < 2 or len(right['spans']) < 2):
            merged.append(block)
            continue
        prose, base = left['spans'][-2:]
        script, continuation = right['spans'][:2]
        size, baseline = prose['size'], prose['origin'][1]
        before, after = (''.join(c['c'] for c in s['chars']) for s in (prose, continuation))
        bounds = fitz.Rect(left['bbox']) | fitz.Rect(right['bbox'])
        # 同一原文字体、字距、字号及普通字基线均须吻合。分开的列、表格、
        # 数字引文或小字号标签不具有这组证据。
        if (not re.search(r'[A-Za-z]{3,}', before) or not re.match(r'^\s+[A-Za-z]{2,}\b', after)
                or prose['font'] != continuation['font']
                or any(s['flags'] & 2 or _bold(s, paragraph=True) for s in (prose, continuation))
                or not all(s['flags'] & 2 and len(s['chars']) == 1 and re.fullmatch(
                    r'[A-Za-z]', s['chars'][0]['c']) for s in (base, script))
                or not .45 * size <= script['size'] <= .8 * size
                or not .18 * size <= baseline - script['origin'][1] <= .65 * size
                or any(abs(s['size'] - size) > .025 * size or abs(s['origin'][1] - baseline) > .05 * size
                       for s in (base, continuation))
                or any(abs(b['bbox'][0] - a['bbox'][2]) > .08 * size
                       for a, b in ((base, script), (script, continuation)))
                or any(bounds.intersects(r['rect']) for r in protected)):
            merged.append(block)
            continue
        # 只重接自然读序，不改变任何源字形。后续 _parts 将基字和上标
        # 一起绑定为原生锚点，原有自然段规则继续识别下一段。
        line = {**left, 'bbox': list(bounds), 'spans': left['spans'] + right['spans']}
        merged[-1] = {**previous, 'bbox': list(fitz.Rect(previous['bbox']) | fitz.Rect(block['bbox'])),
                      'lines': [*left_lines[:-1], line, *right_lines[1:]], '_scripted_prose': True}
    return merged


def _protect_signed_scripts(chars, text):
    """没有叠置另一层时也须保留完整的带符号脚本，例如函数 f 的下标 t−Ta。"""
    for token in re.finditer(r'[^\W_]+(?:[+−-][^\W_]+)+', text):
        # 基字与脚本之间通常没有 PDF 空格，须用字号和基线分开。只接受在
        # 同一偏移基线、左右连续的一整组带符号小字，普通复合词不符合此条件。
        start, end = token.span()
        letters = chars[start:end]
        small = letters[-1]
        cut = len(letters)-1
        while cut:
            left, right = letters[cut-1], letters[cut]
            if (abs(left['size']-small['size']) > .05*small['size']
                    or abs(left['origin'][1]-small['origin'][1]) > .1*small['size']
                    or not -.2*small['size'] <= right['origin'][0]-left['bbox'][2] <= .35*small['size']):
                break
            cut -= 1
        if not cut or not re.fullmatch(r'[^\W_]+(?:[+−-][^\W_]+)+', text[start+cut:end]):
            continue
        base, first = letters[cut-1], letters[cut]
        if (not base['c'].isalnum() or small['size'] >= .85*base['size']
                or not .08*base['size'] < abs(base['origin'][1]-first['origin'][1]) < .8*base['size']
                or not -.25*base['size'] <= first['origin'][0]-base['bbox'][2] <= .4*base['size']):
            continue
        left = cut-1
        while (left and letters[left-1]['c'].isalnum()
               and abs(letters[left-1]['size']-base['size']) < .05*base['size']
               and abs(letters[left-1]['origin'][1]-base['origin'][1]) < .1*base['size']
               and -.2*base['size'] <= letters[left]['origin'][0]-letters[left-1]['bbox'][2] <= .25*base['size']):
            left -= 1
        for char in letters[left:]:
            char['fixed'] = char['_stack_script'] = True


def _schemeless_url_glyphs(block, links):
    """核对 PDF 明示的无协议网址，以完整拼写及逐字热区恢复跨行链接。"""
    targets = {}
    for link in links:
        if uri := link.get('schemeless_uri'):
            targets.setdefault(uri, []).append(fitz.Rect(link['from']))
    if not targets:
        return {}
    # 连字的一个物理字形可以对应 URI 的两个字符。仅在比对地址时展开
    # 拉丁排印连字；字体、原坐标、字形以及 PDF 动作值仍取自原件。
    letters = [(letter, char) for line in block['lines'] for span in line['spans']
               for char in span['chars'] for letter in _url_letters(char['c'])]
    text = ''.join(letter for letter, _ in letters)
    marked = {}
    for uri, rects in targets.items():
        for match in re.finditer(re.escape(uri), text):
            evidence = {}
            for _, char in letters[match.start():match.end()]:
                box = fitz.Rect(char['bbox'])
                center = (box.tl + box.br) * .5
                covers = [rect for rect in rects if center in rect]
                if len(covers) != 1:
                    break
                evidence[id(char)] = (uri, tuple(covers[0]))
            else:
                marked.update(evidence)
    return marked


def _url_letters(value):
    return re.sub(r'[\ufb00-\ufb06]', lambda m: unicodedata.normalize('NFKD', m[0]), value)


def _explanatory_closers(text, chars):
    """已配对的解释性括号可随译文移动；括号内的原生下标仍独立重放。"""
    closers = set()
    for match in re.finditer(r'\(\s*(?:i\.e\.|e\.g\.),?\s+(?P<prose>[^()]+?)\s+'
                             r'(?P<formula>(?:[A-Z][a-z]?\d*)+\d)\)', text):
        closing = match.end() - 1
        if chars[match.start()]['fixed'] or chars[closing]['fixed']:
            continue
        # 必须有可译的普通词、已固定的化学式和真实低位数字。跨行不猜，
        # 保留已有引文、链接、数学函数和单独用括号括起的公式。
        if not any(not any(c['fixed'] for c in chars[m.start():m.end()])
                   for m in re.compile(r'[A-Za-z]{3,}').finditer(text, *match.span('prose'))):
            continue
        start, end = match.span('formula')
        formula = chars[start:end]
        if not all(c['fixed'] and not c['url_evidence'] for c in formula):
            continue
        base = formula[0]
        if (abs(chars[closing]['size'] - base['size']) < .02
                and abs(chars[closing]['origin'][1] - base['origin'][1]) < .08 * base['size']
                and any(c['c'].isdigit() and c['size'] < .85 * base['size']
                        and c['origin'][1] > base['origin'][1] + .08 * base['size'] for c in formula)):
            closers.add(closing)
    return closers


def _parts(block: dict, page_number: int, links: list, *, paragraph=False, greek_variants=True, extended_citations=True, italic_words=False, short_prose=False, ligature_prose=False, binomial_tails=False, script_geometry=False, scientific_identifiers=False, inline_fragments=False) -> list[dict]:
    """按字符坐标分开普通文字和固定锚点，不用白块覆盖公式/引用。

    上标、数学字体及明确引文模式保持原对象。普通斜体不能一律当公式，
    否则会把物种名或强调正文误排除；独立数学区域另外由自动检测保护。
    """
    url_glyphs = _schemeless_url_glyphs(block, links)
    if paragraph and script_geometry >= 2:
        # 正体文字等式也有数学含义，例如 Risk = Hazard × Vulnerability ×
        # Exposure，且可跨视觉行。只识别由明确操作数/运算符组成的等式；
        # 在源字符上做标记，按原物理行保留字形，不让模型重写字体或符号。
        flat = []
        for source_line in block.get('lines', []):
            flat.extend(c for s in source_line['spans'] for c in s['chars'])
            flat.append({'c': '\n'})
        value = ''.join(c['c'] for c in flat)
        operand = r'(?:[A-Za-zα-ωΑ-Ω][A-Za-zα-ωΑ-Ω0-9]*|\d+(?:\.\d+)?)'
        operator = r'\s*[+−*/×÷-]\s*'
        parenthesized = r'\(\s*' + operand + r'(?:' + operator + operand + r')+\s*\)'
        atom = r'(?:' + parenthesized + '|' + operand + ')'
        side = atom + r'(?:' + operator + atom + r')*'
        for equation in re.finditer(r'(?<![\w])' + side + r'\s*=\s*' + side, value):
            if re.search(r'[+−*/×÷-]', equation.group()):
                for char in flat[equation.start():equation.end()]:
                    char['_plain_math'] = True
    result = []
    # 全行斜体自然语言（常见小节标题）中的短词不是变量。变量混排、
    # 数学字体、真实上下标和希腊字母仍走原保护规则。
    # 只在词元识别中隔开经几何确认的词界；整行仍属于同一正文块，
    # 避免把行尾变量误分成独立公式。逐字擦除和重绘继续使用真实源字形。
    lines = block.get('lines', [])
    botanical_text = wrapped_binomial_tails(lines) if paragraph and binomial_tails else set()
    if paragraph and script_geometry >= 5:
        lines = [piece for line in lines for piece in split_at_word_gaps(line)]
    for line in lines:
        chars = []
        for span in line['spans']:
            superscript = _superscript(span, line, paragraph=paragraph)
            math_font = MATH_FONT.search(span['font']) or paragraph and re.match(r'^MT(?:MI|SY|EX)', span['font'])
            for char in span['chars']:
                # 出版社数学字体可能将括号映射到控制码，普通中文字体
                # 无法重建其字形；保留源字形，不能把控制码当正文传给模型。
                # 普通正文 U+00AD 是可选断词符，须随正文删除而非重放为
                # 公式锚点；chars 仍完整保存原字符/坐标，旧模式保持原行为。
                # 预制 Unicode 上下标（如 ⁵）可与正文同字号、同基线且无
                # 上标 flag；其位置已包含在源字体轮廓中。新修订直接保留
                # 这些明确脚本字符，再由后面的量值规则保护完整的幂/单位。
                # 不能把它们交给中文字体重造，也不把它们归一化成普通数字。
                unicode_script = (paragraph and script_geometry >= 3 and
                    char['c'] in '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎')
                chars.append({**char, 'url_evidence': url_glyphs.get(id(char)),
                              'fixed': bool(superscript or math_font or unicode_script or char.get('_plain_math')
                                                  or 'native_text' in char or (not char['c'].isprintable()
                                                      and not (paragraph and char['c'] == '\u00ad'))),
                              'size': span['size'], 'italic': bool(span['flags'] & 2 or
                                  re.search(r'(?:[.-]I|Italic|Oblique)$', span['font']) or
                                  ligature_prose and re.fullmatch(r'[\ufb00-\ufb06]', char['c'])
                                  and span['font'].endswith('.I+fb')),
                              'bold': _bold(span, paragraph=paragraph),
                              'superscript': superscript})
        if not chars:
            continue
        text = ''.join(c['c'] for c in chars)
        if block.get('_scripted_prose'):
            # 已核证的变量说明段中，增量号会与普通正体拼在同一跨度；
            # 单个粗体大写字又可能是原数学矢量。只保留紧贴斜体的运算
            # 符及紧随定义谓词的矢量，不把自然语言一并设为固定字形。
            for match in re.finditer(r'(?<![A-Za-z])[∆∇][A-Za-z](?![A-Za-z])', text):
                operator, variable = chars[match.start():match.end()]
                if variable['italic'] and abs(variable['bbox'][0] - operator['bbox'][2]) <= .08 * variable['size']:
                    operator['fixed'] = variable['fixed'] = True
            for match in re.finditer(r'(?<![A-Za-z])([A-Z])\s+(?:is|are)\b', text):
                variable = chars[match.start()]
                if variable['bold'] and not variable['superscript']:
                    variable['fixed'] = True
        if script_geometry >= 5:
            _protect_signed_scripts(chars, text)
        # 行内变量未必使用数学字体：真实论文的 β 带帽、R_n、T_d 分布在
        # 普通斜体和小字号下标中。按完整变量词元保护基字及上下标，避免
        # 只留下原帽号、却用中文字体重写 β。普通斜体物种名/强调词不适用。
        normal_size = median(c['size'] for c in chars)
        # 斜体 CFF 的连字可能来自独立 .I+fb 子集，且 flags 不带斜体。
        # 展开连字仅用于判断整行是否为自然语言；字形坐标及锚点依据不变。
        prose_text = text
        if ligature_prose:
            prose_text = re.sub(r'[\ufb00-\ufb06]', lambda match: unicodedata.normalize('NFKD', match[0]), text)
        words = re.findall(r'[A-Za-z]+', prose_text)
        italic_prose = (paragraph and sum(len(w) > 3 for w in words) >= 2 and
                        all(c['italic'] for c in chars if c['c'].isalpha()))
        # ϕ/ϑ/ϖ 等数学变体不在 α–ω 范围内；原字形保护不能依赖中文字体覆盖。
        # 旧计划按记录的符号规则复核，新提取显式记录修订号，避免暗改缓存身份。
        greek = 'α-ωΑ-Ω' + ('ϐϑϒϕϖϰϱϲϴϵ϶' if greek_variants and paragraph else '')
        # 普通斜体连接词/拉丁缩写不构成数学变量。只豁免明确词元；
        # 数学字体、原生符号、希腊字母与真实上下标仍保留原字形。
        prose_spans = [m.span() for m in re.finditer(r'\b(?:i\.e\.|e\.g\.)', text)] if italic_words else []
        # 已由坐标确认的完整上下标组独立于相邻正文。保持索引长度，把这组
        # 字形遮出词元匹配，避免没有空格的 Totand 把正文 and 也冻结起来。
        token_text = (''.join(' ' if c.get('_stack_script') or c.get('_filled_fraction') else c['c'] for c in chars)
                      if script_geometry >= 5 else text)
        for token in re.finditer(r'(?<![A-Za-z])[A-Za-z'+greek+'][A-Za-z'+greek+'0-9∧]*', token_text):
            run = chars[token.start():token.end()]
            prose_word = italic_words and (token.group().lower() in {'the', 'and', 'or', 'for'} or
                                            short_prose and token.group() in {'to', 'as'} or
                                            botanical_text and all(tuple(c['origin']) in botanical_text for c in run) or
                                            any(a <= token.start() and token.end() <= b for a,b in prose_spans))
            variable = (bool(re.search('['+greek+']', token.group())) or
                        (paragraph and all(c['italic'] for c in run) and
                         min(c['size'] for c in run) < .85*max(c['size'] for c in run)) or
                        (not italic_prose and not prose_word and len(token.group()) <= 3 and (run[0]['italic'] or
                         run[0]['fixed'] and any(c['italic'] for c in run)) and
                         not (len(token.group()) > 1 and re.fullmatch(r'-\s*', text[token.end():]))) or
                        (token.group().isupper() and len(token.group()) <= 6 and
                         all(c['size'] < .95 * normal_size for c in run)))
            if variable:
                for char in run:
                    char['fixed'] = True
        # 带幂的单位可能横跨普通字体与数学上标。已有单位解析器提供明确
        # 量值/复合单位边界；只要其中有数学字形，就整体保留，不能只留 -2
        # 却重写 m。普通正文里的无数学标记量值仍由翻译内容合同校验。
        linked_citation_words = []
        if paragraph and script_geometry:
            # Copernicus 正体 PEI₃₀、二进制 0001₂ 可没有任何上下标 flag。
            # 同一紧邻词元内同时存在常规字符和缩小且偏离基线的字符才
            # 保护整个词元；不能只重放下标而重排它的基字，也不靠数字值猜。
            for token in re.finditer(r'[A-Za-z0-9α-ωΑ-Ω]+', token_text):
                run = chars[token.start():token.end()]
                largest = max(c['size'] for c in run)
                bases = [c for c in run if c['size'] >= .95*largest]
                baseline = median(c['origin'][1] for c in bases)
                # 正体长词末尾的抬高数字是独立引文，不是该词的数学
                # 上标。例如 anomalies14、regions19–21 若整体固定，
                # 普通英文词就永远不能翻译。必须同时有长纯字母词、
                # 普通正文基字及已识别的小字号抬高数字三类证据。
                # PEI₃₀ 的低位脚本、斜体/短变量、非数字脚本仍按原规则。
                # 旧计划保持原提取，避免改变已经记录的锚点和缓存身份。
                citation = re.fullmatch(r'([A-Za-z]+)([0-9]+)', token.group()) if script_geometry >= 3 else None
                if citation:
                    start = token.start()
                    # ﬁres50 会被原数学词元正则拆成 ﬁ + res50；只把紧邻
                    # 的拉丁排印连字及字母补作正文词证据，不扩大数学词元。
                    # NFKD 仅用于计算该词的字母数，不改写任何源字符。
                    while start and re.fullmatch(r'[A-Za-zﬀ-ﬆ]', chars[start-1]['c']):
                        start -= 1
                    prose = chars[start:token.start()+len(citation[1])]
                    numbers = run[len(citation[1]):]
                    word = ''.join(c['c'] for c in prose)
                    if (len(unicodedata.normalize('NFKD', word)) >= 4 and any(c.islower() for c in word)
                            and all(not c['fixed'] and not c['italic'] and c['size'] >= .95*largest
                            and abs(c['origin'][1]-baseline) < .2*largest for c in prose)
                            and all(c['superscript'] and c['size'] < .85*largest
                                    and c['origin'][1] < baseline-.08*largest for c in numbers)):
                        # events38 还可能被单位解析器读成 event 的38次幂。
                        # 仅在数字落入同号的明确内部书目链接 bm_CR38 时，
                        # 引文证据才优先于单位猜测；无链接的真实 seconds²
                        # 等单位幂仍走原量值保护。普通外链/图号链接不适用。
                        number = ''.join(c['c'] for c in numbers)
                        if any(link.get('nameddest') == 'bm_CR'+number
                               and link.get('page', -1) >= 0
                               and all(fitz.Point((c['bbox'][0]+c['bbox'][2])/2,
                                                  (c['bbox'][1]+c['bbox'][3])/2)
                                       in fitz.Rect(link['from']) for c in numbers)
                               for link in links):
                            linked_citation_words.append((start, token.start()+len(citation[1])))
                        continue
                # 出版社可能完全省略变量与谓词间的空格，如 V 的 wheat
                # 上标、i 下标紧接正体 denotes。不能因同一字符串含上下标
                # 就把普通谓词也锁进公式；仅在明确的 denotes 词尾、脚本
                # 后恢复常规字号/基线且转回非数学正体时截断变量词元。
                # 这里不猜测任意长后缀：未知变量名、正体数学字体或缺乏
                # 脚本几何证据仍按原规则保护。旧计划关闭该修订逐字重放。
                suffix = re.search(r'denotes$', token.group()) if inline_fragments else None
                if suffix and suffix.start() and (token.end() == len(chars) or chars[token.end()]['c'].isspace()):
                    prefix, prose = run[:suffix.start()], run[suffix.start():]
                    if (prefix[-1]['size'] < .85*largest and
                            abs(prefix[-1]['origin'][1]-baseline) > .08*largest and
                            any(c['italic'] and c['size'] >= .95*largest for c in prefix) and
                            all(not c['italic'] and not c['fixed'] and c['size'] >= .95*largest
                                and abs(c['origin'][1]-baseline) < .2*largest for c in prose)):
                        run = prefix
                if any(c['size'] < .85*largest and abs(c['origin'][1]-baseline) > .08*largest
                       for c in run):
                    for char in run:
                        char['fixed'] = True
        quantities = [(q.start, q.end) for q in find_quantities(text)]
        quantities += [(a, b) for a, b, _ in standalone_units(text)]
        for start, end in quantities:
            if any(start < b and end > a for a, b in linked_citation_words):
                continue
            if any(c['fixed'] for c in chars[start:end]):
                for char in chars[start:end]:
                    char['fixed'] = True
        # 坐标和科学计数法必须完整保护，不能把度/负号/指数拆散后
        # 让模型把余下数字当作普通整数。单位文字可翻译，数值不换算。
        if paragraph:
            literals = [r'[<>≤≥]?\s*[−-]\d+(?:\.\d+)?', r'[<>≤≥]\s*\d+(?:\.\d+)?', r'\d{1,3}°\d{1,2}′(?:[–−-]\d{1,3}°\d{1,2}′)?[EWNS]?',
                        r'[+−-]?(?:\d+(?:\.\d+)?\s*×\s*)?10[−-]\d+']
            for pattern in literals:
                for match in re.finditer(pattern, text):
                    for char in chars[match.start():match.end()]:
                        char['fixed'] = True
            if scientific_identifiers:
                # ERA-5、MERRA-2、SSP5-8.5 中的连字符是名称的一部分。
                # 仅匹配同行紧连、至少含两个大写字母的版本名称，把完整
                # 词元作为一个锚点；普通负数、变量和数值范围仍沿用上面的规则。
                for match in SCIENTIFIC_VERSION.finditer(text):
                    for char in chars[match.start():match.end()]:
                        char['fixed'] = True
        citations = list(_citation_spans(text, extended_citations))
        citation_openers = {start - 1 for start, _, qualified in citations if qualified}
        ranges = ([(start, end) for start, end, _ in citations]
                  + [m.span() for m in URL_RE.finditer(text)] + scientific_literal_spans(text))
        # 实测 (r: 0.79–0.99; p < 0.01) 曾只保留斜体 r/p，数字和
        # 运算符却被重新排字。括号内完全由短变量、数字和数学分隔符构成
        # 且含关系运算符时，保护整个表达式。含自然语言说明的括号不适用。
        for expression in re.finditer(r'\([^()]+\)', text):
            inside = expression.group()[1:-1]
            if (re.search(r'[=<>≤≥]', inside) and
                    re.fullmatch(r'[A-Za-zα-ωΑ-Ω0-9\s.,;:+*/=<>≤≥−–%±^-]+', inside) and
                    all(len(word) <= 3 for word in re.findall(r'[A-Za-z]+', inside))):
                ranges.append(expression.span())
        for start, end in ranges:
            for char in chars[start:end]:
                char['fixed'] = True
        # F1,180544 = 11887、p < 0.001 等统计量可跨普通字、斜体和
        # 小字号下标。已有变量证据时保护整条数值关系；否则把下标数字
        # 作为正文字号重排既改变公式排印，又会制造并不存在的空间不足。
        relation = r'(?<![A-Za-z])[A-Za-zα-ωΑ-Ω][A-Za-zα-ωΑ-Ω0-9]*(?:,\d+)*\s*[=<>≤≥]\s*[+−-]?\d+(?:[.,]\d+)*(?:[eE][+−-]?\d+)?'
        for expression in re.finditer(relation, text):
            if chars[expression.start()]['fixed'] or (paragraph and any(
                    'native_text' in c for c in chars[expression.start():expression.end()]) and
                    re.match(r'[A-Z][A-Z0-9]*\s*[=<>≤≥]', expression.group())):
                for char in chars[expression.start():expression.end()]:
                    char['fixed'] = True
        # 标准数学函数名可能用普通正体；仅在紧随已识别数学变量或
        # 数学括号时保护，正文中讨论“log”等单词仍交给翻译器。
        # 用 ASCII 单词边界；数学字体把括号映射为 ð/Þ 时，Unicode
        # 的 \b 会错误地把 SDð 当成同一个单词，漏掉整个函数。
        for function in re.finditer(r'(?<![A-Za-z])(?:exp|log|ln|sin|cos|tan|SD)(?![A-Za-z])', text):
            right = function.end()
            while right < len(chars) and (chars[right]['c'].isspace() or chars[right]['c'] in '('):
                right += 1
            if right < len(chars) and chars[right]['fixed']:
                for char in chars[function.start():function.end()]:
                    char['fixed'] = True
        # 上下标常被提取成独立字形；两侧均已有数学锚点的运算符也是
        # 表达式的一部分，不能把加号等当成需要翻译的极窄正文片段。
        operators = r'[+−=<>≤≥×÷±*/′’][0-9.\s+−=<>≤≥×÷±*/′’]*' if paragraph else r'[+−=<>≤≥×÷±*/][0-9.\s+−=<>≤≥×÷±*/]*'
        for operator in re.finditer(operators, text):
            left, right = operator.start() - 1, operator.end()
            while left >= 0 and chars[left]['c'].isspace():
                left -= 1
            while right < len(chars) and chars[right]['c'].isspace():
                right += 1
            # 变量下标中的 + 1 即使后面接正文，也属于公式；要求整个
            # 非空白运算片段都使用小于正文的字号，不能吞掉正文数值。
            subscript = all(c['size'] < .95 * normal_size
                            for c in chars[operator.start():operator.end()] if not c['c'].isspace())
            if left >= 0 and chars[left]['fixed'] and (
                    right < len(chars) and chars[right]['fixed'] or subscript):
                for char in chars[operator.start():operator.end()]:
                    char['fixed'] = True
        if script_geometry >= 6 and line.get('_before_word_gap'):
            protect_terminal_unit(chars)
        for link in links:
            # 引用框轻微碰到正文词尾时用字符中心归属；但“可点击”本身
            # 也不等于引用。出版社的宽链接框曾覆盖版权说明、附加信息等
            # 正文，因此只保护明确编号或与目标 URI 相符的可见网址片段。
            inside = [c for c in chars if fitz.Point((c['bbox'][0] + c['bbox'][2]) / 2,
                                                    (c['bbox'][1] + c['bbox'][3]) / 2) in fitz.Rect(link['from'])]
            label = ''.join(c['c'] for c in inside).strip(' ()[],.;')
            number = re.fullmatch(r'(?:Fig(?:ure)?\.?\s*)?\d+[a-z]?(?:\s*[,;–−-]\s*(?:\d+[a-z]?|[a-z]))*', label)
            address = ''.join(c['c'] for c in inside if not c['superscript']).strip(' ()[],.;')
            compact_address = re.sub(r'\s+', '', address)
            uri = str(link.get('uri', ''))
            url = compact_address.startswith(('https://', 'http://', 'www.')) or (
                bool(re.search(r'[./?#]', compact_address)) and compact_address in uri) or (
                bool(compact_address) and not re.search(r'\s', address) and uri.endswith(compact_address))
            if number or url:
                for char in inside:
                    char['fixed'] = True
        # 紧贴固定公式/网址的原括号也属于该引用表达式，不能只保留里面
        # 的字符，却把原本约 3 pt 的右括号区域交给一个全角中文字形。
        # URL 跨栏尾段可仅剩 mary 等纯字母，由目标 URI 尾段匹配识别。
        if paragraph and script_geometry >= 10 and block.get('_role', 'body') in {'body', 'caption'}:
            # 在已有括号归属判定前补下标，(P₉₀d) 与 f₉₀d(C) 随后各成一个完整锚点。
            protect_duration_subscripts(chars, text)
        prose_closers = _explanatory_closers(text, chars) if paragraph and inline_fragments >= 3 else ()
        for index, char in enumerate(chars):
            direction = 1 if char['c'] == '(' else -1 if char['c'] == ')' else 0
            # 数据限定句的括号由译文统一处理，不能因紧贴作者姓名而锁定左括号。
            if not direction or index in prose_closers or index in citation_openers:
                continue
            neighbor = index + direction
            while 0 <= neighbor < len(chars) and chars[neighbor]['c'].isspace():
                neighbor += direction
            if 0 <= neighbor < len(chars) and chars[neighbor]['fixed']:
                char['fixed'] = True
        if paragraph:
            # 分开绘制的组合重音属于自然语言单词（如 Niño），不是数学
            # 上标。只解除两侧至少三个拉丁字母且其余字符均为普通正文
            # 的标记；变量 x̂、已有数学/引文锚点仍保持原保护规则。
            for word in re.finditer(r'[A-Za-z]+[\u0300-\u036f][A-Za-z]*', text):
                run = chars[word.start():word.end()]
                letters = [c for c in run if c['c'].isascii() and c['c'].isalpha()]
                if len(letters) >= 3 and not any(c['fixed'] for c in letters):
                    for c in run:
                        c['fixed'] = False
        if paragraph and inline_fragments >= 2:
            # 下标 i,y 可跨三个字体 span：i/y 是小字号斜体，逗号却使用
            # 正常字号正体且没有脚本 flag。把逗号留给正文会将一个变量
            # 拆成两个锚点，重排时 y 被独立对齐到正文基线，破坏原变量。
            # 仅桥接左右已固定且同处低位的小字号字形；逗号自身也必须
            # 与它们同基线、横向紧贴。普通基线的 x, y / 数值列表不会
            # 满足这些证据，不能因为两边是变量就保护普通正文标点。
            bases = [c['origin'][1] for c in chars
                     if c['size'] >= .95*normal_size and c['c'].isalnum()]
            baseline = median(bases) if bases else None
            if script_geometry >= 12:
                protect_greek_variable_subscripts(chars, text)
            if script_geometry >= 6:
                protect_subscript_labels(chars, text, normal_size, baseline)
            for index in range(1, len(chars)-1):
                char, left, right = chars[index], chars[index-1], chars[index+1]
                if char['c'] != ',' or baseline is None:
                    continue
                if (all(c['fixed'] and c['size'] < .85*normal_size
                        and c['origin'][1] > baseline+.08*normal_size for c in (left,right))
                        and abs(left['origin'][1]-right['origin'][1]) < .12*normal_size
                        and abs(char['origin'][1]-left['origin'][1]) < .12*normal_size
                        and -.2*normal_size <= char['bbox'][0]-left['bbox'][2] <= .35*normal_size
                        and -.2*normal_size <= right['bbox'][0]-char['bbox'][2] <= .35*normal_size):
                    char['fixed'] = True
        if any('native_prefix' in char for char in chars):
            # 原字形需要随完整词元重放，例如 Fernández-García 和 Kulić。
            # 科学文本与正则索引使用 NFC，删除和排版仍使用两个绘制记录。
            for word in re.finditer(r"[^\W\d_]+(?:[’'-][^\W\d_]+)*", text):
                letters = chars[word.start():word.end()]
                if any('native_prefix' in char for char in letters):
                    for char in letters:
                        char['fixed'] = True
        runs = []
        for char in chars:
            if char['url_evidence']:
                char['fixed'] = True
            if char.get('_wide_hat_base'):
                char['fixed'] = True
            if (not runs or runs[-1][0]['fixed'] != char['fixed'] or runs[-1][0]['bold'] != char['bold']
                    or runs[-1][0]['url_evidence'] != char['url_evidence']):
                runs.append([])
            runs[-1].append(char)
        for run in runs:
            value = ''.join(c['c'] + c.get('_wide_hat_suffix', '') for c in run)
            if not value.strip():
                continue
            source_chars, marks = [], []
            for char in run:
                if wide_hat := char.get('_wide_hat_prefix'):
                    marks.append({'bbox': wide_hat['rect']})
                    source_chars.append(wide_hat)
                if mark := char.get('native_prefix'):
                    marks.append(mark)
                    source_chars.append({'text': mark['native_text'], 'rect': list(mark['bbox']),
                                         'origin': list(mark['origin']), 'semantic_text': '',
                                         'accent_overlay': char['c'],
                                         **({'combining_text': mark['c']} if mark['native_text'] in {'´', '˘'} else {})})
                source_chars.append({'text': char.get('native_text', char['c']),
                                     'rect': list(char['bbox']), 'origin': list(char['origin']),
                                     **({'fraction_bar': list(char['_filled_fraction'])} if '_filled_fraction' in char else {}),
                                     **({'semantic_text': char['c']} if 'native_text' in char else {}),
                                     **({'source_blank': char['source_blank']} if 'source_blank' in char else {})})
            evidence = {}
            if run[0]['url_evidence']:
                uri, rect = run[0]['url_evidence']
                evidence = {'url_fragment': {'uri': uri, 'rect': list(rect), 'text': _url_letters(value)},
                            'source_url': uri, 'source_link_rect': list(rect)}
            result.append({**evidence, 'page': page_number, 'rect': _rect_union(run + marks),
                           'text': value, 'fixed': run[0]['fixed'],
                           'bold': run[0]['bold'],
                           'size': median(c['size'] for c in run),
                           'baseline': median(c['origin'][1] for c in run),
                           'chars': source_chars})
    if paragraph and script_geometry >= 4:
        result = _protect_enclosed_scripts(result)
    return result


def _protect_enclosed_scripts(parts):
    """恢复被提取器后置的高圆括号内脚本表达式，保留全部原字符和坐标。

    已核查轮廓的高括号可能各占一个原生行，反而排在 C(k) 的 x/y
    下标之后。仅接受同高同位的一对已恢复括号、框内短数学词元和明确
    低位小字号三种证据；普通括注、未知符号和自然语言不能由此冻结。
    """
    def reviewed(part, symbol):
        return (part['fixed'] and part['text'] == symbol and len(part['chars']) == 1
                and part['chars'][0].get('semantic_text') == symbol
                and part['rect'][3] - part['rect'][1] > 1.5 * part['size'])

    for left in list(parts):
        if not reviewed(left, '('):
            continue
        for right in list(parts):
            size = left['size']
            if (not reviewed(right, ')') or right['page'] != left['page']
                    or right['rect'][0] <= left['rect'][2]
                    or max(abs(left['rect'][i] - right['rect'][i]) for i in (1, 3)) > .1*size):
                continue
            inside = [p for p in parts if p is not left and p is not right and p['page'] == left['page']
                      and p['rect'][0] >= left['rect'][2]-.1*size
                      and p['rect'][2] <= right['rect'][0]+.1*size
                      and p['rect'][1] >= left['rect'][1]-.1*size
                      and p['rect'][3] <= left['rect'][3]+.1*size]
            text = ''.join(p['text'] for p in sorted(inside, key=lambda p: p['rect'][0]))
            if (not inside or not re.fullmatch(r'[A-Za-zα-ωΑ-Ω0-9(),\s+−=-]+', text)
                    or any(len(word) > 3 for word in re.findall(r'[A-Za-z]+', text))):
                continue
            bases = [p['baseline'] for p in inside if p['size'] >= .95*size]
            if not bases or not any(p['size'] < .85*size and
                                   p['baseline'] > median(bases)+.08*size for p in inside):
                continue
            selected = [left, *inside, right]
            ordered_chars = sorted((c for p in selected for c in p['chars']),
                                   key=lambda c: c['rect'][0])
            if any(b['rect'][0] - a['rect'][2] > .75*size
                   for a, b in zip(ordered_chars, ordered_chars[1:])):
                # 外框同高不能证明同一表达式；逐字相邻证据排除跨栏或
                # 中间有大空白的偶然括号配对，即使一个run跨越该空白。
                continue
            selected_ids = {id(p) for p in selected}
            position = min(i for i, p in enumerate(parts) if id(p) in selected_ids)
            for part in selected:
                part['fixed'] = True
            # 高括号字体的原点可在正文基线上方一整行。合并锚点应使用
            # 内部常规基字的逻辑基线选取同行正文；每个原字形自己的
            # origin 完全不改，重放时仍保持括号和上下标的相对几何。
            left['baseline'] = median(bases)
            parts = [p for p in parts if id(p) not in selected_ids]
            # 只对有完整包围证据的同一表达式按横坐标排序；不重排正文
            # 全行、其他段落、两栏或独立公式，也不重新造上下标字形。
            parts[position:position] = sorted(selected, key=lambda p: p['rect'][0])
            break
    return parts


def _protect_group_citations(blocks, groups, citation_revision):
    """Match complete citations in established reading order, retaining glyph runs."""
    by_id = {b['id']: b for b in blocks}
    for group in groups:
        text, locations, previous = '', [], None
        for sid in group:
            for index, part in enumerate(by_id[sid]['parts']):
                if previous and (part['page'] != previous['page'] or
                        abs(part['baseline']-previous['baseline']) >= .2*part['size'] or
                        part['rect'][0]-previous['rect'][2] > .15*part['size']):
                    text += ' '
                    locations.append(None)
                for offset, char in enumerate(part['chars']):
                    value = char.get('semantic_text', char['text'])
                    text += value
                    locations.extend([(sid, index, offset)] * len(value))
                previous = part
        fixed = {location for start, end, _ in _citation_spans(text, citation_revision)
                 for location in locations[start:end] if location is not None}
        for sid in group:
            parts = []
            for index, part in enumerate(by_id[sid]['parts']):
                if part['fixed'] or not any((sid, index, i) in fixed for i in range(len(part['chars']))):
                    parts.append(part)
                    continue
                runs = []
                for offset, char in enumerate(part['chars']):
                    protected = (sid, index, offset) in fixed
                    if not runs or runs[-1][0] != protected:
                        runs.append((protected, []))
                    runs[-1][1].append(char)
                for protected, chars in runs:
                    value = ''.join(c.get('semantic_text', c['text']) for c in chars)
                    if not value.strip():
                        continue
                    bounds = fitz.Rect(chars[0]['rect'])
                    for char in chars[1:]:
                        bounds |= fitz.Rect(char['rect'])
                    parts.append({**part, 'fixed': protected, 'text': value,
                                  'rect': list(bounds), 'chars': chars})
            by_id[sid]['parts'] = parts
    # A standalone wrapped citation has no prose to translate. Mixed groups
    # retain their citation-only continuation frames for native glyph placement.
    retained = []
    for group in groups:
        if any(not p['fixed'] for sid in group for p in by_id[sid]['parts']):
            retained.append(group)
        else:
            for sid in group:
                by_id[sid]['kind'] = 'formula'
    return retained


# 辅助章节按阅读顺序持续保护，直到再次遇到明确的正文一级标题。
# 有些期刊把 Methods 放在 References 之后，不能把参考文献之后一律排除。
AUXILIARY_HEADING = re.compile(
    r"^(?:acknowledg(?:e)?ments?|references|bibliography|literature cited|"
    r"author (?:information|contributions?|affiliations?)|affiliations?|"
    r"competing interests?|conflicts? of interest|declarations?|funding(?: information)?|"
    r"(?:data|code|data and code|data/code) availability(?: statement)?|"
    r"availability of data and materials|ethics (?:approval|statement)|"
    r"consent (?:to participate|for publication)|online content|additional information|"
    r"supplementary (?:information|material(?:s)?)|supporting information|"
    r"publisher[’']s note|open access|correspondence(?: and requests for materials)?|"
    r"peer review information|reprints and permissions)(?:[.:]?(?:\s|$))", re.I)
MAIN_HEADING = re.compile(
    r"^(?:(?:\d+[.]?\s+)|(?:[IVX]+[.]\s+))?"
    r"(?:abstract|introduction|background|results(?: and discussion)?|discussion|"
    r"conclusions?|methods|materials and methods|methodology|experimental methods)"
    r"[.:]?$", re.I)


def _preserve_front_matter(blocks: list[dict], *, paragraph=False, first_page=1, middle_dot_names=False, asce_credentials=False, spaced_names=False, pipe_names=False, accented_names=False, surname_particles=False, centered_affiliations=False) -> None:
    """保护显著大号主标题下、摘要/长正文之前的作者与机构。

    短作者名单不一定带多个逗号，不能仅依赖人数。这里联合字号、页面位置
    以及姓名/机构文字证据；不把所有短行都当成作者，也不翻译姓名推测汉字。
    没有可辨识标题层次时不据此扩大保护范围，交由其他分类证据处理。
    """
    first = [b for b in blocks if b['page'] == first_page and b['kind'] == 'body' and b['parts']]
    if len(first) < 2:
        return
    size = lambda b: median(p['size'] for p in b['parts'])
    title = max(first, key=size)
    if size(title) < median(size(b) for b in first) + 1:
        return
    lower = max(b['rect'][3] for b in first if abs(size(b) - size(title)) < .5)
    upper = float('inf')
    for block in sorted(first, key=lambda b: b['rect'][1]):
        if block['rect'][1] < lower:
            continue
        value = block['text']
        if (MAIN_HEADING.fullmatch(value) or paragraph and re.match(r'^(?:Abstract|Introduction)\b', value, re.I)
                or not paragraph and len(value.split()) >= 25):
            upper = block['rect'][1]
            break
        # 数字、星号、匕首是常见机构/通讯上标。必须仍有两个姓名词，
        # 并限定于标题和首个正文段之间，避免吞掉正文的小标题或实体名。
        name_text = value
        if paragraph and all('text' in p for p in block['parts']):
            # 字母机构上标可能紧贴姓氏（例如Singh后接d,e），不能用
            # 普通字符串删除a–f猜姓名。只在原字号明显较小的上标处
            # 加分隔符供姓名结构识别；最终整个作者块仍保留原PDF。
            # parts 已去除各片段边缘空格；新计划在识别副本中恢复词界，
            # 防止 Qimin + Deng 被拼成 QiminDeng。旧计划保留原识别路径。
            normal = max(p['size'] for p in block['parts'])
            name_text = (' ' if spaced_names else '').join(p['text'] if p['size'] >= .85*normal else ',' for p in block['parts'])
        # ASCE 姓名后带会员资格，如 Aff.M.ASCE / M.ASCE；它不是作者
        # 姓名的一部分，只在该刊首页作者识别的临时副本中移除。
        if asce_credentials:
            name_text = re.sub(r'\s*,?\s*(?:Aff\.)?M\.ASCE\b', '', name_text)
        if pipe_names:
            name_text = name_text.replace("|", ";")
        if accented_names:
            # 仅在姓名匹配副本中去除可分解的重音，使 Jiří、Šigut 沿用
            # 同一姓名结构检查；原文和字形保持出版者的姓名拼写。
            name_text = ''.join(c for c in unicodedata.normalize('NFD', name_text)
                                if not unicodedata.combining(c))
        names = re.sub(r"[\d*†‡]+", "", name_text).strip()
        names = re.split(r"\s*(?:,|;|&|·|\band\b)\s*" if middle_dot_names else r"\s*(?:,|;|&|\band\b)\s*", names)
        name_word = r"[A-Z][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*"
        name_pattern = rf"(?:{name_word}\s+){{1,5}}{name_word}"
        if paragraph and surname_particles:
            # 姓氏中的小写虚词只在标题下的姓名块有独立、小字号且抬高的单位编号时启用。
            # 例如 Tobias van Elst 的 38 必须是已固定的上标，普通小标题不能据此保留。
            normal = max(block['parts'], key=lambda p: p['size'])
            if any(p.get('fixed') and re.fullmatch(r'\d+(?:\s*,\s*\d+)*', p['text'].strip())
                   and p['size'] < .85 * normal['size']
                   and p['baseline'] < normal['baseline'] - .08 * normal['size'] for p in block['parts']):
                name_pattern = rf"{name_word}\s+(?:(?:{name_word}|van|von|de|del|der|den|da|dos|di|la|le)\s+){{0,4}}{name_word}"
        is_name = (all(re.fullmatch(name_pattern, name.strip()) for name in names if name.strip())
                   if paragraph else all(re.fullmatch(name_pattern, name) for name in names))
        # 多作者名单可能超过25词；先验证每个分隔项都是姓名，再应用
        # 长正文停止条件。不能因作者多就猜测姓名译法或把名单送入正文。
        affiliation = re.search(r"\b(?:university|institute|department|laboratory|school of|"
                                r"faculty of|hospital|college|e-mail|email)\b|\S+@\S+", value, re.I)
        if paragraph and len(value.split()) >= 25 and not (is_name and len(names) > 1 or affiliation):
            upper = block['rect'][1]
            break
        if is_name or affiliation:
            block['kind'] = 'preserve'
    if paragraph and centered_affiliations:
        _preserve_centered_affiliations(blocks, title, lower, upper)


def _preserve_centered_affiliations(blocks, title, lower, upper):
    """从已保护的居中作者单位行，核对同一首页、同一版式的交替单位行。"""
    center = title['page_width'] / 2

    def centered(rect, size):
        return abs((rect[0] + rect[2]) / 2 - center) <= .35 * size

    def line_size(block):
        return max(p['size'] for p in block['parts'])

    def baseline(block):
        size = line_size(block)
        return median(p['baseline'] for p in block['parts'] if p['size'] >= .85 * size)

    if not centered(title['rect'], line_size(title)):
        return
    page = [b for b in blocks if b['page'] == title['page'] and b['parts']
            and lower <= b['rect'][1] < upper]
    dates = [b['rect'][1] for b in page if re.match(r'^\(?\s*Manuscript (?:received|accepted)\b', b['text'], re.I)]
    before_dates = min(dates, default=upper)
    physical_rows = []
    for block in sorted((b for b in page if b['rect'][1] < before_dates), key=baseline):
        # 作者名单可按上标分为多个原生块。只合计同一正文基线的已保护粗体。
        if physical_rows and abs(baseline(block) - baseline(physical_rows[-1][0])) < .25:
            physical_rows[-1].append(block)
        else:
            physical_rows.append([block])

    pairs = []
    for previous, current in zip(physical_rows, physical_rows[1:]):
        if len(current) != 1:
            continue
        institution, = current
        value = institution['text']
        size = line_size(institution)
        if (institution['kind'] not in {'body', 'preserve'} or not institution['italic']
                or not centered(institution['rect'], size) or value.count(',') < 2
                or not re.search(r'\b(?:university|institute|department|laboratory|college|cent(?:er|re)|agency)\b', value, re.I)
                or any(abs(p['baseline'] - baseline(institution)) > .25 for p in institution['parts'])):
            continue
        authors = [b for b in previous if b['kind'] == 'preserve' and not b['italic']
                   and all(p['bold'] for p in b['parts'])]
        if not authors or not re.search(r'\b[A-Z]{2,}\b', ' '.join(b['text'] for b in authors)):
            continue
        author_size = line_size(authors[0])
        extent = fitz.Rect(authors[0]['rect'])
        for author in authors[1:]:
            extent |= fitz.Rect(author['rect'])
        gap = baseline(institution) - baseline(authors[0])
        if centered(extent, author_size) and size < author_size and size <= gap <= 3 * size:
            pairs.append((institution, size, gap))
    # 至少两对机构与作者已被既有规则保护。只补齐字号、行距相符的
    # 同版式条目，不把居中小标题或摘要中的机构名称改为保护内容。
    witnesses = [(size, gap) for b, size, gap in pairs if b['kind'] == 'preserve']
    if len(witnesses) >= 2:
        for block, size, gap in pairs:
            if block['kind'] == 'body' and any(abs(size - s) <= .05 and abs(gap - g) <= .35
                                              for s, g in witnesses):
                block['kind'] = 'preserve'


def _preserve_copernicus_numbered_affiliations(blocks, first_page):
    """回查已保留作者的原生编号，仅补保护摘要前连续居中的单位行。"""
    page = sorted((b for b in blocks if b['page'] == first_page and b['parts']
                   and b['kind'] in {'body', 'preserve'}), key=lambda b: b['rect'][1])
    abstract = next((i for i, b in enumerate(page) if b['kind'] == 'body'
                     and re.match(r'^Abstract(?:[.:]|$)', b['text'], re.I)), 0)
    contacts = [i for i, b in enumerate(page[:abstract])
                if re.match(r'^Correspondence:\s+.*\b[^\s@]+@[^\s@]+\.[A-Za-z]{2,}\b', b['text'], re.I)]
    if len(contacts) != 1:
        return
    contact, = contacts

    def centered(block, size):
        x0, _, x1, _ = block['rect']
        return abs(x0 + x1 - block['page_width']) <= 2 * size

    affiliations = []
    below = page[contact]
    for block in reversed(page[:contact]):
        # 单位编号须是行首小字号上标，与同一源行的首个字母相邻。仅出现
        # 邮编、地址数字、年份或正文枚举时，不可由文本前缀推断为单位。
        match = re.match(r'^([1-9][0-9]*)\s*[A-Za-z]', block['text'])
        if not match or ',' not in block['text'] or not re.search(
            r'\b(?:university|institute|department|laborator(?:y|ies)|faculty|school|'
            r'cent(?:er|re)|college|agency|observatory)\b', block['text'], re.I
        ):
            break
        label = match[1]
        chars = [c for part in block['parts'] for c in part['chars'] if c['text'].strip()]
        if len(chars) <= len(label):
            break
        digits, letter = chars[:len(label)], chars[len(label)]
        size = fitz.Rect(letter['rect']).height
        if (''.join(c['text'] for c in digits) != label or not letter['text'].isalpha() or
                not all(.08 * size < letter['origin'][1] - c['origin'][1] <= .65 * size
                        and fitz.Rect(c['rect']).height < .85 * size for c in digits) or
                not 0 <= letter['origin'][0] - digits[-1]['origin'][0] <= size or
                not centered(block, size) or below['rect'][1] - block['rect'][3] > 1.5 * size):
            break
        affiliations.append((int(label), block))
        below = block
    affiliations.reverse()
    if (len(affiliations) < 2 or affiliations[0][1]['kind'] != 'preserve' or
            [index for index, _ in affiliations] != list(range(1, len(affiliations) + 1))):
        return

    markers = set()
    for author in reversed(page[:contact - len(affiliations)]):
        # 姓名已经通过首页通用识别。仅从字号和基线都吻合的原生固定片段
        # 读取编号，要求姓名中的编号集合与相邻单位顺序完整对应。
        size = max(p['size'] for p in author['parts'])
        names = [p for p in author['parts'] if p['bold'] and p['size'] >= .95 * size
                 and re.search(r'[A-Za-z]', p['text'])]
        if (author['kind'] != 'preserve' or not names or not centered(author, size) or
                below['rect'][1] - author['rect'][3] > 1.5 * size):
            break
        identified = {int(label) for p in author['parts']
                      if p['fixed'] and p['size'] < .85 * size
                      and re.fullmatch(r'[1-9][0-9]*(?:\s*,\s*[1-9][0-9]*)*', p['text'].strip())
                      and any(.08 * size < name['baseline'] - p['baseline'] <= .65 * size for name in names)
                      for label in re.findall(r'[0-9]+', p['text'])}
        if not identified:
            break
        markers.update(identified)
        below = author
    if markers == {index for index, _ in affiliations}:
        for _, block in affiliations:
            if block['kind'] == 'body':
                block.update(kind='preserve', preserve_reason='Copernicus 首页带编号的作者单位原样保留')


def _first_page_affiliation_ids(blocks, first_page):
    """仅把对齐的单位与通讯作者栏视为首页局部出版信息。"""
    page = [b for b in blocks if b['page'] == first_page and b['parts']
            and b['kind'] in {'body', 'preserve'}]
    for head in page:
        if not (re.match(r'^AFFILIATIONS?\s*:', head['text']) and head['parts'][0]['bold']):
            continue
        left, top = head['rect'][:2]
        size = head['parts'][0]['size']
        column = sorted((b for b in page if b['rect'][1] >= top
                         and abs(b['rect'][0] - left) <= .5 * size
                         and b['rect'][2] - left < .48 * head['page_width']),
                        key=lambda b: b['rect'][1])
        if not column or column[0] is not head:
            continue
        for index, (last, block) in enumerate(zip(column, column[1:]), 1):
            if (block['rect'][1] - last['rect'][3] > 1.5 * size
                    or max(p['size'] for p in block['parts']) > 1.1 * size):
                break
            if re.match(r'^CORRESPONDING AUTHOR\s*:', block['text']) and block['parts'][0]['bold']:
                # 通讯作者须有联系地址，单位须有机构词。只保护两标签间的
                # 同栏连续小字；后文中的书目及文末单位仍用辅助章节规则。
                affiliations = ' '.join(b['text'] for b in column[:index])
                if (re.search(r'\b(?:University|Institute|Department|Laborator(?:y|ies)|'
                              r'Cent(?:er|re)|College|School|Agency)\b', affiliations, re.I)
                        and re.search(r'\b[^\s@]+@[^\s@]+\.[A-Za-z]{2,}\b', block['text'])):
                    return {b['id'] for b in column[:index + 1]}
                break
    return set()


def _preserve_auxiliary_sections(blocks: list[dict], *, paragraph=False,
                                 visual_boundaries=False, frontiers_sidebar_page=None,
                                 royal_society=False, local_affiliations=frozenset()) -> None:
    """原位设置辅助文本分类；小标题与跨页后续内容都不发给翻译器。

    输入为已按阅读顺序排列的源块。依赖明确章节名称，不根据一般正文中
    的单词命中排除整段；短标题、粗体前缀与常见出版声明可以启动保护。
    这是自动识别规则而非任意文档的语义证明，未知版式仍受后续质量门禁约束。
    """
    auxiliary = False
    sidebar_right = None
    if frontiers_sidebar_page is not None:
        first = [b for b in blocks if b['page'] == frontiers_sidebar_page and b['parts']]
        titles = [b for b in first if b['kind'] == 'body']
        if titles:
            size = lambda b: median(p['size'] for p in b['parts'])
            title = max(titles, key=size)
            if (size(title) >= median(size(b) for b in first) + 1
                    and title['rect'][2]-title['rect'][0] > .35*title['page_width']
                    and any(b['text'].strip().upper() == 'OPEN ACCESS'
                            and b['rect'][2] < title['rect'][0] for b in first)):
                sidebar_right = title['rect'][0]
    # 新段落模式翻译摘要、致谢、数据/代码声明、贡献和利益声明等阅读内容。
    # 仅出版服务信息、作者机构和书目继续保护；旧模式保持既有缓存含义。
    preserved_heading = re.compile(
        r"^(?:references|bibliography|literature cited|author (?:information|affiliations?)|"
        r"affiliations?|publisher[’']s note|open access|correspondence|peer review information|"
        r"reprints and permissions)(?:[.:]?(?:\s|$))", re.I)
    reference_top = {b['page']: b['rect'][1] for b in blocks if royal_society
                     and b['kind'] == 'reference' and re.fullmatch(r'References\.?', b['text'], re.I)}
    for block in blocks:
        if block.get('id') in local_affiliations:
            block['kind'] = 'preserve'
            block['preserve_reason'] = '首页作者单位与通讯作者信息原样保留'
            continue
        if (sidebar_right is not None and block['page'] == frontiers_sidebar_page
                and block['rect'][2] <= sidebar_right):
            # Frontiers' narrow publication sidebar is geometrically separate
            # from its unlabelled abstract. Its OPEN ACCESS state cannot leak
            # into the main column, or carry onto the next article page.
            if block['kind'] == 'body':
                block['kind'] = 'preserve'
                block['preserve_reason'] = 'Frontiers 首页出版信息侧栏原样保留'
            continue
        if visual_boundaries and block['kind'] in {'table','figure','formula','caption','header-footer'}:
            continue
        value = block['text']
        # Royal Society 的数据声明和后续简短声明可排在右栏，双栏书目从下方
        # 跨栏起排。左栏阅读顺序先碰到书目标题时，页内真实上下关系仍优先。
        if (block['kind'] == 'body' and block['page'] in reference_top
                and block['rect'][3] < reference_top[block['page']]
                and re.match(r'^Data accessibility[.:](?:\s|$)', value, re.I)):
            continue
        match = AUXILIARY_HEADING.match(value)
        # 附录可能放在致谢后、书目前，仍含需要翻译的科学论证。仅接受
        # 短的明确附录标题，不能因正文提到 Appendix 就结束辅助区保护。
        appendix = paragraph and len(value.split()) <= 18 and re.fullmatch(
            r'Appendix(?:\s+[A-Z0-9])?(?:\s*[:.\u2014\u2013-]\s*\S.*)?', value, re.I)
        if (MAIN_HEADING.fullmatch(value) or appendix or paragraph and
                re.match(r'^(?:Plain Language Summary|Abstract|Introduction)\b', value, re.I)) and block['kind'] == 'body':
            auxiliary = False
        elif match and (not value[match.end():].strip() or
                        any(AUXILIARY_HEADING.fullmatch(p['text'].strip()) for p in block['parts'][:1]) or
                        (block['parts'] and block['parts'][0]['bold']) or
                        re.match(r"^(?:Correspondence|Publisher[’']s note|Open Access|"
                                 r"Peer review information|Reprints and permissions)\b", value, re.I)):
            auxiliary = not paragraph or bool(preserved_heading.match(value))
        if auxiliary and block['kind'] == 'body':
            block['kind'] = 'preserve'


def _royal_society_author_continuation(page, native, text):
    """核实第 2 页左栏续排的作者单位和 ORCID，保留原有拼写及链接。"""
    rect = fitz.Rect(native['bbox'])
    if page.number != 1 or rect.x1 > page.rect.width / 2:
        return None
    # 缩写可能含出版者保留的重音字母（如 LŠ）或姓名连字符。
    marker = r'[^\W\d_](?:[^\W\d_]|-){0,7},\s+\d{4}-\d{4}-\d{4}-[0-9X]{4}'
    if re.fullmatch(rf'{marker}(?:;\s+{marker})+;?', text):
        return 'Royal Society 作者 ORCID 名录原样保留'
    # 单位编号在续页从 1 以上继续。至少两行均需有确切的数字上标、正常
    # 字号的地址与机构关键词，避免把左栏的普通编号列表当作作者单位。
    markers = []
    for line in native['lines']:
        spans = line['spans']
        if len(spans) < 2:
            continue
        raised, address = spans[:2]
        value = ''.join(c['c'] for c in raised['chars']).strip()
        if (re.fullmatch(r'\d{1,2}', value) and raised['size'] < .85 * address['size']
                and raised['origin'][1] < address['origin'][1] - .08 * address['size']):
            markers.append(int(value))
    if (len(markers) >= 2 and markers[0] > 1 and all(a < b for a, b in zip(markers, markers[1:]))
            and len(re.findall(r'(?<![A-Za-z])(?:department|institute|university|laboratory|centre|center)\b',
                               text, re.I)) >= 2):
        return 'Royal Society 续排作者单位原样保留'
    return None


_ORCID_URI = re.compile(r'https://orcid\.org/(?:[0-9]{4}-){3}[0-9]{3}[0-9X]')


def _ecological_monographs_orcid(native, links):
    """核对斜体姓名及其原始 ORCID 链接，识别有标题的名录及同样排版的续页。"""
    if len(links) < 2:
        return None
    identities = set()
    has_name = False
    active_uri, remainder = '', ''
    for index, line in enumerate(native['lines']):
        chars = [c for s in line['spans'] for c in s['chars']]
        value = ''.join(c['c'] for c in chars).strip()
        if not value:
            continue
        if tuple(line['dir']) != (1, 0):
            return None
        if index == 0 and value == 'ORCID' and all(_bold(s, paragraph=True) for s in line['spans']):
            continue
        x0, y0, x1, y1 = _rect_union([c for c in chars if c['c'].strip()])
        center = fitz.Point((x0 + x1) / 2, (y0 + y1) / 2)
        targets = {link['uri'] for link in links if center in link['from']}
        if targets:
            if len(targets) != 1:
                return None
            uri = targets.pop()
            # URL 可以折到下一行。逐行对应原 PDF 中同一目标的链接注释，
            # 并核对完整可见文字，避免只因正文中引用了 ORCID 就保护整块。
            if not remainder:
                if not has_name or not value.startswith('https://orcid.org/'):
                    return None
                active_uri, remainder = uri, uri
                has_name = False
            if uri != active_uri or not remainder.startswith(value):
                return None
            remainder = remainder[len(value):]
            if not remainder:
                identities.add(uri)
        elif (remainder
              or not all(s['flags'] & 2 or re.fullmatch(r'AdvOT[^.]+\.I', s['font'])
                         for s in line['spans'] if any(c['c'].strip() for c in s['chars']))
              or not all(c.isalpha() or c in " .'’-" for c in value)):
            return None
        else:
            has_name = True
    if len(identities) >= 2 and not has_name and not remainder:
        return 'Ecological Monographs 作者 ORCID 名录原样保留'
    return None


def _global_change_biology_orcid_row(native, links, icons, size):
    """核对同一原生块中的斜体姓名、徽标和可见网址。"""
    lines = native['lines']
    if len(lines) != 2 or any(tuple(line['dir']) != (1, 0) for line in lines):
        return None
    name, address = [[s for s in line['spans'] if any(not c['c'].isspace() for c in s['chars'])]
                     for line in lines]
    if not name or not address or not all(s['flags'] & 2 for s in name):
        return None
    name_chars, url_chars = [[c for s in spans for c in s['chars'] if not c['c'].isspace()]
                             for spans in (name, address)]
    if not all(c['c'].isalpha() or c['c'] in " .'’–-\u00ad" for c in name_chars):
        return None
    baseline = name[0]['origin'][1]
    if any(abs(s['origin'][1] - baseline) > .1 * size for s in name + address):
        return None
    name_rect, url_rect = map(fitz.Rect, (_rect_union(name_chars), _rect_union(url_chars)))
    uri = ''.join(c['c'] for s in address for c in s['chars']).strip()
    matches = [link['from'] for link in links if link['uri'] == uri]
    url_center = (url_rect.tl + url_rect.br) / 2
    text_links = [rect for rect in matches if url_center in rect]
    if len(text_links) != 1:
        return None
    # 徽标是夹在姓名和网址之间的独立绿色圆形。徽标和可见网址
    # 各有一个注释，同一目标的两片点击区必须能分别覆盖各自的对象。
    for icon in icons:
        if (name_rect.x1 <= icon.x0 and icon.x1 <= url_rect.x0
                and abs(icon.y1 - baseline) <= .2 * size and .8 * size <= icon.width <= 1.3 * size
                and abs(icon.width - icon.height) <= .1 * size
                and any(rect != text_links[0] and icon in rect for rect in matches)):
            return uri
    return None


def _global_change_biology_orcid(page, raw, links):
    """只保护独立 ORCID 标题后同栏连续出现的作者名录。"""
    if len(links) < 4:
        return set()
    text = [(index, block) for index, block in enumerate(raw) if block.get('lines')]
    for position, (index, block) in enumerate(text):
        lines = block['lines']
        if len(lines) != 1 or tuple(lines[0]['dir']) != (1, 0):
            continue
        spans = lines[0]['spans']
        value = ''.join(c['c'] for s in spans for c in s['chars']).strip()
        if value != 'ORCID' or not all(_bold(s, paragraph=True) for s in spans):
            continue
        # Wiley 的 ORCID 徽标用标准绿色和四段曲线绘制。仅在找到
        # 独立标题后读取矢量图元，不搜索同页其他绿色标记。
        icons = [d['rect'] for d in page.get_drawings() if d.get('fill') and len(d['fill']) == 3
                 and all(abs(a - b) < .005 for a, b in zip(d['fill'], (.647, .804, .224)))
                 and len(d['items']) == 4 and all(item[0] == 'c' for item in d['items'])]
        size = max(s['size'] for s in spans)
        heading = previous = fitz.Rect(block['bbox'])
        rows, identities = set(), set()
        for row_index, row in text[position + 1:]:
            rect = fitz.Rect(row['bbox'])
            # 同栏左沿对齐，且行带连续。两节之间较大的段间距终止名录。
            if abs(rect.x0 - heading.x0) > .1 * size or not 0 <= rect.y0 - previous.y1 <= .5 * size:
                break
            uri = _global_change_biology_orcid_row(row, links, icons, size)
            if uri is None or uri in identities:
                return set()
            rows.add(row_index)
            identities.add(uri)
            previous = rect
        if len(rows) >= 2:
            return rows | {index}
    return set()


def _wiley_front_matter(blocks):
    """用左侧通讯/经费标题与右侧宽摘要正文核定首页栏界，保护确认的作者单位。"""
    first = [b for b in blocks if b['page'] == 1 and b['kind'] == 'body']
    labels = ('abstract', 'correspondence', 'funding information')
    matches = [[b for b in first if b['text'].strip().casefold() == label] for label in labels]
    if any(len(items) != 1 for items in matches):
        return None
    abstract, contact, funding = [items[0] for items in matches]
    a, c, f = [fitz.Rect(b['rect']) for b in (abstract, contact, funding)]
    width = abstract['page_width']
    if (not .25 * width < a.x0 < .5 * width or not a.y1 < c.y0 < f.y0
            or max(c.x1, f.x1) >= a.x0 - 4 or abs(c.x0 - f.x0) > 3):
        return None
    # 先核实两栏在同一高度确实各有独立内容，避免仅凭两个标题改变阅读顺序。
    gutter = a.x0 - 1
    if sum(r.x0 >= gutter and r.width > .45 * width and c.y0 <= r.y0 < f.y0
           for r in (fitz.Rect(b['rect']) for b in first)) < 2:
        return None
    addresses = sorted((b for b in first if abs(b['rect'][0] - c.x0) < 3
                        and b['rect'][2] < gutter and a.y0 - 12 <= b['rect'][1] < c.y0
                        and b['rect'][3] <= c.y0), key=lambda b: b['rect'][1])
    # 只接受与通讯栏对齐、逐条从 1 编号且以机构地址为内容的完整列表；
    # 编号须在每条记录的首个固定片段中，普通左栏正文不会触发。
    if (len(addresses) >= 3 and all(b['parts'] and b['parts'][0]['fixed']
            and re.match(rf'{n}(?!\d)', b['parts'][0]['text'])
            for n, b in enumerate(addresses, 1))
            and sum(bool(re.search(r'\b(?:department|institute|university|station|centre|center)\b',
                                   b['text'].lstrip('0123456789'), re.I)) for b in addresses) >= len(addresses) - 1):
        for block in addresses:
            block['kind'] = 'preserve'
            block['preserve_reason'] = 'Wiley 首页作者单位原样保留'
    return gutter


def _preserve_author_sidebars(blocks: list[dict], first_page: int) -> None:
    """只保护有明确 CRediT 角色与姓名证据的文章首页窄侧栏。

    作者贡献的叙述段落仍需翻译；标题本身不能启动整栏透传。这里同时要求
    窄栏几何、相邻宽正文、至少两种角色及逐项姓名结构。遇到普通文本立即
    停止，Key Points、摘要、致谢或未知内容均不能因位于同栏而被保留。
    """
    role = re.compile(
        r'\b(?:Conceptualization|Data curation|Formal analysis|Funding acquisition|'
        r'Investigation|Methodology|Project administration|Resources|Software|'
        r'Supervision|Validation|Visualization|Writing\s*[-–—]\s*original draft|'
        r'Writing\s*[-–—]\s*review\s*(?:&|and)\s*editing)\s*:', re.I)
    word = r"[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’.-]*"
    name = re.compile(r'(?:' + word + r'\s+|(?:van|von|de|del|der|den|da|dos|di|la|le)\s+){1,5}' + word)
    first = [b for b in blocks if b['page'] == first_page and b['kind'] == 'body' and b['parts']]
    for heading in first:
        if not re.fullmatch(r'Author Contributions\s*:?', heading['text'], re.I):
            continue
        size = median(p['size'] for p in heading['parts'])
        column = sorted((b for b in first if b['rect'][1] >= heading['rect'][3] - .5
                         and abs(b['rect'][0] - heading['rect'][0]) <= size
                         and b['rect'][2] - b['rect'][0] <= .32*b['page_width']),
                        key=lambda b: b['rect'][1])
        records, roles = [], set()
        next_block = None
        for block in column:
            value = block['text']
            matches = list(role.finditer(value))
            # 一个原生块可同时包含前一角色的续行姓名与下一角色；只在识别
            # 副本中移除完整角色标签，原字符、对象与坐标始终保留。
            names = [v.strip() for v in re.split(r'[,;|&]|\band\b', role.sub('|', value)) if v.strip()]
            if (not names and not matches) or any(not name.fullmatch(v) for v in names):
                next_block = block
                break
            records.append(block)
            roles.update(m.group().lower() for m in matches)
        if len(roles) < 2 or not records:
            continue
        right = max(b['rect'][2] for b in records + [heading])
        # 短标题的宽度不能代表栏宽。必须看到同一垂直范围内、与侧栏
        # 分离的宽正文；普通正文中的独立贡献章节不满足这一版式条件。
        if not any(b['rect'][2] - b['rect'][0] >= .4*b['page_width']
                   and b['rect'][1] < records[-1]['rect'][3]
                   and b['rect'][3] > heading['rect'][1]
                   and (b['rect'][0] >= right + size or b['rect'][2] <= heading['rect'][0] - size)
                   for b in first):
            continue
        for block in [heading] + records:
            block.update(kind='preserve', preserve_reason='CRediT 作者贡献侧栏的角色与姓名原样保留')
        # 仅紧随该作者栏、同时带版权年份和明确许可措辞的声明属于出版元信息。
        # 不把未知后续块纳入侧栏，也不让版权文字与最后一条姓名合成正文段。
        if (next_block is not None
                and re.match(r'^(?:©\s*\d{4}|Copyright\s*(?:©\s*)?\d{4})', next_block['text'], re.I)
                and re.search(r'Creative Commons|all rights reserved', next_block['text'], re.I)):
            next_block.update(kind='preserve', preserve_reason='作者详情侧栏的明确版权许可声明原样保留')


def _nonprinting_line(page: fitz.Page, line: dict, paint: dict) -> str | None:
    """识别有绘制证据的非可见文字，返回保留原因而非删除源对象。

    PDF 提取文字不等于页面可见正文。render mode 3 / 零透明度按逐字符
    绘制记录判断；白字还必须在其完整区域实测为纯白，不能丢掉深色底白字。
    未匹配绘制记录、低对比度或部分可见时都保守保留普通分类路径。
    """
    chars = [c for s in line['spans'] for c in s['chars'] if not c['c'].isspace()]
    keys = [(ord(c.get('native_text', c['c'])), round(c['origin'][0], 3), round(c['origin'][1], 3)) for c in chars]
    if keys and all(k in paint and all(paint[k]) for k in keys):
        return 'nonpainting-text'
    # PyMuPDF 版本可能返回带符号 ARGB；颜色仅取 RGB，透明度单独按绘制记录核验。
    if not chars or any(s['color'] & 0xffffff != 0xffffff for s in line['spans'] if s['chars']):
        return None
    rect = fitz.Rect(line['bbox']) & page.rect
    if rect.is_empty:
        return None
    pixels = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=rect,
                             colorspace=fitz.csRGB, alpha=False)
    if pixels.samples and min(pixels.samples) == 255:
        return 'white-text-on-blank-background'
    return None


def _rotated_table_label(page, line, boxes):
    """确认表格检测框左沿的竖排标签仍被同一张表的上下横线围住。"""
    if tuple(line['dir']) not in {(0, -1), (0, 1)}:
        return False
    rect = fitz.Rect(line['bbox'])
    size = max(span['size'] for span in line['spans'])
    for box in boxes:
        if box['kind'] != 'table':
            continue
        table = fitz.Rect(box['rect'])
        if not (table.y0 < rect.y0 < rect.y1 < table.y1 and
                0 <= table.x0 - rect.x0 <= 1.5 * size):
            continue
        # 两条细横线都须跨过标签并延伸到表格右沿。仅贴近表格不足以
        # 忽略竖排正文。用字号限定端点误差，兼容不同尺寸的表格。
        rule_heights = []
        for drawing in page.get_drawings():
            if (drawing['type'] != 's' or drawing['width'] > 1 or
                    len(drawing['items']) != 1 or drawing['items'][0][0] != 'l'):
                continue
            rule = fitz.Rect(drawing['rect'])
            if rule.height < .01 and rule.x0 < rect.x0 and rule.x1 > table.x1 - size:
                rule_heights.append(rule.y0)
        if (any(table.y0 - size < y < rect.y0 for y in rule_heights) and
                any(rect.y1 < y <= table.y1 + size for y in rule_heights)):
            return True
    return False


def _definition_rows(native):
    """根据同行位置、数学字体和对齐的释义列拆分符号表。"""
    lines = native.get('lines', [])
    starts = []
    for i, (left, right) in enumerate(zip(lines, lines[1:])):
        symbol = ''.join(c['c'] for span in left['spans'] for c in span['chars']).strip()
        definition = ''.join(c['c'] for span in right['spans'] for c in span['chars']).strip()
        size = max(span['size'] for span in right['spans'])
        if (0 < len(symbol) <= 18 and not symbol.endswith('.') and definition
                and right['bbox'][0] - left['bbox'][2] > size
                and abs(right['bbox'][1] - left['bbox'][1]) < .4 * size
                and any(MATH_FONT.search(span['font']) or re.match(r'^MT(?:MI|SY)', span['font'])
                        for span in left['spans'])):
            starts.append(i)
    # 三行以上须对齐到同一释义列，避免把独立公式旁的两栏正文识别为表。
    positions = [lines[i+1]['bbox'][0] for i in starts]
    if len(starts) < 3 or max(positions) - min(positions) > 1:
        return [native]
    pieces = [{**native, 'lines': lines[:starts[0]]}] if starts[0] else []
    right_edge = max(line['bbox'][2] for line in lines)
    for start, stop in zip(starts, starts[1:] + [len(lines)]):
        pieces.append({**native, 'lines': [lines[start]], '_definition_symbol': True})
        pieces.append({**native, 'lines': lines[start+1:stop],
                       '_definition_row': f"{native['number']}:{start}",
                       '_definition_right': right_edge})
    return pieces


def _list_marker_box(page, box):
    """排除被视觉检测器误标成独立公式的正文列表编号。

    必须同时看到完整编号和同一行后续英文正文；仅有“(1)”的公式编号
    不满足条件。检测框也不得伸入编号后的正文，避免放过真正公式。
    """
    rect = fitz.Rect(box['rect'])
    for block in page.get_text('rawdict', flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']:
        for line in block.get('lines', []):
            chars = [c for span in line['spans'] for c in span['chars']]
            value = ''.join(c['c'] for c in chars)
            match = re.match(r'^(\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)])\s+[A-Za-z]{2}', value)
            if not match:
                continue
            marker = fitz.Rect()
            for char in chars[:match.end(1)]:
                marker |= fitz.Rect(char['bbox'])
            if (marker.get_area() and (marker & rect).get_area() > .8 * marker.get_area()
                    and rect.x1 <= marker.x1 + 1 and rect.x0 >= marker.x0 - 1
                    and rect.y0 >= marker.y0 - 1 and rect.y1 <= marker.y1 + 1):
                return True
    return False


def normalize_traced_spaces(raw, traces, *, repeated_spaces=False):
    """将有绘制证据的控制码空格恢复为空格，不改动 PDF 或未知数学字形。

    部分 CFF PDF 的 rawdict 将空格提取为控制码，texttrace 却正确识别为
    空格。正文首字母可能与该空格同原点，因此还要核对字体和横向字框，
    且只接受唯一匹配。没有此证据的控制码仍交给原字形安全检查。
    """
    spaces = [(s['font'], c) for s in traces if tuple(s['dir']) == (1, 0)
              for c in s['chars'] if c[0] == 32 and c[1] >= 0]
    for block in raw:
        for line in block.get('lines', []):
            for span in line['spans']:
                for char in span['chars']:
                    # 可选断词符在行内可没有墨迹，texttrace 会把它报告为空格。
                    # 仍须保留 U+00AD 的语义，避免 daily-\u00adscale 被变成
                    # daily- scale 后误按行末断词合并成 dailyscale。
                    if char['c'].isprintable() or char['c'].isspace() or char['c'] == '\u00ad':
                        continue
                    matches = [c for font, c in spaces if font == span['font']
                               and all(abs(a-b) < .001 for a, b in zip(c[2], char['origin']))
                               and abs(c[3][0]-char['bbox'][0]) < .001
                               and abs(c[3][2]-char['bbox'][2]) < .001]
                    if repeated_spaces:
                        # 同一空格可能重复绘制两三次；只合并完全相同的
                        # GID、原点及字框证据，不把同位置的正文首字母混入。
                        if matches and len({c[:2] for c in matches}) == 1:
                            matches = matches[:1]
                    if len(matches) == 1:
                        char['c'] = ' '


def normalize_nonadvancing_spaces(raw):
    """去掉实际占位为零的空格；不按词典猜词，不移除有可见字距的单位间隔。

    出版辅助 U+200B 在内存解包后可能成为 space 字形，但其下一字母
    与空格同原点。该空格不产生视觉间隔，却会把 mainland 拆成 m a i n…。
    仅用同一水平行内的同原点证据；普通空格和跨行间隔均保持。
    """
    for block in raw:
        for line in block.get('lines', []):
            if tuple(line['dir']) != (1, 0):
                continue
            chars = [c for span in line['spans'] for c in span['chars']]
            discard = {id(a) for a, b in zip(chars, chars[1:])
                       if a['c'] == ' ' and not b['c'].isspace()
                       and all(abs(x-y) < .01 for x, y in zip(a['origin'], b['origin']))}
            for span in line['spans']:
                span['chars'] = [c for c in span['chars'] if id(c) not in discard]


def _confirmed_fraction_numerator(entries, denominator, drawing):
    """确认原生横线上方有同字号、居中且完整的分子字形。

    按实际基线和字号取完整片段，否则会把上一行的 pHMo 或 NH3
    裁成伪分子。字形字号来自 PDF 绘制记录。
    """
    rect = fitz.Rect(drawing['rect'])
    size = max(e[4] for e in denominator)
    groups = {}
    for entry in entries:
        if entry[1]['fixed']:
            groups.setdefault((id(entry[1]), round(entry[2]['origin'][1], 3)), []).append(entry)
    for group in groups.values():
        if (not all(abs(e[4]-size) < .001 for e in group)
                or not any(re.search(r'[A-Za-z0-9α-ωΑ-Ω]', e[2].get('semantic_text', e[2]['text'])) for e in group)):
            continue
        ink = fitz.Rect(group[0][3])
        for entry in group[1:]:
            ink |= entry[3]
        if (rect.x0 <= ink.x0 < ink.x1 <= rect.x1
                and 0 < rect.y0-drawing['width']/2-ink.y1 < .5*size
                and round((ink.x0+ink.x1)/2, 3) == round((rect.x0+rect.x1)/2, 3)):
            return True
    return False


def _short_overbar(entries, drawing, *, scripted_functions=False):
    """用短变量的实际墨迹识别上划线，排除具备完整分子的分式。"""
    r = fitz.Rect(drawing['rect'])
    selected = [e for e in entries if r.x0-1 <= e[3].x0 and e[3].x1 <= r.x1+1
                and 0 < e[2]['origin'][1]-r.y0 < 1.6*e[1]['size']
                and e[3].y0 > r.y0]
    value = ''.join(e[2].get('semantic_text', e[2]['text']) for e in selected)
    label = r'(?:pH[∗*]?(?:w|Md|Mo)?|AWC(?:Md|Mo)?|[A-Za-zα-ωΑ-Ω]{1,3}[∗*]?)'
    context = None
    if not (re.fullmatch(label, value) and any(c.isupper() or 'α' <= c <= 'ω' for c in value)):
        # 气候态频率的横线覆盖整个 f_{90 d}(C)。PDF 可能把低位 d 单独
        # 标成普通文字，须由它与数字同字号、同基线来证明它属于下标。
        function = re.fullmatch(r'([A-Za-zα-ωΑ-Ω])(\d{1,3}d)\(([A-Za-zα-ωΑ-Ω])\)', value)
        if not scripted_functions or not function:
            return None
        base = selected[0]
        baseline, size = base[2]['origin'][1], base[4]
        scripts = selected[1:-3]
        # 独立展示式的分子、分母也会各有均值线，应随整式原位保护。
        # 只接手同块同基线、紧挨可译正文的行内函数。
        if base[0]['kind'] not in {'body', 'caption'} or not any(
                not part['fixed'] and re.search(r'[A-Za-z]{2,}', part['text'])
                and abs(part['baseline'] - baseline) < .15*size
                and (-.5 <= r.x0 - part['rect'][2] < size or -.5 <= part['rect'][0] - r.x1 < size)
                for part in base[0]['parts']):
            return None
        # 低位函数也可能是一个分母。线上紧贴任何独立数学字形时放弃新判定，
        # 包括字号不同、没有恰好居中的分子；上一行的普通正文墨迹不能算分子。
        if any(e[1]['fixed'] and r.x0 <= e[3].x0 < e[3].x1 <= r.x1
               and 0 <= r.y0 - drawing['width']/2 - e[3].y1 < .5*size for e in entries):
            return None
        if (any(e[0] is not base[0] for e in selected)
                or not all(e[1]['fixed'] and abs(e[4]-size) <= .02*size
                           and abs(e[2]['origin'][1]-baseline) <= .04*size
                           for e in (base, *selected[-3:]))
                or not all(.5*size <= e[4] <= .85*size and .08*size <= e[2]['origin'][1]-baseline <= .4*size
                           and abs(e[4]-scripts[0][4]) <= .02*size
                           and abs(e[2]['origin'][1]-scripts[0][2]['origin'][1]) <= .04*size for e in scripts)
                or any(a[2]['origin'][0] >= b[2]['origin'][0] or b[3].x0-a[3].x1 > .5*size
                       for a, b in zip(selected, selected[1:]))):
            return None
        context = rf'\overline{{{function[1]}_{{{function[2]}}}({function[3]})}}'
    bounds = fitz.Rect(selected[0][3])
    for entry in selected[1:]:
        bounds |= entry[3]
    if abs(bounds.x0-r.x0) > 1 or abs(bounds.x1-r.x1) > 1:
        return None
    if _confirmed_fraction_numerator(entries, selected, drawing):
        return None
    return selected, bounds, context


def _preserve_vector_fractions(source, blocks, *, include_label=False, glyph_structure=False, native_inline_math=False):
    """有原生横线的短行内分式整体原位保留，不能只让字形随中文流动。

    输入是已分类的标准文本块。要求细短水平矢量线、紧贴线两侧的数学
    字形、相同横向范围共同提供证据；普通下划线和表格线不满足此条件。
    不猜测分式含义，不重画横线，分子分母和源路径继续接受保护区核验。
    """
    from itertools import groupby

    def slice_part(part, start, end):
        chars = part['chars'][start:end]
        bounds = fitz.Rect(chars[0]['rect'])
        for char in chars[1:]:
            bounds |= fitz.Rect(char['rect'])
        return {**part, 'chars': chars, 'text': ''.join(c['text'] for c in chars),
                'rect': list(bounds)}

    def detach_indexed_fraction(page_number, drawing, entries):
        from .source_fractions import indexed_fraction_members

        rule = drawing['rect']
        members = indexed_fraction_members([e for e in entries
                                            if e[0]['kind'] in {'body', 'caption'}
                                            and e[1] in e[0]['parts']], rule)
        if not members:
            return None
        # 小字号分母的末尾可能被 MuPDF 与邻近正常字号正文拼成同一个
        # run。按已确认字形逐段拆分，保留正文及其实际基线。
        selected = {id(e[2]) for e in members}
        touched = {id(e[0]): e[0] for e in members}.values()
        for block in touched:
            residue = [part for part in block['parts']
                       if any(id(c) not in selected and c['text'].strip() for c in part['chars'])]
            # 拆分后不能把仅存的固定片段留在正文类别，否则分组无法覆盖。
            if residue and all(p['fixed'] for p in residue):
                return None
        parts = []
        for block in touched:
            remaining = []
            for part in block['parts']:
                if not any(id(c) in selected for c in part['chars']):
                    remaining.append(part)
                    continue
                runs = groupby(enumerate(part['chars']), key=lambda item: id(item[1]) in selected)
                for fixed, group in runs:
                    indices = [index for index, _ in group]
                    piece = slice_part(part, indices[0], indices[-1]+1)
                    if fixed:
                        parts.append({**piece, 'fixed': True})
                    elif piece['text'].strip():
                        remaining.append(piece)
            block['parts'] = remaining
            block['text'] = _plain(' '.join(p['text'] for p in remaining))
            if remaining:
                bounds = fitz.Rect(remaining[0]['rect'])
                for part in remaining[1:]:
                    bounds |= fitz.Rect(part['rect'])
                block['rect'] = list(bounds)
        half = drawing['width']/2
        bounds = fitz.Rect(rule.x0, rule.y0-half, rule.x1, rule.y1+half)
        for part in parts:
            bounds |= fitz.Rect(part['rect'])
        value = _plain(' '.join(p['text'] for p in parts))
        return {**members[0][0], 'id': segment_id(json.dumps([page_number, list(bounds), value])),
                'kind': 'formula', 'rect': list(bounds), 'text': value, 'parts': parts,
                'native_indexed_fraction': True}

    detached = []
    glyph_cache = {}
    with open_source_pdf(source) as document:
        for number, page in enumerate(document, 1):
            entries = []
            if native_inline_math:
                from .font_geometry import _source_anchor_glyphs
                for block in blocks:
                    if block['page'] != number or block['kind'] not in {'body', 'caption', 'formula'}:
                        continue
                    for part in block['parts']:
                        chars = [c for c in part['chars'] if c['text'].strip()]
                        glyphs = _source_anchor_glyphs(page, chars, glyph_cache)
                        if glyphs and len(glyphs) == len(chars):
                            entries.extend((block, part, c, fitz.Rect(g['rect']), g['size']) for c, g in zip(chars, glyphs))
            drawings = [d for d in page.get_drawings()
                        if d['type'] == 's' and len(d['items']) == 1 and d['items'][0][0] == 'l'
                        and d['rect'].height <= .01 and 5 < d['rect'].width < 100 and d['width'] <= 1]
            if native_inline_math >= 7 and include_label:
                remaining_drawings = []
                for drawing in drawings:
                    fraction = detach_indexed_fraction(number, drawing, entries)
                    if fraction:
                        detached.append(fraction)
                    else:
                        remaining_drawings.append(drawing)
                drawings = remaining_drawings
            candidates = [(b, p) for b in blocks if b['page'] == number
                          and b['kind'] in {'body', 'caption'} for p in b['parts'] if p['fixed']]
            for drawing in drawings:
                r = fitz.Rect(drawing['rect'])
                if native_inline_math and _short_overbar(entries, drawing, scripted_functions=native_inline_math >= 6):
                    # A proven overbar is not a fraction with a chemical script
                    # on the preceding prose line. Its complete label is bound
                    # by the movable-island pass, including a lowered w.
                    continue
                slices = []
                if glyph_structure:
                    # 分子可与 LMF = 或其他文字合成宽锚点；按横线内的真实
                    # 字形截取，不能放宽整个锚点左界而把邻近正文一并保护。
                    selected = []
                    for block, part in candidates:
                        if part not in block['parts']:
                            continue
                        chars = part['chars']
                        indices = [i for i, c in enumerate(chars) if c['text'].strip()
                                   and r.x0-1 <= c['rect'][0] and c['rect'][2] <= r.x1+1]
                        # 距横线近的基字只负责确认此数学 run 属于分式。
                        # _parts 已把同一物理行的相连数学字形绑定为 run；
                        # 一旦确认就保留横线范围内的整个 run，包括低位尾下标，
                        # 不能按每个字符到横线的距离再次截断分子或分母。
                        if not any(abs(chars[i]['origin'][1]-r.y0) <
                                   max(part['size'],chars[i]['rect'][3]-chars[i]['rect'][1])
                                   for i in indices):
                            continue
                        start, end = min(indices), max(indices)+1
                        prefix = ''.join(c['text'] for c in chars[:start])
                        label = re.search(r'(?<!\w)(?:[A-Z]{2,8}\s*)?=\s*$', prefix)
                        if include_label and label:
                            offsets = [0]
                            for char in chars[:start]:
                                offsets.append(offsets[-1]+len(char['text']))
                            if label.start() in offsets:
                                first = offsets.index(label.start())
                                label_chars = [c for c in chars[first:start] if c['text'].strip()]
                                if max(c['origin'][1] for c in label_chars)-min(c['origin'][1] for c in label_chars) < 1:
                                    start = first
                        anchor = slice_part(part, start, end)
                        selected.append((block, anchor))
                        slices.append((block, part, start, end, anchor))
                else:
                    selected = [(b, p) for b, p in candidates
                                if p in b['parts'] and p['rect'][0] >= r.x0-3*p['size']
                                and p['rect'][2] <= r.x1+1
                                and p['rect'][2] > r.x0
                                and abs(p['baseline']-r.y0) < 1.2*p['size']]
                # 必须实际有字形基线位于横线上下，且不是两条普通正文行。
                above = [p for _, p in selected if any(
                    r.x0-1 <= c['origin'][0] <= r.x1 and 0 < r.y0-c['origin'][1] < p['size']
                    for c in p['chars'] if c['text'].strip())]
                below = [p for _, p in selected if any(
                    r.x0-1 <= c['origin'][0] <= r.x1 and 0 < c['origin'][1]-r.y0 < p['size']
                    for c in p['chars'] if c['text'].strip())]
                if not above or not below or (not glyph_structure and len(selected) < 2):
                    continue
                if glyph_structure:
                    def embedded_in_prose(part):
                        block = next(b for b, p in selected if p is part)
                        neighbors = [p for p in block['parts'] if not p['fixed']
                                     and re.search(r'[A-Za-z]{2,}', p['text'])
                                     and abs(p['baseline']-part['baseline']) < .15*part['size']
                                     and abs(p['size']-part['size']) < .1*part['size']]
                        return (any(p['rect'][0] < part['rect'][0]
                                    and abs(part['rect'][0]-p['rect'][2]) < part['size'] for p in neighbors)
                                and any(p['rect'][2] > part['rect'][2]
                                        and abs(p['rect'][0]-part['rect'][2]) < part['size'] for p in neighbors))
                    # Two variables embedded in ordinary prose on both baselines
                    # are not a numerator/denominator. Keep their movable anchors;
                    # an underline between the lines must not remove either variable
                    # from the sentences sent for translation.
                    if all(embedded_in_prose(p) for p in above+below):
                        continue
                for block, part, start, end, anchor in slices:
                    index = block['parts'].index(part)
                    before = [slice_part(part, 0, start)] if start else []
                    after = [slice_part(part, end, len(part['chars']))] if end < len(part['chars']) else []
                    block['parts'][index:index+1] = before + [anchor] + after
                    candidates.extend((block, p) for p in before+after)
                if include_label:
                    # 紧邻等号的 LMF 等拉丁标识与分式一起保留，避免中文
                    # 段落变短后“LMF”和等号相隔数行。仅拆出同基线的
                    # 全大写词尾，前面的自然语言仍交给翻译，不猜变量名。
                    for block, anchor in list(selected):
                        if not anchor['text'].lstrip().startswith('='):
                            continue
                        index = block['parts'].index(anchor)
                        if index == 0:
                            continue
                        previous = block['parts'][index-1]
                        raw = ''.join(c['text'] for c in previous['chars'])
                        match = re.search(r'\b[A-Z]{2,8}$', raw)
                        equals = next((c for c in anchor['chars'] if c['text'] == '='), None)
                        if (previous['fixed'] or not match or not equals
                                or abs(previous['baseline']-equals['origin'][1]) > 1
                                or abs(previous['rect'][2]-anchor['rect'][0]) > 1):
                            continue
                        if match.start() == 0:
                            previous['fixed'] = True
                            selected.insert(0, (block, previous))
                            continue
                        label = {**previous, 'fixed': True, 'text': match.group(),
                                 'chars': previous['chars'][match.start():]}
                        box = fitz.Rect(label['chars'][0]['rect'])
                        for char in label['chars'][1:]:
                            box |= fitz.Rect(char['rect'])
                        label['rect'] = list(box)
                        previous['chars'] = previous['chars'][:match.start()]
                        previous['text'] = raw[:match.start()]
                        box = fitz.Rect(previous['chars'][0]['rect'])
                        for char in previous['chars'][1:]:
                            box |= fitz.Rect(char['rect'])
                        previous['rect'] = list(box)
                        block['parts'].insert(index, label)
                        selected.insert(0, (block, label))
                parts = [p for _, p in selected]
                bounds = fitz.Rect(parts[0]['rect'])
                for part in parts[1:]:
                    bounds |= fitz.Rect(part['rect'])
                if glyph_structure:
                    bounds |= fitz.Rect(r.x0, r.y0-max(.01, drawing['width']/2),
                                        r.x1, r.y1+max(.01, drawing['width']/2))
                value = ' '.join(p['text'] for p in parts)
                template = selected[0][0]
                detached.append({**template, 'id': segment_id(json.dumps([number, list(bounds), value])),
                                 'kind': 'formula', 'rect': list(bounds), 'text': value, 'parts': parts})
                for block, part in selected:
                    block['parts'].remove(part)
                    block['text'] = _plain(' '.join(p['text'] for p in block['parts']))
    blocks[:] = [b for b in blocks if b['parts']] + detached


def _detach_formula_openers(blocks):
    """把误挂在正文末尾的独立开括号归回相邻公式；原字符和坐标保持不变。"""
    # 原生块可把下一行公式的左括号挂到上一段末尾。若该独立左括号
    # 紧接同页的固定公式，原位保留它，不能把它移到中文段落末端。
    # 只接纳纯开括号和横向相邻证据，不扩大到普通文字或完整行内式。
    formulas = [b for b in blocks if b['kind'] == 'formula']
    detached = []
    for body in blocks:
        if body['kind'] != 'body' or len(body['parts']) < 2:
            continue
        part = body['parts'][-1]
        if not part['fixed'] or not re.fullmatch(r'[({\[]', part['text'].strip()):
            continue
        a = fitz.Rect(part['rect'])
        if not any(f['page'] == body['page'] and 0 <= f['rect'][0]-a.x1 < .5*part['size']
                   and min(a.y1,f['rect'][3]) > max(a.y0,f['rect'][1]) for f in formulas):
            continue
        body['parts'] = body['parts'][:-1]
        # parts 已是标准化文本 run，坐标键为 rect；原始 chars 才使用 bbox。
        # 去掉独立括号后用剩余 run 的边界重算正文框，不能沿用含公式的旧框。
        bounds = fitz.Rect(body['parts'][0]['rect'])
        for remaining_part in body['parts'][1:]:
            bounds |= fitz.Rect(remaining_part['rect'])
        body['rect'] = list(bounds)
        body['text'] = _plain(' '.join(p['text'] for p in body['parts']))
        detached.append({**body, 'id': segment_id(json.dumps([part['page'], part['rect'], part['text']])),
                         'kind': 'formula', 'parts': [part], 'rect': part['rect'], 'text': part['text']})
    blocks.extend(detached)


def _split_table_title_label(lines):
    """确认同一原生文字块中紧邻的表号和独立斜体题名。"""
    if len(lines) != 2 or any(tuple(line['dir']) != (1, 0) for line in lines):
        return None
    label, title = lines
    label_spans, title_spans = [
        [span for span in line['spans'] if any(c['c'].strip() for c in span['chars'])]
        for line in lines
    ]
    label_chars = [c for span in label_spans for c in span['chars'] if c['c'].strip()]
    value = _plain(''.join(c['c'] for span in label_spans for c in span['chars']))
    if (not re.fullmatch(r'Table\s+\d+[.:]?', value, re.I)
            or not all(_bold(span, paragraph=True) for span in label_spans)
            or not title_spans or not all(span['flags'] & fitz.TEXT_FONT_ITALIC
                                          or re.fullmatch(r'AdvOT[^.]+\.I(?:\+[A-Za-z0-9]+)?', span['font'])
                                          for span in title_spans)):
        return None
    return fitz.Rect(_rect_union(label_chars))


def _recover_table_titles(page, raw, boxes, page_regions, *, split_titles=False):
    """仅从粗表框扣除视觉检测和原生文字共同确认的独立表题窗口。"""
    captions = [fitz.Rect(r['rect']) for r in page_regions if r['kind'] == 'table_caption']
    if not captions:
        return boxes, set()
    tables = [fitz.Rect(b['rect']) for b in boxes if b['kind'] == 'table']
    lines = [line for native in raw for line in native.get('lines', [])]
    holes = []
    split_title_lines = set()
    for native in raw:
        native_lines = native.get('lines', [])
        label = _split_table_title_label(native_lines) if split_titles else None
        if label is None and len(native_lines) != 1:
            continue
        line = native_lines[-1]
        chars = [c for s in line['spans'] for c in s['chars']]
        value = _plain(''.join(c['c'] for c in chars))
        if (tuple(line['dir']) != (1, 0)
                or (label is None and not re.match(r'^Table\s+\d+\s*[.:]\s+\w', value, re.I))
                or (label is not None and len(re.findall(r'[A-Za-z]{2,}', value)) < 2)):
            continue
        rect = fitz.Rect(_rect_union([c for c in chars if c['c'].strip()]))
        area = rect.get_area()
        title_tables = [r for r in tables if 0 <= rect.y0 - r.y0 <= rect.height
                        and (rect & r).get_area() >= .8 * area]
        if not (area and title_tables and any(
                (rect & r).get_area() >= .8 * area
                and (label is None or (label & r).get_area() >= .8 * label.get_area()) for r in captions)):
            continue
        if label is not None:
            # 两行同起点且间隔小。原生实心横线须在题名墨迹下方并横跨表头，
            # 才能证明这是被粗表框吞入的外部题名，表内行名仍留在保护区。
            if (len(title_tables) != 1 or abs(label.x0 - rect.x0) > .5
                    or not 0 <= rect.y0 - label.y1 <= .5 * rect.height
                    or title_tables[0].y0 < label.y1):
                continue
            table = title_tables[0]
            if not any(d['type'] == 'f' and d['fill_opacity'] == 1 and d['fill'] and max(d['fill']) < .5
                       and len(d['items']) == 1 and d['items'][0][0] == 're'
                       and 0 < d['rect'].height <= 1 and .5 < d['rect'].y0 - rect.y1 <= rect.height
                       and d['rect'].x0 <= rect.x0 and d['rect'].x1 >= rect.x1
                       and d['rect'].width >= .8 * table.width for d in page.get_drawings()):
                continue
        # 排字时会在障碍物周围补半点间距。只在无其他字框/保护对象的
        # 独立标题带留出这半点，表体、分隔线和底色仍按原页校验。
        hole = rect + (-.5, -.5, .5, .5)
        if (any(other is not line and hole.intersects(fitz.Rect(other['bbox'])) for other in lines)
                or any(b['kind'] not in {'caption', 'table'} and hole.intersects(fitz.Rect(b['rect']))
                       for b in boxes)):
            continue
        holes.append(hole)
        if label is not None:
            split_title_lines.add(tuple(line['bbox']))
    if not holes:
        return boxes, split_title_lines
    return [piece for box in boxes for piece in (
        [{**box, 'rect': list(r)} for r in subtract_rectangles(box['rect'], holes)]
        if box['kind'] == 'table' else [box])], split_title_lines


def _recover_figure_caption_continuations(page, raw, boxes, preceding_blocks, preceding_regions):
    """从误判的页脚框恢复前页明确图号的跨页说明。"""
    from .caption_labels import caption_body, source_caption_label

    footers = [fitz.Rect(b['rect']) for b in boxes if b['kind'] == 'header-footer']
    if not footers:
        return boxes

    def figure_label(text):
        label = source_caption_label(text)
        if label is not None and label.kind == '图' and re.fullmatch(r'\s*[.：:|]\s*', caption_body(text)[0]):
            return label
        return None

    previous_figures = [fitz.Rect(r['rect']) for r in preceding_regions if r['kind'] == 'figure']
    labels = set()
    for block in preceding_blocks:
        if block['kind'] != 'caption':
            continue
        label = figure_label(block['text'])
        if label is None:
            continue
        rect = fitz.Rect(block['rect'])
        if any(f.x0 <= rect.x0 and rect.x1 <= f.x1
               and 0 <= rect.y0 - f.y1 <= 3 * rect.height for f in previous_figures):
            labels.add(label)
    if not labels:
        return boxes

    holes = []
    for block in raw:
        lines = block.get('lines', [])
        if len(lines) < 2 or any(tuple(line['dir']) != (1, 0) for line in lines):
            continue
        spans = [s for s in lines[0]['spans'] if any(c['c'].strip() for c in s['chars'])]
        if len(spans) < 2 or not _bold(spans[0], paragraph=True):
            continue
        label = figure_label(''.join(c['c'] for c in spans[0]['chars']))
        if label not in labels:
            continue
        rect = fitz.Rect(block['bbox'])
        hole = rect + (-.5, -.5, .5, .5)
        # 图号、前页图形和原生图注段都要一致。只扣掉图注及排字所需的
        # 半点间距，页眉页脚、页侧出版声明和任何相邻图形仍原样保护。
        if (rect.y0 < 65 or rect.y1 > page.rect.y1 - 30
                or not any(f.contains(rect) for f in footers)
                or any(other is not block and other.get('lines') and hole.intersects(fitz.Rect(other['bbox']))
                       for other in raw)
                or any(b['kind'] != 'header-footer' and hole.intersects(fitz.Rect(b['rect'])) for b in boxes)):
            continue
        holes.append(hole)
    if not holes:
        return boxes
    return [piece for box in boxes for piece in (
        [{**box, 'rect': list(r)} for r in subtract_rectangles(box['rect'], holes)]
        if box['kind'] == 'header-footer' else [box])]


def _trim_raster_figure_captions(page, raw, page_regions, images):
    """在原位图下方、原生图题明确的无图形尾带内，修正粗略的视觉图框。"""
    captions = [fitz.Rect(r['rect']) for r in page_regions if r['kind'] == 'figure_caption']
    figures = [fitz.Rect(r['rect']) & page.rect for r in page_regions if r['kind'] == 'figure']
    if not captions or not figures or not images:
        return {}
    raster = [fitz.Rect(r['rect']) for r in images]
    lines = []
    for block in raw:
        for line in block.get('lines', []):
            chars = [c for span in line['spans'] for c in span['chars'] if c['c'].strip()]
            if chars:
                lines.append((fitz.Rect(_rect_union(chars)), line))

    def in_caption(rect, line):
        return (tuple(line['dir']) == (1, 0) and rect.get_area() > 0
                and any((rect & caption).get_area() >= .8 * rect.get_area() for caption in captions))

    headings = []
    for rect, line in lines:
        if in_caption(rect, line):
            value = _plain(''.join(c['c'] for span in line['spans'] for c in span['chars']))
            if (APPENDIX_CAPTION.match(value)
                    and re.match(r'^(?:(?:Extended Data|Supplementary)\s+)?Fig', value, re.I)):
                headings.append(rect)
    if not headings:
        return {}

    # 使用实际涂绘范围，细分隔线、矢量面板和第二个位图即使非文字也会阻止裁减。
    artwork = [fitz.Rect(bounds) for kind, bounds in page.get_bboxlog()
               if kind in {'fill-image', 'fill-path', 'stroke-path', 'fill-shade'}]
    trimmed = {}
    for figure in figures:
        matches = [head for head in headings if (head & figure).get_area() >= .8 * head.get_area()]
        if len(matches) != 1:
            continue
        head = matches[0]
        # 图题紧贴足以解释粗图框宽度的源位图；上方的图中文字和位图仍受保护。
        if not any(figure.contains(image) and image.width >= .8 * figure.width
                   and .5 <= head.y0 - image.y1 <= head.height for image in raster):
            continue
        tail = fitz.Rect(figure.x0, head.y0 - .5, figure.x1, figure.y1)
        if (any(tail.intersects(rect) for rect in artwork)
                or any(tail.intersects(rect) and not in_caption(rect, line) for rect, line in lines)):
            continue
        trimmed[tuple(figure)] = [figure.x0, figure.y0, figure.x1, tail.y0]
    return trimmed


def _native_drop_caps(page, raw, page_regions, paint, font_cache):
    """定位独立大写字与环绕小字的原生段，记录单独的墨迹删除范围。"""
    prose = [fitz.Rect(r['rect']) for r in page_regions if r['kind'] == 'plain text']
    if not prose:
        return {}
    from .font_geometry import source_anchor_ink_rectangles

    matches = {}
    for native in raw:
        lines = native.get('lines', [])
        if len(lines) != 1 or tuple(lines[0]['dir']) != (1, 0):
            continue
        spans = lines[0]['spans']
        if len(spans) != 1 or len(spans[0]['chars']) != 1:
            continue
        span = spans[0]
        char = span['chars'][0]
        letter, (x, baseline) = char['c'], char['origin']
        if not re.fullmatch(r'[A-Z]', letter) or all(paint.get(
                (ord(letter), round(x, 3), round(baseline, 3)), [True])):
            continue
        a = fitz.Rect(char['bbox'])
        if span['size'] < 20:
            continue
        source_char = {'text': letter, 'origin': list(char['origin']), 'rect': list(a)}
        ink = source_anchor_ink_rectangles(page, [source_char], font_cache)
        if not ink or ink[0].is_empty:
            continue
        r = ink[0]
        for target in raw:
            rows = target.get('lines', [])
            if len(rows) < 3 or any(tuple(line['dir']) != (1, 0) for line in rows[:3]):
                continue
            first = rows[0]
            first_value = ''.join(c['c'] for s in first['spans'] for c in s['chars'])
            size = median(s['size'] for s in first['spans'])
            b = fitz.Rect(first['bbox'])
            if not (re.match(r'^[a-z]{2,}\s+\w', first_value)
                    and span['size'] >= 2.5 * size and 0 <= b.x0 - r.x1 < size
                    and abs(r.y0 - b.y0) < .6 * size
                    and any(rect.contains(r) and (rect & b).get_area() >= .8 * b.get_area()
                            for rect in prose)):
                continue
            # 首字下沉排版的续行先绕字，基线与大字底端齐平，之后回到
            # 左栏，且该行的完整字框在首字墨迹下方。不能凭单行邻近接公式。
            wrapped = 0
            for row in rows:
                if abs(row['bbox'][0] - b.x0) > .25 * size or row['bbox'][1] > baseline:
                    break
                wrapped += 1
            if not 2 <= wrapped <= 4 or wrapped == len(rows):
                continue
            last = rows[wrapped - 1]
            following = fitz.Rect(rows[wrapped]['bbox'])
            if (abs(last['spans'][0]['origin'][1] - baseline) > .3 * size
                    or not a.x0 - .5 * size <= following.x0 <= a.x1
                    or following.y0 <= r.y1 or following.y0 - r.y1 > size):
                continue
            matches.setdefault(id(target), []).append((wrapped, list(lines[0]['bbox']), {
                'page': page.number + 1, 'rect': list(r), 'text': letter, 'chars': [source_char]}))
    claims = [values[0][1] for values in matches.values() if len(values) == 1]
    return {target: values[0] for target, values in matches.items()
            if len(values) == 1 and claims.count(values[0][1]) == 1}


def _join_inline_fragments(blocks):
    """合并被 PDF 拆块的单一正文行，避免中线排序把谓语移到别的段落。

    必须同时有同行、近邻、同字号字重及邻近宽正文边界四种证据。
    通栏标题不能充当宽正文证据，真正双栏的独立栏链保持原样；这不是
    全页分栏重建。只合并逻辑块，原 parts、字符坐标和字形对象均不变。
    """
    def metrics(block):
        ordinary = [p for p in block['parts'] if not p['fixed']]
        if block['kind'] != 'body' or block.get('heading') or block.get('list_start') or not ordinary:
            return None
        size = median(p['size'] for p in ordinary)
        bold = {p['bold'] for p in ordinary}
        if len(bold) != 1 or True in bold:
            return None
        return ordinary, size

    remaining = list(blocks)
    for left in list(remaining):
        if left not in remaining:
            continue
        lm = metrics(left)
        if lm is None:
            continue
        ordinary, size = lm
        baseline = median(p['baseline'] for p in ordinary)
        if any(abs(p['baseline']-baseline) >= .2*size for p in ordinary):
            continue
        a = fitz.Rect(left['rect'])
        candidates = sorted((b for b in remaining if b is not left and b['page'] == left['page']
                             and 0 <= b['rect'][0]-a.x1 <= size), key=lambda b:b['rect'][0])
        for right in candidates:
            rm = metrics(right)
            if rm is None:
                continue
            prose, other_size = rm
            b = fitz.Rect(right['rect'])
            if (abs(size-other_size) >= .25 or b.x1-a.x0 <= .5*left['page_width']
                    or any(abs(p['baseline']-baseline) >= .2*size for p in prose)):
                continue
            # 一条正常字号的宽正文须在上下八个字号内，并左右覆盖该行。
            # 通栏标题的字号/字重或邻近正文的真正双栏几何均不会满足它。
            peers = [p for p in remaining if p is not left and p is not right
                     and p['page'] == left['page'] and metrics(p) is not None]
            if not any(abs(metrics(p)[1]-size) < .25
                       and p['rect'][2]-p['rect'][0] > .5*left['page_width']
                       and abs(p['rect'][0]-a.x0) < size and abs(p['rect'][2]-b.x1) < size
                       and -8*size < p['rect'][1]-a.y1 < 8*size for p in peers):
                continue
            rect = list(a | b)
            value = _plain(left['text']+' '+right['text'])
            left.update(rect=rect, text=value, parts=left['parts']+right['parts'],
                        id=segment_id(json.dumps([left['page'], rect, value], ensure_ascii=False)))
            remaining.remove(right)
            break
    return remaining


def _split_table_unit_parts(left, right):
    """核对被上标拆成原生块的表题，以原字符构造不可拆分的单位锚点。"""
    tail = left['parts'][-1]
    # 只涵盖登记的科学单位符号、单个负指数，以及明确闭合的括注。
    unit = re.search(r'\((?:W|MW|J|g|kg|mol|µmol|μmol|Pa|K)\s+(?:k?m|[cm]m|s|h|d)$', tail['text'])
    if unit is None or tail['fixed'] or len(right['parts']) < 3:
        return None
    script, prose = right['parts'][:2]
    if (not script['fixed'] or script.get('strokes') or script.get('source_url')
            or prose['fixed'] or not re.fullmatch(r'[−-][1-9][0-9]?\)', script['text'])
            or not re.match(r'^\.\s+[A-Z]', prose['text']) or prose['bold'] != tail['bold']):
        return None
    start = unit.start()
    before, base = tail['chars'][:start], tail['chars'][start:]
    exponent = script['chars']
    if (not ''.join(c['text'] for c in before).strip() or ''.join(c['text'] for c in base) != unit[0]
            or ''.join(c['text'] for c in exponent) != script['text']):
        return None
    size, baseline = tail['size'], tail['baseline']
    a, b = fitz.Rect(left['rect']), fitz.Rect(right['rect'])
    # 字序、原点、字号与紧邻墨迹共同区分同一物理行和偶然并排的另一块。
    if (not .45*size <= script['size'] <= .85*size or abs(prose['size']-size) > .1
            or any(abs(p['baseline']-baseline) > .06*size for p in left['parts'])
            or any(abs(c['origin'][1]-baseline) > .06*size for c in (*base, exponent[-1]))
            or any(not .18*size <= baseline-c['origin'][1] <= .65*size for c in exponent[:-1])
            or abs(prose['baseline']-baseline) > .06*size
            or any(not -.06*size <= q['rect'][0]-p['rect'][2] <= .15*size
                   for p, q in zip(base+exponent, base[1:]+exponent+[prose]))
            or not a.x0 <= b.x0 <= a.x0+2*size
            or not any(.85*size < p['baseline']-baseline < 1.65*size and abs(p['rect'][0]-b.x0) < .06*size
                       for p in right['parts'][2:] if not p['fixed'])):
        return None
    # 保留原字形原点和全部字符，包括括号与单位间的原空格。作为一个
    # 锚点重放，换行时也不能拆开量纲符号和上标。
    prefix = {**tail, 'text': tail['text'][:start], 'chars': before,
              'rect': [*tail['rect'][:2], before[-1]['rect'][2], tail['rect'][3]]}
    anchor = {**script, 'text': unit[0]+script['text'], 'chars': base+exponent,
              'rect': list(fitz.Rect(base[0]['rect']) | fitz.Rect(script['rect'])),
              'size': size, 'baseline': baseline, 'scripted_table_unit': True}
    return [*left['parts'][:-1], prefix, anchor, *right['parts'][1:]]


def _join_split_table_units(blocks, protected):
    """合并唯一原表上方的同行表题和上标所在续写块，保护区坐标保持原样。"""
    remaining = list(blocks)
    for left in blocks:
        if (left['kind'] != 'caption' or left.get('local_rotation') or not left['parts']
                or not re.match(r'^Table\s+\d+\s*[.:]\s+', left['text'])):
            continue
        page = left['page']
        peers = [b for b in remaining if b is not left and b['page'] == page]
        page_protected = [r for r in protected if r['page'] == page]
        matches = []
        for right in peers:
            if right['kind'] != 'caption' or right.get('local_rotation') or not right['text'].startswith(('−', '-')):
                continue
            parts = _split_table_unit_parts(left, right)
            if parts is None:
                continue
            box = fitz.Rect(left['rect']) | fitz.Rect(right['rect'])
            size = left['parts'][-1]['size']
            tables = [r['rect'] for r in page_protected if r['kind'] == 'table']
            # 同一物理表的上外缘紧邻并横跨表头。有其他内容或保护对象
            # 穿过合成框时，继续原本的独立排版。
            if sum(abs(r[0]-box.x0) < size and r[2] >= box.x1-.2*size
                   and 0 <= r[1]-box.y1 < size for r in tables) != 1:
                continue
            if any(box.intersects(fitz.Rect(r['rect'])) for r in [*page_protected, *peers] if r is not right):
                continue
            matches.append((right, list(box), parts))
        if len(matches) == 1:
            right, rect, parts = matches[0]
            value = left['text'] + right['text']
            left.update(rect=rect, text=value, parts=parts,
                        id=segment_id(json.dumps([page, rect, value], ensure_ascii=False)))
            remaining.remove(right)
    return remaining


def _join_math_line_fragments(blocks):
    """沿有原生笔画和字形证据的行内公式，接回同一物理行的相邻原块。"""
    def single_line(block):
        # 至少一侧须本身是单行碎片，不能借一处接触合并两个多行段落。
        # 上下标的独立基线不代表另一正文行。
        parts = [p for p in block['parts'] if not p['fixed'] or p.get('math_island')]
        return bool(parts) and max(p['baseline'] for p in parts)-min(p['baseline'] for p in parts) < .2*max(p['size'] for p in parts)

    remaining = list(blocks)
    while True:
        for left in remaining:
            if left['kind'] not in {'body', 'caption'} or left.get('heading'):
                continue
            left_is_single_line = single_line(left)
            right = next((block for block in remaining
                          if block is not left and not block.get('heading')
                          and (block['page'], block['kind']) == (left['page'], left['kind'])
                          and (left_is_single_line or single_line(block))
                          and any(
                              (a.get('math_island') or b.get('math_island'))
                              and abs(a['baseline']-b['baseline']) < .2*max(a['size'], b['size'])
                              and 0 <= max(b['rect'][0]-a['rect'][2], a['rect'][0]-b['rect'][2])
                              < max(a['size'], b['size'])
                              for a in left['parts'] for b in block['parts'])), None)
            if right is None:
                continue
            parts = left['parts'] + right['parts']
            baselines = [p['baseline'] for p in parts if not p['fixed'] or p.get('math_island')]

            def order(part):
                # 上下标跟随最近的正文/公式基线，同一行按 x 排序。
                # 只改变 parts 顺序，保留原字形和笔画用于擦除与重放。
                baseline = min(baselines, key=lambda y: abs(y-part['baseline']))
                if abs(baseline-part['baseline']) >= .7*part['size']:
                    baseline = part['baseline']
                return round(baseline, 1), part['rect'][0]

            parts.sort(key=order)
            rect = list(fitz.Rect(left['rect']) | fitz.Rect(right['rect']))
            value = _plain(' '.join(p['text'] for p in parts))
            left.update(parts=parts, rect=rect, text=value,
                        id=segment_id(json.dumps([left['page'], rect, value], ensure_ascii=False)))
            remaining.remove(right)
            break
        else:
            return remaining


def _preserve_vector_math(source, blocks, *, filled_fractions=False, scripted_overbars=False):
    """将可核验的行内公式连同原生笔画绑定为一个锚点。

    以实际原字形、笔画和相邻同基线正文判定公式边界。独立公式原位保留，
    行内公式随对应中文段落移动，未知字形仍交给源预检处理。
    """
    from .font_geometry import _source_anchor_glyphs
    protected, detached, cache = [], [], {}

    def semantic(char):
        return char.get('semantic_text', char['text'])

    def detach(number, selected, drawings, ink, overbar_context=None):
        selected_ids = {id(e[2]) for e in selected}
        parts = []
        template = selected[0][0]
        bounds = fitz.Rect(ink)
        for drawing in drawings:
            r = fitz.Rect(drawing['rect'])
            half = .5*(drawing['width'] or 0)
            bounds |= fitz.Rect(r.x0, r.y0-half, r.x1, r.y1+half)
        # 行内公式左右有紧邻同基线的正文，以实际正文片段取证。
        # 整段外框过宽，容易把邻近的独立公式误判成行内公式。
        neighbours = []
        for block in [b for b in blocks if b['page'] == number]:
            remaining = []
            for part in block['parts']:
                if part.get('math_island') and not any(id(c) in selected_ids for c in part['chars']):
                    remaining.append(part)
                    continue
                runs = []
                for char in part['chars']:
                    fixed = id(char) in selected_ids
                    if not runs or runs[-1][0] != fixed:
                        runs.append((fixed, []))
                    runs[-1][1].append(char)
                for fixed, chars in runs:
                    piece_rect = fitz.Rect(chars[0]['rect'])
                    for char in chars[1:]:
                        piece_rect |= fitz.Rect(char['rect'])
                    piece = {**part, 'chars': chars, 'rect': list(piece_rect),
                             'text': ''.join(semantic(c) for c in chars)}
                    if fixed:
                        parts.append({**piece, 'fixed': True})
                    elif piece['text'].strip():
                        remaining.append(piece)
                        if block['kind'] in {'body', 'caption'} and not piece['fixed']:
                            baseline = piece['baseline']
                            rect, size = fitz.Rect(piece['rect']), piece['size']
                            gap = max(bounds.x0-rect.x1, rect.x0-bounds.x1, 0)
                            if (bounds.y0 <= baseline <= bounds.y1+.2*size and gap < size
                                    and (rect.x1 <= bounds.x0+.5 or rect.x0 >= bounds.x1-.5)
                                    and (re.search(r'[A-Za-z]{2,}', piece['text']) or
                                         re.fullmatch(r'[\s,;().]+', piece['text']) and
                                         any(not p['fixed'] and re.search(r'[A-Za-z]{2,}', p['text'])
                                             for p in block['parts']))):
                                neighbours.append((gap, block, piece))
            if len(remaining) != len(block['parts']) or any(
                    id(c) in selected_ids for p in block['parts'] for c in p['chars']):
                block['parts'] = remaining
                block['text'] = _plain(' '.join(p['text'] for p in remaining))
                if remaining:
                    block_rect = fitz.Rect(remaining[0]['rect'])
                    for part in remaining[1:]:
                        block_rect |= fitz.Rect(part['rect'])
                    block['rect'] = list(block_rect)
        value = _plain(' '.join(p['text'] for p in parts))
        if len(drawings) == 1 and drawings[0]['type'] == 'f':
            # 分隔符仅表示模型上下文中的微分商。落盘仍用两行原字形与源分数线。
            bar = drawings[0]['rect']
            rows = [sorted((e for e in selected if (e[2]['origin'][1] < bar.y0) == above),
                           key=lambda e: e[2]['origin'][0]) for above in (True, False)]
            value = '/'.join(''.join(semantic(e[2]) for e in row) for row in rows)
        if neighbours:
            from .inline_vectors import select_strokes
            _, owner, prose = min(neighbours, key=lambda item: item[0])
            strokes = select_strokes(page, drawings)
            compact = re.sub(r'\s+', '', value)
            short_bar = len(drawings) == 1 and re.fullmatch(
                r'(?:pH[∗*]?(?:w|Md|Mo)?|AWC(?:Md|Mo)?|[A-Za-zα-ωΑ-Ω]{1,3}[∗*]?)', compact)
            # 上划线记法用于模型上下文，实际仍重放原字形和原路径。
            if overbar_context is not None:
                value = overbar_context
            elif short_bar:
                value = r'\overline{' + compact + '}'
            anchor = {**parts[0], 'fixed': True, 'text': value, 'rect': list(bounds),
                      'chars': [c for p in parts for c in p['chars']],
                      'baseline': prose['baseline'], 'size': prose['size'],
                      'strokes': strokes, 'math_island': True}
            # 分数线可能伸入相邻正文的排版空格；按非空文字的位置排列，
            # 避免将分式插到「estimated from Eq.」之后。旧描边公式保持原约定。
            def edge(part, side):
                if drawings[0]['type'] == 'f':
                    boxes = [c['rect'][side] for c in part['chars'] if semantic(c).strip()]
                    if boxes:
                        return min(boxes) if side == 0 else max(boxes)
                return part['rect'][side]

            before = [i for i, p in enumerate(owner['parts'])
                      if abs(p['baseline']-prose['baseline']) < .6*prose['size']
                      and edge(p, 0) >= bounds.x1-.5]
            after = [i for i, p in enumerate(owner['parts'])
                     if abs(p['baseline']-prose['baseline']) < .6*prose['size']
                     and edge(p, 2) <= bounds.x0+.5]
            index = min(before) if before else max(after)+1
            owner['parts'].insert(index, anchor)
            owner['rect'] = list(fitz.Rect(owner['rect']) | bounds)
            owner['text'] = _plain(' '.join(p['text'] for p in owner['parts']))
            return
        detached.append({**template, 'id': segment_id(json.dumps([number, list(bounds), value])),
                         'kind': 'formula', 'parts': parts, 'text': value, 'rect': list(bounds)})
        protected.append({'page': number, 'rect': list(bounds), 'kind': 'formula'})

    with open_source_pdf(source) as document:
        for number, page in enumerate(document, 1):
            drawings = [d for d in page.get_drawings() if d['type'] == 's' and len(d['items']) == 1
                        and d['items'][0][0] == 'l' and fitz.Rect(d['rect']).height < .01
                        and 5 < fitz.Rect(d['rect']).width < 150 and d['width'] <= 1]
            fractions = {}
            if filled_fractions:
                fractions = {tuple(c['fraction_bar']): [] for b in blocks if b['page'] == number
                             for p in b['parts'] for c in p['chars'] if 'fraction_bar' in c}
            if not drawings and not fractions:
                continue
            entries = []
            for block in blocks:
                if block['page'] != number or block['kind'] not in {'body', 'caption', 'formula'}:
                    continue
                for part in block['parts']:
                    chars = [c for c in part['chars'] if semantic(c).strip()]
                    glyphs = _source_anchor_glyphs(page, chars, cache)
                    if not glyphs or len(glyphs) != len(chars):
                        if any('fraction_bar' in c for c in chars):
                            raise ValueError(f'第 {number} 页行内分式含未能绑定原始字体的字形')
                        continue
                    entries.extend((block, part, char, fitz.Rect(glyph['rect']), glyph['size'])
                                   for char, glyph in zip(chars, glyphs))
            used = set()
            if fractions:
                for entry in entries:
                    if 'fraction_bar' in entry[2]:
                        fractions[tuple(entry[2]['fraction_bar'])].append(entry)
                for drawing in page.get_drawings():
                    selected = fractions.get(tuple(drawing['rect']))
                    if not selected or drawing['type'] != 'f' or any(e[0]['kind'] == 'formula' for e in selected):
                        continue
                    bounds = fitz.Rect(drawing['rect'])
                    for entry in selected:
                        bounds |= entry[3]
                    detach(number, selected, [drawing], bounds)
                    used.update(id(e[2]) for e in selected)
            for formula in [b for b in blocks if b['page'] == number and b['kind'] == 'formula'
                            and '=' in b['text'] and not b.get('native_indexed_fraction')]:
                members = [e for e in entries if e[0] is formula]
                equals = next((e for e in members if semantic(e[2]) == '='), None)
                if equals is None:
                    continue
                size, baseline = equals[1]['size'], equals[2]['origin'][1]
                paths = [d for d in drawings if fitz.Rect(formula['rect']).contains(fitz.Point(
                    (d['rect'][0]+d['rect'][2])/2, d['rect'][1]))]
                if not paths or not any(e[2]['origin'][1] > paths[0]['rect'][1] for e in members):
                    continue
                cursor, prefix = equals[3].x0, []
                for entry in sorted((e for e in entries if e[0] is not formula and
                                     e[3].x1 <= cursor and abs(e[2]['origin'][1]-baseline) < .8*size),
                                    key=lambda e:e[3].x1, reverse=True):
                    if cursor-entry[3].x1 > .7*size:
                        break
                    if not entry[1]['fixed']:
                        if semantic(entry[2]) == '(' and prefix:
                            prefix.append(entry)
                        break
                    prefix.append(entry); cursor = entry[3].x0
                value = ''.join(semantic(e[2]) for e in reversed(prefix))
                if not prefix or not re.fullmatch(r'\(?[A-Za-zα-ωΑ-Ω0-9−-]+',value):
                    continue
                selected = members+prefix
                if value.startswith('('):
                    right = max(e[3].x1 for e in members)
                    closer = next((e for e in entries if semantic(e[2]) == ')'
                                   and 0 <= e[3].x0-right < .7*size
                                   and abs(e[2]['origin'][1]-baseline) < .2*size),None)
                    if closer is None:
                        continue
                    selected.append(closer)
                bounds = fitz.Rect(selected[0][3])
                for entry in selected[1:]: bounds |= entry[3]
                detach(number,selected,paths,bounds)
                used.update(id(e[2]) for e in selected)
            brackets = [e for e in entries if e[2].get('semantic_text') in {'(', ')'}
                        and e[3].height > 1.5*e[1]['size']]
            for left in sorted(brackets, key=lambda e: e[3].x0):
                if semantic(left[2]) != '(' or id(left[2]) in used:
                    continue
                size = left[1]['size']
                rights = [e for e in brackets if semantic(e[2]) == ')' and e[3].x0 > left[3].x1
                          and max(abs(e[3][i]-left[3][i]) for i in (1,3)) < .15*size]
                for right in sorted(rights, key=lambda e: e[3].x0, reverse=True):
                    area = fitz.Rect(left[3].x0, left[3].y0-.3*size, right[3].x1, right[3].y1)
                    selected = [e for e in entries if id(e[2]) not in used
                                and left[2]['origin'][1]-.35*size <= e[2]['origin'][1] <= area.y1+.15*size
                                and e[3].y0 >= area.y0 and e[3].y1 <= area.y1+.1*size
                                and area.x0-.2*size <= e[3].x0 and e[3].x1 <= area.x1+.2*size]
                    value = ''.join(semantic(e[2]) for e in selected)
                    paths = [d for d in drawings if area.x0 <= d['rect'][0]
                             and d['rect'][2] <= area.x1 and area.y0 <= d['rect'][1] <= area.y1]
                    if (not paths or '=' not in value or not value.isprintable()
                            or any(w not in {'pH', 'log'} for w in re.findall(r'[A-Za-z]{2,}', value))):
                        continue
                    bounds = fitz.Rect(selected[0][3])
                    for entry in selected[1:]:
                        bounds |= entry[3]
                    detach(number, selected, paths, bounds)
                    used.update(id(e[2]) for e in selected)
                    break
            for root in [e for e in entries if semantic(e[2]) == '√' and id(e[2]) not in used]:
                size = root[1]['size']
                bars = [d for d in drawings if abs(d['rect'][0]-root[3].x1) < .3*size
                        and abs(d['rect'][1]-root[3].y0) < .15*size]
                if len(bars) != 1:
                    continue
                bar = fitz.Rect(bars[0]['rect'])
                operand = [e for e in entries if id(e[2]) not in used and e is not root
                           and bar.x0-.1*size <= e[3].x0 and e[3].x1 <= bar.x1+.1*size
                           and bar.y0 < e[3].y0 < bar.y0+1.2*size and e[3].y1 <= bar.y0+1.5*size]
                value = ''.join(semantic(e[2]) for e in operand)
                if (not operand or not re.fullmatch(r'[0-9α-ωΑ-ΩA-Za-z+−×·*/.()]+', value)
                        or any(len(w) > 3 for w in re.findall(r'[A-Za-z]+', value))):
                    continue
                selected = [root, *operand]
                # 同基线且间距紧邻的等式前缀属于同一个根式，遇普通正文即结束。
                baseline = max(e[2]['origin'][1] for e in operand)
                cursor, prefix = root[3].x0, []
                for entry in sorted((e for e in entries if e[3].x1 <= cursor
                                     and abs(e[2]['origin'][1]-baseline) < .4*size),
                                    key=lambda e: e[3].x1, reverse=True):
                    if not entry[1]['fixed'] or cursor-entry[3].x1 > .6*size or id(entry[2]) in used:
                        break
                    prefix.append(entry)
                    cursor = entry[3].x0
                if any(semantic(e[2]) == '=' for e in prefix):
                    selected += prefix
                bounds = fitz.Rect(selected[0][3])
                for entry in selected[1:]:
                    bounds |= entry[3]
                detach(number, selected, bars, bounds)
                used.update(id(e[2]) for e in selected)
            for drawing in drawings:
                overbar = _short_overbar([e for e in entries if id(e[2]) not in used], drawing,
                                         scripted_functions=scripted_overbars)
                if overbar is None:
                    continue
                selected, bounds, context = overbar
                detach(number, selected, [drawing], bounds, context)
                used.update(id(e[2]) for e in selected)
            # 分式可能是正文不等式的右操作数；只有相邻正文提供了阅读位置才移动。
            for formula in [b for b in blocks if b['page'] == number and b['kind'] == 'formula']:
                selected = [e for e in entries if e[0] is formula and id(e[2]) not in used]
                if not selected:
                    continue
                if not re.fullmatch(r'[0-9α-ωΑ-Ω+−×·*/().]+', ''.join(semantic(e[2]) for e in selected)):
                    continue
                bounds = fitz.Rect(selected[0][3])
                for entry in selected[1:]: bounds |= entry[3]
                paths = [d for d in drawings if bounds.x0-1 <= d['rect'][0]
                         and d['rect'][2] <= bounds.x1+1 and bounds.y0 < d['rect'][1] < bounds.y1]
                if (not paths or not any(e[2]['origin'][1] < paths[0]['rect'][1] for e in selected)
                        or not any(e[2]['origin'][1] > paths[0]['rect'][1] for e in selected)):
                    continue
                # 要求紧邻完整正文词组，避免把旁边的公式标签当成正文。
                if any(b['page'] == number and b['kind'] == 'body' and not p['fixed']
                       and re.search(r'[A-Za-z]+\s+[A-Za-z]+', p['text'])
                       and bounds.y0 <= p['baseline'] <= bounds.y1+.2*p['size']
                       and max(bounds.x0-p['rect'][2],p['rect'][0]-bounds.x1,0) < p['size']
                       for b in blocks for p in b['parts']):
                    detach(number, selected, paths, bounds)
                    used.update(id(e[2]) for e in selected)
    blocks[:] = [b for b in blocks if b['parts']] + detached
    return protected


def extract_layout(source: Path, detections: list[dict] | None = None, *, paragraph: bool = False, ocr_dir: Path | None = None, journal_adapt: bool = True, journal_rules_version: int = JOURNAL_RULES_VERSION, section_boundaries: bool = True, reference_line_starts: bool = True, content_geometry: bool = True, corpus_evidence: bool = True, symbol_revision: int = 11, frontmatter_after_cover: int = 5, publisher_font_styles: bool = True, spacing_revision: int = 3, extended_citations: int = 5, middle_dot_names: bool = True, publisher_layout: int = 5, italic_words: bool = True, formula_openers: bool = True, dash_lists: bool = True, spaced_names: bool = True, vector_fractions: bool = True, fraction_labels: bool = True, fraction_structure: bool = True, short_prose: bool = True, ligature_prose: bool = True, binomial_tails: bool = True, reading_structure: int = 10, script_geometry: int = 12, author_details: bool = True, inline_fragments: int = 4, rotated_table_labels: bool = True, native_inline_math: int = 7, backmatter_structure: bool = True, scientific_identifiers: int = 3, url_groups: int = 4, native_prose_recovery: bool = True, wide_math_hats: bool = True, wrapped_run_in_headings: bool = True, raster_figure_captions: bool = True, rotated_table_captions: bool = True, filled_rotated_table_captions: bool = True, acknowledgment_sidebars: bool = True, horizontal_table_footnotes: int = 2, split_table_titles: bool = True, scripted_table_units: bool = True,
                   figure_caption_continuations: bool = True, ams_author_metadata: bool = True, jcli_author_metadata: bool = True, caption_space=None, page_progress: Callable[[int, int], None] | None = None) -> dict:
    """收集所有可见文本块，自动分类并形成跨区域逻辑段落断点。

    图表矩形与书目通过源文几何提取；扫描页/旋转文字不猜测性 OCR。
    每块均保留明确分类，不能把未识别正文静默算作已翻译。
    """
    # preserved 旧断点逐字核对旧自动计划；修复只用于新的段落模式，
    # 避免改变已发布旧引擎的保护区域和缓存身份。
    original_source = source
    if caption_space is not None:
        # 检测结果与文件身份仍绑定真实源 PDF，只有排版几何进入临时坐标。
        source = caption_space.path
        detections = caption_space.upright_detections(detections)
    corpus_evidence = corpus_evidence and paragraph
    native_prose_recovery = native_prose_recovery and paragraph
    split_table_titles = split_table_titles and native_prose_recovery
    raster_figure_captions = raster_figure_captions and paragraph
    wide_math_hats = wide_math_hats and corpus_evidence
    wrapped_run_in_headings = wrapped_run_in_headings and paragraph
    ligature_prose = paragraph and italic_words and short_prose and ligature_prose
    binomial_tails = ligature_prose and binomial_tails
    greek_variants = paragraph and symbol_revision >= 1
    caption_pattern = (APPENDIX_CAPTION if reading_structure >= 3 else CAPTION) if paragraph else LEGACY_CAPTION
    blocks, protected, issues = [], [], []
    page_links = {}
    from .journals import (identify_journal, auxiliary_page, preserve_line, publisher_style_flags,
                           royal_society_abstract_tables, csiro_front_matter, ams_author_frontmatter, jcli_author_frontmatter)
    # 新增刊名证据与作者侧栏规则共同绑定计划版本；旧断点必须按生成时
    # 的识别路径重算，不能因升级而悄悄改变保护区域或已有译文身份。
    journal = (identify_journal(original_source, earths_future=author_details, rules_version=journal_rules_version)
               if paragraph and journal_adapt else None)
    csiro = bool(publisher_layout >= 3 and journal and journal['family'] == 'csiro')
    ecological_monographs = bool(publisher_layout >= 3 and journal and journal['name'] == 'Ecological Monographs')
    global_change_biology = bool(publisher_layout >= 3 and journal and journal['name'] == 'Global Change Biology')
    ams_author_lines = {}
    jcli_author_lines = {}
    reading_gutters = {}
    _, _, _, references = _reference_geometry(source, supplementary_boundary=paragraph and reading_structure,
                                               styled_boundaries=paragraph and reading_structure >= 2,
                                               visual_exclusions=[r for r in (detections or []) if r['kind'] in {'table','figure'}]
                                               if paragraph and reading_structure >= 5 else None,
                                               wiley_reference_heading=ecological_monographs,
                                               csiro_gutters=reading_gutters if csiro else None,
                                               acknowledgment_sidebars=paragraph and acknowledgment_sidebars)
    symbol_cache = {}
    # 版面计划沿用源描述符坐标，保持已有段落身份与译文缓存；只有实际
    # 删除及安全删除范围计算使用修正后的临时描述符，不能混入持久计划。
    document, _ = open_source_for_editing(source, normalize_descriptors=False, normalize_rotation=corpus_evidence)
    with document:
        from .source_watermarks import background_layers
        watermarks = background_layers(document) if paragraph and corpus_evidence else {}
        csiro_page, csiro_abstract, csiro_abandon, csiro_metadata = (
            csiro_front_matter(document, detections or []) if csiro else (0, None, set(), {}))
        for number, page in enumerate(document, 1):
            page_regions = [r for r in (detections or []) if r['page'] == number]
            if page_progress is not None:
                page_progress(number, len(document))
            page_links[number] = page.get_links()
            if paragraph and url_groups >= 2:
                from .paragraph_layout import source_link_uri
                for link in page_links[number]:
                    if SCHEMELESS_HOST.match(link.get('uri') or link.get('file') or ''):
                        uri = source_link_uri(page, link)
                        if uri and SCHEMELESS_HOST.match(uri):
                            link['schemeless_uri'] = uri
            orcid_links = [link for link in page_links[number] if (ecological_monographs or global_change_biology)
                           and _ORCID_URI.fullmatch(link.get('uri', ''))]
            cover_reason = auxiliary_page(page.get_text(), number) if journal else None
            if page.rotation or list(page.annots(types=(fitz.PDF_ANNOT_REDACT,)) or []):
                issues.append(f'第{number}页旋转或已有删除标注，尚不受自动源版面模式支持')
            images = visible_image_regions(page, detections or [])
            boxes = list(images)
            native_tables = page.find_tables().tables
            # 本刊摘要底色的矩形边会产生假表格，只撤销原生表格分类；
            # 视觉模型保护区域及源 PDF 的填色对象仍走原流程。
            abstract_boxes = (royal_society_abstract_tables(page, native_tables, detections or [])
                              if publisher_layout >= 2 and journal and journal['family'] == 'royal-society' else set())
            boxes.extend({'page': number, 'rect': list(t.bbox), 'kind': 'table'}
                         for t in native_tables if tuple(t.bbox) not in abstract_boxes)
            boxes.extend({**r, 'kind': 'reference'} for r in references if r['page'] == number)
            visual_kinds = {'figure': 'figure', 'table': 'table', 'isolate_formula': 'formula',
                            'formula_caption': 'formula', 'figure_caption': 'caption',
                            'table_caption': 'caption', 'abandon': 'header-footer'}
            raw = page.get_text('rawdict')['blocks']
            table_footnote_evidence = {}
            if paragraph and horizontal_table_footnotes:
                from .table_footnote import trim_table_footnotes
                table_footnote_evidence = trim_table_footnotes(page, raw, page_regions)
            table_bottoms = {table: bounds for table, (bounds, _) in table_footnote_evidence.items()}
            table_footnote_lines = {note for _, note in table_footnote_evidence.values()}
            boxes.extend({'page': number,
                          'rect': table_bottoms.get(tuple(fitz.Rect(r['rect']) & page.rect), r['rect'])
                          if r['kind'] == 'table' else r['rect'],
                          'kind': visual_kinds[r['kind']]}
                         for r in (detections or []) if r['page'] == number and r['kind'] in visual_kinds
                         and not (number == csiro_page and r['kind'] == 'abandon' and tuple(r['rect']) in csiro_abandon))
            # PDF 允许图片外框超出 CropBox；可见保护区域必须裁切到页面。
            # 但透明图片的大外框可能同时覆盖正文，不能因裁切合法就认定为图内文字。
            boxes = [{**box, 'rect': list(fitz.Rect(box['rect']) & page.rect)} for box in boxes
                     if not (fitz.Rect(box['rect']) & page.rect).is_empty]
            if paragraph:
                boxes = [b for b in boxes if b['kind'] != 'formula' or not _list_marker_box(page, b)]
            trimmed = _trim_raster_figure_captions(page, raw, page_regions, images) if raster_figure_captions else {}
            if trimmed:
                boxes = [{**b, 'rect': trimmed.get(tuple(b['rect']), b['rect'])} if b['kind'] == 'figure' else b
                         for b in boxes]
            # 分类、图注续行排除和之后的安全排字使用同一条图框底边。
            figure_regions = [fitz.Rect((trimmed if r['kind'] == 'figure' else table_bottoms).get(
                                            tuple(fitz.Rect(r['rect']) & page.rect), r['rect']))
                              for r in page_regions if r['kind'] in {'figure', 'table'}]
            for region in (detections or []):
                if region['page'] != number or region['kind'] != 'plain text':
                    continue
                text_rect = fitz.Rect(region['rect'])
                if text_rect.is_empty:
                    continue
                if METADATA.match(_plain(page.get_textbox(text_rect))):
                    continue
                covered_by_image = any((text_rect & fitz.Rect(i['rect'])).get_area() > .5 * text_rect.get_area()
                                       for i in images)
                covered_by_figure = any((text_rect & r).get_area() > .5 * text_rect.get_area() for r in figure_regions)
                # 无文字的图片也可能是扫描正文，不能一概忽略。只有首页
                # 紧随收稿/接收日期、同栏同左边缘的小出版信息图片可保留。
                badge = corpus_evidence and number == 1 and not page.get_textbox(text_rect).strip() and any(
                    re.match(r'^(?:Received|Accepted)\s*:', b[4], re.I)
                    and abs(b[0] - text_rect.x0) < 2 and text_rect.x1 < page.rect.width / 2
                    and 0 <= text_rect.y0 - b[3] <= 3 * (b[3] - b[1])
                    # 位图文本框包含上下留白，可略高于相邻原生日期字框；
                    # 上限仍只容纳单行出版信息，不接受多行扫描正文。
                    and text_rect.height <= 1.5 * (b[3] - b[1])
                    for b in page.get_text('blocks') if b[6] == 0)
                if covered_by_image and not covered_by_figure and not badge:
                    issues.append(f'第{number}页图片外框覆盖自动识别的正文，尚不能自动区分透明图片与图内文字')
                    break
            if paragraph:
                # AGU 的书目总框横跨页面，可能罩住左侧独立致谢栏。只有
                # 看到明确 References 标题和完全位于其左侧的辅助章节，
                # 才从书目保护框扣除该原生块；不能把任意邻栏当成正文。
                native_blocks = page.get_text('blocks')
                reference_heads = [fitz.Rect(b[:4]) for b in native_blocks
                                   if b[6] == 0 and re.match(r'^References\s*$', b[4].strip(), re.I)]
                auxiliary = [fitz.Rect(b[:4]) for b in native_blocks if b[6] == 0
                             and AUXILIARY_HEADING.match(b[4].strip())
                             and not re.match(r'^(?:References|Bibliography)\b', b[4].strip(), re.I)
                             and any(b[2] < h.x0 and abs(b[1]-h.y0) < 2*(h.height+1)
                                     for h in reference_heads)]
                if auxiliary:
                    holes = [fitz.Rect(r.x0-.5,r.y0-.5,r.x1+.5,r.y1+.5) for r in auxiliary]
                    boxes = [piece for box in boxes for piece in (
                        [{**box, 'rect': list(r)} for r in writing_rectangles(box['rect'], holes)]
                        if box['kind'] == 'reference' else [box])]
            if paragraph and reading_structure >= 2:
                auxiliary_reading = []
                for native in page.get_text('dict')['blocks']:
                    lines = native.get('lines', [])
                    if not lines or not lines[0]['spans']:
                        continue
                    first_span = lines[0]['spans'][0]
                    label = first_span['text'].strip().rstrip(':.' if reading_structure >= 3 else ':')
                    if reading_structure >= 7 and len(lines) == 1 and tuple(lines[0]['dir']) == (1, 0):
                        # 有些期刊把附录编号和粗体标题分成同一行的多个原生跨度。
                        # 仅从页内误识别的页眉区域放回整行，保留真正的页眉和相邻图框。
                        rect = fitz.Rect(native['bbox'])
                        spans = [span for span in lines[0]['spans'] if span['text'].strip()]
                        title = _plain(''.join(span['text'] for span in lines[0]['spans']))
                        if (50 <= rect.y0 and rect.y1 <= page.rect.height - 55 and _numbered_appendix_title(title)
                                and all(_bold(span, paragraph=True) for span in spans)):
                            auxiliary_reading.append(rect)
                            continue
                    # 部分期刊用斜体标题引出列内的补充材料获取说明。标题、完整的
                    # 可用性陈述和印刷 DOI 共同区分这段正文与页边的简短栏目名。
                    if publisher_layout >= 4 and label.casefold() == 'supplement':
                        note = ' '.join(s['text'].strip() for line in lines for s in line['spans'])
                        if (re.search(r'\bsupplement\b.+?\bavailable\b', note[len(first_span['text']):], re.I)
                                and re.search(r'https?://doi\.org/10\.\d{4,9}/', note, re.I)):
                            auxiliary_reading.append(fitz.Rect(native['bbox']))
                            continue
                    if (_bold(first_span, paragraph=True) and re.fullmatch(
                            r'Acknowledg(?:e)?ments|Author contributions|Competing interests|'
                            r'Data availability|Code availability', label, re.I) or
                            reading_structure >= 3 and _bold(first_span, paragraph=True) and
                            len(label.split()) <= 18 and re.fullmatch(r'Appendix\s+[A-Z0-9]+[:.]\s+.+', label)):
                        auxiliary_reading.append(fitz.Rect(native['bbox']))
                if auxiliary_reading:
                    holes = [fitz.Rect(r.x0-.5, r.y0-.5, r.x1+.5, r.y1+.5) for r in auxiliary_reading]
                    boxes = [piece for box in boxes for piece in (
                        [{**box, 'rect': list(r)} for r in writing_rectangles(box['rect'], holes)]
                        if box['kind'] == 'header-footer' else [box])]
            if paragraph and figure_caption_continuations:
                boxes = _recover_figure_caption_continuations(
                    page, raw, boxes, (b for b in blocks if b['page'] == number - 1),
                    (r for r in protected if r['page'] == number - 1))
            # 同一坐标可能有不可见OCR层与可见文字重叠：只有全部绘制记录
            # 都不着色才认定为非打印对象，不能因一份隐藏副本而排除可见正文。
            paint = {}
            for span in page.get_texttrace():
                hidden = span['type'] == 3 or span['opacity'] == 0
                for code, _, origin, _ in span['chars']:
                    paint.setdefault((code, round(origin[0], 3), round(origin[1], 3)), []).append(hidden)
            split_title_lines = set()
            if native_prose_recovery:
                boxes, split_title_lines = _recover_table_titles(page, raw, boxes, page_regions,
                                                                  split_titles=split_table_titles)
            rotated_rows = {}
            protected_boxes = boxes
            if paragraph and rotated_table_captions:
                from .rotated_caption import fill_table_title_apertures, rotated_table_bands
                rotated_rows, table_strokes = rotated_table_bands(page, boxes, filled=filled_rotated_table_captions)
                protected_boxes = fill_table_title_apertures(boxes, rotated_rows)
                protected.extend({'page': number, 'rect': list(rect), 'kind': 'table'}
                                 for rect in table_strokes)
            protected.extend(b for b in protected_boxes if not paragraph or b['kind'] != 'caption')
            if publisher_font_styles and paragraph and journal and (journal['family'] == 'asce' or
                    reading_structure >= 2 and journal['family'] == 'science'):
                # ASCE 的 AdvOT 子集字体 .BI / .B / .I 明示字重，但 PDF flags
                # 可能只写 serif。恢复该刊明确命名的样式，防止 RF 等小标题
                # 与下方正文连成一段、把中文正文塞进仅两字宽的标题框。
                # 只改内存中的分类证据；源文件和字形对象保持不变。
                for native in raw:
                    for line in native.get('lines', []):
                        for span in line['spans']:
                            span['flags'] = publisher_style_flags(journal['family'], span['font'], span['flags'],
                                                                       science_styles=reading_structure >= 2)
            if number in watermarks:
                # 显式 /Artifact /Watermark 背景单独保留原绘制层；仅移出
                # 与隔离层字符逐项一致的原生行，不能用字符串忽略正文。
                keys = set(watermarks[number]['characters'])
                raw = [{**b, 'lines': [line for line in b.get('lines', [])
                    if not all((c['c'], tuple(c['origin'])) in keys
                               for span in line['spans'] for c in span['chars'])]}
                       if 'lines' in b else b for b in raw]
            normalize_traced_spaces(raw, page.get_texttrace(), repeated_spaces=corpus_evidence)
            if paragraph and spacing_revision >= 1:
                normalize_nonadvancing_spaces(raw)
            if paragraph:
                from .source_symbols import restore_source_symbols
                restore_source_symbols(page, raw, symbol_cache)
                if corpus_evidence:
                    from .source_symbols import restore_verified_symbols
                    restore_verified_symbols(page, raw, symbol_cache, printable_math=symbol_revision >= 3, latin_math=symbol_revision >= 4,
                                             reviewed_brackets=symbol_revision >= 5, reviewed_decimals=symbol_revision >= 6,
                                             reviewed_type1=symbol_revision >= 7, reviewed_overlays=symbol_revision >= 8,
                                             reviewed_micro_sign=symbol_revision >= 9,
                                             reviewed_spacing_accents=symbol_revision >= 10,
                                             reviewed_inline_math=symbol_revision >= 11)
                    if wide_math_hats:
                        from .source_symbols import restore_wide_math_hats
                        restore_wide_math_hats(page, raw, symbol_cache)
            if paragraph and vector_fractions and native_inline_math >= 5:
                from .source_fractions import mark_inline_fractions
                mark_inline_fractions(page, raw)
            if paragraph and vector_fractions and native_inline_math >= 4:
                # 不同 MuPDF 版本可把同一回退下标拆到下一文本块。先接通有同一基字
                # 几何证据的两个块，再按普通物理行、段落边界和视觉角色分类。
                joined = []
                for native in raw:
                    if (joined and joined[-1].get('lines') and native.get('lines') and
                            _join_stacked_scripts(joined[-1]['lines'][-1], native['lines'][0],
                                                 compound=script_geometry >= 5,
                                                 qualified_upper=script_geometry >= 7,
                                                 primed_duration=script_geometry >= 8,
                                                 relative_duration=script_geometry >= 9,
                                                 indexed_labels=script_geometry >= 11)):
                        joined[-1]['lines'].extend(native['lines'])
                        joined[-1]['bbox'] = list(fitz.Rect(joined[-1]['bbox']) | fitz.Rect(native['bbox']))
                    else:
                        joined.append(native)
                raw = joined
            text_blocks = []
            if paragraph and backmatter_structure:
                raw = [piece for native in raw for piece in _definition_rows(native)]
            if wrapped_run_in_headings:
                raw = [piece for native in raw for piece in _split_wrapped_run_in_heading(native)]
            if paragraph and inline_fragments >= 4:
                raw = _join_scripted_prose_blocks(raw, boxes)
            if number == 1 and ams_author_metadata and journal and journal['family'] == 'ams':
                ams_author_lines = ams_author_frontmatter(raw, page.rect)
            if paragraph and number == 1 and jcli_author_metadata:
                jcli_author_lines = jcli_author_frontmatter(raw, page.rect)
            drop_caps = _native_drop_caps(page, raw, page_regions, paint, symbol_cache) if native_prose_recovery else {}
            global_change_orcid = (_global_change_biology_orcid(page, raw, orcid_links)
                                   if global_change_biology else set())
            for native_index, native in enumerate(raw):
                if not native.get('lines'):
                    continue
                drop_cap = drop_caps.get(id(native))
                # 姓名与网址可能同基线但属于独立原生行，在后续合并前核对链接。
                orcid_reason = _ecological_monographs_orcid(native, orcid_links) if ecological_monographs else None
                if native_index in global_change_orcid:
                    orcid_reason = 'Global Change Biology 作者 ORCID 名录原样保留'
                if paragraph:
                    # 一个视觉行可能因上下标被MuPDF拆为多个“行”，而
                    # 这些片段仍在同一原生块内。只合并同一水平行带、
                    # 从左向右接续的片段，保持原字符顺序及原坐标；真正
                    # 下一正文行或反向开始的分式行不合并。
                    lines = []
                    for line in native['lines']:
                        last = lines[-1] if lines else None
                        a, b = fitz.Rect(last['bbox']) if last else fitz.Rect(), fitz.Rect(line['bbox'])
                        size = max(s['size'] for s in line['spans'])
                        old_size = max((s['size'] for s in last['spans']), default=0) if last else 0
                        baseline = max(s['origin'][1] for s in line['spans'])
                        old_baseline = max(s['origin'][1] for s in last['spans']) if last else 0
                        previous_text = ''.join(c['c'] for s in last['spans'] for c in s['chars']) if last else ''
                        if (vector_fractions and native_inline_math >= 4 and _join_stacked_scripts(
                                last, line, compound=script_geometry >= 5, qualified_upper=script_geometry >= 7,
                                primed_duration=script_geometry >= 8, relative_duration=script_geometry >= 9,
                                indexed_labels=script_geometry >= 11)
                                or last and tuple(line['dir']) == tuple(last['dir']) == (1,0)
                                and re.search(r'[A-Za-zα-ωΑ-Ω]', previous_text)
                                # 悬挂编号不是公式片段；保持独立，后续提取
                                # 才能保留编号与正文的间隔及列表缩进。
                                and not re.fullmatch(r'(?:\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)])', previous_text.strip())
                                and (a.x1-max(size, old_size) <= b.x0 <= a.x1+max(size, old_size) and b.x0 > a.x0
                                     # p 的长上标后，r 下标会退回到 p 右侧，不能
                                     # 按横向倒退拆成独立公式。只接纳小字号、位于
                                     # 已有行带内部的低位片段；分式/下一正文行不合并。
                                     or size < .8*old_size and a.x0 < b.x0 < a.x1
                                     and b.y0 > a.y0 and b.y1 < a.y1+.6*old_size) and
                                min(a.y1,b.y1) > max(a.y0,b.y0) and
                                abs(baseline-old_baseline) < .6*max(size, old_size)):
                            if script_geometry >= 5 and has_word_gap(last, line, after_exponent=script_geometry >= 6):
                                line['spans'][0]['_word_gap_before'] = True
                            last['spans'].extend(line['spans'])
                            last['bbox'] = list(a | b)
                        else:
                            lines.append({**line,'spans':list(line['spans'])})
                    native = {**native,'lines':lines}
                split = []
                native_text = _plain(' '.join(''.join(c['c'] for s in line['spans'] for c in s['chars'])
                                             for line in native['lines']))
                author_reason = (_royal_society_author_continuation(page, native, native_text)
                                 if paragraph and publisher_layout >= 2 and journal
                                 and journal['family'] == 'royal-society' else None)
                author_reason = author_reason or next((reason for rect, reason in csiro_metadata.get(number, [])
                    if (rect + (-.5, -.5, .5, .5)).contains(native['bbox'])), None)
                author_reason = author_reason or orcid_reason
                # CSIRO 把同一基线上的粗体 Abstract. 和正文写入两个原生行。
                # 已验证跨页续接的整块共同分段，仍按缩进和行距识别真正的段落边界。
                abstract_leadin = (number == csiro_page and csiro_abstract is not None
                                   and (csiro_abstract + (-.5, -.5, .5, .5)).contains(native['bbox']))
                # 独立符号行可能用错误Unicode表示圆点（例如提取为“&”）。
                # 依据同行、左侧悬挂位置识别标记并原位保留字形，不猜测
                # 字符编码；其后的正文明确作为新列表项开始。
                markers, list_starts = set(), set()
                if paragraph:
                    for index, candidate in enumerate(native['lines'][:-1]):
                        value = ''.join(c['c'] for s in candidate['spans'] for c in s['chars']).strip()
                        following = native['lines'][index+1]
                        next_text = ''.join(c['c'] for s in following['spans'] for c in s['chars'])
                        a, b = fitz.Rect(candidate['bbox']), fitz.Rect(following['bbox'])
                        if (len(value) == 1 and not value.isalnum() and re.match(r'[A-Za-z]', next_text)
                                and abs(a.y1-b.y1) < .5*b.height and .7*b.height < b.x0-a.x0 < 4*b.height):
                            markers.add(index)
                            list_starts.add(index+1)
                for index, line in enumerate(native['lines']):
                    lr = fitz.Rect(line['bbox'])
                    # 出版社常在短页眉后填充几百个空格，使原生行框横跨
                    # 全页。分类仅看非空字符的外框，否则明确识别的页眉
                    # 会因面积占比过小被误作正文。原生坐标、parts 和缓存
                    # 身份仍保留；旧计划按版本开关重放旧分类，不能静默变更。
                    visible_chars = [c for s in line['spans'] for c in s['chars'] if c['c'].strip()]
                    classification_rect = fitz.Rect(_rect_union(visible_chars)) if paragraph and content_geometry and visible_chars else lr
                    covers = [box for box in boxes if classification_rect.get_area() > 0 and
                              (classification_rect & fitz.Rect(box['rect'])).get_area() / classification_rect.get_area() > .5]
                    role = covers[0]['kind'] if covers else 'body'
                    rotation_band = rotated_rows.get(tuple(line['bbox']))
                    if rotation_band and (role in {'body', 'caption'} or
                                          role == 'table' and 'background_rect' in rotation_band):
                        role = 'caption'
                    else:
                        rotation_band = None
                    if native.get('_definition_symbol'):
                        role = 'table'
                    if (paragraph and rotated_table_labels and role == 'body' and
                            _rotated_table_label(page, line, boxes)):
                        role = 'table'
                    if corpus_evidence and role == 'body':
                        # 数学字体的全局框可能比墨迹高三倍；显式公式内的
                        # 字符基线比整行外框面积更可靠。仅接纳全部基线在
                        # 同一公式框内的行，不扩大公式框或吸收邻近正文。
                        if visible_chars and any(box['kind'] == 'formula' and all(
                                fitz.Point(c['origin']) in fitz.Rect(box['rect'])
                                for c in visible_chars) for box in boxes):
                            role = 'formula'
                        # 预印本的公式与右侧编号可能同一原生行，中间填满
                        # 空格，视觉检测仅识别编号。要求明确赋值、数学字体
                        # 和无自然语言词的独立数学行，保留整条原公式。
                        line_text = ''.join(c['c'] for c in visible_chars)
                        words = re.findall(r'[A-Za-z]+', line_text)
                        if (re.match(r'^[A-Z]{2,6}=', line_text) and
                                re.search(r'[−≤≥∑𝜑𝑃𝑋𝑌]', line_text) and
                                all(len(w) <= 2 or w.isupper() and len(w) <= 6 for w in words)):
                            role = 'formula'
                    # 检测器可能把图上沿的面板标题同时标成图注。没有明确
                    # Figure/Table 标签、且全部字符基线位于图内时保留原图；
                    # 由原生表号与表头分隔线确认的独立题名随表号组成图表题。
                    if role == 'caption' and paragraph and tuple(line['bbox']) not in split_title_lines and (
                            rotation_band is None or 'background_rect' not in rotation_band):
                        line_text = ''.join(c['c'] for s in line['spans'] for c in s['chars'])
                        origins = [c['origin'] for s in line['spans'] for c in s['chars']
                                   if not c['c'].isspace()]
                        if (origins and not caption_pattern.match(_plain(line_text))
                                and any(all(region.contains(fitz.Point(origin)) for origin in origins)
                                        for region in figure_regions)):
                            role = 'figure'
                    if index in markers and role == 'body':
                        role = 'preserve'
                    reason = _nonprinting_line(page, line, paint) if role == 'body' else None
                    journal_reason = preserve_line(journal, page, line, cover_reason, publication_labels=reading_structure >= 2) if journal else None
                    ams_reason = (ams_author_lines.get(tuple(lr)) or jcli_author_lines.get(tuple(lr))
                                  if number == 1 else None)
                    reason = author_reason or ams_reason or journal_reason or reason
                    if reason:
                        role = 'preserve'
                    # 同一个 PDF 文本块可能先有两行大号粗体章节标题，再接
                    # 小号正文。按普通字符加权的字号/字重分段，防止联合翻译
                    # 后把正文填入标题行。图注的粗体前缀仍与整条图注一起保护。
                    style_chars = [(s['size'], _bold(s, paragraph=paragraph)) for s in line['spans']
                                   if not _superscript(s, line, paragraph=paragraph)
                                   for c in s['chars'] if not c['c'].isspace()]
                    style = (median(s[0] for s in style_chars),
                             sum(s[1] for s in style_chars) > len(style_chars) / 2) if style_chars else (0, False)
                    if reading_structure >= 4:
                        style += (all(s['flags'] & 2 for s in line['spans']),)
                    changed = (split and role == 'body' and not abstract_leadin and not caption_pattern.match(native_text) and
                               (abs(split[-1]['_style'][0] - style[0]) > .6 or split[-1]['_style'][1] != style[1]
                                or reading_structure >= 4 and style[1] and split[-1]['_style'][2] != style[2]))
                    paragraph_break = False
                    if (paragraph and split and role == 'body' and not caption_pattern.match(native_text)
                            and not (drop_cap and index < drop_cap[0])):
                        from .paragraph_layout import starts_paragraph
                        paragraph_break = starts_paragraph(native['lines'], split[-1]['lines'], line, dash_lists=dash_lists,
                                                           structured_headings=reading_structure >= 2, number_series=reading_structure >= 6)
                    if (not split or paragraph_break or index in list_starts or split[-1]['_role'] != role
                            or split[-1]['_reason'] != reason or split[-1].get('_rotation_band') != rotation_band or changed):
                        split.append({'lines': [], 'bbox': list(lr), '_role': role, '_style': style,
                                      '_reason': reason, '_list_start': index in list_starts, '_rotation_band': rotation_band,
                                      **({'_drop_cap': drop_cap} if index == 0 and role == 'body' and drop_cap else {}),
                                      **({'_scripted_prose': True} if role == 'body' and native.get('_scripted_prose') else {}),
                                      **({'definition_row': f"{number}:{native['_definition_row']}",
                                          'definition_right': native['_definition_right']}
                                         if '_definition_row' in native else {})})
                    split[-1]['lines'].append(line)
                    split[-1]['bbox'] = list(fitz.Rect(split[-1]['bbox']) | lr)
                text_blocks.extend(split)
            if not text_blocks:
                issues.append(f'第{number}页没有可提取正文，请核对扫描页或纯图页')
            page_start = len(blocks)
            for block in text_blocks:
                rect = fitz.Rect(block['bbox'])
                value = _plain(' '.join(''.join(c['c'] for s in l['spans'] for c in s['chars'])
                                       for l in block['lines']))
                if not value:
                    continue
                kind = block['_role']
                # 独立成块的软连字符只有排印作用。即使视觉模型把它圈在图注内，
                # 也应保留原字形，避免送译文本在去除断行标记后变成空段。
                detached_soft_hyphen = (paragraph and spacing_revision >= 2
                                        and kind in {'body', 'caption'} and value == '\u00ad')
                if detached_soft_hyphen:
                    kind = 'preserve'
                elif kind == 'body' and caption_pattern.match(value):
                    kind = 'caption'
                elif kind == 'body' and re.fullmatch(r'(?:https?://|www\.)\S+', value):
                    # 独立网址（含句末标点）无需翻译。不能只留下网址对象、
                    # 却将其 2 pt 的句点当成正文用中文字体重新排字。
                    kind = 'preserve'
                elif kind == 'body' and not re.search(r'[A-Za-z]{2}', value) and not (
                        paragraph and re.fullmatch(r'(?:18|19|20)\d0s', value)):
                    kind = 'formula'
                elif kind == 'body' and (rect.y1 < 35 or rect.y0 > page.rect.height - 30):
                    kind = 'header-footer'
                elif kind == 'body' and any(tuple(l['dir']) != (1, 0) for l in block['lines']):
                    # 先排除有证据的符号、网址、页眉脚注；真正旋转的自然
                    # 语言正文仍需等待支持，不能把所有旋转文字都静默透传。
                    kind = 'review'
                # 真实 Nature 论文有两段 References 标题与书目合并的块；
                # 使用明确标题或多条编号+年份证据，不把任意数字段落当书目。
                # 编号必须出现在原生行首。拼接后匹配任意空格会把正文中的
                # “−2. These … Fig. 6. Except …”当成两条文献，导致漏译。
                if paragraph and reference_line_starts:
                    numbered_entries = sum(bool(re.match(r'^\s*\d{1,3}\.\s+[A-Z]',
                        ''.join(c['c'] for s in line['spans'] for c in s['chars'])))
                        for line in block['lines'])
                else:
                    numbered_entries = len(re.findall(r'(?:^|\s)\d{1,3}\.\s+[A-Z]', value))
                if (not paragraph or reading_structure < 5 or kind in {'body','reference'}) and (
                        re.match(r'^References(?:\s|$)', value, re.I) or (
                        numbered_entries >= 2 and
                        len(re.findall(r'\b(?:19|20)\d{2}\b', value)) >= 2)):
                    kind = 'reference'
                if METADATA.match(value):
                    kind = 'header-footer'
                words = re.findall(r'[A-Za-z]+', value)
                if (number == 1 and rect.y1 < page.rect.height / 2 and value.count(',') >= 4
                        and len(words) > 8 and sum(w[0].isupper() for w in words) / len(words) > .8):
                    kind = 'preserve'
                parts = _parts(block, number, page_links[number], paragraph=paragraph, greek_variants=greek_variants, extended_citations=paragraph and extended_citations, italic_words=paragraph and italic_words, short_prose=paragraph and short_prose, ligature_prose=ligature_prose, binomial_tails=binomial_tails, script_geometry=paragraph and script_geometry, scientific_identifiers=scientific_identifiers, inline_fragments=paragraph and inline_fragments)
                wrapped_heading = (kind == 'body' and len(block['lines']) == 2 and
                                   all(line.get('_heading_wrap') for line in block['lines']) and
                                   not any(part['fixed'] for part in parts))
                if wrapped_heading:
                    value = value.replace('- ', '', 1)
                if detached_soft_hyphen:
                    # 排印空格可能把原生行框撑满整栏，保护范围应使用连字符本身的字框。
                    marker = next((char for part in parts for char in part['chars']
                                   if char['text'] == '\u00ad'), None)
                    if marker is not None:
                        rect = fitz.Rect(marker['rect'])
                # 只有原位数学/引用锚点的片段没有可翻译正文，直接保护；
                # 例如被出版社拆成独立文本块的行内下标表达式。
                if kind == 'body' and parts and all(p['fixed'] for p in parts):
                    kind = 'formula'
                # 出版社将行内公式拆为独立块，分号/括号仍可能使用正文字体。
                # 只有确定锚点和数学标点、没有任何可翻译词的块整体保留；
                # 某些字体将下标附近的排印痕迹提取为独立下划线，随公式原位保留。
                if (paragraph and symbol_revision >= 2 and kind == 'body' and parts
                        and any(p['fixed'] for p in parts)
                        and all(p['fixed'] or re.fullmatch(r'[\s,;:().\[\]{}]+', p['text'])
                                or (spacing_revision >= 3 and p['text'].strip() == '_')
                                for p in parts)):
                    kind = 'formula'
                if paragraph and number == 1 and (
                        re.match(r'^(?:Received|Accepted)\s+\d', value) or
                        re.match(r'^[A-Z][A-Za-z-]+,\s+[A-Z]\.', value) and
                        re.search(r'\(20\d{2}\)', value) and 'doi.' in value.lower()):
                    kind = 'preserve'
                if kind in ({'body', 'caption'} if paragraph else {'body'}):
                    from .local_ocr import anomalous_lines, diagnose_lines
                    anomalies = anomalous_lines([block])
                    if anomalies:
                        if ocr_dir is not None:
                            # 每块单独目录避免同页多块的局部截图互相覆盖。
                            diagnose_lines(page, anomalies, ocr_dir / f'block-{len(blocks):04d}')
                        if not corpus_evidence:
                            issues.append(f'第{number}页待译区域有未解决的异常编码；需核对局部 OCR 与源字形')
                # ASCE 下载水印的字体外框可伸出 CropBox 约 1 pt。它已由
                # 刊名、边缘位置、出版关键词共同识别为原样保留对象；仅把
                # 保护外框裁到可见页内，原生字形及 parts 坐标均不改写。
                if (journal and block['_reason'] and kind == 'preserve' or
                        corpus_evidence and kind in {'figure', 'table', 'reference', 'formula', 'header-footer', 'preserve'}):
                    visible = rect & page.rect
                    if not visible.is_empty:
                        rect = visible
                identity = segment_id(json.dumps([number, list(rect), value], ensure_ascii=False))
                # 已归入正文的整行粗体附录标题单独送译。相邻两页各有编号时，
                # 若仍共享译段，按源框分配行宽会把前一标题的尾字排到下一页。
                appendix_heading = (paragraph and reading_structure >= 8 and kind == 'body'
                                    and len(block['lines']) == 1 and tuple(block['lines'][0]['dir']) == (1, 0)
                                    and _numbered_appendix_title(value)
                                    and all(p['bold'] for p in parts if p['text'].strip()))
                blocks.append({'id': identity, 'page': number, 'rect': list(rect),
                               'text': value, 'parts': parts, 'kind': kind,
                               'list_start': block['_list_start'],
                               'preserve_reason': block['_reason'],
                               'italic': all(s['flags'] & 2 for l in block['lines'] for s in l['spans']),
                               'heading': bool(wrapped_heading or appendix_heading or paragraph and re.match(r'^[a-z]\.\s+[A-Z]', value) and
                                   all(s['flags'] & 2 for l in block['lines'] for s in l['spans']) or
                                   paragraph and publisher_layout and journal and journal['family'] == 'asce'
                                   and kind == 'body' and value in {'Results', 'Discussion', 'Conclusions'}),
                               **({'wrapped_run_in_heading': True} if wrapped_heading else {}),
                               **({'_scripted_prose': True} if kind == 'body' and block.get('_scripted_prose') else {}),
                               **({'horizontal_table_footnote': True}
                                  if horizontal_table_footnotes >= 2 and kind == 'body' and
                                  len(block['lines']) == 1 and tuple(block['lines'][0]['bbox']) in table_footnote_lines
                                  else {}),
                               'page_width': page.rect.width,
                               **({'local_rotation': block['_rotation_band']}
                                  if kind == 'caption' and block['_rotation_band'] is not None else {}),
                               **({'_drop_cap': block['_drop_cap']} if kind == 'body' and '_drop_cap' in block else {}),
                               **({key: block[key] for key in ('definition_row', 'definition_right')}
                                  if 'definition_row' in block else {})})
            if drop_caps:
                caps = {(tuple(b['rect']), b['text']): b for b in blocks[page_start:]
                        if b['kind'] == 'formula' and len(b['parts']) == 1 and not b['parts'][0]['fixed']}
                absorbed_caps = set()
                for body in blocks[page_start:]:
                    drop_cap = body.pop('_drop_cap', None)
                    if drop_cap is None:
                        continue
                    _, raw_rect, part = drop_cap
                    cap = caps.get((tuple(raw_rect), part['text']))
                    if cap is None:
                        continue
                    body['drop_cap'] = part
                    body['text'] = part['text'] + body['text']
                    body['id'] = segment_id(json.dumps([number, body['rect'], body['text']], ensure_ascii=False))
                    absorbed_caps.add(cap['id'])
                blocks[page_start:] = [b for b in blocks[page_start:] if b['id'] not in absorbed_caps]
    if corpus_evidence:
        # PDF 可把行内分式的横线和分母另写成原生块。分子已作为行内
        # 锚点时，必须一起删除/重放这些紧贴的数学片段；否则固定横线的
        # 全局字框会挡住分子的删除范围。仅合并被单个锚点横向包住、
        # 与之相交、无独立视觉公式框、且不含自然语言的短数学块。
        absorbed = set()
        for body in blocks:
            if body['kind'] not in {'body', 'caption'}:
                continue
            for anchor in body['parts']:
                if not anchor['fixed']:
                    continue
                bounds = fitz.Rect(anchor['rect'])
                for formula in blocks:
                    if (formula['id'] in absorbed or formula['kind'] != 'formula'
                            or formula['page'] != body['page']):
                        continue
                    r = fitz.Rect(formula['rect'])
                    if (r.x0 < bounds.x0-1 or r.x1 > bounds.x1+1 or not r.intersects(bounds)
                            or any(len(w) > 2 for w in re.findall(r'[A-Za-z]+', formula['text']))
                            or any(p['page'] == body['page'] and p['kind'] == 'formula'
                                   and fitz.Rect(p['rect']).intersects(r) for p in protected)):
                        continue
                    anchor['chars'] = anchor['chars'] + [c for part in formula['parts'] for c in part['chars']]
                    anchor['text'] += '\n' + formula['text']
                    anchor['rect'] = list(fitz.Rect(anchor['rect']) | r)
                    absorbed.add(formula['id'])
        blocks = [b for b in blocks if b['id'] not in absorbed]
    if paragraph and vector_fractions:
        _preserve_vector_fractions(source, blocks, include_label=fraction_labels,
                                   glyph_structure=fraction_structure and fraction_labels,
                                   native_inline_math=native_inline_math)
        if native_inline_math:
            protected.extend(_preserve_vector_math(source, blocks, filled_fractions=native_inline_math >= 5,
                                                   scripted_overbars=native_inline_math >= 6))
        if native_inline_math >= 3:
            blocks = _join_math_line_fragments(blocks)
    if paragraph and formula_openers:
        _detach_formula_openers(blocks)
    # 期刊图注也会分成左右两栏；视觉模型有时只识别带 Fig. 标题的一栏。
    # 将同页、同字号、横向相邻且垂直带重合的另一栏归入图注，避免把它
    # 拼进跨页正文。该几何证据不延伸到下方独立正文，也不要求人工改计划。
    captions = [b for b in blocks if b['kind'] == 'caption']
    for body in blocks:
        if body['kind'] != 'body' or not body['parts']:
            continue
        rect = fitz.Rect(body['rect'])
        for caption in captions:
            if caption['page'] != body['page'] or not caption['parts']:
                continue
            other = fitz.Rect(caption['rect'])
            overlap = min(rect.y1, other.y1) - max(rect.y0, other.y0)
            same_size = abs(median(p['size'] for p in body['parts']) -
                            median(p['size'] for p in caption['parts'])) < .25
            adjacent = rect.x0 >= other.x1 or other.x0 >= rect.x1
            if adjacent and same_size and overlap > .5 * min(rect.height, other.height):
                body['kind'] = 'caption'
                break
    if paragraph and inline_fragments:
        blocks = _join_inline_fragments(blocks)
    if paragraph and scripted_table_units:
        blocks = _join_split_table_units(blocks, protected)
    if global_change_biology:
        gutter = _wiley_front_matter(blocks)
        if gutter is not None:
            reading_gutters[1] = gutter
    # 页内先判断是否确有双栏，再按栏阅读。通栏标题必须与下方双栏分开；
    # 这仍是自动排序启发式，不代表任意版式的语义完整性已得到证明。
    blocks.sort(key=lambda b: (b['page'], int(b['rect'][0] >= reading_gutters.get(b['page'], b['page_width'] / 2)),
                               b['rect'][1]))
    # 机构封面可占 PDF 第1页，真正的文章首页在第2/3页。只沿用已有
    # 姓名/机构证据和标题边界，不能把“第1个PDF页面”等同于文章首页。
    first_article = min((b['page'] for b in blocks if b['kind'] == 'body'), default=1) if paragraph and frontmatter_after_cover else 1
    _preserve_front_matter(blocks, paragraph=paragraph, first_page=first_article, middle_dot_names=middle_dot_names,
                           asce_credentials=publisher_layout and journal and journal['family'] == 'asce',
                           spaced_names=spaced_names, pipe_names=reading_structure,
                           accented_names=paragraph and frontmatter_after_cover >= 3,
                           surname_particles=paragraph and frontmatter_after_cover >= 4,
                           centered_affiliations=frontmatter_after_cover >= 5)
    if paragraph and publisher_layout >= 5 and journal and journal['family'] == 'copernicus':
        _preserve_copernicus_numbered_affiliations(blocks, first_article)
    _preserve_auxiliary_sections(blocks, paragraph=paragraph,
        visual_boundaries=paragraph and reading_structure >= 5,
        frontiers_sidebar_page=first_article if paragraph and reading_structure >= 5
        and journal and journal['family'] == 'frontiers' else None,
        royal_society=paragraph and publisher_layout >= 2 and journal and journal['family'] == 'royal-society',
        local_affiliations=_first_page_affiliation_ids(blocks, first_article) if native_prose_recovery else ())
    if paragraph and author_details:
        _preserve_author_sidebars(blocks, first_article)
    if paragraph:
        if corpus_evidence:
            # 作者、通讯标记等在最终前置信息分类后已原样保留，不能继续
            # 使用分类前的正文乱码诊断阻断整篇；未知正文仍逐块明确报错。
            for block in blocks:
                if block['kind'] in {'body', 'caption'} and any(
                        c == '\ufffd' or not c.isprintable() and not c.isspace() and c != '\u00ad'
                        for c in block['text']):
                    issues.append(f'第{block["page"]}页待译区域有未解决的异常编码；需核对局部 OCR 与源字形')
        from .paragraph_layout import identify_url_fragments, paragraph_groups
        groups = paragraph_groups(blocks, section_boundaries=section_boundaries,
                                  mixed_first_page=content_geometry, dash_lists=dash_lists,
                                  pipe_headings=reading_structure, structured_headings=reading_structure >= 2,
                                  appendix_captions=reading_structure >= 3, heading_styles=reading_structure >= 4,
                                  backmatter_structure=backmatter_structure, math_closures=native_inline_math >= 2,
                                  number_series=reading_structure >= 6,
                                  centered_appendix_headings=reading_structure >= 9,
                                  scripted_caption_wraps=reading_structure >= 10)
        if rotated_table_captions:
            from .rotated_caption import group_rotated_captions
            groups = group_rotated_captions(blocks, groups)
        if extended_citations >= 2:
            groups = _protect_group_citations(blocks, groups, extended_citations)
        if url_groups:
            for block in blocks:
                if block['kind'] in {'body', 'caption'}:
                    identify_url_fragments(block['parts'], page_links[block['page']],
                                           printed_hyphens=url_groups >= 3, split_schemes=url_groups >= 4)
        if caption_space is not None:
            caption_space.check_plan_scope(blocks, groups)
        return {'schema': 2, **({'journal': journal} if journal else {}),
                **({'rotated_captions': caption_space.records()} if caption_space is not None else {}),
                **({'symbol_revision': symbol_revision} if symbol_revision else {}),
                **({'frontmatter_revision': max(2, frontmatter_after_cover)} if frontmatter_after_cover else {}),
                **({'reading_structure_revision': int(reading_structure)} if reading_structure else {}),
                **({'scientific_identifier_revision': int(scientific_identifiers)} if scientific_identifiers else {}),
                **({'url_group_revision': int(url_groups)} if url_groups else {}),
                **({'script_geometry_revision': int(script_geometry)} if script_geometry else {}),
                **({'author_details_revision': 1} if author_details else {}),
                **({'inline_fragment_revision': int(inline_fragments)} if inline_fragments else {}),
                **({'native_prose_recovery_revision': 1} if native_prose_recovery else {}),
                **({'split_table_title_revision': 1} if split_table_titles else {}),
                **({'scripted_table_unit_revision': 1} if scripted_table_units else {}),
                **({'raster_figure_caption_revision': 1} if raster_figure_captions else {}),
                **({'figure_caption_continuation_revision': 1} if figure_caption_continuations else {}),
                **({'ams_author_metadata_revision': 1} if ams_author_lines else {}),
                **({'jcli_author_metadata_revision': 1} if jcli_author_lines else {}),
                **({'horizontal_table_footnote_revision': int(horizontal_table_footnotes)} if horizontal_table_footnotes else {}),
                **({'wide_math_hat_revision': 1} if wide_math_hats else {}),
                **({'wrapped_run_in_heading_revision': 1} if wrapped_run_in_headings else {}),
                **({'local_rotated_table_revision': 2 if filled_rotated_table_captions else 1}
                   if rotated_table_captions else {}),
                **({'rotated_table_label_revision': 1} if rotated_table_labels else {}),
                **({'backmatter_structure_revision': 1} if backmatter_structure else {}),
                **({'native_inline_math_revision': int(native_inline_math)} if native_inline_math and vector_fractions else {}),
                **({'publisher_font_revision': 1} if publisher_font_styles else {}),
                **({'spacing_revision': spacing_revision} if spacing_revision else {}),
                **({'author_separator_revision': 1} if middle_dot_names else {}),
                **({'publisher_layout_revision': int(publisher_layout)} if publisher_layout else {}),
                **({'citation_revision': int(extended_citations)} if extended_citations else {}),
                **({'prose_revision': 4 if ligature_prose and binomial_tails else 3 if ligature_prose else 2 if short_prose else 1}
                   if italic_words else {}),
                **({'formula_opener_revision': 1} if formula_openers else {}),
                **({'dash_list_revision': 1} if dash_lists else {}),
                **({'author_spacing_revision': 1} if spaced_names else {}),
                **({'vector_fraction_revision': 3 if fraction_labels and fraction_structure else
                    2 if fraction_labels else 1} if vector_fractions else {}),
                **({'grouping_revision': 2} if section_boundaries else {}),
                **({'reference_revision': 2} if reference_line_starts else {}),
                **({'reference_sidebar_revision': 1} if paragraph and acknowledgment_sidebars else {}),
                **({'geometry_revision': 2} if content_geometry else {}),
                **({'evidence_revision': 1, 'watermarks': [
                    {'page': n, 'text': value['text'], 'sha256': value['sha256']}
                    for n, value in watermarks.items()]} if corpus_evidence and paragraph else {}),
                'source_sha256': digest(original_source), 'blocks': blocks,
                'protected_regions': protected,
                'groups': groups, 'issues': issues}
    bodies = [b for b in blocks if b['kind'] == 'body']
    groups = []
    for body in bodies:
        connect = False
        if groups:
            previous = next(b for b in bodies if b['id'] == groups[-1][-1])
            same_size = abs(median(p['size'] for p in previous['parts']) -
                            median(p['size'] for p in body['parts'])) < .6
            same_weight = (all(p['bold'] for p in previous['parts'] if not p['fixed']) ==
                           all(p['bold'] for p in body['parts'] if not p['fixed']))
            connect = (same_size and same_weight and len(previous['text'].split()) >= 8 and
                       not re.search(r'[.!?:;][\s\d)\]]*$', previous['text']) and
                       bool(re.match(r'[a-z(]', body['text'])) and
                       body['page'] <= previous['page'] + 1)
        if connect:
            groups[-1].append(body['id'])
        else:
            groups.append([body['id']])
    return {'schema': 1, 'source_sha256': digest(source), 'blocks': blocks,
            'protected_regions': protected, 'groups': groups, 'issues': issues}


def load_plan(source: Path, path: Path, detections: list[dict] | None = None, *, paragraph: bool = False,
              skip_block_ids: set[str] | None = None,
              caption_space=None,
              page_progress: Callable[[int, int], None] | None = None) -> tuple[dict, list[dict]]:
    """核对源页与全覆盖分组；不接受伪造原文、坐标、重复翻译或遗漏正文。"""
    plan = json.loads(path.read_text(encoding='utf-8'))
    if plan.get('schema') != (2 if paragraph else 1) or plan.get('source_sha256') != digest(source):
        raise ValueError('版面计划不属于当前源 PDF 或 schema 不受支持')
    # 旧断点按生成时的分组规则严格复核，不能暗改已有译文对应的段落。
    # 新计划显式记录标题边界规则；尚未翻译的任务可备份后重新提取。
    if bool(plan.get('rotated_captions')) != bool(caption_space):
        raise ValueError('版面计划中的竖排图注与源页取证结果不一致')
    publisher_revision = plan.get('publisher_layout_revision', 0)
    actual = extract_layout(source, detections, paragraph=paragraph, journal_adapt="journal" in plan,
                            caption_space=caption_space,
                            journal_rules_version=plan.get("journal", {}).get("rules_version", 1),
                            section_boundaries=plan.get('grouping_revision') == 2,
                            reference_line_starts=plan.get('reference_revision') == 2,
                            acknowledgment_sidebars=plan.get('reference_sidebar_revision') == 1,
                            content_geometry=plan.get('geometry_revision') == 2,
                            corpus_evidence=plan.get('evidence_revision') == 1,
                            symbol_revision=plan.get('symbol_revision', 0),
                            frontmatter_after_cover=plan.get('frontmatter_revision', 0),
                            publisher_font_styles=plan.get('publisher_font_revision') == 1,
                            extended_citations=plan.get('citation_revision', 0),
                            spacing_revision=plan.get('spacing_revision', 0),
                            middle_dot_names=plan.get('author_separator_revision') == 1,
                            publisher_layout=publisher_revision if publisher_revision in (1, 2, 3, 4, 5) else 0,
                            italic_words=plan.get('prose_revision') in {1, 2, 3, 4},
                            short_prose=plan.get('prose_revision') in {2, 3, 4},
                            ligature_prose=plan.get('prose_revision') in {3, 4},
                            binomial_tails=plan.get('prose_revision') == 4,
                            formula_openers=plan.get('formula_opener_revision') == 1,
                            dash_lists=plan.get('dash_list_revision') == 1,
                            spaced_names=plan.get('author_spacing_revision') == 1,
                            vector_fractions=plan.get('vector_fraction_revision') in {1, 2, 3},
                            fraction_labels=plan.get('vector_fraction_revision') in {2, 3},
                            fraction_structure=plan.get('vector_fraction_revision') == 3,
                            reading_structure=plan.get('reading_structure_revision', 0),
                            scientific_identifiers=plan.get('scientific_identifier_revision', 0),
                            url_groups=(plan['url_group_revision'] if plan.get('url_group_revision') in {1, 2, 3, 4} else 0),
                            script_geometry=plan.get('script_geometry_revision', 0),
                            author_details=plan.get('author_details_revision') == 1,
                            inline_fragments=plan.get('inline_fragment_revision', 0),
                            native_prose_recovery=plan.get('native_prose_recovery_revision') == 1,
                            split_table_titles=plan.get('split_table_title_revision') == 1,
                            scripted_table_units=plan.get('scripted_table_unit_revision') == 1,
                            raster_figure_captions=plan.get('raster_figure_caption_revision') == 1,
                            figure_caption_continuations=plan.get('figure_caption_continuation_revision') == 1,
                            ams_author_metadata=plan.get('ams_author_metadata_revision') == 1,
                            jcli_author_metadata=plan.get('jcli_author_metadata_revision') == 1,
                            horizontal_table_footnotes=plan.get('horizontal_table_footnote_revision', 0),
                            wide_math_hats=plan.get('wide_math_hat_revision') == 1,
                            wrapped_run_in_headings=plan.get('wrapped_run_in_heading_revision') == 1,
                            rotated_table_labels=plan.get('rotated_table_label_revision') == 1,
                            rotated_table_captions=plan.get('local_rotated_table_revision') in {1, 2},
                            filled_rotated_table_captions=plan.get('local_rotated_table_revision') == 2,
                            native_inline_math=plan.get('native_inline_math_revision', 0),
                            backmatter_structure=plan.get('backmatter_structure_revision') == 1,
                            page_progress=page_progress)
    if plan != actual:
        raise ValueError('自动版面计划与源文件/检测结果不一致；拒绝人工改写或过期缓存')
    skip_block_ids = skip_block_ids or set()
    if skip_block_ids - {b['id'] for b in actual['blocks']}:
        raise ValueError('保留原文选项包含源 PDF 没有的块')
    original = {b['id']: b for b in actual['blocks']}
    blocks = plan.get('blocks', [])
    # 科研散点图可能在同一坐标重复绘制同一字符（如 Biogeosciences 的
    # G / 下划线图元）。保护对象允许重复，仍逐对象对照 actual；不能把
    # 字典去重后的长度当成源对象数量。正文重复分组仍由下方门禁拒绝。
    if len(blocks) != len(actual['blocks']) or {b['id'] for b in blocks} != set(original):
        raise ValueError('版面计划必须逐一覆盖全部原文块')
    for block in blocks:
        expected = original[block['id']]
        if any(block.get(key) != expected[key] for key in ('page', 'rect', 'text', 'parts')):
            raise ValueError('计划中的原文或坐标发生变化；不允许修改原文和坐标')
        if block['kind'] not in {'body', 'figure', 'table', 'reference', 'caption',
                                 'formula', 'header-footer', 'preserve', 'review'}:
            raise ValueError('未知版面分类')
        if block['kind'] == 'review' and block['id'] not in skip_block_ids:
            from .diagnostics import LocatedError
            raise LocatedError('版面计划仍有待确认的阅读区域',
                [{'id': block['id'], 'source': block['text'], 'pages': [block['page']],
                  'regions': [{'page': block['page'], 'rect': block['rect']}]}], 'extraction')
    # 编码诊断是块级问题；只允许用户明确保留全部相应异常块时继续。
    # 旋转整页、图片覆盖等页级结构错误没有安全的句级跳过，不可一并清空。
    from .diagnostics import LocatedError
    anomalous = [b for b in blocks if b['kind'] in {'body', 'caption'} and any(
        c == '\ufffd' or (not c.isprintable() and not c.isspace() and c != '\u00ad') for c in b['text'])]
    remaining = [b for b in anomalous if b['id'] not in skip_block_ids]
    unresolved = [issue for issue in plan.get('issues', []) if '待译区域有未解决的异常编码' not in issue]
    if not anomalous:
        unresolved.extend(i for i in plan.get('issues', []) if '待译区域有未解决的异常编码' in i)
    if remaining or unresolved:
        raise LocatedError('版面计划存在未解决诊断：' + '; '.join(unresolved or plan['issues']),
            [{'id': b['id'], 'source': b['text'], 'pages': [b['page']],
              'regions': [{'page': b['page'], 'rect': b['rect']}]} for b in remaining], 'extraction')
    # 自动发现的保护范围不可通过删除或改写 JSON 条目绕开。
    if any(p not in plan.get('protected_regions', []) for p in actual['protected_regions']):
        raise ValueError('计划遗漏源图、表格或参考文献的保护区域')
    translated_kinds = {'body', 'caption'} if paragraph else {'body'}
    body_ids = {b['id'] for b in blocks if b['kind'] in translated_kinds}
    assigned = [sid for group in plan['groups'] for sid in group]
    if len(assigned) != len(set(assigned)) or set(assigned) != body_ids:
        raise ValueError('逻辑分组必须覆盖每个正文块一次，不得重复或遗漏')
    by_id = {b['id']: b for b in blocks}
    protected = list(plan['protected_regions'])
    protected.extend(b for b in blocks if b['kind'] not in translated_kinds)
    with open_source_pdf(caption_space.path if caption_space is not None else source) as document:
        for region in protected:
            number, values = region['page'], region['rect']
            if type(number) is not int or not 1 <= number <= len(document):
                raise ValueError('保护区域页号非法')
            if len(values) != 4 or not all(math.isfinite(v) for v in values):
                raise ValueError('保护区域坐标必须为有限数值')
            rect = fitz.Rect(values)
            if rect.is_empty or not document[number - 1].rect.contains(rect):
                raise ValueError('保护区域为空或越界')
    if skip_block_ids:
        from copy import deepcopy
        from itertools import groupby
        plan = deepcopy(plan)
        for block in plan['blocks']:
            if block['id'] in skip_block_ids:
                block['kind'] = 'preserve'
                block['preserve_reason'] = '用户选择跳过，保留原文'
        # 跳过中间的原块时，剩余正文会分隔在原文两侧。分开送给模型，避免
        # 省略的原文两侧被当成连续句子，或译文跨过这块原文排版。
        plan['groups'] = [list(run) for group in plan['groups']
                          for kept, run in groupby(group, key=lambda sid: sid not in skip_block_ids)
                          if kept]
    return plan, units_from_plan(plan, paragraph=paragraph)


def units_from_plan(plan: dict, *, paragraph: bool) -> list[dict]:
    """由已验证的计划构建段落；调用者必须先核对来源及完整字符几何。"""
    blocks = plan['blocks']
    from .paragraph_layout import witnessed_identifiers
    from .citation_surnames import join_citation_surnames, reference_surnames
    names = reference_surnames(blocks) if paragraph and plan.get('citation_revision', 0) >= 4 else set()
    observed_identifiers = (witnessed_identifiers(blocks) if paragraph
                            and plan.get('scientific_identifier_revision', 0) >= 3 else frozenset())
    by_id = {b['id']: b for b in blocks}
    translated_kinds = {'body', 'caption'} if paragraph else {'body'}
    protected = list(plan['protected_regions']) + [b for b in blocks if b['kind'] not in translated_kinds]
    units = []
    for ids in plan['groups']:
        if not ids:
            raise ValueError('逻辑分组不能为空')
        parts = []
        source_edits = []
        for sid in ids:
            block = by_id[sid]
            if 'drop_cap' in block:
                source_edits.append({**block['drop_cap'], 'source_block': sid})
            for index, original_part in enumerate(block['parts']):
                part = dict(original_part)
                if index == 0 and 'drop_cap' in block:
                    part['drop_cap_prefix'] = block['drop_cap']['text']
                # 原段落的短末行也有可用栏内空白。例如 URL 后的英文句点
                # 只有约 2 pt，但中文句号需要整字宽。允许该行最后一段使用
                # 原段落右边界以内的空白；不扩列、不跨越公式或其他文本块。
                # 上下标基线不同但仍属同一物理行，不能因此把前面的正文
                # 扩到引文右侧空白。使用字框垂直重合判断后续同行对象。
                later_on_line = any(min(p['rect'][3], part['rect'][3]) > max(p['rect'][1], part['rect'][1])
                                    for p in block['parts'][index + 1:])
                if not part['fixed'] and not later_on_line:
                    rect = fitz.Rect(part['rect'])
                    rect.x1 = max(rect.x1, block['rect'][2])
                    if list(rect) != part['rect'] or 'writing_rect' in part:
                        part['writing_rect'] = list(rect)
                if not part['fixed']:
                    part['source_block'] = sid
                    rect = fitz.Rect(part.get('writing_rect', part['rect']))
                    # 原英文字框只描述该行字体高度，不包括行间留白。中文
                    # 墨迹可能略高于英文而仍完全容得下；按相邻正文行之间
                    # 空白的中线分配可写高度，保留原字号，不侵入邻行或保护区。
                    # 数学上下标会把一个物理段落拆成多个原生块，因此邻行
                    # 来自同页、同一水平范围内的正文，而不局限于原生块编号。
                    peers = [p for peer in blocks if peer['kind'] == 'body' and peer['page'] == part['page']
                             for p in peer['parts'] if not p['fixed']
                             and min(p['rect'][2], part['rect'][2]) > max(p['rect'][0], part['rect'][0])]
                    above = [p['rect'][3] for p in peers if p['rect'][3] <= rect.y0]
                    below = [p['rect'][1] for p in peers if p['rect'][1] >= rect.y1]
                    if above:
                        rect.y0 -= min(rect.y0 - max(above), part['size']) / 2
                    if below:
                        rect.y1 += min(min(below) - rect.y1, part['size']) / 2
                    if list(rect) != part['rect'] or 'writing_rect' in part:
                        part['writing_rect'] = list(rect)
                    # 邻段的总外框可能覆盖本段末行（例如下一段首行从右侧
                    # 公式后开始、第二行回到栏左边）。避让实际文字片段，
                    # 不把总外框中的空白误当成文字；图表等仍用完整保护区。
                    nearby = protected + [p for b in blocks if b['id'] != sid and b['kind'] == 'body'
                                          for p in b['parts']]
                    part['protected_rects'] = [list(box) for p in nearby if p['page'] == part['page']
                                               for box in fixed_text_rectangles(p) if rect.intersects(box)]
                parts.append(part)
        if paragraph:
            from .paragraph_layout import merge_inline_parts
            parts = merge_inline_parts(parts, join_urls=plan.get('url_group_revision') in {1, 2, 3, 4})
            if names:
                parts = join_citation_surnames(parts, names)
        source_parts, slots, anchors = [], [[]], []
        for part in parts:
            if part['fixed']:
                marker = '{v' + str(len(anchors)) + '}'
                anchors.append(part)
                source_parts.append(marker)
                slots.append([])
            else:
                # 相邻行的字体字框可重叠而墨迹不重叠（实测网址行上方正文）。
                # 不在这里仅凭整框相交否决：模型调用前的字符删除预检必须
                # 证明每个正文字符均能安全删除，排字再避开所有保护区域。
                slots[-1].append(part)
                source_parts.append(part['text'])
        if paragraph and len(ids) == 1 and by_id[ids[0]].get('wrapped_run_in_heading'):
            # 版面提取已经核对完整词。排字和安全删除仍使用未改写的两行字形。
            text = by_id[ids[0]]['text']
        elif paragraph:
            from .paragraph_layout import source_text
            text = source_text(parts, join_wrapped_identifiers=plan.get('scientific_identifier_revision', 0) >= 2,
                               observed_identifiers=observed_identifiers)
        else:
            text = _plain(' '.join(source_parts))
        # 跨行/页断词仅在英文小写续词前连接，保留减号与科学表达式。
        text = re.sub(r'(?<=[A-Za-z])- (?=[a-z])', '', text)
        if not text or not any(slots):
            raise ValueError('自动分组没有可翻译文字，正文分类尚未闭合')
        # 两端对齐的英文词有时被 PDF 提取器拆成多个同基线“行”。这些
        # 词之间没有固定锚点，应共用连续排字区域，不能把原空格变成不可
        # 使用的孔洞。限定同一原生块/字重/字号和相邻范围，避免跨栏合并。
        joined_slots = []
        for slot in slots:
            joined = []
            for part in slot:
                last = joined[-1] if joined else None
                if (last and last.get('source_block') == part.get('source_block')
                        and last['page'] == part['page'] and last['bold'] == part['bold']
                        and abs(last['baseline'] - part['baseline']) < .1
                        and abs(last['size'] - part['size']) < .1
                        and 0 <= part['rect'][0] - last['rect'][2] <= 2 * part['size']):
                    last['writing_rect'] = list(fitz.Rect(last.get('writing_rect', last['rect'])) |
                                                fitz.Rect(part.get('writing_rect', part['rect'])))
                    last['rect'] = list(fitz.Rect(last['rect']) | fitz.Rect(part['rect']))
                    last['chars'] = last['chars'] + part['chars']
                    last['text'] += ' ' + part['text']
                    last['protected_rects'] = last.get('protected_rects', []) + part.get('protected_rects', [])
                else:
                    joined.append(dict(part))
            joined_slots.append(joined)
        units.append({'id': segment_id(text), 'source': text, 'slots': joined_slots,
                      'anchors': anchors, 'blocks': ids,
                      **({'caption': True} if paragraph and all(by_id[sid]['kind'] == 'caption' for sid in ids) else {}),
                      **({'source_edits': source_edits} if source_edits else {})})
    if paragraph:
        from .paragraph_layout import attach_frames
        attach_frames(units, plan)
        for unit in units:
            if rotation := by_id[unit['blocks'][0]].get('local_rotation'):
                unit['local_rotation'] = rotation
    return units


def anchor_errors(unit: dict, target: str) -> list[str]:
    """先代回不可修改的锚点，再检查译文括号；仅数占位符不能发现重复右括号。

    跨物理分段的源文可能本身不配对，因此比较源/目标的末尾深度和最小深度，
    不假定每段均从零开始。允许中英文括号转换及合理新增的完整括号对。
    """
    markers = ['{v' + str(i) + '}' for i in range(len(unit['anchors']))]
    if FORMULA_RE.findall(target) != markers:
        return [f'固定公式/引用锚点的数量或顺序改变：原文要求 {markers!r}；译文实际 {FORMULA_RE.findall(target)!r}']
    if 'source' not in unit:
        return []
    def profile(text):
        for marker, anchor in zip(markers, unit['anchors']):
            text = text.replace(marker, anchor['text'])
        result = []
        for opening, closing in [('(（', ')）'), ('[［', ']］')]:
            depth = lowest = 0
            for character in text:
                depth += 1 if character in opening else -1 if character in closing else 0
                lowest = min(lowest, depth)
            result.append((depth, lowest))
        return result
    if profile(unit['source']) == profile(target):
        return []
    # 只在已经判定失败后抽取可读证据，不改变允许中英文括号等价的规则。
    bracket_sequences = []
    for text in (unit['source'], target):
        for marker, anchor in zip(markers, unit['anchors']):
            text = text.replace(marker, anchor['text'])
        bracket_sequences.append(''.join(c for c in text if c in '()（）[]［］'))
    return [f'还原固定锚点后括号不配对：不得重复锚点已有括号；'
            f'原文括号序列 {bracket_sequences[0]!r}；译文括号序列 {bracket_sequences[1]!r}']


def _fit_slot(slot, tokens, unit, current, regular_font, bold_font, *, spread=False):
    """在两个固定锚点之间排完整文字；均匀换行失败时由调用方采用已验证布局。"""
    rest, placements = list(tokens), []
    remaining_parts = list(slot)
    while remaining_parts and rest:
        part = remaining_parts.pop(0)
        if part.get('bold') and bold_font is None:
            raise ValueError('粗体源文字缺少对应中文粗体字体')
        font = bold_font if part.get('bold') else regular_font
        # 保护检查在 144 dpi 的整像素上执行；排字避让同一像素范围，
        # 再留半个像素的抗锯齿边界，防止字框不交叠而边缘墨迹互相覆盖。
        obstacles = []
        for anchor in unit['anchors']:
            if anchor['page'] == part['page'] and anchor.get('rect'):
                for rect in fixed_text_rectangles(anchor):
                    box = fitz.Rect((rect * 2).irect) / 2
                    obstacles.append(fitz.Rect(box.x0 - .25, box.y0 - .25, box.x1 + .25, box.y1 + .25))
        obstacles.extend(fitz.Rect(r) for r in part.get('protected_rects', []))
        free = writing_rectangles(part.get('writing_rect', part['rect']), obstacles)
        if not free:
            continue
        best = None
        for rect in sorted(free, key=lambda r: r.get_area(), reverse=True):
            width = rect.width - .1
            if spread and remaining_parts:
                # 按剩余源行宽度分配译文，避免短中文全部挤在段首、原引用
                # 却孤立在几行之后。只调整已有文字的换行，不增加或删减内容。
                following = sum(fitz.Rect(p.get('writing_rect', p['rect'])).width
                                for p in remaining_parts)
                fraction = width / (width + following)
                desired = font.text_length(''.join(rest), fontsize=current) * fraction
                width = min(width, max(desired, font.text_length(rest[0], fontsize=current)))
            line, count = '', 0
            while count < len(rest) and font.text_length(line + rest[count], fontsize=current) <= width:
                line += rest[count]
                count += 1
            # 中文避头尾：不能把逗号等标点留到下一行，也不把左括号
            # 单独留在行末。只调整本段换行，不把文字移过固定引用锚点。
            while count > 0 and count < len(rest) and rest[count][0] in NO_LINE_START:
                count -= 1
            while count > 0 and count < len(rest) and rest[count - 1][-1] in NO_LINE_END:
                count -= 1
            line = ''.join(rest[:count])
            if not line.strip():
                continue
            left, bottom, right, top = line_ink(font, line, current)
            # 保持原行区域，在区域内微调基线以容纳真实汉字墨迹；
            # 引用上下方的空白高度不足时不能仅凭字符串宽度判定成功。
            lowest, highest = rect.y0 + top, rect.y1 + bottom
            if lowest > highest or right - min(0, left) > rect.width:
                continue
            if '_line_baseline' in part:
                baseline = part['_line_baseline']
                if not lowest <= baseline <= highest:
                    continue
            else:
                baseline = min(highest, max(lowest, part.get('baseline', lowest)))
            item = {**part, 'rect': list(rect), 'target': line, 'font_size': current,
                    'baseline': baseline, 'origin_x': rect.x0 - min(0, left)}
            # 上一行下标侵入时，面积最大的空白矩形可能更窄，少放
            # 一个字；略矮但更宽的区域却能放全。按实际容字数选择，
            # 不能选到第一个局部可行矩形就误报整段溢出。
            if best is None or count > best[0]:
                best = count, item
        if best is not None:
            placements.append(best[1])
            del rest[:best[0]]
            # 上一行的下标可能只侵入本行中间，左右仍有足够高度。
            # 允许在同一基线上继续使用右侧不相交区域，避免只选一片
            # 空白而误报溢出；游标严格右移，不重复占用任何写入区域。
            outer = fitz.Rect(part.get('writing_rect', part['rect']))
            cursor = best[1]['rect'][2]
            if rest and outer.x1 - cursor > .1:
                remaining_parts.insert(0, {**part, 'writing_rect': [cursor, outer.y0, outer.x1, outer.y1],
                                           '_line_baseline': best[1]['baseline']})
    return placements, rest


def fit_unit(unit: dict, target: str, font: fitz.Font, min_size: float | None,
             bold_font: fitz.Font | None = None) -> list[dict]:
    """锚点之间分别排字，锚点保持源位置；全文译文仍来自一次联合翻译。

    不强迫把中文语序挪过固定引用。若无法在锚点之间容纳译文，等待可验证的自动恢复；
    不移动公式、不截断译文、不把溢出称为已解决。
    """
    if 'local_rotation' in unit:
        from .rotated_caption import local_caption_placements
        return local_caption_placements(unit, target, font, min_size, bold_font)
    if 'frames' in unit:
        from .paragraph_layout import fit_paragraph
        return fit_paragraph(unit, target, font, min_size, bold_font)
    errors = anchor_errors(unit, target)
    if errors:
        raise ValueError('; '.join(errors))
    regular_font = font
    chunks = FORMULA_RE.split(target)
    sizes = [p['size'] for slot in unit['slots'] for p in slot]
    size = median(sizes)
    floor = size if min_size is None else min_size
    if not math.isfinite(floor) or floor <= 0 or floor > size:
        raise ValueError('最小字号必须为正数，且不大于源正文字号')
    for step in range(math.ceil((size - floor) * 10) + 1):
        current = max(floor, size - step / 10)
        placements, complete = [], True
        for chunk_index, (chunk, slot) in enumerate(zip(chunks, unit['slots'])):
            # 中英文之间的可选空格不属于科学标记。窄引文间隙里一个空格
            # 就可能挤出完整模型名称；中文排版可直接相邻，数值与 ASCII
            # 单位内部的空格则保持，不能拆开或改写标识符来伪造容纳成功。
            compact = chunk if '_manual_revision' in unit else re.sub(
                r'(?<=[\u3400-\u9fff]) +(?=[A-Za-z0-9])|(?<=[A-Za-z0-9]) +(?=[\u3400-\u9fff])',
                '', _plain(chunk))
            rest = re.findall(r'https?://\S+|' + DATA_FIELD_RE.pattern + r'|[A-Za-z0-9]+(?:[.−–/-][A-Za-z0-9]+)*|.', compact)
            # 已有范围线/连字符是合法换行点，例如窄行中的（1981–2014）。
            # 不拆英文单词或小数，不增删连字符；各行重新连接仍是完整原标记。
            rest = [piece for token in rest for piece in
                    ([token] if token.startswith(('http://', 'https://')) else re.split(r'(?<=[–/-])', token)) if piece]
            fitted, rest_left = _fit_slot(slot, rest, unit, current, regular_font, bold_font)
            if not rest_left and len(slot) > 1:
                # 保持正常行宽，把需要的行均匀放在原段落高度内。若强制
                # 每条英文源行都写中文，会产生只有半栏宽的碎行。跨页、
                # 跨栏及图片间隙两侧的边界行必须保留，不能把某一段腾空。
                boundaries = set()
                for i in range(1, len(slot)):
                    previous, following = slot[i - 1], slot[i]
                    a, b = fitz.Rect(previous['rect']), fitz.Rect(following['rect'])
                    if (previous['page'] != following['page'] or b.y0 < a.y0 - 1
                            or b.y0 - a.y1 > 2 * max(a.height, b.height)):
                        boundaries.update((i - 1, i))
                for count in range(min(len(slot), max(2, len(fitted))), len(slot) + 1):
                    indices = boundaries | {round(i * (len(slot) - 1) / (count - 1)) for i in range(count)}
                    selected = [slot[i] for i in sorted(indices)]
                    balanced, pending = _fit_slot(selected, rest, unit, current, regular_font, bold_font, spread=True)
                    if not pending and len(balanced) >= len(fitted):
                        fitted = balanced
                        break
            if fitted and chunk_index < len(unit['anchors']) and slot:
                last, original_last = fitted[-1], slot[-1]
                anchor = unit['anchors'][chunk_index]
                # 只有实际写到引用前的最后源行，才向该行右侧贴齐。引用与
                # 公式的位置始终不动；不能把上一行的字平移到另一页或跨过锚点。
                if (last['page'] == anchor['page'] and last['rect'][1] < original_last['rect'][3]
                        and last['rect'][3] > original_last['rect'][1]
                        and anchor['rect'][0] >= last['rect'][2]):
                    selected_font = bold_font if last.get('bold') else regular_font
                    left, _, right, _ = line_ink(selected_font, last['target'], current)
                    advance = selected_font.text_length(last['target'], fontsize=current)
                    last['origin_x'] = max(last['rect'][0] - min(0, left),
                                           last['rect'][2] - max(advance, right) - .05)
            placements.extend(fitted)
            rest = rest_left
            if rest:
                complete = False
                break
        if complete:
            return placements
    raise ValueError(f'完整译文无法放入原区域和固定引文之间：段落 {unit.get("id", "unknown")[:12]}，'
                     f'锚点间区域 {chunk_index + 1} 尚余 {len("".join(rest))} 字符；保留断点等待修正')


def _verify_white_text_fringe(source, page, editable, before, after, difference, scale):
    """用原字形在白底上的精确 RGB 重放确认透明掩模漏掉的渐淡像素。"""
    from .font_geometry import source_anchor_ink_rectangles, source_anchor_masks
    from .safe_text import fixed_characters

    pale, white = (254, 254, 254), (255, 255, 255)
    bounds = difference.getbbox()
    left, top, right, bottom = bounds
    changed = []
    for y in range(top, bottom):
        for x in range(left, right):
            point = x, y
            if any(difference.getpixel(point)):
                if before.getpixel(point) != pale or after.getpixel(point) != white:
                    return False
                changed.append(point)

    footprint = fitz.Rect(*(edge / scale for edge in bounds))
    intersecting = {index: kind for index, (kind, box) in enumerate(page.get_bboxlog())
                    if kind != 'ignore-text' and footprint.intersects(box)}
    if set(intersecting.values()) != {'fill-text'}:
        return False
    regions = [part for part in editable if part['page'] == page.number + 1 and fixed_characters(part)]
    allowed = {(ord(char['text']), tuple(char['origin'])) for part in regions
               for char in fixed_characters(part) if len(char['text']) == 1}
    retained = [{'text': chr(code), 'origin': origin, 'rect': box}
                for span in page.get_texttrace() if span['seqno'] in intersecting
                for code, gid, origin, box in span['chars']
                if gid >= 0 and not chr(code).isspace() and (code, origin) not in allowed]
    if retained:
        # 判断未翻译字形使用原轮廓，而非推进框，避免放行相邻斜体的墨迹。
        ink = source_anchor_ink_rectangles(page, retained, {})
        margin = 1 / scale
        if not ink or any((box + (-margin, -margin, margin, margin)).intersects(footprint) for box in ink):
            return False
    # MuPDF 在白底绘制时可产生 RGB 254，但同一点透明 alpha 量化为 0。
    # 仅承认同一原字形在同一白底的精确值，仍拒绝新增墨迹、移动和改色。
    replay, _ = source_anchor_masks(source, regions, scale=scale,
                                    allow_blank_soft_hyphen=True, on_white=True)
    mask = replay.get(page.number + 1)
    return mask is not None and all(mask.getpixel(p) == pale for p in changed)


def verify_unchanged(source: Path, candidate: Path, editable: list[dict], *, scale: int = 2, expected_links: dict | None = None) -> dict:
    """比较每页所有非正文像素，并核对链接与页框，不用对象数量冒充内容相同。

    检查分辨率记录在报告中；这证明该分辨率下的可见内容一致，不声称文件字节
    完全一致。正文框边界外只留一像素抗锯齿容差，保护区域仍另外逐区比较。
    """
    pages = []
    body_masks = None
    with open_source_pdf(source) as before, fitz.open(candidate) as after:
        if annotated := remove_review_annotations(after):
            raise ValueError(f'译文第{annotated[0]}页仍含非链接批注')
        if len(before) != len(after):
            raise ValueError('源/译页数改变')
        for number, (a, b) in enumerate(zip(before, after), 1):
            if a.mediabox != b.mediabox or a.cropbox != b.cropbox or a.rotation != b.rotation:
                raise ValueError('源页面几何改变')
            def links(values):
                return sorted(str({k: (tuple(round(x, 3) for x in v) if expected_links is not None and isinstance(v, (fitz.Rect, fitz.Point)) else str(v)) for k, v in sorted(link.items()) if k not in {'xref', 'id'}})
                              for link in values)
            expected = expected_links[number] if expected_links is not None else a.get_links()
            if expected_links is not None:
                from .paragraph_layout import links_equal
                equal = links_equal(expected, b.get_links())
            else:
                equal = links(expected) == links(b.get_links())
            if not equal:
                raise ValueError(f'第{number}页链接发生变化')
            x, y = a.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False), b.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            left, right = Image.frombytes('RGB', (x.width, x.height), x.samples), Image.frombytes('RGB', (y.width, y.height), y.samples)
            diff = ImageChops.difference(left, right)
            mask = ImageDraw.Draw(diff)
            for part in editable:
                if part['page'] == number:
                    r = fitz.Rect(part.get('writing_rect', part['rect'])) * scale
                    mask.rectangle((math.floor(r.x0) - 1, math.floor(r.y0) - 1,
                                    math.ceil(r.x1) + 1, math.ceil(r.y1) + 1), fill=(0, 0, 0))
            if diff.getbbox():
                # 原始j等字形的负左侧承可能越过PDF字符推进框。只扣除
                # 已绑定原字体、原坐标的待译正文实际墨迹，不扩大矩形
                # 容差；未知字体仍严格失败，邻近固定字形另有独立校验。
                if body_masks is None:
                    from .font_geometry import source_anchor_masks
                    # 断词标记仅在已证实对应无墨空格时可忽略，避免它阻断
                    # 同行可译字形的精确掩模；固定区仍沿用严格检查。
                    body_masks, _ = source_anchor_masks(source, editable, scale=scale,
                                                         allow_blank_soft_hyphen=True)
                if number in body_masks:
                    ink = body_masks[number].point(lambda value: 255 if value else 0)
                    diff.paste((0, 0, 0), mask=ink)
                if diff.getbbox() and not _verify_white_text_fringe(source, a, editable, left, right, diff, scale):
                    from .diagnostics import LocatedError
                    region = [v/scale for v in diff.getbbox()]
                    # 差异区不一定属于某个句子；显示真实像素范围及该范围
                    # 的原页上下文，不把邻近正文伪称为已定位的失败译文。
                    raise LocatedError(f'第{number}页正文区域外像素改变，拒绝发布候选', [{
                        'pages': [number], 'source': a.get_textbox(fitz.Rect(region)),
                        'regions': [{'page': number, 'rect': region}],
                        'errors': ['preservation.pixels 原文保护范围出现可见差异；可能存在越界排字、位移或源内容缺失。'],
                    }], 'preservation')
            pages.append({'page': number, 'outside_pixels_equal': True})
    return {'dpi': scale * 72, 'pages': pages}
