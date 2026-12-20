"""识别两端对齐的正文词间留白，保留 PDF 原有的字形与物理片段。"""
import re
import unicodedata
from .quantities import standalone_units


def wrapped_binomial_tails(lines):
    """返回换行双名中短词尾的字形原点，仅供排除短斜体变量的启发式识别。"""
    tails = set()
    for previous, following in zip(lines, lines[1:]):
        left, right = previous['spans'], following['spans']
        if len(left) < 2 or len(right) < 2:
            continue
        stem, tail = left[-1], right[0]
        if not (stem['flags'] & 2 and tail['flags'] & 2 and stem['font'] == tail['font']
                and abs(stem['size'] - tail['size']) < .1 and stem['chars']
                and stem['chars'][-1]['c'] == '-'):
            continue
        if not (tail['origin'][0] < stem['origin'][0]
                and .8 * stem['size'] <= tail['origin'][1] - stem['origin'][1] <= 1.8 * stem['size']):
            continue
        # 只在“常用名（斜体双名 正体命名人）”内处理，行末短横须属斜体词，
        # 同一原生块的次行以同字形样式继续。一般复合词、数学变量无这组证据。
        # MuPDF 可将同一字体的词与空格分别保存为 span。先按原有连续字体
        # 找出两段斜体文字，避免以 span 数量或断词处是否单独成 span 判定。
        head_start = next((i + 1 for i in range(len(left)-2, -1, -1)
                           if left[i]['font'] != stem['font']), 0)
        tail_end = next((i for i, span in enumerate(right) if span['font'] != tail['font']), len(right))
        if (not head_start or tail_end == len(right)
                or left[head_start-1]['flags'] & 2 or right[tail_end]['flags'] & 2):
            continue
        before, head, rest, author = (''.join(c['c'] for span in spans for c in span['chars'])
                                     for spans in (left[:head_start], left[head_start:],
                                                   right[:tail_end], right[tail_end:]))
        if not (re.search(r'[A-Za-z]\s*\($', before)
                and re.match(r'\s+[A-Z][a-z]*\.(?=[\s);,]|$)', author)):
            continue
        # 只解除短斜体规则可能误判的拉丁词尾，不能仅因上下两行都是斜体
        # 就删除连字符。已含词内连接号、以其他单词结尾的双名维持原分类。
        suffix = rest.partition(' ')[0]
        if not re.fullmatch(r'(?:[a-z]?(?:us|um)|ica)', suffix):
            continue
        if not (head.endswith('-') and re.fullmatch(r'[A-Z][a-z]{2,} [a-z]{3,}', head[:-1] + rest)):
            continue
        continuation = [c for span in right[:tail_end] for c in span['chars']]
        tails.update(tuple(c['origin']) for c in continuation[:len(suffix)])
    return tails


def has_word_gap(previous_line, next_line, *, after_exponent=False):
    """判断同一水平行带的两个原生片段之间是否有明确的英文词界。

    调用方已检查片段从左向右接续。真实脚本可与基字采用不同的字号或基线，
    第五版只接受同字号同基线的明显词间留白。第六版还识别单位幂结束后
    回到常规基线的英文连接词；单位之间的留白仍可保留为原量纲的一部分。
    """
    left = next((s for s in reversed(previous_line['spans']) if s['chars']), None)
    right = next((s for s in next_line['spans'] if s['chars']), None)
    if left is None or right is None:
        return False
    before, after = left['chars'][-1], right['chars'][0]
    size = max(left['size'], right['size'])
    if after['bbox'][0] - before['bbox'][2] < .5 * size:
        return False
    right_text = ''.join(c['c'] for c in right['chars'])
    if (after_exponent and before['c'].isdigit() and left['size'] < .85 * right['size']
            and after['origin'][1] - before['origin'][1] > .08 * size
            and re.match(r'(?:in|of|at|on|by|to|for|from|with|during|and|or)\b', right_text)):
        # 指数可由多个小字体 span 写入。右词须与前面的基字同字号同基线，
        # 以免把两套上下标中的小字误当正文；两端字形证据均来自真实 PDF。
        return any(s['chars'] and abs(s['size'] - right['size']) <= .1 * size
                   and abs(s['chars'][-1]['origin'][1] - after['origin'][1]) <= .1 * size
                   for s in reversed(previous_line['spans']))
    if (abs(left['size'] - right['size']) > .1 * size
            or abs(before['origin'][1] - after['origin'][1]) > .1 * size):
        return False
    # 只据左右相邻的词判断。早先同一行的英文不能把后面的纯变量或单位拆开。
    left_text = ''.join(c['c'] for c in left['chars'])
    left_word = re.search(r'[^\s]*$', left_text)[0]
    right_word = re.match(r'\S*', right_text)[0]
    return bool(re.search(r'[a-z]{2}', left_word) or re.search(r'[a-z]{2}', right_word))


def protect_duration_subscripts(chars, text):
    """补全行内变量的小字号时段下标，例如 P 的「90 d」。原字形和排印间距一起重放。"""
    # 仅在可译行中接手已确认的数学基字和低位数字。独立展示公式整块保留；
    # 正文的「90 d moving average」和下一单词的首字母不属于这个数学对象。
    if not re.search(r'[A-Za-z]{3,}', text):
        return
    for mark in re.finditer(r'(?<![\w])([A-Za-zα-ωΑ-Ω])([0-9]+)( +d)(?![\w])', text):
        base = chars[mark.start()]
        digits = chars[mark.start(2):mark.end(2)]
        suffix = chars[mark.start(3):mark.end()]
        small = digits[0]
        size = base['size']
        if not (base['fixed'] and all(c['fixed'] for c in digits)
                and .5*size <= small['size'] < .85*size
                and .08*size < small['origin'][1] - base['origin'][1] < .4*size):
            continue
        # 数字、源空格及正体 d 要处于同一低位基线，且左右实际接续；
        # 大间隙、回到正文基线或增大的字号都不能把后边的文字拉入锚点。
        script = digits + suffix
        if (any(abs(c['size'] - small['size']) > .02*small['size']
                or abs(c['origin'][1] - small['origin'][1]) > .04*small['size'] for c in script)
                or any(not -.2*size <= right['bbox'][0] - left['bbox'][2] <= .25*size
                       for left, right in zip([base] + script[:-1], script))
                or suffix[-1]['origin'][0] - digits[-1]['bbox'][2] > .35*size):
            continue
        for c in suffix:
            c['fixed'] = True


def protect_subscript_labels(chars, text, normal_size, baseline):
    """将紧接低位逗号的正体文字下标并入原变量，例如 D 的 i,ref 下标。"""
    if baseline is None:
        return
    for match in re.finditer(r'(?<=[A-Za-z0-9]),[a-z]+', text):
        comma = match.start()
        left = chars[comma - 1]
        if chars[comma + 1]['fixed'] or chars[comma + 1]['italic']:
            continue
        if not (left['fixed'] and left['size'] < .85 * normal_size
                and left['origin'][1] > baseline + .08 * normal_size):
            continue
        # 逗号和后续字母必须继续同一低位小字。字号/基线恢复或排印留白
        # 就结束脚标，正文逗号、单位后的介词及下一词仍由原分类器处理。
        end = comma
        while end < match.end():
            c, previous = chars[end], chars[end - 1]
            if (abs(c['size'] - left['size']) > .1 * left['size']
                    or abs(c['origin'][1] - left['origin'][1]) > .08 * normal_size
                    or not -.2 * normal_size <= c['bbox'][0] - previous['bbox'][2] <= .2 * normal_size):
                break
            end += 1
        if end > comma + 1:
            for c in chars[comma:end]:
                c['fixed'] = True


def protect_greek_variable_subscripts(chars, text):
    """保留紧接原生希腊变量的低位正体标记，例如 ψ 的 soil,i 下标。"""
    for match in re.finditer(r'[a-z]{2,}(?:-[a-z]+)*', text):
        start, end = match.span()
        if start == 0:
            continue
        base, first = chars[start - 1:start + 1]
        letter = unicodedata.normalize('NFKC', base['c'])
        name = unicodedata.name(letter, '') if len(letter) == 1 else ''
        size = base['size']
        if (not base['fixed'] or not name.startswith('GREEK ') or ' LETTER ' not in name
                or not .45 * size <= first['size'] <= .85 * size
                or not .1 * size <= first['origin'][1] - base['origin'][1] <= .5 * size):
            continue
        # 字母与基字之间须有连续的横向字距。相邻正文恢复普通字号或
        # 基线后即结束，避免把希腊字母后的普通词、注释或标点设为固定。
        if any(abs(c['size'] - first['size']) > .08 * first['size']
               or abs(c['origin'][1] - first['origin'][1]) > .05 * size
               or not -.15 * size <= c['bbox'][0] - previous['bbox'][2] <= .15 * size
               for previous, c in zip(chars[start - 1:end - 1], chars[start:end], strict=True)):
            continue
        for c in chars[start:end]:
            c['fixed'] = True


def protect_terminal_unit(chars):
    """在有真实词间距的单位幂末端，按量纲语法补齐原字形，如 gC m⁻² d⁻¹。"""
    exponent = chars[-1]
    if not exponent['fixed'] or not exponent['c'].isdigit():
        return
    # 排版器可将 gC、m⁻²、d⁻¹ 分成独立片段，PDF 不含空格字符。临时空格
    # 只供既有单位解析器认出相邻因子，不生成源 PDF 中不存在的字形。
    spaced, indices = [], []
    for i, c in enumerate(chars):
        if i and c['bbox'][0] - chars[i-1]['bbox'][2] >= .5 * max(c['size'], chars[i-1]['size']):
            spaced.append(' ')
            indices.append(None)
        spaced.append(c['c'])
        indices.append(i)
    if None not in indices:
        return
    text = ''.join(spaced)
    for start, end, _ in standalone_units(text):
        if end == len(text) and ' ' in text[start:end] and re.search(r'[−-]\d+$', text[start:end]):
            for c in chars[indices[start]:]:
                c['fixed'] = True


def split_at_word_gaps(line):
    """按已有词界给词元分类器提供分片视图，段落识别仍使用完整视觉行。

    各视图复用原 PDF 的 span 和 char，每个字形恰好出现一次。后续正文组合
    从相邻片段的坐标恢复语义空格，因此无需构造可被误擦除或重绘的空格字形。
    """
    start = 0
    for i, span in enumerate(line['spans']):
        if i and span.get('_word_gap_before'):
            yield {**line, 'spans': line['spans'][start:i], '_before_word_gap': True}
            start = i
    yield {**line, 'spans': line['spans'][start:]} if start else line
