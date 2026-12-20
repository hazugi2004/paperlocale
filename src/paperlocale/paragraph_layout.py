"""自然段排版：物理框保存位置，逻辑段保证连续，行内原字形随正文流动。

不根据译文中的换行新增段落，不用空格撑满行，也不把引文锁在旧英文位置。
跨页/栏/图的段落仍只翻译一次；按原物理框容量分配连续的译文词元。
独立公式、图内文字、书目沿用源版面保护。未知原字体的行内字形明确报错。
"""
from __future__ import annotations

from .font_geometry import open_source_pdf

import math
import re
from itertools import product
from statistics import median

import pymupdf as fitz

from .contracts import DATA_FIELD_RE
from .font_geometry import line_ink, _source_anchor_glyphs
from .citation_surnames import physical_fragments, physical_placements, surname_tokens
from .protected_unicode import reviewed_type1_delta_width
from .source_layout import CAPTION, APPENDIX_CAPTION, MAIN_HEADING, NO_LINE_START, NO_LINE_END, SCHEMELESS_HOST, anchor_errors


def _closes_number_series(previous, following):
    """原句在括号内的数字并列处换行，例如「clusters (1 and / 2) and ...」。"""
    return (re.match(r'^\s*\d{1,3}\)(?:\s|$)', following) is not None
            and re.search(r'\(\s*\d{1,3}(?:\s*,\s*\d{1,3})*\s*,?\s+(?:and|or)\s*$',
                          previous, re.I) is not None)


def starts_paragraph(native_lines, preceding, line, *, dash_lists=False, structured_headings=False,
                     number_series=False):
    """原生块可包含多段；用首行缩进或额外行距划分，忽略同行上标碎片。"""
    if not preceding:
        return False
    previous = preceding[-1]
    sizes = [s['size'] for s in line['spans'] for c in s['chars'] if not c['c'].isspace()]
    # 控制码空格恢复后可能留下纯空白的原生行；它不构成新段落，
    # 也没有可用于估算正文行距的字号样本。
    if not sizes:
        return False
    size = median(sizes)
    baseline = max(s['origin'][1] for s in line['spans'])
    previous_y = max(s['origin'][1] for s in previous['spans'])
    if baseline - previous_y < .6 * size:
        return False
    value = ''.join(c['c'] for s in line['spans'] for c in s['chars'])
    prefix = ' '.join(''.join(c['c'] for s in l['spans'] for c in s['chars']) for l in preceding)
    # 数字并列的右括号可恰在物理行首。只豁免前文已见「(数字 and/or」的情形；
    # 段首缩进、行距、标题和真正的悬挂编号仍按原有几何检查处理。
    if (dash_lists and re.match(r'^[–—]\s+[A-Za-z]', value) or
            re.match(r'^(?:\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)]|[•●▪])(?:\s+[A-Za-z]|$)', value)
            and not (number_series and _closes_number_series(prefix, value))):
        return True
    if structured_headings and MAIN_HEADING.fullmatch(prefix.strip()):
        return True
    if re.match(r'^\d+(?:\.\d+)+\.?\s', prefix) and len(prefix.split()) <= 18:
        # 正常字重的两行小节标题可能与正文共用PDF块。以相对本块
        # 正文行距的额外留白结束标题，保留同样行距的标题续行。
        ys = sorted({round(s['origin'][1],2) for l in native_lines for s in l['spans']})
        gaps = [b-a for a,b in zip(ys,ys[1:]) if b-a > .6*size]
        if gaps and baseline-previous_y > 1.15*median(gaps):
            return True
    # 同一编号项的正文左边界来自续行，不能把含编号的首行当左边界；
    # 否则每条续行都会被误判为新段落。
    if re.match(r'^(?:\(\d{1,3}\)|\d{1,3}[.)])\s+', prefix):
        body_left = min((l['bbox'][0] for l in preceding[1:]), default=line['bbox'][0])
        if abs(line['bbox'][0]-body_left) < .7*size and baseline-previous_y < 1.65*size:
            return False
    # 字母编号的斜体标题可以自然续行；正文开始时的字体变化终止续接。
    if (re.match(r'^[a-z]\.\s+', prefix) and baseline-previous_y < 1.65*size and
            all(s['flags'] & 2 for l in [*preceding, line] for s in l['spans'])):
        return False
    # 独立圆点/编号在左侧悬挂，不能拿它作为正文左边界，否则列表
    # 的每条续行都会被误判为首行缩进，拆成多个自然段。
    prose_lines = [l for l in native_lines if re.search(r'[A-Za-z]{2}',
                   ''.join(c['c'] for s in l['spans'] for c in s['chars']))]
    left = min(l['bbox'][0] for l in (prose_lines or native_lines))
    indent = line['bbox'][0] - left
    widths = [l['bbox'][2] - l['bbox'][0] for l in native_lines]
    # 公式后的小片段也可能从右侧开始；段首缩进应小于四个正常字号。
    return (.75 * size < indent < 4 * size and max(widths) > 10 * size or
            baseline - previous_y > 1.65 * size)


def _centered_appendix_continuation(previous, following, title_rect, continuation_rect, size):
    # 同号粗体的附录标题可能由两个居中原生行排印。只有带连接词、向内缩进
    # 且紧贴正常行距的短续行才共享标题框，保留相邻正文和独立小节的边界。
    title = previous['text'].strip()
    continuation = following['text'].strip()
    if (not previous.get('heading') or following.get('heading') or following.get('list_start')
            or previous.get('italic') or following.get('italic')
            or previous['page'] != following['page']
            or not re.match(r'^Appendix\s+[A-Z0-9]+\s*:\s+\S', title)
            or not re.match(r'^(?:for|of|in|on|with|from)\s+\S', continuation)
            or len(continuation.split()) > 9 or continuation.endswith(('.', '!', '?', ';', ':'))
            or continuation_rect.x0 - title_rect.x0 < size
            or title_rect.x1 - continuation_rect.x1 < size
            or abs(continuation_rect.x0 + continuation_rect.x1 - title_rect.x0 - title_rect.x1) > size):
        return False
    baselines = []
    for block in (previous, following):
        baseline = block['parts'][0]['baseline']
        if any(not part['bold'] or abs(part['size'] - size) > .1
               or abs(part['baseline'] - baseline) > .1 for part in block['parts']):
            return False
        baselines.append(baseline)
    return .9 * size <= baselines[1] - baselines[0] <= 1.5 * size


def _caption_script_successor(previous, following):
    """用普通文字基线及紧邻的原生指数确认跨块同行。"""
    if (previous['page'] != following['page'] or previous['kind'] != 'caption'
            or following['kind'] != 'caption' or len(following['parts']) < 2):
        return False
    left = previous['parts'][-1]
    exponent, right = following['parts'][:2]
    size = left['size']
    return (not left['fixed'] and exponent['fixed'] and not right['fixed']
            and re.search(r'[A-Za-z)]$', left['text'].rstrip())
            and re.fullmatch(r'[−-]\d{1,2}[)\]]?', exponent['text'].strip())
            and abs(left['baseline'] - right['baseline']) <= .05
            and abs(size - right['size']) <= .05 and left['bold'] == right['bold']
            and .35 * size <= exponent['size'] < .85 * size
            and .2 * size <= right['baseline'] - exponent['baseline'] <= .65 * size
            and abs(left['rect'][2] - exponent['rect'][0]) <= .05
            and abs(exponent['rect'][2] - right['rect'][0]) <= .05)


def _ordered_caption_blocks(blocks):
    """上标可以让续块的外框顶部早于标题，按已证实的同行进宽恢复读序。"""
    for index in range(1, len(blocks)):
        continuation, heading = blocks[index - 1:index + 1]
        if (APPENDIX_CAPTION.match(heading['text']) and not APPENDIX_CAPTION.match(continuation['text'])
                and _caption_script_successor(heading, continuation)):
            blocks[index - 1:index + 1] = [heading, continuation]
    return blocks


def paragraph_groups(blocks, *, section_boundaries=True, mixed_first_page=True, dash_lists=False, pipe_headings=False, structured_headings=False, appendix_captions=False, heading_styles=False, backmatter_structure=False, math_closures=False, number_series=False, centered_appendix_headings=False, scripted_caption_wraps=False):
    """正文与图注分别建立阅读链；缩进段首和标题是不可跨越的段落边界。"""
    groups = []
    # AGU 首页为窄侧栏加宽正文，按页面中线分类会把侧栏续行与摘要交错。
    # 只在首面存在明确的宽正文和完全位于其左侧的窄栏时分别读取两条链；
    # 常规双栏/通栏及后续跨页顺序沿用原计划。
    first = [b for b in blocks if b['page'] == 1 and b['kind'] == 'body']
    wide = [b for b in first if 'page_width' in b and b['rect'][2]-b['rect'][0] > .5*b['page_width']
            and .25*b['page_width'] < b['rect'][0] < .5*b['page_width']]
    gutter = min((b['rect'][0] for b in wide), default=None)
    sidebar = gutter is not None and any(b['rect'][2] < gutter and
                  b['rect'][2]-b['rect'][0] < .3*b['page_width'] for b in first)
    if sidebar:
        top, bottom = min(b['rect'][1] for b in wide), max(b['rect'][3] for b in wide)
        lower = [b for b in first if b['rect'][1] >= bottom and
                 .3*b['page_width'] < b['rect'][2]-b['rect'][0] < .5*b['page_width']]
        # 必须在摘要下方同时看到正常宽度的左右两栏，才认定版式已切换。
        # AGU 窄侧栏可能比主栏更长，仅因超过主栏底部不能截断侧栏阅读链。
        mixed_first_page = mixed_first_page and any(b['rect'][0] < .25*b['page_width'] for b in lower) \
                           and any(b['rect'][0] >= .5*b['page_width'] for b in lower)
        def reading_key(block):
            # Elsevier 首页上半是关键词侧栏+宽摘要，下半已恢复标准双栏。
            # 不能把摘要的分栏线沿用到整页，否则下半左/右正文会按 y
            # 交错。只有侧栏高度范围内使用侧栏分栏线，其余按正常栏序。
            band = (0 if block['rect'][3] <= top else 1 if block['rect'][1] < bottom else 2) \
                   if mixed_first_page and block['page'] == 1 else 0
            sidebar_column = block['page'] == 1 and (not mixed_first_page or band == 1)
            column = int(block['rect'][2] >= gutter) if sidebar_column else int(block['rect'][0] >= block['page_width']/2)
            return block['page'], band, column, block['rect'][1]
        blocks = sorted(blocks, key=reading_key)
    for kind in ('body', 'caption'):
        previous = None
        candidates = [block for block in blocks if block['kind'] == kind]
        if kind == 'caption' and scripted_caption_wraps:
            candidates = _ordered_caption_blocks(candidates)
        for block in candidates:
            ordinary = [p for p in block['parts'] if not p['fixed']]
            if not ordinary:
                continue
            size = median(p['size'] for p in ordinary)
            indent = block['parts'][0]['rect'][0] - block['rect'][0]
            connect = False
            if previous:
                old = [p for p in previous['parts'] if not p['fixed']]
                a, b = fitz.Rect(previous['rect']), fitz.Rect(block['rect'])
                style = (abs(median(p['size'] for p in old) - size) < .6 and
                         is_bold(old) == is_bold(ordinary))
                if heading_styles and is_bold(old) and is_bold(ordinary) and previous.get('italic') != block.get('italic'):
                    style = False
                new_frame = block['page'] != previous['page'] or b.y0 < a.y0 or b.y0 - a.y1 > 2 * size
                full_end = old[-1]['rect'][2] > a.x1 - 2 * size
                incomplete = (not re.search(r'[.!?:;][\s\d)\]]*$', previous['text']) or
                              bool(re.search(r'\b(?:i\.e|e\.g)\.$', previous['text'])))
                connect = (style and block['page'] <= previous['page'] + 2 and indent < .7 * size and
                           (len(previous['text']) >= 25 or not new_frame) and
                           (incomplete or new_frame and full_end))
                # 编号首行可能以句号结束，后续悬挂行仍属于该列表项。
                # 只在同页紧邻、字号字重一致且左侧确有悬挂缩进时连接。
                if (kind == 'body' and style and block['page'] == previous['page'] and
                        (re.match(r'^(?:\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)]|[•●▪])\s+[A-Za-z]', previous['text']) or dash_lists and re.match(r'^[–—]\s+[A-Za-z]', previous['text'])) and
                        .7*size < b.x0-a.x0 < 4*size and -.5*size <= b.y0-a.y1 < size):
                    connect = True
                if kind == 'caption':
                    connect = (style and block['page'] == previous['page'] and
                               not (APPENDIX_CAPTION if appendix_captions else CAPTION).match(block['text']))
                elif (block.get('list_start') or dash_lists and re.match(r'^[–—]\s+[A-Za-z]', block['text'])
                      or re.match(r'^(?:\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)]|[•●▪])\s+[A-Za-z]', block['text'])
                      and not (number_series and previous['page'] == block['page']
                               and abs(a.x0-b.x0) < .7*size and -.5*size <= b.y0-a.y1 < size
                               and _closes_number_series(previous['text'], block['text']))):
                    connect = False
                # 编号小节标题及独立公式之间的连接词各占原物理位置，
                # 不能把正文分配到标题/“and”的短框中。
                heading = lambda text: len(text.split()) <= 18 and bool(
                    re.match(r'^\d+(?:\.\d+)+\.?\s+[A-Z]', text) or
                    pipe_headings and re.match(r'^\d+(?:\.\d+)*\s*\|\s*[A-Z]', text) or
                    structured_headings and MAIN_HEADING.fullmatch(text))
                if sidebar and kind == 'body' and previous['page'] == block['page'] == 1 and (
                        (a.x1 < gutter) != (b.x1 < gutter)):
                    connect = False
                if kind == 'body' and (previous.get('heading') or block.get('heading') or heading(previous['text']) or heading(block['text']) or
                                       new_frame and re.fullmatch(r'and|or', block['text'], re.I)):
                    connect = False
                # 同栏紧邻的斜体续行与居中的粗体附录续行可以继续原生标题。
                title_group = any(b.get('heading') for b in blocks if b['id'] in groups[-1])
                if kind == 'body' and title_group:
                    connect = (style and block.get('italic') and not block.get('heading') and
                               block['page'] == previous['page'] and
                               -.5*size <= b.y0-a.y1 < size and abs(b.x0-a.x0) < 4*size)
                    if centered_appendix_headings and _centered_appendix_continuation(previous, block, a, b, size):
                        connect = True
                # 独立公式是物理和语义边界：公式两侧的“with/where”
                # 指向不同原位等式，不能合并后将解释文字移到另一式旁。
                # 以公式中心位于两个正文框之间为证据，同行的行内碎片
                # 不触发；公式自身继续使用源对象并接受像素保护检查。
                if kind == 'body' and previous['page'] == block['page'] and any(
                        f['kind'] == 'formula' and f['page'] == block['page'] and
                        a.y1 < (f['rect'][1]+f['rect'][3])/2 < b.y0 and
                        min(a.x0,b.x0) < f['rect'][2] and max(a.x1,b.x1) > f['rect'][0]
                        for f in blocks):
                    connect = False
                # 恢复原生脚本接缝后，定义仍应紧随本页公式；隔页的上一段
                # 即使句子未完，也不能吸收这一独立定义并夺走其原公式邻位。
                if (connect and kind == 'body' and block.get('_scripted_prose')
                        and block['page'] > previous['page'] + 1
                        and re.match(r'^where\b', block['text'], re.I)
                        and any(f['kind'] == 'formula' and f['page'] == block['page']
                                and 0 <= b.y0 - f['rect'][3] < 2 * size
                                and min(b.x1, f['rect'][2]) - max(b.x0, f['rect'][0]) > size
                                for f in blocks)):
                    connect = False
                # 独立的摘要/关键词标题是语义边界，即使与作者同字号、
                # 同字重，也不能因作者行没有句号而跨过日期行合并。
                if section_boundaries and kind == 'body' and any(
                        re.fullmatch(r'Abstract|Keywords', value.strip(), re.I)
                        for value in (previous['text'], block['text'])):
                    connect = False
                if backmatter_structure and kind == 'body':
                    # 数据可用性、作者贡献等声明首行可以紧接正文。按明确
                    # 栏目切段，避免相邻两条声明共享一个译段和物理写入框。
                    if re.match(r'^(?:Acknowledg(?:e)?ments|Author contributions|'
                                r'Competing interests|Review statement|'
                                r'(?:Data|Code|Data and code) availability)\s*[.:]',
                                block['text'], re.I):
                        connect = False
                    if previous.get('definition_row') or block.get('definition_row'):
                        connect = previous.get('definition_row') == block.get('definition_row')
                if (math_closures and kind == 'body' and previous['page'] == block['page']
                        and not previous.get('heading') and not block.get('heading')
                        and not previous.get('definition_row') and not block.get('definition_row')
                        and abs(a.x0 - b.x0) < 1 and a.y0 < b.y0 < a.y1
                        and block['text'].lstrip().startswith(')')
                        and previous['text'].count('(') > previous['text'].count(')')
                        and any(part.get('strokes') for part in previous['parts'])):
                    # 根号的原生笔画使两块框在公式所在行重叠。后一块的右括号
                    # 闭合上一块的括注，应合成一个译段，保留原读序与公式。
                    connect = True
            if connect and 'drop_cap' not in block:
                groups[-1].append(block['id'])
            else:
                groups.append([block['id']])
            previous = block
    return groups


def _caption_wider_successor(a, b):
    # 图 6 中第一行的源框因 PDF 浮点计算相差不到 0.001 pt。后框从同一行
    # 左缘展开并覆盖余下图注时，采用后框，避免把这一小条差值扩为整栏。
    return abs(a.y0 - b.y0) <= .01 and a.x1 <= b.x1 and a.y1 <= b.y1


def _caption_continues_inline(previous, following, size):
    """区分图注的原生同行公式续块与普通缩进、跨列或换行。"""
    if previous['kind'] != 'caption' or following['kind'] != 'caption':
        return False
    a, b = fitz.Rect(previous['rect']), fitz.Rect(following['rect'])
    tail, head = previous['parts'][-1], following['parts'][0]
    # 行内上下标会让字符框横向轻微交叠，基线也可错开。统一同栏的可写范围时，
    # 容许这个字形尺度的误差，要求块框重合，并且前框末端确有固定原字形。
    return (abs(a.x0 - b.x0) <= .01 and a.y0 - .01 <= b.y0 < a.y1
            and (a in b or b in a or _caption_wider_successor(a, b) or abs(a.x1 - b.x1) <= .01)
            and tail['fixed'] and abs(head['baseline'] - tail['baseline']) < .5 * size
            and abs(head['rect'][0] - tail['rect'][2]) <= .5 * size)


def attach_frames(units, plan):
    """每个原段落片段保留一个框；同一栏连续的原生块合并，不跨图填空。"""
    blocks = {b['id']: b for b in plan['blocks']}
    fraction_ends = {}
    for block in blocks.values():
        if block.get('native_indexed_fraction'):
            baseline = next(c['origin'][1] for p in block['parts'] for c in p['chars'] if c['text'] == '=')
            fraction_ends.setdefault(block['page'], []).append((block['rect'][2], baseline))
    for unit, ids in zip(units, plan['groups']):
        frames = []
        for index, sid in enumerate(ids):
            b = blocks[sid]
            parts = b['parts']
            ordinary = [p for p in parts if not p['fixed']]
            # A citation can occupy a whole continuation frame. Its native
            # glyph runs still supply the original size, weight and baselines.
            metrics = ordinary or parts
            size = median(p['size'] for p in metrics)
            rect = fitz.Rect(b['rect'])
            if b.get('definition_row'):
                # 短释义也可使用整列宽度，原位保留左栏数学符号。
                rect.x1 = b['definition_right']
            ys = sorted(set(round(p['baseline'], 2) for p in metrics))
            gaps = [y-x for x,y in zip(ys, ys[1:]) if .8*size < y-x < 1.7*size]
            frame = {'page': b['page'], 'rect': list(rect), 'size': size,
                     'bold': is_bold(metrics),
                     'leading': median(gaps) if gaps else size * 1.2,
                     'indent': max(0, parts[0]['rect'][0] - rect.x0),
                     'weight': len(b['text']), 'source_block': sid}
            if len(ids) == 1 and b.get('horizontal_table_footnote'):
                frame['horizontal_table_footnote'] = True
            if b['kind'] == 'body' and len(ids) == 1 and len(ys) == 2 and gaps and frame['indent'] > 4*size:
                first_origin = next((c['origin'][0] for c in parts[0]['chars'] if c['text'].strip()), None)
                if first_origin is not None and any(
                    0 <= first_origin-right < .5*size and abs(ys[0]-baseline) < .08*size
                    for right, baseline in fraction_ends.get(b['page'], ())
                ):
                    frame['indexed_fraction_baselines'] = ys
            last = frames[-1] if frames else None
            # 悬挂缩进列表常被PDF拆为“带编号首行”和“内缩的后续行”。
            # 它们属于同一连续段落，不应按字符比例分给两个容量失衡的框。
            # 仅合并同页、右边界一致、紧邻且有明确列表编号的片段；后续
            # 行仍保留内缩，不能借合并框侵入编号左侧空白或邻近公式。
            hanging = (last and last['page'] == frame['page'] and
                       re.match(r'^(?:\(\d{1,3}\)|\d{1,3}[.)]|[a-z][.)]|[•●▪–—])\s+',
                                blocks[last['source_block']]['text']) and
                       .7*size < rect.x0-last['rect'][0] < 4*size)
            # 同段末行可比前行短；原生数学片段也可能与同一行正文框
            # 交叠。合并这些连续框，不把最后一句硬塞到短末行里。
            overlap = (last and (fitz.Rect(last['rect']) & rect).get_area() > 0)
            # 已证实续接到同一个指数的图注框必须共用首行；后续行沿原
            # 图注的左缘续排，避免两个片段分别占用相交写区。
            if (last and plan.get('reading_structure_revision', 0) >= 10
                    and _caption_script_successor(blocks[ids[index - 1]], b)):
                left = last['rect'][0]
                last['rect'] = list(fitz.Rect(last['rect']) | rect)
                last['weight'] += frame['weight']
                if len(ys) > 1:
                    last['hanging_indent'] = max(0, rect.x0 - left)
                    last['leading'] = frame['leading']
                continue
            if (last and last['page'] == frame['page'] and
                    ((abs(last['rect'][0] + last.get('hanging_indent', 0) - rect.x0) < 1 and rect.x1 <= last['rect'][2]+2) or
                     hanging and rect.x1 <= last['rect'][2]+2 or overlap) and
                    (overlap or -.5*size <= rect.y0-last['rect'][3] < size) and
                    frame['indent'] < .7*size):
                if hanging:
                    last['hanging_indent'] = rect.x0-last['rect'][0]
                last['rect'] = list(fitz.Rect(last['rect']) | rect)
                last['weight'] += frame['weight']
            else:
                if (overlap and last['page'] == frame['page'] and frame['indent'] >= .7 * size
                        and last['bold'] == frame['bold'] and abs(last['size'] - size) < .1
                        and _caption_continues_inline(blocks[ids[index - 1]], b, size)):
                    frame['continues_caption'] = True
                frames.append(frame)
        unit['frames'] = frames
        unit['kind'] = blocks[ids[0]]['kind']


def identify_url_fragments(parts, links, *, printed_hyphens=False, split_schemes=False):
    """以源链接注释定位字形，保留跨行网址各自的点击矩形。"""
    links = [(link['uri'], fitz.Rect(link['from'])) for link in links
             if link.get('uri', '').startswith(('https://', 'http://'))]
    if not links:
        return
    for part in parts:
        text = part['text'].strip().replace('\u00ad', '')
        if re.search(r'\s', text):
            continue
        # 排印断词符可以没有字形。网址外侧的括号按原样保留，
        # 但必须位于链接框外才能从目标地址的比对文本中排除。
        word = [(char['text'], fitz.Rect(char['rect'])) for char in part['chars']
                if char['text'].strip() and char['text'] != '\u00ad']
        if not word:
            continue
        # 仅把单独排在行末的协议视为候选。相邻源注释还须拼出完整 URI。
        split_scheme = split_schemes and not part['fixed'] and text.removeprefix('(') in ('http:', 'https:')
        alternates = []
        for uri, rect in links:
            covered = [(text, (box.tl + box.br) * .5 in rect) for text, box in word]
            start = int(covered[0] == ('(', False))
            end = len(covered) - int(covered[-1] == (')', False))
            chunk = covered[start:end]
            if chunk and all(inside for _, inside in chunk):
                visible = ''.join(text for text, _ in chunk)
                if split_scheme:
                    if visible == text.removeprefix('(') and uri.startswith(visible + '//'):
                        alternates.append({'uri': uri, 'rect': list(rect), 'text': visible,
                                           'split_scheme': True})
                    continue
                if visible in uri:
                    part['url_fragment'] = {'uri': uri, 'rect': list(rect), 'text': visible}
                    break
                if printed_hyphens and '\u2010' in visible:
                    uri_text = visible.replace('\u2010', '-')
                    if uri_text in uri:
                        alternates.append({'uri': uri, 'rect': list(rect), 'text': visible,
                                           'uri_text': uri_text})
        else:
            # 排印连字符和独立协议段都要求源注释唯一。只有续段合成完整 URI
            # 才能创建固定锚点，写回时继续使用原字形与原注释目标。
            if len(alternates) == 1:
                part['url_fragment'] = alternates[0]


def _join_url_fragments(parts):
    """只合并连续源片段可无损拼成完整 URI 的一处链接。"""
    index = 0
    while index < len(parts):
        first = parts[index]
        evidence = first.get('url_fragment')
        if not evidence or (not first['fixed'] and not evidence.get('split_scheme')) or first.get('strokes'):
            yield first
            index += 1
            continue
        uri = evidence['uri']
        visible = evidence.get('uri_text', evidence['text'])
        end = index + 1
        while uri.startswith(visible) and visible != uri and end < len(parts):
            previous, part = parts[end - 1:end + 1]
            following = part.get('url_fragment')
            gap = part['baseline'] - previous['baseline']
            if (not following or following['uri'] != uri or part.get('strokes')
                    or part['page'] != previous['page'] or not -.2 * part['size'] <= gap <= 2 * part['size']):
                break
            # 协议和双斜线必须是相邻的不同行，且分别有自己的原生点击范围。
            if (end == index + 1 and evidence.get('split_scheme')
                    and (gap <= .2 * part['size'] or following['rect'] == evidence['rect']
                         or not following['text'].startswith('//'))):
                break
            visible += following.get('uri_text', following['text'])
            end += 1
        if visible != uri or end == index + 1:
            yield first
            index += 1
            continue
        # 无网址前缀的中段可能原被归入正文。只有确证完整 URI 后，
        # 才将这种片段从可译文字改为固定字形，以免误锁可点击的正文。
        fragments = [{**part, 'fixed': True, 'source_url': uri,
                      'source_link_rect': part['url_fragment']['rect']}
                     for part in parts[index:end]]
        rect = fitz.Rect(first['rect'])
        for fragment in fragments[1:]:
            rect |= fitz.Rect(fragment['rect'])
        yield {**first, 'fixed': True, 'rect': list(rect), 'text': ''.join(
            fragment['text'].strip().replace('\u00ad', '') for fragment in fragments),
            'chars': [char for fragment in fragments for char in fragment['chars']],
            'url_fragments': fragments}
        index = end


def _linked_url_continuation(page, anchor, next_part, cache):
    """在下一源行的同目标注释内核对网址尾段，保留原字形和颜色。"""
    prefix = anchor['text'].removeprefix('(').replace('\u00ad', '')
    uri = anchor['source_url']
    if not re.match(r'https?://', prefix) or not uri.startswith(prefix):
        return None
    suffix = uri[len(prefix):]
    if (not suffix or next_part['page'] != anchor['page'] or
            not 0 < next_part['baseline']-anchor['baseline'] <= 2*anchor['size']):
        return None
    chars, text = [], ''
    for char in next_part['chars']:
        chars.append(char)
        text += char['text'].replace('\u00ad', '')
        if not suffix.startswith(text):
            return None
        if text == suffix:
            break
    if text != suffix:
        return None
    centers = [(r.tl+r.br)*.5 for c in chars if c['text'] != '\u00ad'
               for r in (fitz.Rect(c['rect']),)]
    links = [link for link in page.get_links() if link.get('uri') == uri
             and all(center in link['from'] for center in centers)]
    if len(links) != 1:
        return None
    glyphs = _source_anchor_glyphs(page, chars, cache, allow_blank_soft_hyphen=True)
    if not glyphs or ''.join(g['text'] for g in glyphs) != suffix:
        return None
    ink = fitz.Rect()
    for glyph in glyphs:
        glyph['rect'] = list(glyph['rect'])
        ink |= fitz.Rect(glyph['rect'])
    return {'text': suffix, 'page': anchor['page'], 'size': next_part['size'],
            'baseline': next_part['baseline'], 'body_baseline': next_part['baseline'],
            'glyphs': glyphs, 'ink': list(ink), 'source_url': uri,
            'source_link_rect': list(links[0]['from'])}


def _bind_fixed_url_tail(page, prefix, tail):
    """从紧邻的已绑定网址前缀核对下一行的固定字形和原点击范围。"""
    uri = prefix.get('source_url')
    start = prefix['text'].removeprefix('(').replace('\u00ad', '')
    if (not uri or not start.startswith(('https://', 'http://')) or not uri.startswith(start)
            or start == uri or prefix['page'] != tail['page'] or tail.get('strokes')
            or not 0 < tail['baseline'] - prefix['baseline'] <= 2 * prefix['size']):
        return
    suffix = uri[len(start):]
    glyphs = tail['glyphs']
    text = ''.join(glyph['text'] for glyph in glyphs)
    if (text != tail['text'].strip().replace('\u00ad', '')
            or any(len(glyph['text']) != 1 for glyph in glyphs)
            or not re.fullmatch(re.escape(suffix) + r'\)?[.,;]?', text)):
        return
    addresses = glyphs[:len(suffix)]
    centers = [(r.tl + r.br) * .5 for glyph in addresses for r in (fitz.Rect(glyph['rect']),)]
    links = [link for link in page.get_links() if link.get('uri') == uri
             and all(center in link['from'] for center in centers)]
    if len(links) != 1:
        return
    tail.update(source_url=uri, source_link_rect=list(links[0]['from']))
    # 出版社的整行注释可同时盖住后置句读；仍逐字重放，点击区限于网址。
    for glyph in glyphs[len(suffix):]:
        glyph['url_outer_punctuation'] = True


def _bind_accent_words(chars, glyphs):
    """限定 ActualText 到重叠重音所在的单词，按实际绘制记录设置边界。"""
    def position(char, text):
        return tuple(round(v, 3) for v in char['origin']), text

    native_glyphs = {position(glyph, glyph['text']): glyph for glyph in glyphs}
    bound, letters = [], []
    # 源声明字宽帮助阅读器从字形位置还原空格。组合重音自身不推进字距。
    for char in chars:
        text = char.get('semantic_text', char['text'])
        glyph = native_glyphs.get(position(char, text))
        bound.append(glyph)
        letters.append('\u0301' if 'accent_overlay' in char else text)
        if glyph is not None:
            if 'accent_overlay' in char:
                glyph['accent_overlay'] = True
                if 'combining_text' in char:
                    glyph['combining_text'] = char['combining_text']
            else:
                glyph['reading_width'] = round((char['rect'][2]-char['rect'][0])*1000/glyph['size'], 4)
    word_pattern = r"(?:\u0301?[^\W\d_])+(?:[’'-](?:\u0301?[^\W\d_])+)*"
    for word in re.finditer(word_pattern, ''.join(letters)):
        members = [glyph for glyph in bound[word.start():word.end()] if glyph is not None]
        # 用原字序为整词提供 NFC 文本。若 ActualText 覆盖整段引文，部分
        # 阅读器会把英文词间空格也分配给单个绘制字形，反而在词内插空。
        if any('combining_text' in glyph for glyph in members):
            # 间距重音有原字宽。单独标为空 ActualText，基字的 ToUnicode 提供 NFC；
            # 避免阅读器把多出的绘制部件分配到词尾，同时保留其真实轮廓和字符映射。
            for glyph in members:
                if glyph.get('accent_overlay'):
                    glyph.update(actual_text='', actual_text_end=True)
        elif any(glyph.get('accent_overlay') for glyph in members):
            members[0]['actual_text'] = ''.join(char.get('semantic_text', char['text'])
                                                for char in chars[word.start():word.end()])
            members[-1]['actual_text_end'] = True


def bind_inline_glyphs(source, units):
    """翻译前绑定原嵌入字体字形，拒绝无证据的数学字体替换。

    CFF 按原字形名重放轮廓、颜色和上下标偏移；标准 Base14 字体使用原字体。
    不把数学字符交给中文字体，不把行内公式栅格化。
    """
    cache = {}
    with open_source_pdf(source) as document:
        for unit in units:
            to_upright = None
            if 'local_rotation' in unit:
                from .rotated_caption import upright_unit
                source_unit = unit
                to_upright = fitz.Matrix(*unit['local_rotation']['to_upright'])
                unit = upright_unit(unit)
                source_unit['_upright_bound_anchors'] = unit['anchors']
            physical_anchors = ((index, fragment) for index, anchor in enumerate(unit['anchors'])
                                for fragment in physical_fragments(anchor))
            for index, anchor in physical_anchors:
                page = document[anchor['page'] - 1]
                # 只在匹配源链接时忽略可选断词符。原字符仍用于删除检查，
                # 实际 URL、可见连字符与其他源字形继续从原 PDF 取证。
                url_text = anchor['text'].replace('\u00ad', '')
                soft_break = url_text != anchor['text']
                url_syntax = re.search(r'[/#&]', url_text)
                if not anchor.get('source_url') and (soft_break or url_syntax) and not re.search(r'\s', url_text):
                    url_chars = [c for c in anchor['chars'] if c['text'].strip() and c['text'] != '\u00ad']
                    # 开括号在链接以外，但仍需正常重放原字形。
                    if re.match(r'\(https?://', url_text) and url_chars and url_chars[0]['text'] == '(':
                        url_text, url_chars = url_text[1:], url_chars[1:]
                    centers = [fitz.Point((x0+x1)/2, (y0+y1)/2)
                               for x0, y0, x1, y1 in (c['rect'] for c in url_chars)]
                    for link in page.get_links():
                        uri = link.get('uri', '')
                        if not re.match(r'https?://', uri):
                            continue
                        covered = [center in link['from'] for center in centers]
                        candidate = url_text
                        # 跨行链接可只剩 DOI 路径尾段。闭括号边缘如在
                        # 链接框外，只从链接匹配文本中去除，原字形照常重放。
                        if soft_break and covered and not covered[-1] and url_chars[-1]['text'] == ')':
                            candidate, covered = candidate[:-1], covered[:-1]
                        matches_uri = candidate in uri if url_syntax else uri.endswith(candidate)
                        # 独占一行的印刷网址可带链接框外的句号。只有内部字形
                        # 都在同一框内、其完整文本等于原 URI 时才接受；重放
                        # 仍保留源句号和占位符，点击范围仍由原注释判定。
                        outer_period = (len(covered) > 1 and not covered[-1] and all(covered[:-1])
                                        and url_chars[-1]['text'] == '.' and candidate == uri + '.')
                        if outer_period or (covered and all(covered) and matches_uri):
                            anchor['source_url'] = uri
                            anchor['source_link_rect'] = list(link['from'])
                            break
                # 可选断词符也可能出现在引文人名中。仅当原点、原字宽与
                # 空轮廓的空格绘制记录均核对一致时，才略过该无墨迹字符。
                glyphs = _source_anchor_glyphs(page, anchor['chars'], cache,
                                               allow_base14=True, to_upright=to_upright,
                                               allow_blank_soft_hyphen=any(
                                                   c['text'] == '\u00ad' for c in anchor['chars']))
                if not glyphs:
                    # 区分缺少字体证据与矢量分式拆分后留下的纯空白片段。
                    from .diagnostics import LocatedError, unit_location
                    location = unit_location(unit)
                    location['anchor_text'] = anchor['text']
                    location['anchor_region'] = {'page': anchor['page'], 'rect': anchor['rect']}
                    message = (f"第{anchor['page']}页行内字形尚不支持原字体重排：{anchor['text']!r}"
                               if any(c['text'].strip() for c in anchor['chars']) else
                               f"第{anchor['page']}页行内固定片段缺少可核验字形，请核对相邻公式或引文边界")
                    raise LocatedError(message, [location], 'source-glyph')
                if unit['anchors'][index].get('citation_fragments'):
                    # 引文仍用嵌入字体逐字绘制。Type 1 单字资源的 /Widths 若为零，
                    # 阅读器会在每对字母间虚构空格；沿用源字符的实际进宽供检索。
                    widths = {tuple(c['origin']): c['rect'][2] - c['rect'][0] for c in anchor['chars']}
                    for g in glyphs:
                        if not g.get('truetype') and 'source_code' not in g:
                            g['reading_width'] = round(widths[tuple(g['origin'])] * 1000 / g['size'], 4)
                if any('accent_overlay' in char for char in anchor['chars']):
                    _bind_accent_words(anchor['chars'], glyphs)
                if anchor.get('scripted_table_unit'):
                    # 默认逐字重放可使提取器按字号切断上标。一个语义单位
                    # 在同一标记内容序列内存储源码点，字形仍以原坐标绘制。
                    glyphs[0]['actual_text'] = anchor['text']
                    glyphs[-1]['actual_text_end'] = True
                for g in glyphs:
                    # 每个字形仍在独立绝对坐标绘制。零进宽可能让阅读器略去
                    # 原生 Δ。仅复用已验证的编码进宽，不改变排版几何。
                    if (width := reviewed_type1_delta_width(page, g, cache)) is not None:
                        g['reading_width'] = width
                    g['rect'] = list(g['rect'])
                ink = fitz.Rect(glyphs[0]['rect'])
                for g in glyphs[1:]:
                    ink |= fitz.Rect(g['rect'])
                for stroke in anchor.get('strokes', ()):
                    ink |= fitz.Rect(stroke['rect'])
                anchor['glyphs'] = glyphs
                anchor['ink'] = list(ink)
                peers = [p for slot in unit['slots'] for p in slot if p['page'] == anchor['page']]
                # 用最近正文基线保留上标/下标的相对高度；上标本身的基线不是正文基线。
                anchor['body_baseline'] = min(peers, key=lambda p: abs(p['baseline']-anchor['baseline']))['baseline'] if peers else anchor['baseline']
                if anchor.get('math_island'):
                    # 笔画和上下标沿用源提取已核证的相邻正文基线。
                    anchor['body_baseline'] = anchor['baseline']
                if index and not anchor.get('source_url') and not unit['slots'][index]:
                    _bind_fixed_url_tail(page, unit['anchors'][index-1], anchor)
                # 旧计划可能把链接的下一行识别成正文。仅保存运行时证据，
                # 以免改变译文占位符、段落 ID 及已校验的翻译缓存。
                if (anchor.get('source_url') and not unit['anchors'][index].get('url_fragments')
                        and unit['slots'][index+1]):
                    continuation = _linked_url_continuation(
                        page, anchor, unit['slots'][index+1][0], cache)
                    if continuation:
                        anchor['linked_continuation'] = continuation


def compact_target(text):
    """仅清除中文排版的无语义空白；英文词组及数值与单位之间仍可有空格。"""
    text = re.sub(r'\s+', ' ', text).strip()
    return re.sub(r'(?<=[\u3400-\u9fff，。；：！？（）]) +| +(?=[\u3400-\u9fff，。；：！？（）])', '', text)


def frame_boundary(tokens, desired, anchors):
    """在容量比例附近择句读跨框，避免把“我们”拆为两个框的孤字。

    只移动切点，不改写或增删译文。括号内单位和行内原字形一起参与
    括号深度判断；优先附近句读，否则保留合法的原比例边界。
    """
    depth = 0
    balanced, clauses = [], []
    for i, token in enumerate(tokens[:-1], 1):
        match = re.fullmatch(r'\{v(\d+)\}', token)
        value = anchors[int(match[1])]['text'] if match else token
        for char in value:
            if char in '（([【':
                depth += 1
            elif char in '）)]】':
                depth = max(0, depth-1)
        if depth == 0 and tokens[i][0] not in NO_LINE_START and value[-1] not in NO_LINE_END:
            balanced.append(i)
            if value[-1] in '。；，！？;!?':
                clauses.append(i)
    # 窄侧栏的单行框通常只能容纳容量估算附近的字。跨出数十词元去追
    # 后一句逗号会把整句硬塞到该行，导致后续框尚有空间却提前报溢出。
    nearby = [i for i in clauses if abs(i-desired) <= 3]
    # 原文可能含跨栏长括号，甚至自身缺右括号；内容合同会保留原文写法。
    # 此处不能为了寻找“括号外”切点退回数百词元，否则首框大片空白、
    # 后框容量被人为耗尽。跨框只是物理换栏，可在比例附近连续排完整括号。
    choices = nearby or [i for i in balanced if abs(i-desired) <= 3]
    return min(choices, key=lambda i: (abs(i-desired), i)) if choices else desired


def wrap_citation_anchors(unit, tokens):
    """宽引文按原分号、明确网址按原路径/参数分隔符换行，公式不拆分。

    模型仍只见原来的一个标记；内容合同先校验整个标记。这里只拆已有
    字形列表，每个字形恰好出现一次，字体、颜色、字号不改。避免一整行
    引文加句末中文标点超过栏宽，导致避头规则反复退回而误报容量不足。
    """
    from .source_layout import CITATION
    anchors = list(unit['anchors'])
    # A complete source citation may span several native line anchors. Confirm
    # its full syntax in reading order before allowing any fragment to wrap.
    source, expanded, cursor, spans = unit.get('source', ''), '', 0, []
    for marker in re.finditer(r'\{v(\d+)\}', source):
        expanded += source[cursor:marker.start()]
        index = int(marker[1])
        text = anchors[index]['text']
        spans.append((index, len(expanded)+len(text)-len(text.lstrip()),
                      len(expanded)+len(text.rstrip())))
        expanded += text
        cursor = marker.end()
    expanded += source[cursor:]
    citation_ranges = [match.span() for match in CITATION.finditer(expanded)]
    for match in re.finditer(r'\([^();]+(?:;[^();]+)+\)', expanded):
        # PDF 字距有时让提取层读成 etal.、al.2024 或 Wang2014。仅在
        # 括号内每个分号片段均符合作者—年份引文时，用补空格的副本
        # 确认断行位置；原范围、文字与绘制字形仍按原 PDF。
        citation = re.sub(r'\betal\.', 'et al.', match[0])
        citation = re.sub(r'(?<=[A-Za-zÀ-ÖØ-öø-ž.])(?=(?:18|19|20)\d{2}[a-z]?\b)', ' ', citation)
        if all(CITATION.fullmatch('('+part.strip()+')') for part in citation[1:-1].split(';')):
            citation_ranges.append(match.span())
    citation_parts = {index for left, right in citation_ranges
                      for index, start, end in spans if left <= start < end <= right}
    # 内容合同只看完整网址。开始排版后才恢复各源行的可折行片段，
    # 每片保有原字形、原基线和对应的点击区域。
    physical = {}
    for index, anchor in enumerate(unit['anchors']):
        if anchor.get('citation_fragments'):
            physical['{v'+str(index)+'}'] = surname_tokens(anchor, anchors)
            continue
        fragments = anchor.get('url_fragments')
        if not fragments:
            continue
        anchors[index] = fragments[0]
        marker = '{v'+str(index)+'}'
        pieces = [marker]
        for fragment in fragments[1:]:
            pieces.append('{v'+str(len(anchors))+'}')
            anchors.append(fragment)
        physical[marker] = pieces
    tokens = [piece for token in tokens for piece in physical.get(token, [token])]
    width = min(f['rect'][2]-f['rect'][0] for f in unit['frames'])
    replacements = {}
    for i, anchor in enumerate(anchors.copy()):
        if anchor.get('citation_fragments') or anchor.get('surname_pieces'):
            continue
        citation = ';' in anchor['text'] and (i in citation_parts or CITATION.fullmatch(anchor['text']))
        url = anchor.get('source_url') or re.match(r'\(?https?://', anchor['text']) or (
                                       '&' in anchor['text'] and
                                       re.fullmatch(r'[\w%+=.&-]+', anchor['text']) and
                                       re.search(r'%[0-9A-Fa-f]{2}', anchor['text']) and '=' in anchor['text'])
        # 跨页引文可占据整条源行，该行没有正文。只对已由完整引文语法
        # 或链接验证、且所有原字形同线的锚点使用自身基线，避免借用下一行。
        if ((anchor.get('source_url') or i in citation_parts) and anchor.get('glyphs') and
                all(abs(g['origin'][1]-anchor['baseline']) < .1*anchor['size'] for g in anchor['glyphs'])):
            anchor = {**anchor, 'body_baseline': anchor['baseline']}
            anchors[i] = anchor
        if (not (citation or url) or
                anchor['ink'][2]-anchor['ink'][0] < .8*width or not anchor.get('glyphs')):
            continue
        groups, current = [], []
        for position, glyph in enumerate(anchor['glyphs']):
            current.append(glyph)
            if (glyph['text'] in ('/&#' if url else ';') and not
                    (url and glyph['text'] == '/' and position+1 < len(anchor['glyphs'])
                     and anchor['glyphs'][position+1]['text'] == '/')):
                groups.append(current); current = []
        if current:
            groups.append(current)
        if len(groups) < 2:
            continue
        replacement = []
        for glyphs in groups:
            ink = fitz.Rect(glyphs[0]['rect'])
            for glyph in glyphs[1:]:
                ink |= fitz.Rect(glyph['rect'])
            replacement.append('{v'+str(len(anchors))+'}')
            anchors.append({**anchor, 'glyphs': glyphs, 'ink': list(ink),
                            'text': ''.join(g['text'] for g in glyphs)})
        replacements['{v'+str(i)+'}'] = replacement
    return anchors, [piece for token in tokens for piece in replacements.get(token, [token])]


def _native_hat_retry_rect(unit):
    """只按原生宽帽公式的真实墨迹补足单行框的高度。"""
    if (unit['kind'] != 'body' or 'local_rotation' in unit
            or len(unit['blocks']) != 1 or len(unit['frames']) != 1):
        return None
    frame, = unit['frames']
    parts = [part for slot in unit['slots'] for part in slot]
    if not parts or any(p['page'] != frame['page'] for p in parts):
        return None
    baseline = parts[0]['baseline']
    if any(abs(p['baseline'] - baseline) > .1 for p in parts):
        return None
    anchors = unit['anchors']
    # 0.1 pt 只容纳同一原生基线的浮点抖动，跨行、跨页的锚点
    # 仍用原框。只有源提取已核证且预检绑定了原 GID 的宽帽公式能扩大框。
    if any(a['page'] != frame['page'] or abs(a.get('body_baseline', math.inf) - baseline) > .1
           or 'ink' not in a for a in anchors):
        return None
    hats = []
    for anchor in anchors:
        for char in anchor['chars']:
            trace = char.get('source_trace', {})
            if (char['text'] == '\u0302' and trace.get('font') == 'StixTwoMathExt'
                    and trace.get('gid') in {4, 5}
                    and any(g['text'] == char['text'] and g['glyph_id'] == trace['gid']
                            and tuple(g['origin']) == tuple(char['origin']) for g in anchor['glyphs'])):
                hats.append(fitz.Rect(anchor['ink']))
                break
    if not hats:
        return None
    original = fitz.Rect(frame['rect'])
    enlarged = fitz.Rect(original.x0, min(original.y0, *(h.y0 for h in hats)),
                         original.x1, max(original.y1, *(h.y1 for h in hats)))
    return enlarged if enlarged != original else None


def attach_paragraph_obstacles(units, obstacles_by_page, page_bounds):
    """记录常规框障碍，并为经核证的单行宽帽重试单独核对邻框和固定墨迹。"""
    frames_by_page = {}
    for unit in units:
        retry = _native_hat_retry_rect(unit)
        for frame in unit['frames']:
            page = frame['page']
            bounded = retry if retry is not None and page_bounds[page].contains(retry) else None
            frames_by_page.setdefault(page, []).append((frame, bounded))
    for page, entries in frames_by_page.items():
        obstacles = [(box, fitz.Rect(box)) for box in obstacles_by_page.get(page, ())]
        writable = [(frame, fitz.Rect(frame['rect']) if retry is None else retry) for frame, retry in entries]
        for frame, retry in entries:
            original = fitz.Rect(frame['rect'])
            frame['obstacles'] = [box for box, rect in obstacles if rect.intersects(original)]
            if retry is not None and not any(other is not frame and rect.intersects(retry)
                                             for other, rect in writable):
                frame['native_hat_retry'] = {'rect': list(retry),
                                             'obstacles': [box for box, rect in obstacles if rect.intersects(retry)]}


def _writing_frames(source_frames):
    """图注同行续框只在排字时合并，原定位框仍用于保存的人工修订。"""
    frames = []
    for frame in source_frames:
        if not frame.get('continues_caption'):
            frames.append(frame)
            continue
        prior = frames[-1]
        a, b = fitz.Rect(prior['rect']), fitz.Rect(frame['rect'])
        if _caption_wider_successor(a, b):
            combined = b
        elif a in b or b in a:
            combined = a | b
        else:
            # 两个近似同宽框只取共同列宽，避免把浮点边缘差铺进相邻区域。
            combined = fitz.Rect(max(a.x0, b.x0), min(a.y0, b.y0),
                                 min(a.x1, b.x1), max(a.y1, b.y1))
        frames[-1] = {**prior, 'rect': list(combined), 'weight': prior['weight'] + frame['weight'],
                      'obstacles': prior.get('obstacles', []) + frame.get('obstacles', [])}
    return frames


def fit_paragraph(unit, target, font, min_size, bold_font):
    """在完整段落框中逐词元顺序排字；不分散行、不右推引文前的文字。

    单段最多收缩至原字号的 80%，保持全部内容；显式 min_size 优先。
    达到下限仍溢出则抛错，不截断、不自动生成缺字 PDF。
    """
    errors = anchor_errors(unit, target)
    if errors:
        raise ValueError('; '.join(errors))
    # 人工确认的单段文字保留空格和标点；段落框仍照常自动换行。
    verbatim = '_manual_revision' in unit
    text = target if verbatim else compact_target(target)
    anchors = list(unit['anchors'])
    for index, anchor in enumerate(unit['anchors']):
        continuation = anchor.get('linked_continuation')
        if not continuation:
            continue
        # 只替换紧随原网址占位符且逐字相同的尾段。段落中同名工具
        # 或其他英文原样排字，未匹配的文本也不做猜测性替换。
        marker = '{v'+str(index)+'}'
        suffix = re.escape(continuation['text'])
        text, replaced = re.subn(re.escape(marker)+r' *'+suffix+r'(?![A-Za-z0-9._~%+/\-])',
                                 lambda _: marker+'{v'+str(len(anchors))+'}', text, count=1)
        if replaced:
            anchors.append(continuation)
    # 让数据字段整体换行，保留 PDF 回读时可直接复制的完整字段名。
    tokens = re.findall(r'\{v\d+\}|' + DATA_FIELD_RE.pattern + r'|[A-Za-z0-9]+(?:[.−–/-][A-Za-z0-9]+)*|.', text)
    frames = _writing_frames(unit['frames'])
    anchors, tokens = wrap_citation_anchors({**unit, 'anchors': anchors, 'frames': frames}, tokens)
    size = median(f['size'] for f in unit['frames'])
    floor = size*.8 if min_size is None else min_size
    if not 0 < floor <= size:
        raise ValueError('最小字号必须为正数且不大于原字号')
    sizes = [max(floor, size-step/10) for step in range(math.ceil((size-floor)*10)+1)]
    # 先保留按原字数比例分配的版面。只有所有允许字号均失败时，才按
    # 同一批框的真实可写容量顺序排字。引文和网址占一个词元，但可能占满一行。
    flows = (False, True) if len(frames) > 1 else (False,)
    frame_options = [(frames, False)]
    if len(frames) == 1 and (retry := frames[0].get('native_hat_retry')):
        # 常规版面与字号组合均失败后再使用原生墨迹包络。重试保留原行，
        # 不把上下留给公式帽符的空间用于添加译文行。
        frame_options.append(([{**frames[0], **retry}], True))
    if len(frames) == 1 and (baselines := frames[0].get('indexed_fraction_baselines')):
        # 分式左侧原位保留时，缩字号也会压缩行距，使第二行反而碰到分母。
        # 仅对同一已核证分式右侧的原生两行，保留其基线重试。字号下限、
        # 原框及逐项墨迹避让保持不变，也不新增原文没有的第三行。
        frame_options.append(([{**frames[0], 'row_baselines': baselines}], False))
    for (frames, one_line_only), flow, current in product(frame_options, flows, sizes):
        remaining, placed = list(tokens), []
        for fi, frame in enumerate(frames):
            rect = fitz.Rect(frame['rect'])
            obstacles = [fitz.Rect(b) for b in frame.get('obstacles', [])]
            face = bold_font if frame['bold'] and bold_font is not None else font
            leading = max(current*1.13, frame['leading']*current/size)
            # 跨物理边界分配连续词元。容量重试沿用实际墨迹、禁则和障碍物检查。
            last_frame = fi == len(frames)-1
            limit = len(remaining)
            if not flow and not last_frame:
                share = frame['weight']/sum(f['weight'] for f in frames[fi:])
                limit = max(1, round(len(remaining)*share))
                if limit < len(remaining):
                    limit = frame_boundary(remaining, limit, anchors)
            while limit < len(remaining) and (remaining[limit][0] in NO_LINE_START or remaining[limit-1][-1] in NO_LINE_END):
                limit += 1
            portion = remaining[:limit]
            cursor = 0
            prose = ''.join(t for t in portion if not re.fullmatch(r'\{v\d+\}', t))
            _, prose_bottom, _, prose_top = line_ink(face, prose, current) if prose.strip() else (0,0,0,0)
            # 表格边缘紧贴单行注释时，上标 a/b/c 的墨迹高于中文正文。
            # 避让宽障碍须计入本框内的原字号锚点，否则上标会被横向挤到表外，
            # 或整行无谓下移一个行距，误报溢出。最终仍逐字核验所有障碍和框边界。
            anchor_tops = [anchors[int(match[1])]['body_baseline'] -
                           anchors[int(match[1])]['ink'][1]
                           for token in portion if (match := re.fullmatch(r'\{v(\d+)\}', token))]
            clearance_top = max([prose_top] + anchor_tops)
            baseline = rect.y0 + current*.88
            row = 0
            previous_bottom = rect.y0 - .5
            row_baselines = frame.get('row_baselines')
            while cursor < len(portion) and (not one_line_only or row == 0):
                if row_baselines:
                    if row == len(row_baselines):
                        break
                    baseline = row_baselines[row]
                elif baseline > rect.y1+.01:
                    break
                # 图框边缘有时仅侵入图注首行不到 1 pt。若先排左侧几个字
                # 再横跳整幅图，会产生巨大的词间空白。宽障碍覆盖半行以上
                # 时先将整行基线降至其下沿，仍受段落边界和最终墨迹检查约束。
                while True:
                    wide = [b for b in obstacles if (b & rect).width > .5*rect.width
                            and b.intersects(fitz.Rect(rect.x0, baseline-clearance_top,
                                                       rect.x1, baseline-prose_bottom))]
                    if not wide:
                        break
                    baseline = max(b.y1 for b in wide) + clearance_top + .001
                line_start = cursor
                # 超过普通首行缩进的空白可能属于同行前置公式/另一文本块。
                # 不能把这种几何占位压成两个汉字，否则会与独立排版的连接词重叠。
                indent = frame['indent'] if frame['indent'] > 4*size else min(frame['indent'], 2*current)
                x = rect.x0 + (indent if row == 0 and fi == 0
                               else frame.get('hanging_indent', 0))
                line_items, horizontal_bounds = [], []
                while cursor < len(portion):
                    token = portion[cursor]
                    match = re.fullmatch(r'\{v(\d+)\}', token)
                    anchor = anchors[int(match[1])] if match else None
                    terminal_period = False
                    if anchor:
                        ink = fitz.Rect(anchor['ink'])
                        # 同行公式被 PDF 拆为固定左半和可译块中的右括号时，
                        # 首个闭合片段必须接回原字形位置，不能随中文基线上移。
                        # 只处理首词元、短闭合片段及紧邻的已保护墨迹；完整
                        # 引文和后续普通行内公式仍正常流动。
                        if (row == 0 and fi == 0 and cursor == 0 and len(anchor['text']) <= 12
                                and re.search(r'[)\]}]$', anchor['text'])
                                and not re.search(r'[(\[{]', anchor['text'])
                                and any(0 <= ink.x0-b.x1 < .5*size and
                                        min(ink.y1,b.y1)>max(ink.y0,b.y0) for b in obstacles)):
                            x = ink.x0-.25
                            baseline = anchor['body_baseline']
                        width = ink.width + .5
                        left, right = 0, width
                        top, bottom = anchor['body_baseline']-ink.y0, anchor['body_baseline']-ink.y1
                    else:
                        width = face.text_length(token, fontsize=current)
                        ink_left, bottom, ink_right, top = (line_ink(face, token, current)
                                                            if token.strip() else (0, 0, 0, 0))
                        # 进宽决定下一词元原点；j 的左钩或 f 的右端可伸出进宽。
                        # 同时容纳进宽与墨迹，只在触及段落边或障碍时移动原点。
                        left, right = min(0, ink_left), max(width, ink_right)
                        x = max(x, rect.x0 - left)
                        # 固定锚点后的句号及已核证外置脚注的句末句号，
                        # 进宽不足时按实际墨迹核验，原字形必须完全留在原框内。
                        # 此行以句号结束，空白进宽不供后续词元使用。
                        footnote_end = frame.get('horizontal_table_footnote') and row == 0 and cursor == len(portion)-1
                        if (token == '。' and line_items and x+right > rect.x1+.001
                                and ('inline_anchor' in line_items[-1] or footnote_end)):
                            period = fitz.Rect(x+ink_left, baseline-top, x+ink_right, baseline-bottom)
                            if (not period.is_empty and rect.x0 <= period.x0 < period.x1 <= rect.x1
                                    and not any(period.intersects(box) for box in obstacles)):
                                left, right = ink_left, ink_right
                                terminal_period = True
                    # 同行逐个跳过固定公式墨迹，整行被占用时改到下一行。
                    # 文字、行内锚点都适用；不覆盖、移动或删减固定公式。
                    while True:
                        hit = [b for b in obstacles if b.intersects(
                            fitz.Rect(x+left, baseline-top, x+right, baseline-bottom))]
                        if not hit:
                            break
                        x = max(b.x1 for b in hit) - left + .001
                    if x+right > rect.x1+.001 or baseline-bottom > rect.y1+.001:
                        break
                    if baseline-top < rect.y0-.001:
                        delta = rect.y0+top-baseline
                        baseline += delta
                        for prior in line_items:
                            prior['baseline'] += delta
                            prior['rect'][1] += delta
                            prior['rect'][3] += delta
                            if 'shift' in prior:
                                prior['shift'][1] += delta
                        if baseline-bottom > rect.y1+.001:
                            break
                    if token == ' ' and not line_items and not verbatim:
                        cursor += 1
                        continue
                    item = {'page': frame['page'], 'rect': [x+left if terminal_period else x, baseline-top,
                            x+right if terminal_period else x+width, baseline-bottom],
                            'font_size': current, 'baseline': baseline, 'origin_x': x,
                            'bold': frame['bold'], 'target': token, 'paragraph_id': unit['id']}
                    if anchor:
                        item['inline_anchor'] = anchor
                        item['shift'] = [x-ink.x0+.25, baseline-anchor['body_baseline']]
                    line_items.append(item)
                    horizontal_bounds.append((x+left, x+right))
                    x += width
                    cursor += 1
                    if terminal_period:
                        break
                # 避头尾规则只挪动最后词元，不注入空格或丢弃标点。
                while line_items and cursor < len(portion) and (
                        portion[cursor][0] in NO_LINE_START or line_items[-1]['target'][-1] in NO_LINE_END):
                    cursor -= 1
                    line_items.pop()
                    horizontal_bounds.pop()
                if not line_items:
                    baseline += leading
                    row += 1
                    continue
                # 上标/下标的真实墨迹可能高于当前中文行高；按相邻两行
                # 的实际墨迹留出间隔，避免缩字号后公式撞入上一行。
                gap = min(p['rect'][1] for p in line_items) - previous_bottom
                if gap < .5:
                    delta = .5-gap
                    baseline += delta
                    for p in line_items:
                        p['baseline'] += delta
                        p['rect'][1] += delta
                        p['rect'][3] += delta
                        if 'shift' in p:
                            p['shift'][1] += delta
                # 上下标导致基线下移后重新检查；整行重新排，不能留下一条
                # 调整前安全、调整后撞入公式的文字。词元游标回退保证不丢字。
                if any(fitz.Rect(left, p['rect'][1], right, p['rect'][3]).intersects(b)
                       for p, (left, right) in zip(line_items, horizontal_bounds) for b in obstacles):
                    cursor = line_start
                    baseline += leading
                    row += 1
                    continue
                previous_bottom = max(p['rect'][3] for p in line_items)
                if previous_bottom > rect.y1 + .001:
                    cursor = line_start
                    break
                placed.extend(line_items)
                baseline += leading
                row += 1
            if cursor < len(portion):
                if not flow or last_frame or not cursor:
                    break
                limit = cursor
            del remaining[:limit]
        if not remaining:
            fitted = merge_text_runs(physical_placements(placed))
            if one_line_only:
                for item in fitted:
                    item['native_hat_retry'] = True
            return fitted
    pages = sorted({frame['page'] for frame in unit['frames']})
    page_label = f"第{pages[0]}页" if len(pages) == 1 else f"第{pages[0]}–{pages[-1]}页"
    # 失败时 remaining 可能仍包含整框内容，不能将其长度报告为实际溢出量。
    raise ValueError(f"{page_label}完整译文无法放入段落框")


def write_inline(page, item, font_refs):
    """以原字体重放字形，坐标只作平移；ToUnicode 保留可检索字符。"""
    document = page.parent
    commands = []
    dx, dy = item['shift']
    anchor = item['inline_anchor']
    from_upright = fitz.Matrix(*item['from_upright']) if 'from_upright' in item else fitz.Identity
    for g in anchor['glyphs']:
        point = fitz.Point(g['origin'][0]+dx, g['origin'][1]+dy) * from_upright
        color = tuple(g['color'])
        # 旧计划只含锐音符。新计划在整词 ActualText 之外也为原字形写入对应的组合重音。
        text = g.get('combining_text', '\u0301') if g.get('accent_overlay') else g['text']
        width = g.get('reading_width', 0)
        key = (g['xref'], g['name'], text, width)
        if key not in font_refs:
            original = g['xref']
            base = document.xref_get_key(original, 'BaseFont')[1]
            # PyMuPDF 返回解码后的 PDF 名称；写回字典必须重新转义空格等字节。
            base = '/' + ''.join(chr(c) if 33 <= c <= 126 and chr(c) not in '#%()/<>[]{}'
                                 else f'#{c:02X}' for c in base.lstrip('/').encode())
            descriptor = document.xref_get_key(original, 'FontDescriptor')[1]
            if g.get('truetype'):
                descriptor = f'{g["descriptor"]} 0 R'
            name = ''.join(chr(c) if 33 <= c <= 126 and chr(c) not in '#%()/<>[]{}' else f'#{c:02X}' for c in g['name'].encode())
            cmap = document.get_new_xref()
            document.update_object(cmap, '<<>>')
            unicode = text.encode('utf-16-be').hex()
            code = g.get('source_code', '0000' if g.get('truetype') else '00')
            limit = 'f' * len(code)
            document.update_stream(cmap, ('/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n'
                '/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n'
                f'/CMapName /PLInline def /CMapType 2 def\n1 begincodespacerange <{code}> <{limit}> endcodespacerange\n'
                f'1 beginbfchar <{code}> <{unicode}> endbfchar\nendcmap CMapName currentdict /CMap defineresource pop end end').encode())
            ref = document.get_new_xref()
            if 'source_code' in g:
                # 编码和原字体字典原样复用；只更新检索文本的 ToUnicode。
                document.update_object(ref, document.xref_object(original))
                document.xref_set_key(ref, 'ToUnicode', f'{cmap} 0 R')
            elif g.get('truetype'):
                # CID 0 显式映射到原 GID，直接引用原 FontFile2 描述符；
                # 不转曲、不按 Unicode 猜字体，也不改变数值或字符基线。
                mapping = document.get_new_xref()
                document.update_object(mapping, '<<>>')
                document.update_stream(mapping, g['glyph_id'].to_bytes(2, 'big'))
                descendant = document.get_new_xref()
                document.update_object(descendant, f'<< /Type /Font /Subtype /CIDFontType2 /BaseFont {base} '
                    f'/FontDescriptor {descriptor} /DW {g["advance"]:.10f} /CIDToGIDMap {mapping} 0 R '
                    '/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>')
                document.update_object(ref, f'<< /Type /Font /Subtype /Type0 /BaseFont {base} '
                    f'/Encoding /Identity-H /DescendantFonts [{descendant} 0 R] /ToUnicode {cmap} 0 R >>')
            else:
                document.update_object(ref, f'<< /Type /Font /Subtype /Type1 /BaseFont {base} '
                    f'/FontDescriptor {descriptor} /FirstChar 0 /LastChar 0 /Widths [{width:.10f}] '
                    f'/Encoding << /Type /Encoding /Differences [0 /{name}] >> /ToUnicode {cmap} 0 R >>')
            font_refs[key] = ref
        ref = font_refs[key]
        alias = f'PLInline{ref}'
        owner, prefix = page.xref, ''
        for component in ('Resources', 'Font'):
            key = prefix+component
            kind, value = document.xref_get_key(owner, key)
            if kind == 'xref':
                owner, prefix = int(value.split()[0]), ''
            else:
                if kind == 'null':
                    document.xref_set_key(owner, key, '<<>>')
                prefix = key+'/'
        document.xref_set_key(owner, prefix+alias, f'{ref} 0 R')
        paint = ' '.join(str(v) for v in color) + (' g' if len(color)==1 else ' rg' if len(color)==3 else ' k')
        # 字形原点是 MuPDF 的裁切后页面坐标；PDF 内容流使用 MediaBox
        # 坐标。height-y 只适用于 CropBox 原点为零的页面。非零裁切边距
        # 必须逆变换，否则所有重放引文会一起偏移到栏外（HESS 实例）。
        pdf_point = point * ~page.transformation_matrix
        a, b = from_upright.a, from_upright.b
        if 'actual_text' in g:
            # 复制与检索读取核对过的源词元，绘制仍使用每个组成字形。
            actual_text = g['actual_text'].encode('utf-16-be').hex()
            commands.append(f'/Span <</ActualText <feff{actual_text}>>> BDC')
        commands.append(f'q {paint} BT /{alias} {g["size"]:.10f} Tf {a:g} {-b:g} {b:g} {a:g} '
                        f'{pdf_point.x:.10f} {pdf_point.y:.10f} Tm <{g.get("source_code", "0000" if g.get("truetype") else "00")}> Tj ET Q')
        if g.get('actual_text_end'):
            commands.append('EMC')
    if commands:
        ref = document.get_new_xref()
        document.update_object(ref, '<<>>')
        document.update_stream(ref, ('\n'.join(commands)).encode())
        refs = page.get_contents()+[ref]
        document.xref_set_key(page.xref, 'Contents', '['+' '.join(f'{r} 0 R' for r in refs)+']')
    if item['inline_anchor'].get('strokes'):
        from .inline_vectors import write_strokes
        write_strokes(page, item['inline_anchor']['strokes'], item['shift'])


def verify_inline(candidate, placements):
    """落盘后核验每个原字形的 ID、字号、颜色及平移位置，不以截图近似代替。

    CFF 轮廓直接引用原 FontDescriptor；复核实际绘制记录，防止锚点漏排、
    控制码替换或上下标基线改变。源保护区的像素检查由公共流程另行执行。
    """
    evidence = []
    with fitz.open(candidate) as document:
        traces = {i: [(s,c) for s in p.get_texttrace() for c in s['chars']]
                  for i,p in enumerate(document,1)}
        for item in placements:
            if 'inline_anchor' not in item:
                continue
            dx,dy = item['shift']
            anchor = item['inline_anchor']
            stroke_checks = []
            if anchor.get('strokes'):
                from .inline_vectors import verify_strokes
                stroke_checks = verify_strokes(document[item['page']-1], anchor['strokes'], item['shift'])
            from_upright = fitz.Matrix(*item['from_upright']) if 'from_upright' in item else fitz.Identity
            for g in anchor['glyphs']:
                expected = fitz.Point(g['origin'][0]+dx, g['origin'][1]+dy) * from_upright
                found = [(s,c) for s,c in traces[item['page']] if
                         tuple(s['dir']) == (from_upright.a, from_upright.b) and
                         abs(c[2][0]-expected[0]) < .002 and abs(c[2][1]-expected[1]) < .002 and
                         abs(s['size']-g['size']) < .002 and tuple(s['color']) == tuple(g['color']) and
                         (c[1] == g['glyph_id'] if 'glyph_id' in g else c[0] == ord(g['text']))]
                if len(found) != 1:
                    raise ValueError(f"第{item['page']}页行内原字形重放校验失败：{g['text']!r}")
            evidence.append({'source_page': anchor['page'], 'page': item['page'],
                             'text': anchor['text'], 'shift': [dx,dy], 'glyphs': len(anchor['glyphs']),
                             **({'strokes': stroke_checks} if stroke_checks else {})})
    return evidence


def merge_text_runs(placements):
    """同行相邻普通字一次写入，减少 PDF 对象并保持自然的文本提取顺序。"""
    result = []
    for item in placements:
        last = result[-1] if result else None
        if (last and 'inline_anchor' not in last and 'inline_anchor' not in item and
                last['page'] == item['page'] and last['bold'] == item['bold'] and
                abs(last['baseline']-item['baseline']) < .001 and
                abs(last['rect'][2]-item['rect'][0]) < .001):
            last['target'] += item['target']
            last['rect'] = list(fitz.Rect(last['rect']) | fitz.Rect(item['rect']))
        else:
            result.append(item)
    return result


def witnessed_identifiers(blocks):
    """收集同文单个原排文字片段内的完整缩写，保留区分连字符的拼写证据。"""
    word = re.compile(r'(?<![\w‐‑−-])[A-Z][A-Z0-9][A-Za-z0-9]*(?:[-‐‑][A-Za-z0-9]+)*(?![\w‐‑−-])')
    return {token.replace('‐', '-').replace('‑', '-') for block in blocks
            for part in block['parts'] for token in word.findall(part['text'])}


def source_text(parts, *, join_wrapped_identifiers=False, observed_identifiers=frozenset()):
    """从保留源字符/坐标的片段生成语义文本，复原合字与可选断词。

    U+00AD 仅在普通正文中作为排印控制移除，原始 parts 不变，供逐字
    删除校验。断词后的字母续接不插空格；显式连字符、减号和公式锚点
    保持原义，不把所有横线当作可删除断词符。
    """
    import unicodedata
    result, previous, anchor_index = '', None, 0
    for part in parts:
        value = '{v'+str(anchor_index)+'}' if part['fixed'] else part['text']
        if 'drop_cap_prefix' in part:
            value = part['drop_cap_prefix'] + value.lstrip()
        anchor_index += int(part['fixed'])
        fragments = physical_fragments(part)
        if previous:
            same_line = (part['page'] == previous['page'] and
                         abs(fragments[0]['baseline']-previous['baseline']) < .2*part['size'])
            gap = fragments[0]['rect'][0]-previous['rect'][2]
            soft_join = (not previous['fixed'] and not part['fixed']
                         and previous['text'].endswith('\u00ad')
                         and bool(re.match(r'[A-Za-z]', value)))
            # 括号可核对字段边界，例如 (GPP_DT_VUT_ / REF)。仅将同一段内
            # 左沿对齐、相邻两行的字段拼回，不改变原字形、字框或删除范围。
            consecutive = (
                not same_line and not previous['fixed'] and not part['fixed']
                and part['page'] == previous['page'] and 'source_block' in part
                and part['source_block'] == previous.get('source_block')
                and abs(part['size'] - previous['size']) < .1
                and .8 * part['size'] <= part['baseline'] - previous['baseline'] <= 1.8 * part['size']
            )
            identifier_join = (
                join_wrapped_identifiers and consecutive
                and abs(part['rect'][0] - previous['rect'][0]) < .5 * part['size']
                and re.search(r'\([A-Z][A-Z0-9]*(?:_[A-Z][A-Z0-9]*){2,}_$', previous['text'].rstrip())
                and re.match(r'[A-Z][A-Z0-9]*(?:_[A-Z][A-Z0-9]*)*\)', value)
            )
            # 出版者可能用印刷短横拆开 ND- / VImax。仅当新一物理行回到左边、
            # 同文另有完整拼写且没有带连字符的相反证据时，才从入模文本消去短横。
            dash_join = False
            if (observed_identifiers and consecutive and previous['text'].rstrip().endswith('-')
                    and part['rect'][0] <= previous['rect'][0] + .5 * part['size']):
                left = re.search(r'(?<![\w‐‑−-])([A-Z][A-Z0-9]+)-$', previous['text'].rstrip())
                right = re.match(r'([A-Z][A-Za-z0-9]*)(?![\w‐‑−-])', value.lstrip())
                if left and right:
                    dash_join = (left[1]+right[1] in observed_identifiers
                                 and left[1]+'-'+right[1] not in observed_identifiers)
            if dash_join:
                result = result.rstrip().removesuffix('-')
                value = value.lstrip()
            elif identifier_join:
                result = result.rstrip()
            elif (not same_line or gap > .15*part['size']) and not soft_join:
                result += ' '
        if not part['fixed']:
            value = value.replace('\u00ad', '')
        result += value
        # 逻辑网址两端分别沿用各自的物理行，紧随末段的句号不因合并被加空格。
        previous = fragments[-1]
    # 只展开排印合字，不用全局 NFKC 改变上标数值或数学含义。
    for char in ('ﬀ','ﬁ','ﬂ','ﬃ','ﬄ'):
        result = result.replace(char,unicodedata.normalize('NFKC',char))
    return re.sub(r'\s+', ' ', result).strip()


def is_bold(parts):
    """标题中的普通数字/连接号不应把整条粗体标题降为正文。"""
    total = sum(len(p['text'].strip()) for p in parts)
    return sum(len(p['text'].strip()) for p in parts if p['bold']) > total/2


def merge_inline_parts(parts, *, join_urls=False):
    """连续的数学字体片段合为同一锚点，保留原有上下标和内部间距。"""
    result = []
    for part in _join_url_fragments(parts) if join_urls else parts:
        last = result[-1] if result else None
        # 原生公式已有可核证的字形和笔画边界，相邻锚点不能改变它的归属。
        if (last and last['fixed'] and part['fixed'] and not last.get('strokes') and not part.get('strokes')
                and not last.get('url_fragments') and not part.get('url_fragments')
                and not last.get('source_url') and not part.get('source_url')
                and last['page'] == part['page'] and
                (-max(part['size'],last['size']) < part['rect'][0]-last['rect'][2] < max(part['size'],last['size'])
                 # 上下标共享横向起点，较长上标后出现的下标仍属于同一
                 # 不可拆分锚点；保持字符原坐标，绝不把 r 另排到下一行。
                 or part['size'] < .8*last['size'] and
                 last['rect'][0] < part['rect'][0] < last['rect'][2]) and
                min(last['rect'][3],part['rect'][3]) > max(last['rect'][1],part['rect'][1])):
            last['text'] += part['text']
            last['rect'] = list(fitz.Rect(last['rect'])|fitz.Rect(part['rect']))
            last['chars'] += part['chars']
        else:
            result.append({**part, 'chars': list(part['chars'])})
    return result


def _insert_uri_link(page, link):
    """安全写入移动后的 URI 注释；网址按原字符保存，不修剪或重新编码目标。

    PyMuPDF 1.25.2 的 insert_link 将 URI 直接嵌入 PDF 括号字符串，
    原网址含单括号或反斜杠时会产生坏注释。使用其官方字符串编码函数
    同时处理括号、反斜杠和 Unicode；其余链接种类仍沿用原写入路径。
    页坐标必须逆变换到 PDF 坐标，不能假定 CropBox 原点为零。
    """
    _insert_native_link(page, link['from'], f'/A << /S /URI /URI {fitz.get_pdf_str(link["uri"])} >>')


def _insert_native_link(page, placement, destination):
    """追加由原 URI 或原生目标字节验证的 Link 注释。"""
    document = page.parent
    kind, annots = document.xref_get_key(page.xref, 'Annots')
    if kind == 'xref':
        annots = document.xref_object(int(annots.split()[0]))
    elif kind == 'null':
        annots = '[]'
    if not annots.strip().startswith('[') or not annots.strip().endswith(']'):
        raise ValueError('链接注释列表不是有效的 PDF 数组')
    box = fitz.Rect(placement) * ~page.transformation_matrix
    coordinates = ' '.join(f'{value:.10f}' for value in box)
    xref = document.get_new_xref()
    document.update_object(xref, '<< /Type /Annot /Subtype /Link /Border [0 0 0] '
                           f'/Rect [{coordinates}] {destination} >>')
    # 保留列表中的所有原注释引用，仅向本页追加新链接；间接数组也不原地
    # 改写，以免意外改变共享同一数组的其他页面。
    document.xref_set_key(page.xref, 'Annots', annots.strip()[:-1] + f' {xref} 0 R]')


def _source_link_xref(page, link):
    """部分命名目标使 MuPDF 返回零编号；这时用原页唯一批注矩形定位。"""
    if link.get('xref'):
        return link['xref']
    candidates = []
    for xref, kind, _ in page.annot_xrefs():
        if kind != fitz.PDF_ANNOT_LINK:
            continue
        value = page.parent.xref_get_key(xref, 'Rect')
        if value[0] != 'array':
            continue
        coords = [float(v) for v in value[1].strip('[]').split()]
        box = fitz.Rect(coords).normalize() * page.transformation_matrix
        if max(abs(a-b) for a,b in zip(box, link['from'])) < .002:
            candidates.append(xref)
    if len(candidates) != 1:
        raise ValueError(f'第{page.number+1}页链接原注释无法唯一定位')
    return candidates[0]


def source_link_uri(page, link, xref=None):
    """按源 PDF 动作区分无协议 URI 和同名文件的 Launch 动作。"""
    xref = xref or _source_link_xref(page, link)
    if page.parent.xref_get_key(xref, 'A/S') == ('name', '/URI'):
        kind, uri = page.parent.xref_get_key(xref, 'A/URI')
        if kind == 'string':
            return uri
    return link.get('uri') if link['kind'] == fitz.LINK_URI else None


def relocate_links(document, original, placements):
    """引文移动时同步其点击区域，目标 URI/页号保持不变；未移动区域保持原样。"""
    expected = {i: list(p.get_links()) for i,p in enumerate(original,1)}
    moving = [p for p in placements if 'inline_anchor' in p and 'from_upright' not in p]
    named_destinations = None
    for source_page, source in enumerate(original, 1):
        for link in source.get_links():
            rect = fitz.Rect(link['from'])
            touching = [p for p in moving if p['inline_anchor']['page'] == source_page and
                        rect.intersects(fitz.Rect(p['inline_anchor']['ink']))]
            if not touching:
                continue
            xref = _source_link_xref(source, link)
            uri = source_link_uri(source, link, xref)
            matches = [p for p in touching if 'source_link_rect' not in p['inline_anchor'] or
                       (p['inline_anchor']['source_url'] == uri and
                        p['inline_anchor']['source_link_rect'] == list(rect))]
            if not matches:
                continue
            moved_links = []
            for item in matches:
                box = fitz.Rect()
                for glyph in item['inline_anchor']['glyphs']:
                    if glyph.get('url_outer_punctuation'):
                        continue
                    ink = fitz.Rect(glyph['rect'])
                    # 上一行 g、p 等字形的下伸部分可能擦到下一行网址框。
                    # 网址按源字形中心确认归属，含引用和链接的混合锚点也适用。
                    if uri and (uri.startswith(('http://', 'https://')) or SCHEMELESS_HOST.match(uri)):
                        covered = (ink.tl+ink.br)*.5 in rect
                    else:
                        covered = rect.intersects(ink)
                    if covered:
                        box |= ink
                if box.is_empty:
                    continue
                dx,dy=item['shift'];box=fitz.Rect(box.x0+dx,box.y0+dy,box.x1+dx,box.y1+dy)
                changed = {k:v for k,v in link.items() if k not in ('xref','id')}
                changed['from'] = box
                moved_links.append((item['page'], changed))
            if not moved_links:
                continue
            destination = None
            if (link['kind'] == fitz.LINK_NAMED and uri is None
                    and original.xref_get_key(xref, 'A')[0] == 'null'
                    and original.xref_get_key(xref, 'Dest')[0] == 'string'):
                from io import BytesIO
                from pypdf import PdfReader
                from pypdf.generic import ByteStringObject, TextStringObject
                if named_destinations is None:
                    named_destinations = PdfReader(BytesIO(original.tobytes(garbage=0)))
                native = named_destinations.get_object(xref).raw_get('/Dest')
                if isinstance(native, (ByteStringObject, TextStringObject)):
                    # 命名目标按 PDF 字符串原始字节查找。不得用 get_links()
                    # 暴露的展示串重新编码 U+FEFF、回车或其他非 ASCII 字符。
                    destination = f'/Dest <{native.original_bytes.hex()}>'
            deletion = {**link, 'xref': xref}
            document[source_page-1].delete_link(deletion)
            expected[source_page].remove(link)
            # 一条长网址换行后各段仍指向同一原始目标；删除旧点击区一次，
            # 按实际字形组建立多个新区域，不把整条链接留在旧英文位置。
            for target_page, changed in moved_links:
                if uri is not None:
                    _insert_uri_link(document[target_page-1], {**changed, 'uri': uri})
                elif destination is not None:
                    _insert_native_link(document[target_page-1], changed['from'], destination)
                else:
                    document[target_page-1].insert_link(changed)
                expected[target_page].append(changed)
    return expected


def links_equal(expected, actual):
    """链接目标逐字段相同；新浮点坐标仅容许PDF序列化的0.002点误差。"""
    pending = list(actual)
    def same(a,b):
        keys = (set(a)|set(b))-{'xref','id'}
        for key in keys:
            x,y=a.get(key),b.get(key)
            if isinstance(x,(fitz.Point,fitz.Rect)) and isinstance(y,type(x)):
                if max(abs(m-n) for m,n in zip(x,y)) > .002:
                    return False
            elif x != y:
                return False
        return True
    for link in expected:
        found = next((i for i,p in enumerate(pending) if same(link,p)),None)
        if found is None:
            return False
        pending.pop(found)
    return not pending
