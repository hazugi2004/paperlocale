"""已由源版面确认的图表题，其标签须完整翻译且保留原编号。"""
from __future__ import annotations

import re
from dataclasses import dataclass


_NUMBER = r'(?P<number>[A-Z]?\d+(?:\.\d+)*[A-Z]?|[IVXLCDM]+)(?![A-Z0-9_-])'
_SOURCE_LABEL = re.compile(
    r'^\s*(?:(?P<qualifier>Extended\s+Data|Supplementary)\s+)?'
    r'(?P<kind>F\s*I\s*G(?:\s*U\s*R\s*E)?\.?|T\s*A\s*B\s*L\s*E)\s*'
    + _NUMBER, re.IGNORECASE,
)
_CHINESE_PREFIX = r'^\s*(?P<qualifier>扩展(?:数据)?|补充(?:材料|数据)?)?\s*(?P<kind>[图表])\s*'
_TARGET_PREFIX = re.compile(_CHINESE_PREFIX)
_TARGET_LABEL = re.compile(_CHINESE_PREFIX + _NUMBER, re.IGNORECASE)
_AFTER_LABEL = re.compile(r'^[\s.。．：:|]+')


@dataclass(frozen=True)
class CaptionLabel:
    qualifier: str
    kind: str
    number: str

    @property
    def chinese(self) -> str:
        return f'{self.qualifier}{self.kind}{self.number}'


def _english_label(match: re.Match[str]) -> CaptionLabel:
    qualifier = match['qualifier'] or ''
    qualifier = {'extended data': '扩展数据', 'supplementary': '补充'}.get(' '.join(qualifier.lower().split()), '')
    return CaptionLabel(qualifier, '表' if match['kind'][0].upper() == 'T' else '图', match['number'])


def _chinese_qualifier(match: re.Match[str]) -> str:
    qualifier = match['qualifier'] or ''
    if qualifier.startswith('扩展'):
        return '扩展数据'
    if qualifier.startswith('补充'):
        return '补充'
    return ''


def _chinese_label(match: re.Match[str]) -> CaptionLabel:
    return CaptionLabel(_chinese_qualifier(match), match['kind'], match['number'])


def source_caption_label(text: str) -> CaptionLabel | None:
    """只解析标记本身，由调用方提供此段确属图表题的证据。"""
    match = _SOURCE_LABEL.match(text)
    return _english_label(match) if match else None


def caption_body(text: str, *, translated: bool = False) -> tuple[str, int]:
    """为科学词汇校验和保护范围提供标签后的正文和其原位置。"""
    match = (_TARGET_LABEL if translated else _SOURCE_LABEL).match(text)
    end = match.end() if match else 0
    return text[end:], end


def caption_label_errors(source: str, target: str) -> list[str]:
    expected = source_caption_label(source)
    if expected is None:
        return []
    translated = _TARGET_LABEL.match(target)
    if translated is None or _chinese_label(translated) != expected:
        return [f'caption_label 图表题应以「{expected.chinese}」开头，保留图表类型、修饰和编号。']
    suffix = _AFTER_LABEL.sub('', target[translated.end():])
    suffix = re.sub(r'^[（(]\s*', '', suffix)
    english = _SOURCE_LABEL.match(suffix)
    chinese = _TARGET_LABEL.match(suffix)
    if (english and _english_label(english) == expected) or (chinese and _chinese_label(chinese) == expected):
        # 原图表题正文也可能恰从英文交叉引用开始。仅拦标题自身的回显。
        following = _SOURCE_LABEL.match(_AFTER_LABEL.sub('', caption_body(source)[0]))
        if not following or _english_label(following) != expected:
            return [f'caption_label 中文标签「{expected.chinese}」后重复了同一标签。']
    return []


def project_cached_caption(source: str, target: str) -> str:
    """把已有缓存中的确切英文标签或相邻双写投影成单个中文标签。"""
    expected = source_caption_label(source)
    if expected is None:
        return target
    following = _SOURCE_LABEL.match(_AFTER_LABEL.sub('', caption_body(source)[0]))
    if following and _english_label(following) == expected:
        return target
    chinese = _TARGET_LABEL.match(target)
    prefix = chinese or _TARGET_PREFIX.match(target)
    if prefix:
        qualifier = _chinese_qualifier(prefix)
        if prefix['kind'] != expected.kind or qualifier not in ('', expected.qualifier):
            return target
        if chinese and _chinese_label(chinese) != expected:
            return target
        suffix = _AFTER_LABEL.sub('', target[prefix.end():])
    else:
        suffix = target
    english = _SOURCE_LABEL.match(suffix)
    if english and _english_label(english) == expected:
        return expected.chinese + suffix[english.end():]
    return target


def confirmed_caption_ids(units, *, source_language: str, target_language: str) -> frozenset[str]:
    """按 ID 共享译文时，任一次正文出现都会取消该 ID 的标题专用语义。"""
    if source_language.lower().split('-')[0] != 'en' or target_language.lower() not in {'zh', 'zh-cn'}:
        return frozenset()
    captions, others = set(), set()
    for unit in units:
        destination = captions if unit.get('caption') and source_caption_label(unit['source']) else others
        destination.add(unit['id'])
    return frozenset(captions - others)
