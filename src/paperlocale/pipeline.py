"""可断点续跑的片段翻译阶段。

本模块只处理 ``segments.jsonl -> translations.jsonl``。PDF 收集、重建和
视觉 QA 属于后续明确阶段，不能在翻译成功时被隐式触发。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import replace
from itertools import accumulate
from pathlib import Path
from subprocess import TimeoutExpired

from .caption_labels import project_cached_caption
from .contracts import (
    FORMULA_RE,
    read_jsonl,
    segment_id,
    unexpected_placeholder_aliases,
    validate_translation,
    write_jsonl_atomic,
)
from .domains import DomainPack
from .providers import CodexLocalProvider, Segment, TranslationContext, TranslationProvider


def restored_content_errors(source: str, target: str, anchors: dict | None) -> list[str]:
    """检查恢复后的完整句子；只识别有证据的缺口，不声称自动证明语义忠实。

    anchors=None 表示没有锚点上下文，只检查伪造标记；空映射表示段落确无
    锚点，仍需检查源文括号。源文自己的不配对结构不能擅自修正。
    """
    leaked = unexpected_placeholder_aliases(" ".join((source, *(anchors or {}).values())), target)
    errors = [f'restored_content unexpected placeholder: {leaked!r}'] if leaked else []
    if anchors is None:
        return errors
    from .source_layout import anchor_errors
    markers = FORMULA_RE.findall(source)
    if any(marker not in anchors for marker in markers):
        return errors + ['restored_content 缺少源锚点上下文']
    unit = {'source': source, 'anchors': [{'text': anchors[m]} for m in markers]}
    errors.extend('restored_content ' + e for e in anchor_errors(unit, target))
    # 本次观察到碎片翻译以省略号代替真实内容；原文已有省略号则不误报。
    if re.search(r'…|\.{3}', target) and not re.search(r'…|\.{3}', source + ''.join(anchors.values())):
        errors.append('restored_content 原文没有省略号，译文不得用省略号代替未翻译内容')
    return errors


def _duplicate_anchor_closer(source: str, target: str, anchors: dict[str, str]) -> tuple[str, int] | None:
    """定位唯一紧邻锚点且实无配对对象的额外右括号，坐标对应未展开的译文。"""
    # 允许锚点紧邻句读，保留原文在句读后立即关闭外层括号的结构。
    punctuation = re.compile(r'[.!?;,:。！？；，：、](?!\s*[)）\]］])')
    before_punctuation = {
        match.group() for match in FORMULA_RE.finditer(source)
        if punctuation.match(source, match.end())
    }
    candidates = []
    for match in FORMULA_RE.finditer(target):
        marker, end = match.group(), match.end()
        if marker not in before_punctuation or end == len(target):
            continue
        for opening, closing in (('(（', ')）'), ('[［', ']］')):
            if target[end] in closing and anchors[marker].endswith(tuple(closing)):
                candidates.append((marker, end, opening, closing))
    if len(candidates) != 1:
        return None
    marker, end, opening, closing = candidates[0]
    # 如果这枚括号可以关闭又一层左括号，它可能是合法的外层括号。
    # 某个更早位置已经失衡时，也无法把问题唯一归因于这枚括号。
    depth = 0
    for character in FORMULA_RE.sub(lambda match: anchors[match.group()], target[:end]):
        depth += (character in opening) - (character in closing)
        if depth < 0:
            return None
    if depth == 0:
        return marker, end
    return None


def _unpaired_appendix_citation(source: str, target: str, anchors: dict[str, str]) -> tuple[str, int, str] | None:
    """用句读引出附录与引文，保留出版社锚点中原有的孤立右括号。"""
    surname = r"[^\W\d_]+"
    citation = re.search(
        rf"\bAppendix (?P<appendix>[A-Z]\d?); (?P<authors>{surname} and {surname}),\s*"
        r"(?P<marker>\{v\d+\})\.(?=\s|$)",
        source,
    )
    if not citation:
        return None
    marker = citation['marker']
    if not re.fullmatch(r'[12]\d{3}[a-z]?[)）]', anchors[marker]):
        return None
    # 两侧分别平衡才能排除正常闭合的外层括号或另一处源文残缺。
    from .source_layout import anchor_errors
    outside = source[:citation.start('marker')], source[citation.end('marker'):]
    if any(anchor_errors({'source': '', 'anchors': []},
                         FORMULA_RE.sub(lambda match: anchors[match.group()], fragment))
           for fragment in outside):
        return None
    appendix, authors = map(re.escape, (citation['appendix'], citation['authors']))
    addition = re.search(
        rf"(?<=[\u3400-\u9fff0-9])[(（]\s*(?P<see>见)?\s*附录\s*{appendix}\s*[;；]\s*"
        rf"{authors}\s*[,，]\s*{re.escape(marker)}",
        target,
    )
    if addition:
        return marker, addition.start(), '，' if addition['see'] else '，见'
    return None


def _abbreviation_from_retry(source: str, initial: str, retry: str) -> tuple[str, dict] | None:
    """从重试稿的条件句取回缺失的缩写指代，保留首稿的量值、方向及全部锚点。"""
    from .contracts import scientific_quantities

    matches = list(re.finditer(
        r'(?:^|(?<=[。！？]))\s*只有[在当](?P<insert>\s*(?P<abbr>[A-Z]{2,})\s*所对应的)'
        r'(?P<body>[\u3400-\u9fff]{2,}?(?<![不未非])(?P<relation>低于|高于)[^。！？]*)', retry,
    ))
    if len(matches) != 1 or sorted(FORMULA_RE.findall(source)) != sorted(FORMULA_RE.findall(retry)):
        return None
    change = matches[0]
    body, abbreviation = change['body'], change['abbr']
    token = re.compile(rf'(?<![A-Za-z0-9_]){abbreviation}(?![A-Za-z0-9_])')
    expected = len(token.findall(source))
    if (FORMULA_RE.search(body) or token.search(body) or expected != len(token.findall(initial)) + 1
            or len(token.findall(retry)) != expected):
        return None
    # 去掉重试新增的指代后，原条件、量、上下方向和主句必须在首稿逐字相同。
    # 只借用新增短语；首稿自己的「只有在/只有当」和其他句子都保留。
    originals = list(re.finditer(
        r'(?:^|(?<=[。！？]))\s*只有[在当](?=' + re.escape(body) + r'(?:[。！？]|$))', initial,
    ))
    quantities = scientific_quantities(body)
    if len(originals) != 1 or len(quantities) != 1:
        return None
    key = quantities[0].signature
    # 三方以唯一的同一物理量（如 4.6 m）定位句子。原文还须以该缩写作为
    # 条件的主语；从邻句或另一测量对象借来的缩写不能补到这里。
    for text in (source, initial, retry):
        if sum(q.signature == key for q in scientific_quantities(text)) != 1:
            return None
    direction = {'低于': 'below', '高于': 'above'}[change['relation']]
    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z])', source)
    if not any(
        not FORMULA_RE.search(sentence) and len(token.findall(sentence)) == 1
        and re.search(rf'\bwhen\s+(?:the\s+)?{abbreviation}\s+is\s+{direction}\b', sentence, re.I)
        and any(q.signature == key for q in scientific_quantities(sentence))
        for sentence in sentences
    ):
        return None
    offset = originals[0].end()
    return initial[:offset] + change['insert'] + initial[offset:], {
        'kind': 'restored_abbreviation_referent', 'abbreviation': abbreviation,
        'quantity': key, 'offset': offset, 'inserted': change['insert'],
    }


def _postpose_when_condition(source: str, target: str) -> tuple[str, dict] | None:
    """仅复位已知角色的完整主句和 when 条件，保留各自的模型、量与限定语。"""
    expected, actual = FORMULA_RE.findall(source), FORMULA_RE.findall(target)
    if len(actual) != len(expected) or len(set(expected)) != len(expected):
        return None
    changed = [i for i, (a, b) in enumerate(zip(expected, actual)) if a != b]
    if len(changed) != 2 or changed[1] != changed[0] + 1:
        return None
    first, second = changed
    effect, difference = expected[first], expected[second]
    if (actual[first], actual[second]) != (difference, effect):
        return None

    # 仅接受明确、肯定的“纳入…对 A 影响大，当两种模拟的 B 同时相差较大”
    # 结构。only when、否定、嵌套条件或改变影响程度均不符合这里的原文证据。
    source = ' '.join(source.split())
    model = r'[A-Z][A-Z0-9_-]*'
    frame = re.search(
        r'(?:^|[,;])\s*suggesting that the inclusion of (?P<entity>[a-z]+) has a large (?:effect|impact) on\s*'
        + re.escape(effect) + r'\s*,?\s+when there is a coincidental and large difference in\s*'
        + re.escape(difference) + rf' between the (?P<left>{model}) and (?P<right>{model}) simulations\.',
        source)
    if not frame or frame['left'] == frame['right']:
        return None
    left, right = re.escape(frame['left']), re.escape(frame['right'])
    phrase = re.search(
        r'(?:^|[，,。；;：:])\s*(?:结果表明|这表明|表明|提示)\s*[,，：:]?\s*(?P<both>当\s*(?P<condition>'
        + left + r'\s*[和与]\s*' + right + r'\s*模拟的\s*' + re.escape(difference)
        + r'\s*(?:也|同时)?\s*存在较大差异)\s*时\s*[,，]\s*'
        + r'(?P<main>纳入\s*(?P<entity>[\u3400-\u9fff]{2,10}?)\s*(?:会\s*)?对\s*' + re.escape(effect)
        + r'\s*(?:产生较大影响|有较大影响|的影响较大)))(?=\s*(?:[。.！？!?]|$))', target)
    if not phrase:
        return None
    # 用前文同一英文对象的另一个“impact of … on {锚点}”及其中文对应独立核实
    # “纳入”的对象。没有这个见证，不能只因两个公式相邻就认可修订。
    witnesses = re.findall(r'\b(?:impact|effect) of ' + re.escape(frame['entity']) + r' on\s*('
                           + FORMULA_RE.pattern + ')', source[:frame.start()])
    if not any(re.search(re.escape(phrase['entity']) + r'\s*对\s*' + re.escape(anchor)
                         + r'\s*的影响', target[:phrase.start('both')]) for anchor in witnesses):
        return None
    replacement = phrase['main'] + '，这种情况出现在' + phrase['condition'] + '时'
    return target[:phrase.start('both')] + replacement + target[phrase.end('both'):], {
        'kind': 'postposed_when_condition', 'effect_anchor': effect, 'difference_anchor': difference,
    }


def make_batches(
    segments: list[Segment],
    *,
    max_segments: int,
    max_characters: int,
) -> list[list[Segment]]:
    """同时限制片段数和字符数，避免结构化输出过长而截断。"""

    if max_segments <= 0 or max_characters <= 0:
        raise ValueError("批次上限必须为正数")
    batches: list[list[Segment]] = []
    current: list[Segment] = []
    current_characters = 0
    for segment in segments:
        size = len(segment.source)
        if current and (
            len(current) >= max_segments
            or current_characters + size > max_characters
        ):
            batches.append(current)
            current = []
            current_characters = 0
        current.append(segment)
        current_characters += size
    if current:
        batches.append(current)
    return batches


def translate_segment_file(
    *,
    segments_path: Path,
    translations_path: Path,
    provider: TranslationProvider,
    domain: DomainPack,
    max_segments: int = 200,
    max_characters: int = 30000,
    reference_segment_ids: set[str] | frozenset[str] = frozenset(),
    reference_policy: str = "preserve",
    passthrough_segment_ids: set[str] | frozenset[str] = frozenset(),
    contract_repair: bool = True,
    anchor_text: dict[str, dict[str, str]] | None = None,
    manually_covered: frozenset[str] = frozenset(),
    caption_segment_ids: frozenset[str] = frozenset(),
    progress=None,
) -> tuple[int, int]:
    """翻译尚未通过门禁的片段，并在每批成功后原子写入断点。

    返回 ``(复用数量, 新译数量)``。新物理量/科学表达式规则发现的失效缓存先归档，
    再只重译失效项；其它既有门禁错误仍明确失败，避免静默覆盖人工修订。
    """

    if reference_policy not in {"preserve", "translate-titles"}:
        raise ValueError(f"参考文献策略非法：{reference_policy}")
    raw_segments = read_jsonl(segments_path)
    segments: list[Segment] = []
    seen: set[str] = set()
    for row in raw_segments:
        source = str(row.get("source", ""))
        sid = str(row.get("id", ""))
        if not source or sid != segment_id(source):
            raise ValueError(f"片段缺少原文或 ID 不一致：{sid!r}")
        if sid in seen:
            raise ValueError(f"片段包含重复 ID：{sid}")
        seen.add(sid)
        segments.append(Segment(id=sid, source=source))

    unknown_reference_ids = set(reference_segment_ids) - seen
    if unknown_reference_ids:
        raise ValueError(f"参考文献映射包含未知片段 ID：{sorted(unknown_reference_ids)}")
    unknown_passthrough_ids = set(passthrough_segment_ids) - seen
    if unknown_passthrough_ids:
        raise ValueError(f"透传映射包含未知片段 ID：{sorted(unknown_passthrough_ids)}")
    if manually_covered - seen:
        raise ValueError('人工修订包含当前文档没有的片段')
    overlap = set(reference_segment_ids) & set(passthrough_segment_ids)
    if overlap:
        raise ValueError(f"参考文献与透传映射不能包含相同片段：{sorted(overlap)}")

    def full_errors(source, target, sid, selected_domain):
        anchors = None if anchor_text is None else anchor_text.get(sid, {})
        errors = validate_translation(source, target, selected_domain, anchor_text=anchors,
                                      caption=sid in caption_segment_ids)
        return errors + restored_content_errors(source, target, anchors)

    def check_new_candidate(segment: Segment, target: str) -> tuple[dict[str, object], list[str]]:
        row: dict[str, object] = {"id": segment.id, "source": segment.source, "target": target}
        if segment.id in reference_segment_ids:
            return row, validate_translation(segment.source, target, None)
        errors = full_errors(segment.source, target, segment.id, domain)
        if (contract_repair and len(errors) == 1
                and errors[0].startswith('restored_content 还原固定锚点后括号不配对：')):
            anchors = (anchor_text or {}).get(segment.id, {})
            duplicate = _duplicate_anchor_closer(segment.source, target, anchors)
            appendix = None if duplicate else _unpaired_appendix_citation(segment.source, target, anchors)
            if duplicate or appendix:
                if duplicate:
                    marker, index = duplicate
                    kind, replacement = 'duplicate_anchor_closer', ''
                else:
                    marker, index, replacement = appendix
                    kind = 'unpaired_appendix_citation'
                normalized = target[:index] + replacement + target[index + 1:]
                if not full_errors(segment.source, normalized, segment.id, domain):
                    row['target'] = normalized
                    normalization = {'kind': kind, 'anchor': marker, 'removed': target[index]}
                    if replacement:
                        normalization['replacement'] = replacement
                    row['normalization'] = normalization
                    return row, []
        return row, errors

    existing_rows = read_jsonl(translations_path) if translations_path.exists() else []
    rejected_path = translations_path.with_name("rejected_translations.jsonl")
    existing: dict[str, dict[str, object]] = {}
    cached_ids: set[str] = set()
    quantity_rejections = []
    for row in existing_rows:
        sid = str(row.get("id", ""))
        if sid in cached_ids:
            raise ValueError(f"既有译文包含重复 ID：{sid}")
        cached_ids.add(sid)
        source = str(row.get("source", ""))
        target = str(row.get("target", ""))
        if sid not in seen or source != next(item.source for item in segments if item.id == sid):
            raise ValueError(f"既有译文不属于当前片段集合：{sid}")
        if sid in manually_covered:
            # 保留以前的自动译文供历史追溯。当前全部位置均使用另外验证的
            # 人工文字，不用旧自动结果判断这一段是否需要再调用模型。
            existing[sid] = row
            continue
        if sid in passthrough_segment_ids:
            errors = [] if target == source else ["人工透传片段必须与原文完全相同"]
        elif sid in reference_segment_ids and reference_policy == "preserve":
            errors = [] if target == source else ["preserve 策略要求参考文献原样保留"]
        elif sid in reference_segment_ids:
            errors = validate_translation(source, target, None)
        else:
            # 旧模型回复保持原字串。只有标题身份和编号均可证实才以排字投影检验。
            projected = project_cached_caption(source, target) if sid in caption_segment_ids else target
            errors = full_errors(source, projected, sid, domain)
        if errors:
            if all(error.startswith(("quantity ", "scientific_literal ", "restored_content ", "figure_panel ",
                                     "mixed_prose "))
                   for error in errors):
                origin = ("cached_prose_validation" if any(error.startswith("mixed_prose ") for error in errors)
                          else "cached_quantity_validation")
                quantity_rejections.append({**row, "errors": errors, "origin": origin})
                continue
            from .diagnostics import LocatedError
            raise LocatedError(f"既有译文未通过门禁：{sid}: {errors}", [{**row, "errors": errors}], 'translation')
        existing[sid] = row

    if quantity_rejections:
        # 新科学内容门禁可能揭示旧版独立计数放过的缓存。先持久保留原候选及诊断，
        # 再排出失效项；中断后合格缓存仍能复用，绝不修改原候选来凑计数。
        archive_path = translations_path.with_name("quantity_cache_rejections.jsonl")
        archive = read_jsonl(archive_path) if archive_path.exists() else []
        for rejection in quantity_rejections:
            if rejection not in archive:
                archive.append(rejection)
        write_jsonl_atomic(archive_path, archive)
        write_jsonl_atomic(translations_path, list(existing.values()))
        print(f"PaperLocale：已归档{len(quantity_rejections)}条旧科学内容缓存，仅重译失效片段", flush=True)

    reused_count = len(existing)
    ordered = list(existing.values())
    # 参考文献 preserve 和人工透传都不应进入 Provider。先原子保存原文，
    # 即使后续模型批次失败，这些人工决定也可在断点中稳定复用。
    preserved_ids = set(passthrough_segment_ids)
    if reference_policy == "preserve":
        preserved_ids.update(reference_segment_ids)
    preserved_count = 0
    for segment in segments:
        if segment.id in preserved_ids and segment.id not in existing:
            row = {"id": segment.id, "source": segment.source, "target": segment.source}
            existing[segment.id] = row
            ordered.append(row)
            preserved_count += 1
    if preserved_count:
        write_jsonl_atomic(translations_path, ordered)

    pending = [segment for segment in segments if segment.id not in existing and segment.id not in manually_covered]
    manual_only_count = len(manually_covered - existing.keys())
    if progress:
        progress(len(ordered) + manual_only_count, len(segments))
    context = TranslationContext(
        source_language=domain.source_language,
        target_language=domain.target_language,
        domain=domain,
        reference_policy=reference_policy,
        reference_segment_ids=frozenset(reference_segment_ids),
        anchor_text=anchor_text or {},
        caption_segment_ids=caption_segment_ids,
    )
    provider_limit = provider.max_batch_segments
    effective_max_segments = (
        min(max_segments, provider_limit)
        if provider_limit is not None
        else max_segments
    )
    provider_character_limit = getattr(provider, 'max_batch_characters', None)
    effective_max_characters = (
        min(max_characters, provider_character_limit)
        if provider_character_limit is not None
        else max_characters
    )
    provenance = provider.provenance() if pending else None
    planned = make_batches(
        pending,
        max_segments=effective_max_segments,
        max_characters=effective_max_characters,
    )
    batches = deque((batch, False) for batch in planned)
    while batches:
        batch, already_split = batches.popleft()
        from .diagnostics import LocatedError, SplitCodexBatchTimeout
        try:
            translated = provider.translate(batch, context)
        except Exception as error:
            if isinstance(provider, CodexLocalProvider) and isinstance(error, TimeoutExpired):
                if contract_repair and len(batch) > 1 and not already_split:
                    # 按源字符数在段间二分；不改变正常批界、模型、上下文或子批的门禁。
                    sizes = list(accumulate(len(segment.source) for segment in batch))
                    cut = min(range(1, len(batch)), key=lambda n: abs(2 * sizes[n - 1] - sizes[-1]))
                    children = (batch[:cut], batch[cut:])
                    audit_path = translations_path.with_name('codex_batch_splits.jsonl')
                    history = read_jsonl(audit_path) if audit_path.exists() else []
                    history.append({
                        'reason': 'codex_process_timeout', 'timeout_seconds': error.timeout,
                        'parent_ids': [segment.id for segment in batch], 'parent_characters': sizes[-1],
                        'child_ids': [[segment.id for segment in child] for child in children],
                        'child_characters': [sizes[cut - 1], sizes[-1] - sizes[cut - 1]],
                    })
                    write_jsonl_atomic(audit_path, history)
                    print(f'PaperLocale：Codex 请求超时，{len(batch)} 段拆为 '
                          f'{cut} 和 {len(batch) - cut} 段，各尝试一次。', flush=True)
                    batches.extendleft((child, True) for child in reversed(children))
                    continue
                # 原异常的命令行含临时文件路径；界面只显示实测时限和受影响的段。
                failure = SplitCodexBatchTimeout if already_split else LocatedError
                message = f'Codex 翻译进程超过 {error.timeout} 秒。'
                if already_split:
                    message += '拆分后的子批仍超时，已保留通过的译文。'
                raise failure(message, [{'id': x.id, 'source': x.source} for x in batch], 'provider') from error
            # 服务失败可能涉及整个批次，明确标为批次上下文，不指控其中某句。
            raise LocatedError(str(error), [{'id': x.id, 'source': x.source} for x in batch], 'provider') from error
        if [item.id for item in translated] != [item.id for item in batch]:
            raise ValueError("Provider 返回顺序或 ID 与输入批次不一致")
        accepted: list[dict[str, object]] = []
        rejected: list[dict[str, object]] = []
        for source_segment, result in zip(batch, translated):
            row, errors = check_new_candidate(source_segment, result.target)
            if errors:
                rejected.append({**row, "errors": errors})
                continue
            accepted.append({**row, "provider": provenance})
        if accepted:
            # 即使同批另有失败项，也先保存已通过门禁的结果，避免重复消耗模型额度。
            ordered.extend(accepted)
            write_jsonl_atomic(translations_path, ordered)
        if rejected:
            # 先保存首轮失败证据。即使随后同 Provider 调用遇到网络错误，
            # 已通过译文和原始候选仍可从断点复核，不会重复消耗整批额度。
            write_jsonl_atomic(rejected_path, rejected)
            # 先落盘成功片段与失败证据，再遵守调用方的“首错即停”要求。
            # 不改变 Provider、模型或推理强度，也不借重试绕过作者姓名透传确认。
            if not contract_repair:
                raise LocatedError(
                    f"首轮内容校验失败，已禁用模型修复重试；详见 {rejected_path}。"
                    "若失败项是作者姓名等无需翻译内容，请核对源 PDF 后使用 "
                    "confirm-passthrough，不要放宽正文中文门禁。", rejected, "translation"
                )
            rejected_by_id = {str(row["id"]): row for row in rejected}
            repair_batch = [
                segment for segment in batch if segment.id in rejected_by_id
            ]
            repair_context = replace(
                context,
                repair_feedback={
                    segment.id: (
                        str(rejected_by_id[segment.id]["target"]),
                        tuple(str(error) for error in rejected_by_id[segment.id]["errors"]),
                    )
                    for segment in repair_batch
                },
            )
            try:
                repaired = provider.translate(repair_batch, repair_context)
            except Exception as error:
                affected = [{'id': x.id, 'source': x.source} for x in repair_batch]
                if already_split and isinstance(error, TimeoutExpired):
                    # 子批的定向修订继续沿用已消耗的拆分预算，不能由外层再次自动调用。
                    message = f'Codex 拆分子批的内容修订超过 {error.timeout} 秒，已保留通过的译文。'
                    raise SplitCodexBatchTimeout(message, affected, 'provider') from error
                raise LocatedError(str(error), affected, 'provider') from error
            if [item.id for item in repaired] != [item.id for item in repair_batch]:
                raise ValueError("Provider 修复重试返回顺序或 ID 与输入批次不一致")

            repaired_accepted: list[dict[str, object]] = []
            final_rejected: list[dict[str, object]] = []
            for source_segment, result in zip(repair_batch, repaired):
                row, errors = check_new_candidate(source_segment, result.target)
                repair_kind = 'provider_retry'
                initial = rejected_by_id[source_segment.id]
                initial_errors = initial['errors']
                attempts = [{'target': initial['target'], 'errors': initial_errors},
                            {'target': result.target, 'errors': errors}]
                if len(errors) == 1 and errors[0].startswith('restored_content 固定公式/引用锚点的数量或顺序改变'):
                    recovered = None
                    if len(initial_errors) == 1 and initial_errors[0].startswith('abbreviation 标记缺失'):
                        recovered = _abbreviation_from_retry(source_segment.source, initial['target'], result.target)
                    if recovered is None:
                        recovered = _postpose_when_condition(source_segment.source, result.target)
                    if recovered:
                        candidate, evidence = recovered
                        if not full_errors(source_segment.source, candidate, source_segment.id, domain):
                            row.update(target=candidate, normalization=evidence)
                            repair_kind = evidence['kind']
                            if repair_kind == 'postposed_when_condition':
                                row['attempts'] = attempts
                            errors = []
                if errors:
                    final_rejected.append(
                        {
                            **row,
                            "errors": errors,
                            "attempts": attempts,
                        }
                    )
                    continue
                repaired_accepted.append({**row, "provider": provenance, "contract_repair": repair_kind})

            if repaired_accepted:
                ordered.extend(repaired_accepted)
                write_jsonl_atomic(translations_path, ordered)
            if final_rejected:
                write_jsonl_atomic(rejected_path, final_rejected)
                raise LocatedError(
                    f"同一 Provider 定向重试后仍有 {len(final_rejected)} 条译文"
                    f"未通过门禁；合格译文已保存，失败候选见 {rejected_path}", final_rejected, "translation"
                )
            rejected_path.unlink()
        if progress:
            progress(len(ordered) + manual_only_count, len(segments))
        if rejected_path.exists():
            # 成功重试后清除已经解决的诊断文件，避免把旧失败误认为当前状态。
            rejected_path.unlink()
    # 失败片段后来被人工确认为透传时，pending 可能为空，不会进入上方模型循环；
    # 此时也必须清除已经失效的 rejected_translations.jsonl。
    if rejected_path.exists():
        rejected_path.unlink()
    return reused_count, preserved_count + len(pending)
