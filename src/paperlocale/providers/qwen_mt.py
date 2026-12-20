"""通过阿里云百炼 OpenAI 兼容接口调用 Qwen-MT 专用翻译模型。"""

from __future__ import annotations

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from ..caption_labels import caption_body, source_caption_label
from ..contracts import (
    ABBREVIATION_RE, NUMBER_RE, FORMULA_RE, STYLE_RE, glossary_abbreviation_text, match_glossary,
    protected_counts, validate_translation, scientific_quantities, scientific_literal_spans,
)
from ..domains import DomainPack
from ..quantities import standalone_units
from .base import Segment, Translation, TranslationContext, TranslationProvider


class QwenRequestError(RuntimeError):
    """Provider 已完成其有界处理；外层工作流不得再次自动重放 HTTP 请求。"""


def _translation_terms(text: str, domain: DomainPack | None, prompt: str, protected: dict[str, str]) -> dict:
    """按当前请求的原文生成精准干预和语境建议，分段恢复时也重新匹配。"""
    terms = dict(protected)
    suggestions = {}
    matches = match_glossary(text, domain) if domain is not None else []
    for surface, entry in matches:
        if entry.required:
            terms.setdefault(surface, entry.target)
        else:
            suggestions[surface] = entry.target
    options = {"domains": prompt, "terms": [
        {"source": source, "target": target} for source, target in terms.items()
    ]}
    if suggestions:
        # 术语干预用于必用译名，双语参考译例用于可按上下文调整的推荐译法。
        options["tm_list"] = [
            {"source": source, "target": target} for source, target in suggestions.items()
        ]
    return options


class QwenMTProvider(TranslationProvider):
    """逐片段调用 Qwen-MT，避免把控制提示误当成待翻译正文。"""

    # Qwen-MT 的官方语义是单条 user message。把上限公开给流水线，
    # 可以保证每条成功译文都立即进入原子检查点。
    max_batch_segments = 1

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: int = 300,
        min_request_interval_seconds: float = 1.1,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError("Qwen-MT base_url 必须是 HTTPS URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Qwen-MT base_url 不得包含用户名或密码")
        if parsed.query or parsed.fragment:
            raise ValueError("Qwen-MT base_url 不得包含查询参数或片段")
        if parsed.path.rstrip("/").endswith("/chat/completions"):
            raise ValueError("Qwen-MT base_url 不得包含 /chat/completions")
        if not api_key:
            raise ValueError("api_key 不能为空")
        if not model:
            raise ValueError("model 不能为空")
        if not math.isfinite(min_request_interval_seconds) or min_request_interval_seconds < 0:
            raise ValueError("请求最小间隔必须是非负有限数")
        self.min_request_interval_seconds = min_request_interval_seconds
        self._next_request_at = 0.0
        self.base_url = base_url.rstrip("/")
        self.endpoint = self.base_url + "/chat/completions"
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    def provenance(self) -> dict[str, object]:
        """只记录可审计的模型和端点身份，不记录 API Key。"""

        return {
            "provider": "qwen-mt",
            "model": self.model,
            "base_url": self.base_url,
        }

    @staticmethod
    def _language_code(language: str) -> str:
        """把 PaperLocale 语言标签转为 Qwen-MT 接口使用的代码。"""

        aliases = {"zh-CN": "zh", "zh-TW": "zh_tw"}
        return aliases.get(language, language.split("-", 1)[0].lower())

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        """按官方单轮语义逐条翻译，并由调用方继续执行完整性门禁。"""

        if len(segments) != 1:
            raise ValueError("Qwen-MT Provider 每次必须且只能翻译一个片段")
        translations: list[Translation] = []
        for segment in segments:
            literal_spans = scientific_literal_spans(segment.source)
            from ..contracts import DOI_RE
            if (literal_spans == [(0, len(segment.source))]
                    or DOI_RE.fullmatch(segment.source.strip())):
                # 完整数学片段或纯 DOI 不包含待翻译正文，原样返回，仍由
                # 流水线验证全部门禁。fullmatch 防止把含 DOI 的正文整段透传。
                translations.append(Translation(segment.id, segment.source))
                continue
            # 专用翻译模型有时会把纯占位符视为无语义噪声并删除。先替换成可读的
            # ASCII 哨兵，响应返回后再逐一恢复；原始片段与最终译文仍由合同核对。
            # BabelDOC 有时把变量写成 ``{v2}HDI-P{v3}``。若只保护两侧
            # 占位符，Qwen 可能保留前者却省略变量和后者；因此优先把整个
            # “占位符+缩写+占位符”作为一个不可拆分对象，再处理剩余标记。
            annotated_abbreviation_re = re.compile(
                r"(?:\{v\d+\}[A-Z][A-Z0-9/-]+(?:\{v\d+\})?"
                r"|[A-Z][A-Z0-9/-]+\{v\d+\})"
            )
            formula_expression_re = re.compile(r"[A-Z][A-Z0-9/-]*\s+\{v\d+\}[.:]?\d+")
            formula_expressions = formula_expression_re.findall(segment.source)
            expression_placeholders = {
                placeholder
                for expression in formula_expressions
                for placeholder in FORMULA_RE.findall(expression)
            }
            protected_markup = (
                formula_expressions
                + annotated_abbreviation_re.findall(segment.source)
                + [
                    placeholder
                    for placeholder in FORMULA_RE.findall(segment.source)
                    if placeholder not in expression_placeholders
                ]
                + STYLE_RE.findall(segment.source)
            )
            domain = None if segment.id in context.reference_segment_ids else context.domain
            label = source_caption_label(segment.source) if segment.id in context.caption_segment_ids else None
            label_end = caption_body(segment.source)[1] if label else 0
            counts = protected_counts(segment.source, domain=domain, caption=label is not None)
            sentinels: dict[str, str] = {}
            # 与原文里的字面标记隔离；每次出现都使用独立标识，避免重复缩写
            # 被专用翻译模型合并后仍被误判为完整。只做原位置替换，禁止事后补词。
            prefix = "PLPROTECTED"
            while prefix in segment.source:
                prefix += "X"

            def shield(value: str) -> str:
                sentinel = f"[{prefix}{len(sentinels) + 1:04d}]"
                sentinels[sentinel] = value
                return f" {sentinel} "

            # URL 内部可以有公式占位符；在点/斜线之后的版面空格，仅当后方
            # 仍是带点/斜线的地址片段时一起保护。保留源字符串，不猜测或修复网址。
            # 先保护完整地址，再处理其余公式，避免嵌套哨兵或只保护域名前缀。
            url_pattern = re.compile(
                r"https?://(?:\{v\d+\}|[^\s)\]}>;,，。；：！？）】》\u3400-\u9fff{]+"
                r"|(?<=[./])\s+(?=[A-Za-z0-9_~%-]+[./])|\s+(?=/[A-Za-z0-9_~%.-]))+", re.IGNORECASE
            )
            # 在原文坐标中一次性收集保护区，合并重叠或直接相邻范围，而不是分多轮替换。
            # GLDAS-2 与数字2.0共享字符，必须合成GLDAS-2.0这一完整保护区；
            # URL内的编号/公式也同理，不能把后续轮次用于扫描已生成的哨兵。
            spans = [match.span() for pattern in (url_pattern,
                     re.compile(r"\[PLPROTECTED[A-Z]*\d+\]"),
                     re.compile(r"\d+(?:\.\{v\d+\})+"))
                     for match in pattern.finditer(segment.source)]
            spans.extend(literal_spans)
            for value in dict.fromkeys(protected_markup):
                spans.extend(match.span() for match in re.finditer(re.escape(value), segment.source))
            abbreviation_text = glossary_abbreviation_text(segment.source, domain)
            for pattern, text, values in ((ABBREVIATION_RE, abbreviation_text, counts["abbreviation"]),
                                          (NUMBER_RE, segment.source, counts["number"])):
                spans.extend(match.span() for match in pattern.finditer(text)
                             if match.group() in values)
            def protect_ranges(ranges) -> str:
                # 正常翻译和有界恢复共用同一原文坐标合并过程；坏候选被丢弃后
                # 才重建映射，绝不从模型返回的可疑ID推断物理量应插入的位置。
                sentinels.clear()
                merged: list[tuple[int, int]] = []
                for start, end in sorted(ranges):
                    if end <= label_end:
                        continue
                    start = max(start, label_end)
                    if merged and start <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                    else:
                        merged.append((start, end))
                # 专用模型只搬运标题的哨兵。恢复时使用由源标签确定的中文图号，
                # 避免将可翻译的 TABLE 当成普通科学缩写送入专用模型。
                pieces = [shield(label.chinese)] if label else []
                cursor = label_end
                for start, end in merged:
                    pieces.extend((segment.source[cursor:start], shield(segment.source[start:end])))
                    cursor = end
                pieces.append(segment.source[cursor:])
                return "".join(pieces)

            quantities = scientific_quantities(segment.source)
            quantity_ranges = [(q.start, q.end) for q in quantities]
            # 首轮允许完整物理量自然翻译，如10 km -> 10千米，由共享配对门禁
            # 判断等价；数字不能先被拆走，留下孤立单位让模型猜测。
            normal_ranges = [(a, b) for a, b in spans
                             if not any(a < d and b > c for c, d in quantity_ranges)]
            source_for_translation = protect_ranges(normal_ranges)

            # 固定标识符优先。在保护后的实际请求文本中重新匹配，确保发给
            # API 的 source 确实存在于输入（如复数、大小写和长短划线）。
            protected_terms: dict[str, str] = {}
            for category in ("url", "doi", "number", "abbreviation", "unit"):
                for value in counts[category]:
                    if value in source_for_translation:
                        protected_terms.setdefault(value, value)

            # Qwen-MT 不支持 system message；领域说明必须放在 translation_options。
            body = {
                "model": self.model,
                "messages": [{"role": "user", "content": source_for_translation}],
                "translation_options": {
                    "source_lang": self._language_code(context.source_language),
                    "target_lang": self._language_code(context.target_language),
                    # 领域说明来自当前 DomainPack，Provider 不再内置任何
                    # 学科、论文或目标语言特例。
                    **_translation_terms(source_for_translation, domain, context.domain.prompt,
                                         {**protected_terms, **{marker: marker for marker in sentinels}}),
                },
            }
            denominators = [q.denominator for q in quantities if q.denominator]
            unrecognized = [q.unknown_denominator for q in quantities if q.unknown_denominator]
            if denominators:
                # 完整统计分母可自然译为中文，限定条件必须和对应数字一起保留。
                body['translation_options']['domains'] += (
                    '\n完整翻译这些统计分母及限定语，保留它们对应的数值和单位：'
                    + json.dumps(denominators, ensure_ascii=False)
                )
            if unrecognized:
                body['translation_options']['domains'] += (
                    '\n以下统计分母保留原文，便于核对统计对象：'
                    + json.dumps(unrecognized, ensure_ascii=False)
                )
            if segment.id in context.anchor_text:
                # Qwen 看见的是本次请求的保护标记，说明必须使用同一映射，
                # 不能把磁盘 {vN} 直接当成模型输入中已有的标记。
                anchors = context.anchor_text[segment.id]
                meanings = {marker: anchors[value] for marker, value in sentinels.items() if value in anchors}
                body['translation_options']['domains'] += (
                    '\n以下保护标记在 PDF 中原样显示对应文字及括号。译文保留标记，'
                    '不要重复它们已含的文字/标点，代回原文后语句与括号须完整：' +
                    json.dumps(meanings, ensure_ascii=False))
                if segment.id in context.repair_feedback:
                    body['translation_options']['domains'] += '\n修正要求：' + str(context.repair_feedback[segment.id])
            target = self._request_translation(body)
            marker_pattern = r"\[" + prefix + r"\d{4,}\]"
            # 连同改写命名空间/空格的标记一起识别为异常，不模糊映射到合法ID。
            returned_marker_pattern = r"\[\s*PLPROTECTED[^\]\r\n]*\]"
            returned_markers = re.findall(returned_marker_pattern, target)
            # 未知或重复标记意味着整段候选不可用，不能猜测其对应原文。
            # 与缺标记共用下方唯一的原文间隙恢复路径，整份坏候选被丢弃；
            # 若分段请求本身又产生标记，仍立即失败，不递归重试。
            valid_markers = (set(returned_markers) == set(sentinels)
                             and all(target.count(marker) == 1 for marker in sentinels))
            restored_target = target
            if valid_markers:
                for marker, value in sentinels.items():
                    restored_target = restored_target.replace(marker, value)
            def restored_anchor_errors(candidate):
                # 通用合同只检查占位符本身；有原文锚点时还须代回其括号，
                # 避免把“1990)”外再加右括号的译文保存成合格断点。
                if segment.id not in context.anchor_text:
                    return []
                from ..source_layout import anchor_errors
                mapping = context.anchor_text[segment.id]
                unit = {"source": segment.source, "anchors": [
                    {"text": mapping[marker]} for marker in FORMULA_RE.findall(segment.source)
                ]}
                return anchor_errors(unit, candidate)
            # 标记完整也可能被模型粘到额外数字上，如 20[year] -> 202015。
            # 对还原后的整段运行同一门禁，不能仅凭标记个数就接受候选。
            needs_repair = not valid_markers or bool(
                validate_translation(segment.source, restored_target, domain, caption=label is not None)
                + restored_anchor_errors(restored_target)
            )
            if needs_repair:
                # 已实测专用模型会删去重复 SST 的某次标记。仅做一次确定性分段：
                # 标识符在原位置由本地保留，只让模型翻译相邻文本，不再让它复制
                # 标记，也不从失败译文猜测插入位置。各片段保持原序；最终整段仍
                # 经调用方数字/术语/公式门禁。此分支不递归、不切模型。
                # 恢复阶段把数值、范围、完整单位表达式作为不可拆的原文片段。
                # 裸单位也在原位保留，防止原先km所在的短间隙再次丢单位。
                recovery_ranges = spans + quantity_ranges + [
                    (a, b) for a, b, _ in standalone_units(segment.source, exclude_dotted_initials=True)
                ]
                # 括号跨越文字与固定锚点时，片段模型看不到另一半。将原文
                # 括号同样原位保留，避免各片段自行补齐而产生重复或缺失。
                recovery_ranges += [m.span() for m in re.finditer(r'[()（）\[\]［］]', segment.source)]
                source_for_translation = protect_ranges(recovery_ranges)
                parts = re.split("(" + marker_pattern + ")", source_for_translation)
                repaired = []
                for part in parts:
                    if part in sentinels:
                        repaired.append(sentinels[part])
                    elif re.search(r"[A-Za-z]{2,}", part):
                        fragment_body = {
                            **body, "messages": [{"role": "user", "content": part.strip()}],
                            # 分段输入已移除全部保护标记；整段的标记映射及修正反馈
                            # 不再适用，沿用它们会诱导模型凭空输出标记。仅保留领域
                            # 基础说明和本片段实际出现的术语，标记仍由本地原位恢复。
                            "translation_options": {
                                "source_lang": self._language_code(context.source_language),
                                "target_lang": self._language_code(context.target_language),
                                **_translation_terms(part, domain, context.domain.prompt,
                                                     {word: word for word in protected_terms if word in part}),
                            },
                        }
                        translated_part = self._request_translation(fragment_body)
                        if re.search(returned_marker_pattern, translated_part):
                            raise ValueError("Qwen-MT 分段译文包含意外保护标记")
                        fragment_errors = validate_translation(part, translated_part, domain)
                        if fragment_errors:
                            raise ValueError(f"Qwen-MT 分段译文未通过门禁：{fragment_errors}")
                        repaired.append(" " + translated_part.strip() + " ")
                    else:
                        repaired.append(part)
                target = "".join(repaired)
            else:
                target = restored_target
            # Qwen 常把指标名中的 ASCII 连字符排成不换行连字符；指标身份要求
            # ``HDI-P`` 等标记逐字保留，因此只在两侧都是 ASCII 字母或数字时还原。
            target = re.sub(
                r"(?<=[A-Za-z0-9])[\u2010\u2011](?=[A-Za-z0-9])",
                "-",
                target,
            )
            errors = restored_anchor_errors(target)
            if errors:
                raise ValueError('Qwen-MT 译文固定锚点校验失败：' + '; '.join(errors))
            translations.append(Translation(id=segment.id, target=target.strip()))
        return translations

    def _request_translation(self, body: dict) -> str:
        """发送一次官方单条翻译请求；网络错误策略与整段调用保持一致。"""

        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        rate_limit_retried = False
        for attempt in range(3):
            # Qwen-MT 默认60 RPM且可能按秒限速；整段和分段共用此实例节奏。
            delay = self._next_request_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_request_at = time.monotonic() + self.min_request_interval_seconds
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout_seconds
                ) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                try:
                    error = json.loads(detail).get("error", {})
                    code = error.get("code")
                    message = error.get("message", "")
                except (ValueError, AttributeError):
                    code = None
                    message = ""
                token_throttled = code == "Throttling.AllocationQuota" or (
                    code == "insufficient_quota" and isinstance(message, str)
                    and message.startswith("Allocated quota exceeded, please increase your quota limit."))
                if (exc.code == 429 and (code in {"limit_requests", "Throttling.RateQuota"} or token_throttled)
                        and not rate_limit_retried and attempt < 2):
                    # 百炼此特定 AllocationQuota 消息表示 TPS/TPM 限流。
                    # 不把其他 insufficient_quota（如套餐总额度）当可恢复限流。
                    # 不无限等待配额窗口；最多等待60秒并重试一次，仍失败交回断点。
                    retry_after = exc.headers.get("Retry-After", "60") if exc.headers else "60"
                    try:
                        wait_seconds = float(retry_after)
                    except ValueError:
                        wait_seconds = 60.0
                    if math.isfinite(wait_seconds) and 0 <= wait_seconds <= 60:
                        rate_limit_retried = True
                        print("Qwen-MT：请求或Token限流，等待后仅重试一次", flush=True)
                        time.sleep(max(1.0, wait_seconds))
                        continue
                raise QwenRequestError(
                    f"Qwen-MT 接口返回 HTTP {exc.code}：{detail[-2000:]}"
                ) from exc
            except (urllib.error.URLError, http.client.RemoteDisconnected) as exc:
                # 实际长文运行中观察到代理端口耗尽和远端临时断连；仅对这两类
                # 连接失败做两次短重试，HTTP 业务错误仍立即失败并保留原诊断。
                if attempt == 2:
                    reason = getattr(exc, "reason", str(exc))
                    raise RuntimeError(f"无法连接 Qwen-MT 接口：{reason}") from exc
                time.sleep(2)

        # 根据服务端实际输入+输出Token用量平滑后续请求，目标20,000 TPM。
        # 这是本进程的保守调度目标，不是账户额度承诺；其他进程共用配额
        # 仍可能触发上面的有界等待。未返回有效usage时不猜测Token数量。
        usage = payload.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
            self._next_request_at = max(self._next_request_at,
                                        time.monotonic() + tokens * 60 / 20000)
        try:
            target = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("Qwen-MT 响应缺少 choices[0].message.content") from exc
        if not isinstance(target, str):
            raise TypeError("Qwen-MT 返回的 message.content 不是字符串")
        return target
