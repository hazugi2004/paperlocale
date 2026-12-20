"""为真实大图内容流提供局部、有限的解析预算，不改变PDF内容或全局配置。"""
from contextlib import contextmanager
from io import BytesIO

import pypdf
from pypdf.generic import ContentStream
from pypdf.generic import _data_structures as stream_syntax


# pypdf 6.21的默认200万token会拒绝正常的密集地图：真实66MB页需约1398万。
# 按该量测最多允许1600万，
# 未知的更大程序仍明确失败，不用无限预算换取表面完成。解压大小、数组、
# 字典、递归及其他原生资源上限全部保留；只调整当前内容流的语法工作量。
MAX_CONTENT_TOKENS = 16_000_000


@contextmanager
def content_parsing_budget(data: bytes):
    """按已解码字节量限制本次解析；正常/异常退出均恢复调用者配置。

    每个语法项至少占用一个输入字节；操作数及其内部对象可能各计一次，
    因此以2×字节量加1给出保守预算，并保留明确上限。它不是放宽科学
    内容、像素或字形校验，也不保证任意畸形/超大PDF可解析。
    pypdf>=6中较早版本没有此配置API，继续其原生解析行为。
    """
    apply = getattr(pypdf, 'apply_configuration', None)
    get = getattr(pypdf, 'get_configuration', None)
    if apply is None or get is None:
        yield
        return
    current = get()
    budget = max(current.stream_parsing_work_maximum_count,
                 min(2 * len(data) + 1, MAX_CONTENT_TOKENS))
    with apply(stream_parsing_work_maximum_count=budget):
        yield


def parsed_content_stream(stream, reader):
    """使用原生语法解析器，保留字符串/注释/内联图片语义，不正则切流。"""
    parsed = ContentStream(stream, reader)
    with content_parsing_budget(parsed.get_data()):
        # operations是惰性属性，必须在局部预算内真正解析；返回后只读
        # 已解析列表，不把放宽的配置泄漏到后续页面或并行任务。
        parsed.operations
    return parsed


def selected_content_operations(stream, reader, operators):
    """完整解析语法，只留调用者实际检查的操作，限制密集图形页的常驻内存。

    不按原始字节搜索关键词；字符串、注释、内联图数据均由原解析器消费。
    返回独立操作列表，包括空列表；不能在恢复默认预算后再触发惰性解析。
    """
    parsed = ContentStream(stream, reader)
    data = parsed.get_data()

    class Selected(list):
        def append(self, operation):
            if operation[1] in operators:
                super().append(operation)

    parsed._operations = Selected()
    with content_parsing_budget(data):
        parsed._parse_content_stream(BytesIO(data))
    return parsed._operations


# The positioned parser is adapted from pypdf 7.4.2, pypdf/generic/_data_structures.py.
# Copyright (c) 2006, Mathieu Fenniak
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# * Redistributions of source code must retain the above copyright notice,
# this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
# this list of conditions and the following disclaimer in the documentation
# and/or other materials provided with the distribution.
# * The name of the author may not be used to endorse or promote products
# derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.


def parse_positioned_content(parsed, stream):
    """解析操作数，同时使每次 append 对应真实的原始字节结束位置。"""
    simple_token = getattr(stream_syntax, '_CONTENT_STREAM_SIMPLE_TOKEN', None)
    if simple_token is None:
        parsed._parse_content_stream(stream)
        return

    # pypdf 7.3 起常见 token 仅推进内存游标，不会更新流的 tell()。
    # 复用其同一词法与对象解析规则，记录图形和文字操作的真实字节边界。
    from pypdf._utils import read_non_whitespace, read_until_regex
    from pypdf.errors import PdfReadError
    from pypdf.generic import FloatObject, NameObject, NumberObject, read_object
    from pypdf.generic._image_inline import read_inline_image
    from pypdf.generic._utils import StreamParsingBudget

    data = stream.getvalue()
    budget = StreamParsingBudget(
        remaining_budget=pypdf.get_configuration().stream_parsing_work_maximum_count,
    )
    position = 0
    operands = []
    while position < len(data):
        token = simple_token.match(data, position)
        if token is not None:
            parsed._check_limits(parsing_budget=budget, token_decrement=1)
            position = token.end()
            decimal, integer, name, operator = token.groups()
            if operator is not None:
                stream.seek(position)
                parsed._operations.append((operands, operator))
                operands = []
            elif decimal is not None:
                operands.append(float.__new__(FloatObject, decimal))
            elif integer is not None:
                operands.append(int.__new__(NumberObject, integer))
            else:
                operands.append(NameObject(name.decode()))
            continue

        stream.seek(position)
        first = read_non_whitespace(stream)
        if not first:
            break
        if first == b'%':
            while stream.read(1) not in (b'\r', b'\n', b''):
                pass
        else:
            stream.seek(-1, 1)
            if first.isalpha() or first in (b"'", b'"'):
                operator = read_until_regex(
                    stream=stream, regex=NameObject.delimiter_pattern,
                    length=parsed._OPERATOR_LENGTH_LIMIT,
                )
                parsed._check_limits(parsing_budget=budget, token_decrement=2 if operator == b'BI' else 1)
                if operator == b'BI':
                    if operands:
                        raise PdfReadError('Inline image operator BI must not be preceded by operands.')
                    image = read_inline_image(content_stream=parsed, stream=stream, parsing_budget=budget)
                    parsed._operations.append((image, b'INLINE IMAGE'))
                else:
                    parsed._operations.append((operands, operator))
                    operands = []
            else:
                parsed._check_limits(parsing_budget=budget, token_decrement=1)
                operands.append(read_object(stream, None, parsed.forced_encoding, parsing_budget=budget))
        position = stream.tell()
