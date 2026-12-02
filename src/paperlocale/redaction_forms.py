"""保留正文删除框之外的原生 PDF 插图及其坐标变换顺序。"""
from collections import Counter
import re

import pymupdf as fitz

from .vector_precision import _operations


def _form_calls(data, resources):
    """按实际绘制顺序读取 Form，而非按资源表顺序猜测对应关系。"""
    pdf = fitz.mupdf
    objects = pdf.pdf_dict_gets(resources, 'XObject')
    chain = ()
    stack = []
    for operands, operator, start, end, ctm in _operations(data):
        if operator == b'q':
            stack.append(chain)
        elif operator == b'Q':
            chain = stack.pop()
        elif operator == b'cm':
            chain += ((start, end),)
        elif operator == b'Do':
            name = str(operands[0])[1:]
            obj = pdf.pdf_dict_gets(objects, name)
            if pdf.pdf_to_name(pdf.pdf_dict_gets(obj, 'Subtype')) == 'Form':
                yield name, obj, ctm, chain, start, end


def _form_geometry(obj):
    pdf = fitz.mupdf
    return (fitz.Rect(pdf.pdf_dict_get_rect(obj, fitz.PDF_NAME('BBox'))),
            fitz.Matrix(pdf.pdf_dict_get_matrix(obj, fitz.PDF_NAME('Matrix'))))


def restore_untouched_forms(page, original_stream, original_resources, rectangles):
    """原生删除器已分离各次 Form 调用；只恢复能以原 BBox 证明无交集的实例。

    递归时使用 PDF 原坐标，将局部 BBox 经 Form Matrix、调用点 CTM 与父变换
    映射到页。父级仍有待删文字时只修其子图；共享源对象始终只读。
    """
    pdf = fitz.mupdf
    doc = page.parent
    rectangles = [fitz.Rect(rect) for rect in rectangles]

    def restore(source, target, source_res, target_res, parent, target_stream):
        before = list(_form_calls(source, source_res))
        after = list(_form_calls(target, target_res))
        if len(before) != len(after):
            return
        uses = Counter(item[0] for item in after)
        changes = []
        for old, new in zip(before, after):
            _, src_obj, src_ctm, src_chain, _, _ = old
            name, dst_obj, dst_ctm, dst_chain, start, end = new
            if uses[name] != 1:
                # 目标资源仍在不同位置复用时，不能以一个框替换其他实例。
                continue
            box, matrix = _form_geometry(src_obj)
            if not box.is_valid or box.is_empty or src_ctm != dst_ctm or (box, matrix) != _form_geometry(dst_obj):
                continue
            # 删除器可把三次 cm 合为一次。合并后的浮点值即便相等，在设备
            # 矩阵下依次相乘仍会造成亚像素位移。仅还原独立 q…Do Q 块内
            # 唯一的 cm；中间只允许设备灰色设定，不移动剪裁或其他绘制。
            if len(src_chain) > 1 and len(dst_chain) == 1:
                left, right = dst_chain[0]
                if (re.search(rb'(?:^|\s)q\s*$', target[max(0, left - 32):left])
                        and re.fullmatch(rb'\s*(?:[+\-.\d]+\s+[gG]\s*)*', target[right:start])
                        and re.match(rb'\s*Q\b', target[end:])):
                    changes.append((left, right, b'\n'.join(source[a:b] for a, b in src_chain)))
            transform = matrix * fitz.Matrix(src_ctm) * parent
            bounds = box * transform
            # 外扩千分之一点覆盖浮点舍入；贴边或重叠的文字仍由原删除器处理。
            bounds = fitz.Rect(bounds.x0 - .001, bounds.y0 - .001,
                               bounds.x1 + .001, bounds.y1 + .001)
            if not any(bounds.intersects(rect) for rect in rectangles):
                # 未声明私有资源时，源 Form 可能依赖父域的旧资源名，不能直接
                # 接到已重命名的资源域。继续保留原生分离结果及后续严格核验。
                if pdf.pdf_is_dict(pdf.pdf_dict_gets(src_obj, 'Resources')):
                    pdf.pdf_dict_puts(pdf.pdf_dict_gets(target_res, 'XObject'), name, src_obj)
                continue
            src_ref, dst_ref = pdf.pdf_to_num(src_obj), pdf.pdf_to_num(dst_obj)
            if src_ref == dst_ref:
                continue
            src_res = pdf.pdf_dict_gets(src_obj, 'Resources')
            dst_res = pdf.pdf_dict_gets(dst_obj, 'Resources')
            if (pdf.pdf_dict_len(pdf.pdf_dict_gets(src_res, 'XObject')) and
                    pdf.pdf_dict_len(pdf.pdf_dict_gets(dst_res, 'XObject'))):
                restore(doc.xref_stream(src_ref), doc.xref_stream(dst_ref), src_res, dst_res,
                        transform, dst_ref)
        if changes:
            for start, end, original in reversed(changes):
                target = target[:start] + b'\n' + original + b'\n' + target[end:]
            doc.update_stream(target_stream, target)

    native = page._pdf_page()
    contents = page.get_contents()
    if len(contents) == 1:
        restore(original_stream, page.read_contents(), original_resources,
                pdf.pdf_page_resources(native), fitz.Matrix(1, 1), contents[0])
