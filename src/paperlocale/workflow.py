"""PDF 翻译运行清单和单向状态机。

每个阶段都先检查前置状态，再执行唯一外部命令，成功后才原子更新清单。
网络、模型或版面引擎失败时，既有片段和译文仍可用于断点续跑。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pymupdf as fitz
from fontTools import subset as fonttools_subset
from fontTools.ttLib import TTFont

from . import __version__
from .contracts import read_jsonl, validate_translation_files
from .domains import DomainPack
from .passthrough import (
    confirm_passthrough_map,
    load_passthrough_map,
    passthrough_segment_ids,
)
from .pipeline import translate_segment_file
from .process_environment import local_helper_environment
from .providers import TranslationProvider
from .qa import _bound_preservation_report, inspect_pdf_pair
from .references import (
    REFERENCE_POLICIES,
    confirm_reference_review,
    load_reference_map,
    prepare_reference_review,
    preserve_reference_layout,
)
from .segment_safety import (
    load_segment_safety_summary,
    prepare_segment_safety_review,
)

STATES = (
    "initialized",
    "collected",
    "translated",
    "validated",
    "rendered",
    "qa_generated",
    "accepted",
)
SCHEMA_VERSION = 4
UNATTENDED_ACTOR = "paperlocale-unattended"
UNATTENDED_PASSTHROUGH_REASON = (
    "PaperLocale 确定性版面安全规则识别为不能独立翻译，无人值守模式原样保留"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(path: Path) -> str:
    """运行清单需要绑定确切源 PDF，因此此处哈希具有实际完整性用途。"""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_path(run_dir: Path) -> Path:
    return run_dir / "run_manifest.json"


def load_manifest(run_dir: Path) -> dict[str, object]:
    path = _manifest_path(run_dir)
    if not path.is_file():
        raise FileNotFoundError(f"运行清单不存在：{path}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("status") not in STATES:
        raise ValueError(f"运行清单状态非法：{manifest.get('status')!r}")
    return manifest


def save_manifest(run_dir: Path, manifest: dict[str, object]) -> None:
    """原子更新清单，避免进程中断留下半个 JSON。"""

    run_dir.mkdir(parents=True, exist_ok=True)
    manifest["updated_at"] = _utc_now()
    path = _manifest_path(run_dir)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def _verify_source_pdf(manifest: dict[str, object]) -> Path:
    """确认后续阶段仍在处理初始化时绑定的同一份源 PDF。"""

    source = Path(str(manifest["source_pdf"]))
    if not source.is_file():
        raise FileNotFoundError(f"源 PDF 不存在：{source}")
    actual = _sha256(source)
    expected = str(manifest["source_sha256"])
    if actual != expected:
        raise ValueError(
            "源 PDF 在运行初始化后发生变化；请恢复原文件或创建新的运行目录"
        )
    return source


def _verify_rendered_pdf(
    manifest: dict[str, object],
    *,
    bind_legacy: bool = False,
    expected_sha256: str | None = None,
) -> Path:
    """确认候选 PDF 与渲染阶段绑定的 SHA-256 一致。

    v0.1.0 的运行清单尚无 ``rendered_sha256``。它只允许在重新执行 QA 时
    绑定当前候选；已有旧 QA 不能直接 accept，必须重新生成报告。
    """

    rendered = manifest.get("rendered_pdf")
    expected = manifest.get("rendered_sha256")
    # 交互式审校还要核对用户实际看过的候选。即使另一版已重新通过 QA，也不能沿用这次确认。
    if expected_sha256 is not None and expected_sha256 != expected:
        raise ValueError("当前候选与复核者刚审阅的版本不同；请重新打开并核对候选 PDF")
    if not isinstance(rendered, str) or not Path(rendered).is_file():
        raise FileNotFoundError("运行清单中的 rendered_pdf 不存在")
    path = Path(rendered).resolve()
    actual = _sha256(path)
    if not isinstance(expected, str) or not expected:
        if not bind_legacy:
            raise ValueError("运行清单缺少译文 PDF 哈希；请重新执行 qa")
        manifest["rendered_sha256"] = actual
        manifest["schema_version"] = SCHEMA_VERSION
        return path
    if actual != expected:
        raise ValueError("译文 PDF 在 render 后发生变化；请重新执行 render 和 qa")
    return path


def export_run_pdf(
    run_dir: Path, *,
    require_qa: bool = True,
    expected_rendered_sha256: str | None = None,
    output_pdf: Path | None = None,
) -> Path:
    """将完整候选安全复制到用户指定位置，默认放在源 PDF 所在目录。

    运行目录里的 PDF 仍是 QA 和修复的唯一依据。目标若属于本运行的旧导出，
    可在重新 QA 后更新；未知文件一律拒绝覆盖，以免误删用户已有译文。
    """
    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    allowed = {"qa_generated", "accepted"} if require_qa else {"rendered", "qa_generated", "accepted"}
    if manifest["status"] not in allowed:
        raise ValueError("当前阶段不允许导出译文；默认要求完成机器 QA")
    source = _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest, expected_sha256=expected_rendered_sha256)
    # 只有 run --no-qa 明确调用时允许未检查候选，状态始终保持 rendered；
    # 普通导出和人工验收仍要求当前源文、译文与 QA 报告哈希完全一致。
    if require_qa:
        report = json.loads(Path(str(manifest["qa_report"])).read_text(encoding="utf-8"))
        if (report.get("errors") or report.get("translated_sha256") != manifest["rendered_sha256"]
                or report.get("source_sha256") != manifest["source_sha256"]):
            raise ValueError("机器 QA 与当前源文或译文不一致，不能导出")
    if output_pdf is not None:
        destination = output_pdf.expanduser().absolute()
    elif manifest.get("output_pdf"):
        destination = Path(str(manifest["output_pdf"]))
    else:
        destination = source.with_name(f"{source.stem}_translated_by_paperlocale.pdf")
    if destination.resolve() in {source.resolve(), rendered.resolve()}:
        raise ValueError("输出位置不能覆盖源 PDF 或运行目录中的候选 PDF")
    if destination.suffix.lower() != ".pdf":
        raise ValueError("输出文件必须使用 .pdf 扩展名")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise FileExistsError(f"目标是符号链接，拒绝覆盖：{destination}")
    existing_hash = None
    if destination.exists():
        existing_hash = _sha256(destination) if destination.is_file() else None
        if existing_hash != manifest["rendered_sha256"] and (
                manifest.get("exported_pdf") != str(destination)
                or manifest.get("exported_sha256") != existing_hash):
            raise FileExistsError(f"目标已有不同内容，拒绝覆盖：{destination}")
    if existing_hash != manifest["rendered_sha256"]:
        temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
        try:
            with rendered.open("rb") as source_handle, temporary.open("wb") as output_handle:
                shutil.copyfileobj(source_handle, output_handle)
                output_handle.flush()
                os.fsync(output_handle.fileno())
            if _sha256(temporary) != manifest["rendered_sha256"]:
                raise RuntimeError("译文复制后哈希不一致，未替换目标文件")
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    # 审校时允许改名解决目标冲突。只在安全导出成功后记录新位置，失败仍能使用原来的检查报告。
    if output_pdf is not None:
        manifest["output_pdf"] = str(destination)
    manifest.update(exported_pdf=str(destination), exported_sha256=manifest["rendered_sha256"])
    save_manifest(root, manifest)
    return destination


def _verify_domain_languages(
    manifest: dict[str, object],
    domain: DomainPack,
) -> None:
    """拒绝语言或已记录领域包不一致，避免续跑时静默更换术语合同。"""

    expected = (str(manifest["source_language"]), str(manifest["target_language"]))
    actual = (domain.source_language, domain.target_language)
    if actual != expected:
        raise ValueError(
            "领域包语言与运行不一致："
            f"run={expected[0]}->{expected[1]}, domain={actual[0]}->{actual[1]}"
        )
    recorded = manifest.get("domain_pack")
    if isinstance(recorded, dict):
        recorded_identity = (str(recorded.get("id")), str(recorded.get("version")))
        actual_identity = (domain.pack_id, domain.version)
        if actual_identity != recorded_identity:
            raise ValueError(
                "领域包与翻译记录不一致："
                f"run={recorded_identity[0]}@{recorded_identity[1]}, "
                f"domain={actual_identity[0]}@{actual_identity[1]}"
            )
        recorded_hash = recorded.get("content_sha256")
        if isinstance(recorded_hash, str) and recorded_hash != domain.content_sha256:
            raise ValueError(
                "领域包内容与翻译记录不一致："
                f"run={recorded_hash}, domain={domain.content_sha256}"
            )


def _domain_provenance(domain: DomainPack) -> dict[str, str]:
    """生成运行清单使用的领域包完整身份。"""

    return {
        "id": domain.pack_id,
        "version": domain.version,
        "content_sha256": domain.content_sha256,
    }


def prepare_reference_review_run(run_dir: Path) -> dict[str, object]:
    """为已收集运行生成全片段复核清单，不自动确认任何不确定片段。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] != "collected":
        raise ValueError(
            f"reference-review 只接受 collected，当前为 {manifest['status']}"
        )
    source = _verify_source_pdf(manifest)
    return prepare_reference_review(
        source_pdf=source,
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        output_dir=root,
    )


def confirm_reference_run(
    run_dir: Path,
    *,
    additional_segment_ids: list[str],
    confirmed_by: str,
    excluded_automatic_segment_ids: list[str] | tuple[str, ...] = (),
) -> dict[str, object]:
    """确认自动结果和用户补充 ID；已有断点译文后禁止改写映射。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] != "collected":
        raise ValueError(
            f"confirm-references 只接受 collected，当前为 {manifest['status']}"
        )
    translations = Path(str(manifest["translations_path"]))
    if translations.exists() and read_jsonl(translations):
        raise ValueError("已有断点译文，不能改变参考文献映射")
    source = _verify_source_pdf(manifest)
    return confirm_reference_review(
        source_pdf=source,
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        output_dir=root,
        additional_segment_ids=additional_segment_ids,
        confirmed_by=confirmed_by,
        excluded_automatic_segment_ids=excluded_automatic_segment_ids,
    )


def confirm_passthrough_run(
    run_dir: Path,
    *,
    segment_ids: list[str],
    reason: str,
    confirmed_by: str,
) -> dict[str, object]:
    """确认无需翻译的片段，并把映射哈希立即绑定到运行清单。

    部分批次失败后运行状态仍为 ``collected``，因此可以把失败但确实不应翻译的
    片段加入映射。若该片段已有与原文不同的合格译文，则拒绝改变其既有语义。
    """

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] != "collected":
        raise ValueError(
            f"confirm-passthrough 只接受 collected，当前为 {manifest['status']}"
        )
    _verify_source_pdf(manifest)
    segments_path = Path(str(manifest["segments_path"]))
    translations_path = Path(str(manifest["translations_path"]))
    translation_rows = (
        read_jsonl(translations_path) if translations_path.is_file() else []
    )
    existing_translations = {
        str(row.get("id", "")): row for row in translation_rows
    }
    if len(existing_translations) != len(translation_rows):
        raise ValueError("既有译文包含重复 ID，不能确认人工透传")
    for sid in set(segment_ids):
        row = existing_translations.get(sid)
        if row is not None and row.get("target") != row.get("source"):
            raise ValueError(f"片段已有非透传译文，不能改为人工透传：{sid}")
    reference_map_path = root / "reference_map.json"
    if not reference_map_path.is_file():
        raise ValueError("请先执行 confirm-references，再确认人工透传片段")
    reference_mapping = load_reference_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=segments_path,
        map_path=reference_map_path,
    )
    reference_ids = {
        str(segment_id)
        for segment_id in reference_mapping["reference_segment_ids"]
    }
    overlap = set(segment_ids) & reference_ids
    if overlap:
        raise ValueError(
            f"参考文献片段不能重复确认为人工透传：{sorted(overlap)}"
        )

    mapping = confirm_passthrough_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=segments_path,
        output_dir=root,
        segment_ids=segment_ids,
        reason=reason,
        confirmed_by=confirmed_by,
    )
    map_path = root / "passthrough_map.json"
    manifest["passthrough_map"] = str(map_path.resolve())
    manifest["passthrough_map_sha256"] = _sha256(map_path)
    manifest["passthrough_segment_count"] = len(passthrough_segment_ids(mapping))
    manifest["schema_version"] = SCHEMA_VERSION
    save_manifest(root, manifest)
    return mapping


def _load_reference_configuration(
    root: Path,
    manifest: dict[str, object],
    reference_policy: str,
) -> tuple[set[str], Path]:
    """读取人工确认映射；缺失时先生成复核文件，再明确停止。"""

    if reference_policy not in REFERENCE_POLICIES:
        raise ValueError(
            "reference_policy 必须是 " + ", ".join(REFERENCE_POLICIES)
        )
    recorded_policy = manifest.get("reference_policy")
    if isinstance(recorded_policy, str) and recorded_policy != reference_policy:
        raise ValueError(
            "参考文献策略与已有断点不一致："
            f"run={recorded_policy}, current={reference_policy}"
        )
    map_path = root / "reference_map.json"
    if not map_path.is_file():
        summary = prepare_reference_review_run(root)
        raise ValueError(
            "参考文献映射尚未人工确认；请检查 "
            f"{summary['review_jsonl']}，然后执行 paperlocale confirm-references"
        )
    mapping = load_reference_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        map_path=map_path,
    )
    selected = {str(segment_id) for segment_id in mapping["reference_segment_ids"]}
    return selected, map_path


def _prepare_unattended_configuration(
    root: Path,
    manifest: dict[str, object],
) -> dict[str, object]:
    """为无人值守运行生成确定性参考文献与片段安全映射。

    无人值守模式只接受现有算法已经给出的确定性结果：不猜测
    额外参考文献范围，也不把普通合同失败改为透传。生成的映射仍
    绑定源 PDF 和 ``segments.jsonl`` 哈希，因此断点续跑不会静默换文件。
    """

    if manifest["status"] != "collected":
        raise ValueError(
            f"无人值守准备只接受 collected，当前为 {manifest['status']}"
        )
    reference_map_path = root / "reference_map.json"
    if not reference_map_path.is_file():
        confirm_reference_run(
            root,
            additional_segment_ids=[],
            excluded_automatic_segment_ids=[],
            confirmed_by=UNATTENDED_ACTOR,
        )
        manifest = load_manifest(root)
    reference_mapping = load_reference_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        map_path=reference_map_path,
    )
    reference_ids = {
        str(segment_id)
        for segment_id in reference_mapping["reference_segment_ids"]
    }

    # 先生成现有的确定性安全清单，再只补齐尚未映射的 ID。
    # 这些片段是被版面引擎拆断的 ASCII 词或页面不可定位的短对象；
    # 让模型独立改写它们可能比原样保留更容易损坏 PDF 文本对象。
    summary = prepare_segment_safety_review(
        source_pdf=Path(str(manifest["source_pdf"])),
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        output_dir=root,
    )
    required_ids = [
        str(segment_id)
        for segment_id in summary["required_passthrough_segment_ids"]
        if str(segment_id) not in reference_ids
    ]
    passthrough_ids: set[str] = set()
    passthrough_map_path = root / "passthrough_map.json"
    if passthrough_map_path.is_file():
        passthrough_ids, _ = _load_passthrough_configuration(root, manifest)
    missing_ids = [
        segment_id
        for segment_id in required_ids
        if segment_id not in passthrough_ids
    ]
    if missing_ids:
        confirm_passthrough_run(
            root,
            segment_ids=missing_ids,
            reason=UNATTENDED_PASSTHROUGH_REASON,
            confirmed_by=UNATTENDED_ACTOR,
        )
        manifest = load_manifest(root)

    # 清单中明确记录自动模式及其实际采用的边界数量，
    # 后续不会把系统决定误报为人工复核。
    manifest["execution_mode"] = "unattended"
    manifest["unattended_reference_segment_count"] = len(reference_ids)
    manifest["unattended_passthrough_segment_count"] = len(required_ids)
    manifest["schema_version"] = SCHEMA_VERSION
    save_manifest(root, manifest)
    return manifest


def _load_passthrough_configuration(
    root: Path,
    manifest: dict[str, object],
) -> tuple[set[str], Path | None]:
    """读取可选人工透传映射，并拒绝绕过确认命令的字节改写。"""

    map_path = root / "passthrough_map.json"
    if not map_path.is_file():
        if (
            "passthrough_map" in manifest
            or "passthrough_map_sha256" in manifest
            or manifest.get("passthrough_segment_count") not in {None, 0}
        ):
            raise FileNotFoundError("运行清单已绑定透传映射，但映射文件不存在")
        return set(), None
    recorded_hash = manifest.get("passthrough_map_sha256")
    if not isinstance(recorded_hash, str):
        raise ValueError("透传映射未由 confirm-passthrough 绑定到运行清单")
    if _sha256(map_path) != recorded_hash:
        raise ValueError("透传映射在人工确认后发生变化")
    mapping = load_passthrough_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        map_path=map_path,
    )
    return passthrough_segment_ids(mapping), map_path


def _recorded_reference_configuration(
    manifest: dict[str, object],
) -> tuple[set[str], str]:
    """验证阶段读取翻译时绑定的映射；无字段表示 v0.2 旧运行。"""

    policy = manifest.get("reference_policy")
    if not isinstance(policy, str):
        return set(), "preserve"
    map_value = manifest.get("reference_map")
    if not isinstance(map_value, str):
        raise ValueError("运行清单缺少翻译时绑定的 reference_map")
    map_path = Path(map_value)
    expected_hash = manifest.get("reference_map_sha256")
    if not isinstance(expected_hash, str) or _sha256(map_path) != expected_hash:
        raise ValueError("参考文献映射在翻译后发生变化")
    mapping = load_reference_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        map_path=map_path,
    )
    return {str(segment_id) for segment_id in mapping["reference_segment_ids"]}, policy


def _recorded_passthrough_configuration(
    manifest: dict[str, object],
) -> set[str]:
    """验证阶段重新核对翻译时绑定的透传映射。"""

    map_value = manifest.get("passthrough_map")
    if not isinstance(map_value, str):
        if manifest.get("passthrough_segment_count") not in {None, 0}:
            raise ValueError("运行清单缺少翻译时绑定的 passthrough_map")
        return set()
    map_path = Path(map_value)
    expected_hash = manifest.get("passthrough_map_sha256")
    if not isinstance(expected_hash, str) or _sha256(map_path) != expected_hash:
        raise ValueError("透传映射在翻译后发生变化")
    mapping = load_passthrough_map(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        map_path=map_path,
    )
    return passthrough_segment_ids(mapping)


def _prepare_segment_safety_configuration(
    root: Path,
    manifest: dict[str, object],
    passthrough_ids: set[str],
    reference_ids: set[str],
) -> set[str]:
    """生成确定性安全清单，并阻止未确认的碎词或不可见短片段进入模型。"""

    summary = prepare_segment_safety_review(
        source_pdf=Path(str(manifest["source_pdf"])),
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        output_dir=root,
    )
    summary_path = root / "segment_safety_summary.json"
    manifest["segment_safety_summary"] = str(summary_path.resolve())
    manifest["segment_safety_summary_sha256"] = _sha256(summary_path)
    all_required = {
        str(sid) for sid in summary["required_passthrough_segment_ids"]
    }
    reference_exempt = all_required & reference_ids
    required = all_required - reference_ids
    manifest["segment_safety_required_count"] = len(required)
    manifest["segment_safety_reference_exempt_count"] = len(reference_exempt)
    manifest["schema_version"] = SCHEMA_VERSION
    save_manifest(root, manifest)
    missing = sorted(required - passthrough_ids)
    if missing:
        raise ValueError(
            "检测到不可安全独立翻译的片段；请检查 "
            f"{summary['review_jsonl']}，再用 confirm-passthrough 确认全部 ID："
            f"{missing}"
        )
    return required


def _recorded_segment_safety_configuration(
    manifest: dict[str, object],
    passthrough_ids: set[str],
    reference_ids: set[str],
) -> set[str]:
    """验证阶段核对翻译前生成的安全清单及其人工透传闭合关系。"""

    summary_value = manifest.get("segment_safety_summary")
    if not isinstance(summary_value, str):
        # v0.3.1 和早期 schema 4 运行没有安全清单，仍允许按原证据验证。
        return set()
    summary_path = Path(summary_value)
    expected_hash = manifest.get("segment_safety_summary_sha256")
    if not isinstance(expected_hash, str) or _sha256(summary_path) != expected_hash:
        raise ValueError("片段安全复核摘要在翻译后发生变化")
    summary = load_segment_safety_summary(
        source_sha256=str(manifest["source_sha256"]),
        segments_path=Path(str(manifest["segments_path"])),
        summary_path=summary_path,
    )
    required = {
        str(sid) for sid in summary["required_passthrough_segment_ids"]
    } - reference_ids
    missing = sorted(required - passthrough_ids)
    if missing:
        raise ValueError(f"片段安全复核所需透传映射不闭合：{missing}")
    return required


def _provider_resume_identity(provenance: dict[str, object]) -> dict[str, object]:
    """返回决定断点能否续跑的 Provider 配置身份。

    本机 CLI 的版本号用于审计执行环境。续跑沿用已锁定的 Provider、模型和档位。
    其余 Provider 继续用完整 provenance 核对断点身份。
    """

    identity = dict(provenance)
    if identity.get("provider") == "codex-local":
        identity.pop("codex_cli_version", None)
    elif identity.get("provider") == "antigravity-local":
        identity.pop("agy_cli_version", None)
    return identity


def _record_provider_version_transition(
    manifest: dict[str, object],
    *,
    recorded_provider: dict[str, object],
    current_provider: dict[str, object],
) -> None:
    """记录同一本机 Provider 配置在断点间的 CLI 版本变化。"""

    history_value = manifest.get("translation_provider_history")
    if history_value is None:
        history: list[dict[str, object]] = [
            {
                "observed_at": str(manifest.get("created_at", "")),
                "translation_count_before": 0,
                "provenance": dict(recorded_provider),
            }
        ]
    elif isinstance(history_value, list) and all(
        isinstance(entry, dict) for entry in history_value
    ):
        history = list(history_value)
    else:
        raise ValueError("translation_provider_history 字段非法")

    current_entry = {
        "observed_at": _utc_now(),
        "translation_count_before": int(manifest.get("translation_count", 0)),
        "provenance": dict(current_provider),
    }
    if not history or history[-1].get("provenance") != current_entry["provenance"]:
        history.append(current_entry)
    manifest["translation_provider_history"] = history


def _layout_provenance(executable: str) -> dict[str, str]:
    """读取实际 pdf2zh-next 命令版本和同环境 BabelDOC 包版本。"""

    completed: subprocess.CompletedProcess[str] | None = None
    for attempt in range(2):
        try:
            completed = subprocess.run(
                [executable, "--version"],
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=60,
                check=False,
                env=local_helper_environment(),
            )
            break
        except subprocess.TimeoutExpired as exc:
            # pdf2zh-next 干净安装后的首次启动可能超过 60 秒；被终止后第二次会复用
            # 已建立的本地缓存。只对这个已观察到的冷启动超时重试一次。
            if attempt == 1:
                raise RuntimeError("读取 pdf2zh-next 版本连续两次超时") from exc
    if completed is None:  # pragma: no cover - 循环只会成功赋值或抛出异常。
        raise RuntimeError("无法启动 pdf2zh-next 版本探测")
    combined = completed.stdout + "\n" + completed.stderr
    match = re.search(r"pdf2zh-next version:\s*([^\s]+)", combined)
    if completed.returncode != 0 or match is None:
        raise RuntimeError(
            f"无法读取 pdf2zh-next 版本，exit={completed.returncode}"
        )
    resolved_executable = shutil.which(executable) or str(
        Path(executable).expanduser().resolve()
    )
    # pdf2zh_next 由 pip 安装在兼容环境的 bin/Scripts 中。跟随入口符号链接，
    # 但不 resolve 解释器，否则 venv 的 python 会被误当作基础 Python。
    interpreter = _layout_python(resolved_executable)
    try:
        probe = subprocess.run(
            [str(interpreter), "-I", "-c",
             "from importlib.metadata import version; print(version('babeldoc'))"],
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=True,
            env=local_helper_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法从旧排版环境读取 BabelDOC 版本：{interpreter}") from exc
    return {
        "executable": resolved_executable,
        "pdf2zh_next_version": match.group(1),
        "babeldoc_version": probe.stdout.strip(),
    }


def initialize_run(
    *,
    source_pdf: Path,
    run_dir: Path,
    source_language: str,
    target_language: str,
    pages: str | None = None,
) -> dict[str, object]:
    """创建一次绑定源文件身份的运行；已有清单时拒绝覆盖。"""

    source = source_pdf.expanduser().resolve()
    root = run_dir.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"源 PDF 不存在：{source}")
    if _manifest_path(root).exists():
        raise FileExistsError(f"运行目录已有清单，请继续原运行或使用新目录：{root}")
    manifest: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        # 不同版本可以读取同一清单架构，但新运行必须留下
        # 实际创建它的 PaperLocale 版本，便于重现和故障定位。
        "paperlocale_version": __version__,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "status": "initialized",
        "source_pdf": str(source),
        "source_sha256": _sha256(source),
        "source_language": source_language,
        "target_language": target_language,
        "pages": pages,
        "segments_path": str(root / "segments.jsonl"),
        "translations_path": str(root / "translations.jsonl"),
        "collect_output_dir": str(root / "collect_output"),
        "render_output_dir": str(root / "render_output"),
        "qa_output_dir": str(root / "qa"),
        "rendered_pdf": None,
        "rendered_sha256": None,
    }
    save_manifest(root, manifest)
    return manifest


def _layout_python(executable: str) -> Path:
    resolved = shutil.which(executable) or executable
    return Path(resolved).resolve().with_name("python.exe" if os.name == "nt" else "python")


def _resolve_pdf2zh(executable: str | Path | None) -> str:
    if executable:
        return os.path.expanduser(executable)
    # macOS 安装器将旧引擎放在当前发布版本的独立 venv 中。即使用户 PATH
    # 上有其他 pdf2zh_next，App 仍能复现旧断点绑定的引擎版本。
    scripts = "Scripts" if os.name == "nt" else "bin"
    managed = shutil.which("pdf2zh_next", path=str(Path(sys.prefix) / "legacy-layout" / scripts))
    if managed:
        return managed
    # 直接执行 ``.venv/bin/python`` 不会自动把 ``.venv/bin`` 加入 PATH，
    # 但 pip 会把 pdf2zh_next 安装在该解释器旁边。检查这个确定位置可让
    # 已正确安装的隔离环境无需预先 activate，同时不跨环境猜测其他命令。
    sibling = Path(sys.executable).with_name("pdf2zh_next")
    if sibling.is_file():
        return str(sibling)
    resolved = shutil.which("pdf2zh_next")
    if resolved:
        return resolved
    raise FileNotFoundError(
        "未找到 pdf2zh_next；请在单独的虚拟环境安装 paperlocale[legacy-layout]，"
        "并通过 --pdf2zh-bin 指定该环境的 pdf2zh_next"
    )


def _bridge_command(*parts: str | Path) -> str:
    """用 shell 安全引用生成上游 ``--clitranslator-command`` 参数。"""

    return shlex.join([str(part) for part in parts])


def _common_layout_args(
    manifest: dict[str, object],
    *,
    pdf2zh_bin: str,
    output_dir: Path,
    bridge_command: str,
) -> list[str]:
    """收集和渲染共享同一版面参数，保证片段 ID 可以复现。"""

    command = [
        pdf2zh_bin,
        str(manifest["source_pdf"]),
        "--lang-in",
        str(manifest["source_language"]),
        "--lang-out",
        str(manifest["target_language"]),
        "--output",
        str(output_dir),
        "--qps",
        "1",
        "--pool-max-workers",
        "1",
        "--watermark-output-mode",
        "no_watermark",
        "--ignore-cache",
        "--no-dual",
        "--no-auto-extract-glossary",
        "--clitranslator",
        "--clitranslator-command",
        bridge_command,
        "--clitranslator-timeout",
        "180",
    ]
    if manifest.get("pages"):
        command.extend(["--pages", str(manifest["pages"])])
    return command


def _invoke(command: list[str], log_path: Path, timeout_seconds: int = 7200) -> None:
    """执行版面阶段并保存日志；非零退出时不更新运行状态。"""

    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"PaperLocale：开始 {log_path.stem}，阶段日志：{log_path}", file=sys.stderr, flush=True)
    completed = subprocess.run(
        command,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout_seconds,
        check=False,
        env=local_helper_environment(),
    )
    log_path.write_text(
        completed.stdout + "\n--- STDERR ---\n" + completed.stderr,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise RuntimeError(f"版面阶段失败，exit={completed.returncode}；详见 {log_path}")
    print(f"PaperLocale：{log_path.stem} 已完成", file=sys.stderr, flush=True)


def collect_run(run_dir: Path, pdf2zh_bin: str | Path | None = None) -> None:
    """让版面引擎遍历 PDF 并收集稳定片段，不做任何真实翻译。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] != "initialized":
        raise ValueError(f"collect 只接受 initialized，当前为 {manifest['status']}")
    _verify_source_pdf(manifest)
    segments = Path(str(manifest["segments_path"]))
    write_target = Path(str(manifest["collect_output_dir"]))
    write_target.mkdir(parents=True, exist_ok=True)
    bridge = _bridge_command(
        sys.executable,
        "-m",
        "paperlocale.layout_bridge",
        "collect",
        "--segments",
        segments,
    )
    layout_executable = _resolve_pdf2zh(pdf2zh_bin)
    layout_provenance = _layout_provenance(layout_executable)
    command = _common_layout_args(
        manifest,
        pdf2zh_bin=layout_executable,
        output_dir=write_target,
        bridge_command=bridge,
    )
    _invoke(command, root / "logs" / "collect.log")
    rows = read_jsonl(segments)
    if not rows:
        raise RuntimeError("版面引擎成功退出但未收集到任何片段")
    manifest["segment_count"] = len(rows)
    manifest["layout_engine"] = layout_provenance
    manifest["schema_version"] = SCHEMA_VERSION
    manifest["status"] = "collected"
    save_manifest(root, manifest)


def translate_run(
    *,
    run_dir: Path,
    provider: TranslationProvider,
    domain: DomainPack,
    max_segments: int = 200,
    max_characters: int = 30000,
    reference_policy: str = "preserve",
    unattended: bool = False,
    contract_repair: bool = True,
) -> tuple[int, int]:
    """翻译已收集片段，成功后把运行推进到 ``translated``。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"collected", "translated"}:
        raise ValueError(f"translate 不接受状态：{manifest['status']}")
    _verify_source_pdf(manifest)
    _verify_domain_languages(manifest, domain)
    if unattended and manifest["status"] == "collected":
        manifest = _prepare_unattended_configuration(root, manifest)
    reference_ids, reference_map_path = _load_reference_configuration(
        root,
        manifest,
        reference_policy,
    )
    passthrough_ids, passthrough_map_path = _load_passthrough_configuration(
        root,
        manifest,
    )
    overlap = reference_ids & passthrough_ids
    if overlap:
        raise ValueError(
            f"参考文献与透传映射不能包含相同片段：{sorted(overlap)}"
        )
    _prepare_segment_safety_configuration(
        root,
        manifest,
        passthrough_ids,
        reference_ids,
    )
    provider_provenance = provider.provenance()
    recorded_provider = manifest.get("translation_provider")
    if isinstance(recorded_provider, dict) and recorded_provider != provider_provenance:
        if _provider_resume_identity(recorded_provider) != _provider_resume_identity(
            provider_provenance
        ):
            raise ValueError(
                "Provider 配置与已有断点译文不一致："
                f"run={recorded_provider!r}, current={provider_provenance!r}"
            )
        _record_provider_version_transition(
            manifest,
            recorded_provider=recorded_provider,
            current_provider=provider_provenance,
        )
    # 在模型调用前绑定领域包和 Provider；即使本批只有部分译文通过，
    # 已原子保存的断点也不会变成来源不明的数据。
    manifest["domain_pack"] = _domain_provenance(domain)
    if not isinstance(recorded_provider, dict):
        manifest["translation_provider"] = provider_provenance
    manifest["contract_repair"] = contract_repair
    manifest["reference_policy"] = reference_policy
    manifest["reference_map"] = str(reference_map_path.resolve())
    manifest["reference_map_sha256"] = _sha256(reference_map_path)
    manifest["reference_segment_count"] = len(reference_ids)
    if passthrough_map_path is not None:
        manifest["passthrough_map"] = str(passthrough_map_path.resolve())
        manifest["passthrough_map_sha256"] = _sha256(passthrough_map_path)
    else:
        manifest.pop("passthrough_map", None)
        manifest.pop("passthrough_map_sha256", None)
    manifest["passthrough_segment_count"] = len(passthrough_ids)
    manifest["schema_version"] = SCHEMA_VERSION
    save_manifest(root, manifest)
    translations_path = Path(str(manifest["translations_path"]))
    rejected_path = translations_path.with_name("rejected_translations.jsonl")
    try:
        reused, translated = translate_segment_file(
            segments_path=Path(str(manifest["segments_path"])),
            translations_path=translations_path,
            provider=provider,
            domain=domain,
            max_segments=max_segments,
            max_characters=max_characters,
            reference_segment_ids=reference_ids,
            reference_policy=reference_policy,
            passthrough_segment_ids=passthrough_ids,
            contract_repair=contract_repair,
        )
    except Exception:
        # translate_segment_file 可能已经保存同批中通过门禁的译文；清单同步记录
        # 真实断点数量，但状态保持 collected，绝不把部分成功冒充为完成。
        manifest["translation_count"] = (
            len(read_jsonl(translations_path)) if translations_path.exists() else 0
        )
        if rejected_path.exists():
            manifest["rejected_translations"] = str(rejected_path.resolve())
        save_manifest(root, manifest)
        raise
    manifest["translation_count"] = reused + translated
    manifest.pop("rejected_translations", None)
    manifest["status"] = "translated"
    save_manifest(root, manifest)
    return reused, translated


def validate_run(run_dir: Path, domain: DomainPack) -> None:
    """重新全量验证断点译文，只有全部闭合才推进状态。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"translated", "validated"}:
        raise ValueError(f"validate 不接受状态：{manifest['status']}")
    _verify_source_pdf(manifest)
    _verify_domain_languages(manifest, domain)
    reference_ids, reference_policy = _recorded_reference_configuration(manifest)
    passthrough_ids = _recorded_passthrough_configuration(manifest)
    _recorded_segment_safety_configuration(
        manifest,
        passthrough_ids,
        reference_ids,
    )
    validate_translation_files(
        Path(str(manifest["segments_path"])),
        Path(str(manifest["translations_path"])),
        domain,
        reference_segment_ids=reference_ids,
        reference_policy=reference_policy,
        passthrough_segment_ids=passthrough_ids,
    )
    manifest["validated_count"] = len(read_jsonl(Path(str(manifest["translations_path"]))))
    manifest["status"] = "validated"
    save_manifest(root, manifest)


def render_run(run_dir: Path, pdf2zh_bin: str | Path | None = None) -> Path:
    """用已经验证的译文查表重建 PDF，并要求输出候选唯一。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"validated", "rendered"}:
        raise ValueError(f"render 不接受状态：{manifest['status']}")
    _verify_source_pdf(manifest)
    translations = Path(str(manifest["translations_path"]))
    output_dir = Path(str(manifest["render_output_dir"]))
    output_dir.mkdir(parents=True, exist_ok=True)
    bridge = _bridge_command(
        sys.executable,
        "-m",
        "paperlocale.layout_bridge",
        "lookup",
        "--translations",
        translations,
    )
    layout_executable = _resolve_pdf2zh(pdf2zh_bin)
    layout_provenance = _layout_provenance(layout_executable)
    recorded_layout = manifest.get("layout_engine")
    if isinstance(recorded_layout, dict):
        for field in ("pdf2zh_next_version", "babeldoc_version"):
            if recorded_layout.get(field) != layout_provenance[field]:
                raise ValueError(
                    f"collect 与 render 的版面引擎版本不一致：{field} "
                    f"run={recorded_layout.get(field)!r}, "
                    f"current={layout_provenance[field]!r}"
                )
    else:
        # 旧运行没有版面版本；重新 render 时从当前实际环境开始建立记录。
        manifest["layout_engine"] = layout_provenance
    command = _common_layout_args(
        manifest,
        pdf2zh_bin=layout_executable,
        output_dir=output_dir,
        bridge_command=bridge,
    )
    _invoke(command, root / "logs" / "render.log")
    candidates = sorted(output_dir.rglob("*.pdf"))
    if len(candidates) != 1:
        raise RuntimeError(f"渲染后应有且仅有一个 PDF，实际 {len(candidates)} 个")
    from tempfile import TemporaryDirectory
    from .font_geometry import remove_review_annotations

    candidate = candidates[0]
    # 只清理布局引擎生成的文件。保留其可点击链接和内容流，成功落盘
    # 后再替换并绑定最终摘要，源 PDF 始终只读。
    with TemporaryDirectory(dir=candidate.parent) as scratch:
        cleaned = Path(scratch) / candidate.name
        with fitz.open(candidate) as document:
            if remove_review_annotations(document):
                document.save(cleaned, garbage=1, deflate=True)
        if cleaned.is_file():
            cleaned.replace(candidate)
    manifest["rendered_pdf"] = str(candidate.resolve())
    manifest["rendered_sha256"] = _sha256(candidate)
    manifest["schema_version"] = SCHEMA_VERSION
    manifest["status"] = "rendered"
    manifest.pop("reference_layout_preserved", None)
    save_manifest(root, manifest)
    return candidate.resolve()


def restore_reference_layout(run_dir: Path, *, regions_file: Path | None = None) -> Path:
    """按 preserve 策略保留源书目版面，记录备份并使旧 QA/验收失效。

    首次排版及旧 rendered 断点都通过同一入口；已记录的恢复不重复执行。
    没有唯一书目区域时不猜测、不修改 PDF，仍交由完整 QA 与视觉复核。
    """

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated"}:
        raise ValueError("参考文献版面恢复只接受 rendered 或 qa_generated")
    source = _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest)
    if manifest.get("reference_policy", "preserve") != "preserve":
        return rendered
    regions = None
    review = None
    if regions_file is not None:
        review = json.loads(regions_file.read_text(encoding="utf-8"))
        if not isinstance(review, dict):
            raise ValueError("参考文献区域审核必须是JSON对象")
        if (review.get("source_sha256") != manifest["source_sha256"]
                or review.get("translated_sha256") != manifest["rendered_sha256"]):
            raise ValueError("参考文献区域审核不属于当前源文和译文")
        if not isinstance(review.get("reviewed_by"), str) or not review["reviewed_by"].strip():
            raise ValueError("参考文献区域审核缺少复核者")
        regions = review.get("regions")
        if not isinstance(regions, list) or not regions or any(not isinstance(r, dict) for r in regions):
            raise ValueError("参考文献审核必须包含非空区域列表")
    if manifest.get("reference_layout_preserved") and regions_file is None:
        return rendered
    candidate = root / ".reference-layout.tmp.pdf"
    try:
        regions = preserve_reference_layout(source, rendered, candidate, regions=regions)
        if not regions:
            return rendered
        before_hash = str(manifest["rendered_sha256"])
        after_hash = _sha256(candidate)
        backup_dir = root / "repair_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"reference-before-{before_hash[:16]}.pdf"
        shutil.copy2(rendered, backup)
        candidate.replace(rendered)
        try:
            manifest.setdefault("repair_history", []).append({
                "type": "reference-layout", "applied_at": _utc_now(),
                "description": f"PaperLocale {__version__} preserve 源参考文献版面",
                "before_sha256": before_hash, "after_sha256": after_hash,
                "backup_pdf": str(backup), "regions": regions, "region_review": review,
            })
            manifest["reference_layout_preserved"] = {"version": __version__, "regions": regions}
            manifest["rendered_sha256"] = after_hash
            manifest["status"] = "rendered"
            manifest.pop("qa_report", None)
            manifest.pop("accepted_by", None)
            save_manifest(root, manifest)
        except Exception:
            shutil.copy2(backup, candidate)
            candidate.replace(rendered)
            raise
    finally:
        candidate.unlink(missing_ok=True)
    return rendered


def qa_run(
    run_dir: Path,
    *,
    dpi: int = 144,
    pdftoppm_bin: str | Path | None = None,
    restore_vectors: bool = False,
) -> dict[str, object]:
    """生成机器 QA 与逐页对照图，并记录通过检查的导出状态。"""

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated"}:
        raise ValueError(f"qa 不接受状态：{manifest['status']}")
    _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest, bind_legacy=True)
    preservation = None
    if manifest.get('layout_mode') in {'paragraph', 'preserved'}:
        # 图片数量例外需要当前成功版面保护报告的共同证据。旧报告、缺文件
        # 或过期计划不能让 QA 放行；不给例外凭据，仍执行通常的缺图检查。
        try:
            plan = Path(str(manifest.get('layout_plan', '')))
            report_path = Path(str(manifest.get('preservation_report', '')))
            candidate = json.loads(report_path.read_text(encoding='utf-8'))
            if (plan.is_file() and _sha256(plan) == manifest.get('layout_plan_sha256')
                    and isinstance(candidate, dict)
                    and candidate.get('layout_plan_sha256') == manifest.get('layout_plan_sha256')):
                with fitz.open(rendered) as document:
                    page_count = len(document)
                if _bound_preservation_report(candidate, str(manifest['source_sha256']),
                                               str(manifest['rendered_sha256']), page_count):
                    preservation = candidate
        except (OSError, ValueError, TypeError):
            pass
    report = inspect_pdf_pair(
        source_pdf=Path(str(manifest["source_pdf"])),
        translated_pdf=rendered,
        output_dir=Path(str(manifest["qa_output_dir"])),
        dpi=dpi,
        pdftoppm_bin=pdftoppm_bin,
        canonical_source_geometry=manifest.get('layout_mode') == 'paragraph',
        preservation_report=preservation,
    )
    if report.get("source_sha256") != manifest["source_sha256"]:
        raise RuntimeError("源 PDF 在 QA 读取期间发生变化")
    if report.get("translated_sha256") != manifest["rendered_sha256"]:
        raise RuntimeError("译文 PDF 在 QA 读取期间发生变化")
    if report["errors"]:
        # 只在调用者明确选择恢复、且全部错误均为矢量数量减少时修复一次。
        # 不捕获任意 RuntimeError，不消费旧 QA，也不掩盖图片、页数等其他错误。
        vector_errors = [
            f"第{page['page']}页矢量绘图减少："
            f"source={page['source_vector_drawings']}, "
            f"translated={page['translated_vector_drawings']}"
            for page in report["pages"]
            if page["source_vector_drawings"] > page["translated_vector_drawings"]
        ]
        if restore_vectors and vector_errors and report["errors"] == vector_errors:
            restore_source_vectors(
                root,
                description=f"PaperLocale {__version__} 有界恢复：修复本次 QA 确认的缺失源矢量",
            )
            # 复用带备份和哈希绑定的既有修复入口；新 PDF 必须重新通过完整 QA。
            # 第二次不再允许自动修复，避免恢复失败时循环重放路径。
            return qa_run(root, dpi=dpi, pdftoppm_bin=pdftoppm_bin)
        raise RuntimeError(f"PDF 机器 QA 失败：{report['errors']}")
    manifest["qa_report"] = str(Path(str(manifest["qa_output_dir"])) / "qa_report.json")
    manifest["schema_version"] = SCHEMA_VERSION
    manifest["status"] = "qa_generated"
    save_manifest(root, manifest)
    return report


def _verify_vector_repair(before: Path, candidate: Path) -> list[dict[str, int]]:
    """确认候选只增加矢量绘图，保留页框、文字位置、图片及既有路径。"""

    before_document = fitz.open(before)
    candidate_document = fitz.open(candidate)
    changes: list[dict[str, int]] = []
    try:
        if before_document.page_count != candidate_document.page_count:
            raise ValueError("矢量修复候选改变了 PDF 页数")
        for index in range(before_document.page_count):
            before_page = before_document[index]
            candidate_page = candidate_document[index]
            if any(
                abs(left - right) > 0.1
                for left, right in zip(before_page.rect, candidate_page.rect)
            ):
                raise ValueError(f"矢量修复候选改变了第{index + 1}页尺寸")
            if before_page.get_text() != candidate_page.get_text():
                raise ValueError(f"矢量修复候选改变了第{index + 1}页文字")
            if before_page.get_text("words") != candidate_page.get_text("words"):
                raise ValueError(f"矢量修复候选改变了第{index + 1}页文字位置")
            if before_page.rotation != candidate_page.rotation or before_page.cropbox != candidate_page.cropbox:
                raise ValueError(f"矢量修复候选改变了第{index + 1}页旋转或裁切")
            if len(before_page.get_images(full=True)) != len(
                candidate_page.get_images(full=True)
            ):
                raise ValueError(f"矢量修复候选改变了第{index + 1}页图片数量")
            def image_identity(page: fitz.Page) -> Counter:
                return Counter((item["digest"], tuple(round(v, 2) for v in item["bbox"]))
                               for item in page.get_image_info(hashes=True))
            if image_identity(before_page) != image_identity(candidate_page):
                raise ValueError(f"矢量修复候选改变了第{index + 1}页图片内容或位置")
            before_count = len(before_page.get_drawings())
            candidate_count = len(candidate_page.get_drawings())
            # 数量增加不能证明原图未被替换；路径、样式和重复次数都必须保留。
            if Counter(_vector_drawing_key(d) for d in before_page.get_drawings()) - Counter(
                _vector_drawing_key(d) for d in candidate_page.get_drawings()
            ):
                raise ValueError(f"矢量修复候选改变了第{index + 1}页已有路径")
            if candidate_count < before_count:
                raise ValueError(f"矢量修复候选减少了第{index + 1}页矢量绘图")
            if candidate_count > before_count:
                changes.append(
                    {
                        "page": index + 1,
                        "before": before_count,
                        "after": candidate_count,
                    }
                )
    finally:
        candidate_document.close()
        before_document.close()
    if not changes:
        raise ValueError("矢量修复候选没有增加任何矢量绘图")
    return changes


def _vector_drawing_key(drawing: dict[str, object]) -> tuple[object, ...]:
    """路径及绘制样式共同定义身份，避免同边界的表框、斜线或填充相互冒充。

    忽略内容流序号等序列化身份；坐标与颜色保留两位小数以容纳 PDF 重写舍入。
    不把透明度 0 当成缺省值，否则不可见路径会被错误画成不透明对象。
    """

    def normalized(value: object) -> object:
        if isinstance(value, (int, float)):
            return round(float(value), 2)
        if isinstance(value, (list, tuple, fitz.Point, fitz.Rect, fitz.Quad)):
            return tuple(normalized(item) for item in value)
        return value

    # MuPDF 重写填充路径时会删除四点完全重合的零长度贝塞尔段。
    # 该段没有填充面积；若按指令数量误判丢失，会把整个置信带再次叠画。
    # 仅规范化纯填充路径中的这种精确退化段。描边路径可能有可见端帽，
    # 以及任一点不同的曲线，都必须保留并参与身份核对。
    items = drawing.get('items')
    if drawing.get('type') == 'f' and items is not None:
        # 纯填充会隐式闭合所有子路径。删除孤立移动点后，MuPDF 可能把
        # closePath 从 False 变为 None；描边及填充加描边仍须比较闭合状态。
        drawing = {**drawing, 'closePath': None}
        items = [item for item in items if not (
            item[0] == 'c' and len(item) == 5 and all(p == item[1] for p in item[2:]))]
    return tuple(normalized(items if key == 'items' else drawing.get(key)) for key in (
        "items", "type", "color", "fill", "width", "lineCap", "lineJoin",
        "dashes", "even_odd", "closePath", "fill_opacity", "stroke_opacity",
    ))


def _page_content_drawings(page: fitz.Page) -> list[dict[str, object]]:
    """提取页面内容自身的路径，注释外观由原注释对象负责。"""
    drawings = page.get_drawings()
    if not drawings or not page.annot_xrefs():
        return drawings

    # get_drawings 的 seqno 对应绘制日志的下标。MuPDF 先绘制页面内容，再
    # 绘制注释和表单组件；用同一页的纯内容日志取得分界，保留原路径和样式。
    mupdf = fitz.mupdf
    operations = []
    device = fitz.JM_new_bbox_device(operations, False)
    mupdf.fz_run_page_contents(page.this, device, mupdf.FzMatrix(), mupdf.FzCookie())
    mupdf.fz_close_device(device)
    return [drawing for drawing in drawings if drawing['seqno'] < len(operations)]


def _missing_source_vector_drawings(
    source_page: fitz.Page,
    translated_page: fitz.Page,
) -> list[dict[str, object]]:
    """按路径、样式和重复次数返回译文页中缺失的源矢量绘图。"""

    translated_counts: dict[tuple[object, ...], int] = {}
    for drawing in _page_content_drawings(translated_page):
        key = _vector_drawing_key(drawing)
        translated_counts[key] = translated_counts.get(key, 0) + 1

    missing: list[dict[str, object]] = []
    for drawing in _page_content_drawings(source_page):
        key = _vector_drawing_key(drawing)
        if translated_counts.get(key, 0):
            translated_counts[key] -= 1
        else:
            missing.append(drawing)
    return missing


def _replay_vector_drawing(
    page: fitz.Page,
    drawing: dict[str, object],
) -> None:
    """用 PyMuPDF 原生路径操作重放一个源矢量对象。"""

    shape = page.new_shape()
    for item in drawing["items"]:
        operator = item[0]
        if operator == "l":
            shape.draw_line(item[1], item[2])
        elif operator == "c":
            shape.draw_bezier(item[1], item[2], item[3], item[4])
        elif operator == "re":
            shape.draw_rect(item[1])
        elif operator == "qu":
            shape.draw_quad(item[1])
        else:
            raise ValueError(f"源 PDF 包含不支持的矢量操作：{operator!r}")

    line_cap_value = drawing.get("lineCap")
    if isinstance(line_cap_value, (tuple, list)):
        line_cap = max(int(value) for value in line_cap_value)
    elif line_cap_value is None:
        line_cap = 0
    else:
        line_cap = int(line_cap_value)
    line_join_value = drawing.get("lineJoin")
    width_value = drawing.get("width")
    shape.finish(
        width=float(width_value) if width_value is not None else 1.0,
        color=drawing.get("color"),
        fill=drawing.get("fill"),
        lineCap=line_cap,
        lineJoin=int(line_join_value) if line_join_value is not None else 0,
        dashes=drawing.get("dashes"),
        even_odd=bool(drawing.get("even_odd", False)),
        closePath=bool(drawing.get("closePath", False)),
        fill_opacity=float(drawing["fill_opacity"]) if drawing.get("fill_opacity") is not None else 1.0,
        stroke_opacity=float(drawing["stroke_opacity"]) if drawing.get("stroke_opacity") is not None else 1.0,
    )
    shape.commit(overlay=True)


def restore_source_vectors(
    run_dir: Path,
    *,
    description: str,
) -> Path:
    """只重放译文 PDF 中按路径及样式身份缺失的源矢量路径。

    候选先写入独立临时 PDF，再复用 ``apply_vector_repair`` 的文字、
    页面、图片和矢量增量验证与原子替换，不直接改写已绑定产物。
    """

    if not description.strip():
        raise ValueError("description 不能为空")
    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated", "accepted"}:
        raise ValueError(
            "restore-source-vectors 只接受 rendered、qa_generated 或 accepted，"
            f"当前为 {manifest['status']}"
        )
    source = _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest)
    qa_report_path = root / "qa" / "qa_report.json"
    if not qa_report_path.is_file():
        raise FileNotFoundError("缺少机器 QA 报告；请先执行 paperlocale qa")
    qa_report = json.loads(qa_report_path.read_text(encoding="utf-8"))
    # 矢量恢复只能消费与当前源文件、当前译文候选同时绑定的 QA 结论。
    # 仅凭路径或旧报告中的页号不足以证明它仍属于这一次 PDF 状态。
    if qa_report.get("source_sha256") != manifest["source_sha256"]:
        raise ValueError("机器 QA 报告不属于当前源 PDF")
    if qa_report.get("translated_sha256") != manifest["rendered_sha256"]:
        raise ValueError("机器 QA 报告不属于当前译文 PDF")
    qa_pages = qa_report.get("pages")
    if not isinstance(qa_pages, list):
        raise ValueError("机器 QA 报告缺少 pages")
    # QA 中 source > translated 的页集合是本次修复的唯一允许列表；即使逐对象
    # 比较在其他页面发现细小边界差异，也不得越过机器 QA 的页级门禁进行重放。
    vector_loss_pages = {
        int(page["page"])
        for page in qa_pages
        if isinstance(page, dict)
        and isinstance(page.get("page"), int)
        and isinstance(page.get("source_vector_drawings"), int)
        and isinstance(page.get("translated_vector_drawings"), int)
        and page["source_vector_drawings"] > page["translated_vector_drawings"]
    }
    if not vector_loss_pages:
        raise ValueError("机器 QA 没有报告矢量绘图减少页")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = root / f".source-vector-repair-{timestamp}.pdf"
    source_document = fitz.open(source)
    translated_document = fitz.open(rendered)
    restored_pages: list[dict[str, object]] = []
    try:
        if source_document.page_count != translated_document.page_count:
            raise ValueError("源 PDF 与译文 PDF 页数不一致")
        for page_index in range(source_document.page_count):
            if page_index + 1 not in vector_loss_pages:
                continue
            source_page = source_document[page_index]
            translated_page = translated_document[page_index]
            missing = _missing_source_vector_drawings(source_page, translated_page)
            if not missing:
                continue
            for drawing in missing:
                _replay_vector_drawing(translated_page, drawing)
            restored_pages.append(
                {
                    "page": page_index + 1,
                    "restored_count": len(missing),
                    "bboxes": [
                        [round(float(value), 3) for value in drawing["rect"]]
                        for drawing in missing
                    ],
                }
            )
        if not restored_pages:
            raise ValueError("译文 PDF 没有按精确边界缺失的源矢量对象")
        translated_document.save(candidate, garbage=4, deflate=True)
    finally:
        translated_document.close()
        source_document.close()

    try:
        repaired = apply_vector_repair(
            root,
            repaired_pdf=candidate,
            description=description,
        )
        repaired_manifest = load_manifest(root)
        history = repaired_manifest.get("repair_history")
        if not isinstance(history, list) or not history:
            raise RuntimeError("源矢量修复后缺少 repair_history")
        last_entry = history[-1]
        if not isinstance(last_entry, dict):
            raise RuntimeError("repair_history 最后一项格式非法")
        last_entry["source_vector_restoration"] = restored_pages
        save_manifest(root, repaired_manifest)
        return repaired
    finally:
        candidate.unlink(missing_ok=True)


def rollback_last_repair(
    run_dir: Path,
    *,
    reason: str,
) -> Path:
    """按 repair_history 哈希绑定备份回滚最后一次 PDF 修复。"""

    if not reason.strip():
        raise ValueError("reason 不能为空")
    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated", "accepted"}:
        raise ValueError(
            "rollback-last-repair 只接受 rendered、qa_generated 或 accepted，"
            f"当前为 {manifest['status']}"
        )
    _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest)
    history = manifest.get("repair_history")
    if not isinstance(history, list) or not history:
        raise ValueError("当前运行没有可回滚的 repair_history")
    # repair_history 是按 before -> after 串联的修复链。回滚只能从链尾开始，
    # 否则会跳过后续修复，使当前 PDF 与审计历史失去一一对应关系。
    last_entry = history[-1]
    if not isinstance(last_entry, dict):
        raise ValueError("repair_history 最后一项格式非法")
    before_hash = last_entry.get("before_sha256")
    after_hash = last_entry.get("after_sha256")
    backup_value = last_entry.get("backup_pdf")
    if not all(
        isinstance(value, str) and value
        for value in (before_hash, after_hash, backup_value)
    ):
        raise ValueError("repair_history 最后一项缺少回滚身份")
    if manifest["rendered_sha256"] != after_hash:
        raise ValueError("当前译文 PDF 已不是最后一次修复的产物")
    backup = Path(backup_value).expanduser().resolve()
    if not backup.is_file() or _sha256(backup) != before_hash:
        raise ValueError("最后一次修复的备份不存在或哈希不一致")

    current_snapshot = root / f".rollback-current-{after_hash[:12]}.pdf"
    shutil.copy2(rendered, current_snapshot)
    temporary = rendered.with_name(rendered.name + ".rollback.tmp")
    try:
        # 备份先复制到目标 PDF 同目录，再用原子替换恢复；复制、替换、清单更新
        # 共用同一恢复边界，任一步失败都把 PDF 还原为调用前的 after 版本。
        shutil.copy2(backup, temporary)
        temporary.replace(rendered)
        if _sha256(rendered) != before_hash:
            raise RuntimeError("回滚后 PDF 哈希与备份不一致")
        rolled_back = dict(last_entry)
        rolled_back["rolled_back_at"] = _utc_now()
        rolled_back["rollback_reason"] = reason.strip()
        rollback_history = manifest.setdefault("repair_rollback_history", [])
        if not isinstance(rollback_history, list):
            raise ValueError("repair_rollback_history 字段非法")
        rollback_history.append(rolled_back)
        history.pop()
        if last_entry.get("type") == "reference-layout":
            manifest.pop("reference_layout_preserved", None)
        manifest["rendered_sha256"] = before_hash
        manifest["status"] = "rendered"
        manifest["schema_version"] = SCHEMA_VERSION
        # QA 与人工 accept 都绑定回滚前的 after 哈希，因此只解除清单中的当前
        # 绑定；历史 QA 文件和逐页对照图仍保留在磁盘，供后续审计而不冒充现状。
        manifest.pop("qa_report", None)
        manifest.pop("accepted_by", None)
        save_manifest(root, manifest)
        return rendered
    except Exception:
        restore = rendered.with_name(rendered.name + ".rollback-restore.tmp")
        shutil.copy2(current_snapshot, restore)
        restore.replace(rendered)
        raise
    finally:
        temporary.unlink(missing_ok=True)
        current_snapshot.unlink(missing_ok=True)


def apply_vector_repair(
    run_dir: Path,
    *,
    repaired_pdf: Path,
    description: str,
) -> Path:
    """受控导入矢量修复候选，并在清单留下可回滚、可审计历史。"""

    if not description.strip():
        raise ValueError("description 不能为空")
    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated", "accepted"}:
        raise ValueError(
            "apply-vector-repair 只接受 rendered、qa_generated 或 accepted，"
            f"当前为 {manifest['status']}"
        )
    _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest)
    candidate = repaired_pdf.expanduser().resolve()
    if not candidate.is_file():
        raise FileNotFoundError(f"矢量修复候选不存在：{candidate}")
    if candidate == rendered:
        raise ValueError("矢量修复候选必须是独立文件，不能原地覆盖已绑定 PDF")

    vector_changes = _verify_vector_repair(rendered, candidate)
    before_hash = str(manifest["rendered_sha256"])
    after_hash = _sha256(candidate)
    if after_hash == before_hash:
        raise ValueError("矢量修复候选与当前 PDF 字节完全相同")
    history = manifest.setdefault("repair_history", [])
    if not isinstance(history, list):
        raise ValueError("运行清单 repair_history 字段非法")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = root / "repair_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{timestamp}-before-{before_hash[:12]}.pdf"
    shutil.copy2(rendered, backup)

    temporary = rendered.with_name(rendered.name + ".repair.tmp")
    shutil.copy2(candidate, temporary)
    temporary.replace(rendered)
    try:
        if _sha256(rendered) != after_hash:
            raise RuntimeError("矢量修复候选复制后哈希不一致")
        history.append(
            {
                "applied_at": _utc_now(),
                "type": "vector",
                "description": description.strip(),
                "candidate_pdf": str(candidate),
                "backup_pdf": str(backup.resolve()),
                "before_sha256": before_hash,
                "after_sha256": after_hash,
                "vector_changes": vector_changes,
            }
        )
        manifest["rendered_sha256"] = after_hash
        manifest["status"] = "rendered"
        manifest["schema_version"] = SCHEMA_VERSION
        manifest.pop("qa_report", None)
        manifest.pop("accepted_by", None)
        save_manifest(root, manifest)
    except Exception:
        # PDF 与清单必须共同成功；清单写入失败时用已生成的备份恢复旧候选。
        restore = rendered.with_name(rendered.name + ".restore.tmp")
        shutil.copy2(backup, restore)
        restore.replace(rendered)
        raise
    return rendered


def _normalized_pdf_text(value: str) -> str:
    """忽略 PDF 抽取产生的换行差异，但不改写实际文字内容。"""

    # 中文连续排版在 PDF 抽取时会按视觉行插入空白；它不是译文中的词间空格。
    # 只合并紧邻汉字或中文标点的排版空白（包括 H 与右括号之间的换行），
    # 英文词和数字之间的分隔仍须保持一致。
    cjk = r"\u3400-\u9fff，。；：！？、（）“”《》"
    value = re.sub(rf"(?<=[{cjk}])\s+|\s+(?=[{cjk}])", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _outside_word_signature(
    page: fitz.Page,
    rectangle: fitz.Rect,
) -> list[tuple[object, ...]]:
    """记录修复矩形外文字及坐标，确保文字删除没有波及相邻正文。"""

    words: list[tuple[object, ...]] = []
    for word in page.get_text("words"):
        word_rectangle = fitz.Rect(word[:4])
        if word_rectangle.intersects(rectangle):
            continue
        words.append(
            (
                *(round(float(value), 2) for value in word[:4]),
                str(word[4]),
            )
        )
    return sorted(words)


def _subset_repair_font(
    font_file: Path,
    replacement: str,
    *,
    font_data: bytes | None = None,
) -> tuple[bytes, dict[str, object]]:
    """只为本次替换文字建立字体子集，不改写 PDF 中已有字体程序。"""

    original_font = (fitz.Font(fontbuffer=font_data) if font_data is not None
                     else fitz.Font(fontfile=str(font_file)))
    missing = sorted(
        {
            character
            for character in replacement
            if not character.isspace()
            and original_font.has_glyph(ord(character)) == 0
        }
    )
    if missing:
        preview = "".join(missing[:12])
        raise ValueError(f"font-file 缺少 replacement 所需字形：{preview!r}")

    original_bytes = bytes(original_font.buffer)
    try:
        font = TTFont(
            BytesIO(font_data) if font_data is not None else str(font_file),
            fontNumber=0,
            recalcTimestamp=False,
        )
    except Exception as error:
        raise ValueError(f"font-file 无法由 FontTools 读取：{font_file}") from error
    try:
        options = fonttools_subset.Options()
        # 保留字体声明的全部排版特性，避免阿拉伯文等复杂文字在修复后失去字形替换。
        options.layout_features = ["*"]
        subsetter = fonttools_subset.Subsetter(options=options)
        subsetter.populate(text=replacement)
        subsetter.subset(font)
        output = BytesIO()
        font.save(output, reorderTables=True)
        subset_bytes = output.getvalue()
    except Exception as error:
        raise ValueError(f"font-file 无法为 replacement 生成子集：{font_file}") from error
    finally:
        font.close()

    if len(subset_bytes) >= len(original_bytes):
        raise RuntimeError(
            "字体子集没有减小嵌入程序；拒绝生成可能异常膨胀的修复 PDF"
        )
    subset_font = fitz.Font(fontbuffer=subset_bytes)
    subset_missing = sorted(
        {
            character
            for character in replacement
            if not character.isspace()
            and subset_font.has_glyph(ord(character)) == 0
        }
    )
    if subset_missing:
        preview = "".join(subset_missing[:12])
        raise RuntimeError(f"生成的字体子集缺少 replacement 字形：{preview!r}")

    font_sha256 = _sha256(font_file)
    subset_sha256 = hashlib.sha256(subset_bytes).hexdigest()
    return subset_bytes, {
        "font_file": str(font_file),
        "font_file_sha256": font_sha256,
        **({"font_program_sha256_before_subset": hashlib.sha256(original_bytes).hexdigest()}
           if font_data is not None else {}),
        "font_name": original_font.name,
        "font_subset_sha256": subset_sha256,
        "font_resource_name": f"PLRepair{subset_sha256[:12]}",
        "font_program_bytes_before_subset": len(original_bytes),
        "font_program_bytes_after_subset": len(subset_bytes),
        "font_subset_bytes_saved": len(original_bytes) - len(subset_bytes),
    }


def _wrap_repair_text(text: str, font: fitz.Font, size: float, width: float) -> str:
    """中文按实际字宽断行，英文词和数字保持完整；只增加换行，不改内容。

    PyMuPDF textbox 对带空格的中英混排可能只在空格处换行，导致严重短行和
    虚假的高度溢出。仅对含中文的段落显式换行；超宽英文词仍交给预检报错。
    """
    if not re.search(r"[\u3400-\u9fff]", text):
        return text
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for token in re.findall(r"[A-Za-z0-9]+(?:[.−–-][A-Za-z0-9]+)*|[^A-Za-z0-9]", paragraph):
            if line and font.text_length(line + token, fontsize=size) > width:
                lines.append(line)
                line = ""
            line += token
        lines.append(line)
    return "\n".join(lines)


def _fit_repair_text(text: str, font_bytes: bytes, size: float,
                     minimum: float | None, rectangle: fitz.Rect) -> tuple[str, float]:
    """在内存页预检同一字体的排版；只在用户给出的下限内以0.1pt缩小字号。

    不扩大矩形、不删除文字。默认不缩小。所有候选均不可写入真实 PDF，
    因此放不下时原候选、备份与验收状态不受影响。
    """
    font = fitz.Font(fontbuffer=font_bytes)
    floor = size if minimum is None else minimum
    sizes = [max(floor, size - step / 10) for step in range(math.ceil((size - floor) * 10) + 1)]
    for actual_size in sizes:
        wrapped = _wrap_repair_text(text, font, actual_size, rectangle.width - 0.1)
        with fitz.open() as probe:
            page = probe.new_page(width=rectangle.width, height=rectangle.height)
            page.insert_font(fontname="repair_probe", fontbuffer=font_bytes)
            remaining = page.insert_textbox(page.rect, wrapped, fontname="repair_probe", fontsize=actual_size)
        if remaining >= 0:
            return wrapped, actual_size
    raise ValueError("replacement 无法放入 rect；请扩大矩形或减小 --font-size，或显式设置 --min-font-size")


def _create_text_repair_candidate(
    *,
    rendered: Path,
    candidate: Path,
    page_number: int,
    rectangle: fitz.Rect,
    replacement: str,
    font_file: Path | None,
    font_size: float | None,
    single_line: bool,
    min_font_size: float | None = None,
) -> dict[str, object]:
    """只在候选中删除指定文字，并在需要时嵌入子集替换字体。"""

    document = fitz.open(rendered)
    try:
        if not 1 <= page_number <= document.page_count:
            raise ValueError(
                f"page 超出范围：{page_number}，当前 PDF 共 {document.page_count} 页"
            )
        page = document[page_number - 1]
        if (
            not all(math.isfinite(float(value)) for value in rectangle)
            or not rectangle.is_valid
            or rectangle.is_empty
        ):
            raise ValueError("rect 必须是有限且非空的 PDF 点坐标矩形")
        if not page.rect.contains(rectangle):
            raise ValueError(f"rect 超出第{page_number}页边界：{tuple(rectangle)}")

        before_text = page.get_textbox(rectangle)
        if not _normalized_pdf_text(before_text):
            raise ValueError("指定 rect 内没有可替换文字")
        # 明确改变换行位置也是有效的版式修复；不能用内容归一化抹掉它。
        # 完全相同的输入仍拒绝，生成后仍验证实际文字与矩形外内容。
        if before_text.strip() == replacement.strip():
            raise ValueError("replacement 与 rect 内现有文字相同")

        # apply_redactions 会处理页面上的全部 redaction；已有标注必须先由用户处置，
        # 否则一次图注修复可能意外执行无关删除。
        if list(page.annots(types=(fitz.PDF_ANNOT_REDACT,)) or []):
            raise ValueError(f"第{page_number}页已有 redaction 标注，拒绝批量应用")

        placement_evidence: dict[str, object]
        if replacement:
            if font_file is None or font_size is None:
                raise ValueError("非空 replacement 必须提供 font-file 和 font-size")
            if single_line and ("\n" in replacement or "\r" in replacement):
                raise ValueError("single-line replacement 不能包含换行")
            subset_bytes, font_evidence = _subset_repair_font(font_file, replacement)
            font_resource_name = str(font_evidence["font_resource_name"])
            requested_font_size = font_size
            if not single_line:
                replacement, font_size = _fit_repair_text(
                    replacement, subset_bytes, font_size, min_font_size, rectangle,
                )
        else:
            # 只删除模式不嵌入任何字体程序。保留显式空字段，
            # 使 repair_history 能区分“没有记录”与“经审计的文字删除”。
            subset_bytes = b""
            font_resource_name = ""
            font_evidence = {
                "font_file": None,
                "font_file_sha256": None,
                "font_name": None,
                "font_subset_sha256": None,
                "font_resource_name": None,
                "font_program_bytes_before_subset": 0,
                "font_program_bytes_after_subset": 0,
                "font_subset_bytes_saved": 0,
            }
            placement_evidence = {"placement_mode": "removal-only"}
        # redaction 只负责移除文字；透明填充避免白色覆盖层遮住矩形内仍保留的
        # 图片或矢量对象。下面的 images/graphics NONE 则禁止删除这些对象本身。
        page.add_redact_annot(rectangle, fill=False, cross_out=False)
        applied = page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        )
        if not applied:
            raise RuntimeError("PyMuPDF 没有应用文字修复 redaction")

        if replacement:
            font_xref = page.insert_font(
                fontname=font_resource_name,
                fontbuffer=subset_bytes,
            )
            if single_line:
                repair_font = fitz.Font(fontbuffer=subset_bytes)
                text_width = repair_font.text_length(replacement, fontsize=font_size)
                text_height = font_size * (
                    repair_font.ascender - repair_font.descender
                )
                if text_width > rectangle.width or text_height > rectangle.height:
                    raise ValueError(
                        "single-line replacement 无法放入 rect："
                        f"text=({text_width:.3f}, {text_height:.3f}), "
                        f"rect=({rectangle.width:.3f}, {rectangle.height:.3f})"
                    )
                baseline = rectangle.y0 + font_size * repair_font.ascender
                page.insert_text(
                    fitz.Point(rectangle.x0, baseline),
                    replacement,
                    fontname=font_resource_name,
                    fontsize=font_size,
                    color=(0, 0, 0),
                )
                placement_evidence = {
                    "placement_mode": "single-line",
                    "text_width": round(float(text_width), 3),
                    "text_height": round(float(text_height), 3),
                    "baseline": round(float(baseline), 3),
                }
            else:
                remaining_height = page.insert_textbox(
                    rectangle,
                    replacement,
                    fontname=font_resource_name,
                    fontsize=font_size,
                    color=(0, 0, 0),
                )
                if remaining_height < 0:
                    raise ValueError(
                        "replacement 无法放入 rect；请扩大矩形或减小 --font-size"
                    )
                placement_evidence = {
                    "placement_mode": "textbox",
                    "remaining_height": round(float(remaining_height), 3),
                    "requested_font_size": requested_font_size,
                    "actual_font_size": font_size,
                    "min_font_size": min_font_size,
                }

            embedded_font = document.extract_font(font_xref)[-1]
            if hashlib.sha256(embedded_font).hexdigest() != font_evidence[
                "font_subset_sha256"
            ]:
                raise RuntimeError("嵌入的修复字体与已验证子集哈希不一致")
        document.save(candidate, garbage=4, deflate=True)
    finally:
        document.close()

    return {
        "before_text": before_text,
        **placement_evidence,
        **font_evidence,
    }


def _verify_text_repair(
    *,
    before: Path,
    candidate: Path,
    page_number: int,
    rectangle: fitz.Rect,
    replacement: str,
) -> dict[str, object]:
    """确认候选只改变目标矩形文字，并保持页面、图片、链接和既有矢量。"""

    before_document = fitz.open(before)
    candidate_document = fitz.open(candidate)
    try:
        if before_document.page_count != candidate_document.page_count:
            raise ValueError("文字修复候选改变了 PDF 页数")
        for index in range(before_document.page_count):
            before_page = before_document[index]
            candidate_page = candidate_document[index]
            if any(
                abs(left - right) > 0.1
                for left, right in zip(before_page.rect, candidate_page.rect)
            ):
                raise ValueError(f"文字修复候选改变了第{index + 1}页尺寸")
            if len(before_page.get_images(full=True)) != len(
                candidate_page.get_images(full=True)
            ):
                raise ValueError(f"文字修复候选改变了第{index + 1}页图片数量")
            if len(before_page.get_links()) != len(candidate_page.get_links()):
                raise ValueError(f"文字修复候选改变了第{index + 1}页链接数量")
            if len(list(before_page.annots() or [])) != len(
                list(candidate_page.annots() or [])
            ):
                raise ValueError(f"文字修复候选改变了第{index + 1}页标注数量")
            if len(candidate_page.get_drawings()) < len(before_page.get_drawings()):
                raise ValueError(f"文字修复候选减少了第{index + 1}页矢量绘图")
            if (
                index != page_number - 1
                and before_page.get_text() != candidate_page.get_text()
            ):
                raise ValueError(f"文字修复候选改变了非目标第{index + 1}页文字")

        before_page = before_document[page_number - 1]
        candidate_page = candidate_document[page_number - 1]
        if _outside_word_signature(before_page, rectangle) != _outside_word_signature(
            candidate_page, rectangle
        ):
            raise ValueError("文字修复候选改变了 rect 外的文字或坐标")
        after_text = candidate_page.get_textbox(rectangle)
        if _normalized_pdf_text(after_text) != _normalized_pdf_text(replacement):
            raise ValueError(
                "修复后 rect 文字与 replacement 不一致："
                f"{after_text!r} != {replacement!r}"
            )
        return {
            "after_text": after_text,
            "image_count": len(candidate_page.get_images(full=True)),
            "vector_count_before": len(before_page.get_drawings()),
            "vector_count_after": len(candidate_page.get_drawings()),
            "link_count": len(candidate_page.get_links()),
            "annotation_count": len(list(candidate_page.annots() or [])),
        }
    finally:
        candidate_document.close()
        before_document.close()


def apply_text_repair(
    run_dir: Path,
    *,
    page_number: int,
    rectangle: tuple[float, float, float, float],
    replacement: str,
    font_file: Path | None,
    font_size: float | None,
    description: str,
    single_line: bool = False,
    min_font_size: float | None = None,
) -> Path:
    """在一个明确矩形内受控替换文字，并强制重新执行机器与人工 QA。"""

    removal_only = replacement == ""
    if min_font_size is not None and (
        removal_only or single_line or font_size is None
        or not math.isfinite(min_font_size) or min_font_size <= 0
        or min_font_size > font_size
    ):
        raise ValueError("min-font-size 只适用于多行文字，且必须有限、为正、不大于 font-size")
    if removal_only and single_line:
        raise ValueError("single-line 只适用于非空 replacement")
    if not removal_only and not replacement.strip():
        raise ValueError("replacement 不能只包含空白字符")
    if not description.strip():
        raise ValueError("description 不能为空")
    if not removal_only:
        if font_file is None or font_size is None:
            raise ValueError("非空 replacement 必须提供 font-file 和 font-size")
        if not math.isfinite(font_size) or font_size <= 0:
            raise ValueError("font-size 必须是有限且大于 0 的数值")

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] not in {"rendered", "qa_generated", "accepted"}:
        raise ValueError(
            "apply-text-repair 只接受 rendered、qa_generated 或 accepted，"
            f"当前为 {manifest['status']}"
        )
    _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest)
    resolved_font = font_file.expanduser().resolve() if font_file else None
    if resolved_font is not None and not resolved_font.is_file():
        raise FileNotFoundError(f"font-file 不存在：{resolved_font}")

    repair_rectangle = fitz.Rect(rectangle)
    before_hash = str(manifest["rendered_sha256"])
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = root / f".text-repair-{timestamp}-{before_hash[:12]}.pdf"
    try:
        repair = _create_text_repair_candidate(
            rendered=rendered,
            candidate=candidate,
            page_number=page_number,
            rectangle=repair_rectangle,
            replacement=replacement,
            font_file=resolved_font,
            font_size=font_size,
            single_line=single_line,
            min_font_size=min_font_size,
        )
        structure = _verify_text_repair(
            before=rendered,
            candidate=candidate,
            page_number=page_number,
            rectangle=repair_rectangle,
            replacement=replacement,
        )
        after_hash = _sha256(candidate)
        if after_hash == before_hash:
            raise RuntimeError("文字修复候选与当前 PDF 字节完全相同")

        history = manifest.setdefault("repair_history", [])
        if not isinstance(history, list):
            raise ValueError("运行清单 repair_history 字段非法")
        backup_dir = root / "repair_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{timestamp}-before-{before_hash[:12]}.pdf"
        shutil.copy2(rendered, backup)

        temporary = rendered.with_name(rendered.name + ".text-repair.tmp")
        shutil.copy2(candidate, temporary)
        temporary.replace(rendered)
        try:
            if _sha256(rendered) != after_hash:
                raise RuntimeError("文字修复候选复制后哈希不一致")
            history.append(
                {
                    "applied_at": _utc_now(),
                    "type": "text-removal" if removal_only else "text-overlay",
                    "description": description.strip(),
                    "page": page_number,
                    "rect": [round(float(value), 3) for value in repair_rectangle],
                    "replacement": replacement,
                    "font_size": font_size,
                    "backup_pdf": str(backup.resolve()),
                    "before_sha256": before_hash,
                    "after_sha256": after_hash,
                    **repair,
                    **structure,
                }
            )
            manifest["rendered_sha256"] = after_hash
            manifest["status"] = "rendered"
            manifest["schema_version"] = SCHEMA_VERSION
            manifest.pop("qa_report", None)
            manifest.pop("accepted_by", None)
            save_manifest(root, manifest)
        except Exception:
            # PDF 与清单必须共同成功；清单写入失败时恢复已经备份的旧候选。
            restore = rendered.with_name(rendered.name + ".restore.tmp")
            shutil.copy2(backup, restore)
            restore.replace(rendered)
            raise
        return rendered
    finally:
        candidate.unlink(missing_ok=True)


def run_to_qa(
    *,
    run_dir: Path,
    provider: TranslationProvider | None,
    domain: DomainPack,
    pdf2zh_bin: str | Path | None = None,
    dpi: int = 144,
    pdftoppm_bin: str | Path | None = None,
    reference_policy: str = "preserve",
    max_segments: int = 200,
    max_characters: int = 30000,
    unattended: bool = False,
    contract_repair: bool = True,
    restore_vectors: bool = True,
) -> dict[str, object]:
    """从当前断点沿生产路径推进，机器 QA 通过后即可导出。

    每个阶段仍由原有阶段函数完成并原子更新清单；这里仅按清单状态依次调用，
    不复制翻译、验证或渲染逻辑。已经完成翻译的运行不再要求 Provider，方便
    在模型额度或登录环境不可用时继续执行验证、重建与 QA。
    """

    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] == "initialized":
        collect_run(root, pdf2zh_bin)
        manifest = load_manifest(root)
    if manifest["status"] == "collected":
        if provider is None:
            raise ValueError("运行尚未翻译；请提供 --provider 后重试")
        translate_run(
            run_dir=root,
            provider=provider,
            domain=domain,
            max_segments=max_segments,
            max_characters=max_characters,
            reference_policy=reference_policy,
            unattended=unattended,
            contract_repair=contract_repair,
        )
        manifest = load_manifest(root)
    if manifest["status"] == "translated":
        validate_run(root, domain)
        manifest = load_manifest(root)
    if manifest["status"] == "validated":
        render_run(root, pdf2zh_bin)
        manifest = load_manifest(root)
    if manifest["status"] == "rendered":
        restore_reference_layout(root)
        qa_run(
            root, dpi=dpi, pdftoppm_bin=pdftoppm_bin,
            restore_vectors=restore_vectors,
        )
        manifest = load_manifest(root)

    if manifest["status"] in {"qa_generated", "accepted"}:
        # 无需执行新阶段时仍核对产物身份，避免把已被替换的 PDF 报告为可验收。
        _verify_source_pdf(manifest)
        _verify_rendered_pdf(manifest)
    return manifest


def accept_run(
    run_dir: Path, *, reviewed_by: str, expected_rendered_sha256: str | None = None,
    export: bool = False, output_pdf: Path | None = None,
) -> Path | None:
    """记录人工逐页验收；必须显式提供复核者，不允许自动批准。"""

    if not reviewed_by.strip():
        raise ValueError("reviewed_by 不能为空")
    root = run_dir.expanduser().resolve()
    manifest = load_manifest(root)
    if manifest["status"] != "qa_generated":
        raise ValueError(f"accept 只接受 qa_generated，当前为 {manifest['status']}")
    source = _verify_source_pdf(manifest)
    rendered = _verify_rendered_pdf(manifest, expected_sha256=expected_rendered_sha256)
    report_path = Path(str(manifest.get("qa_report", "")))
    if not report_path.is_file():
        raise FileNotFoundError("QA 报告不存在")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("errors"):
        raise ValueError("QA 报告仍包含机器错误，不能人工批准")
    if Path(str(report.get("source_pdf", ""))).resolve() != source:
        raise ValueError("QA 报告不属于当前源 PDF")
    if Path(str(report.get("translated_pdf", ""))).resolve() != rendered:
        raise ValueError("QA 报告不属于当前译文 PDF")
    if report.get("source_sha256") != manifest["source_sha256"]:
        raise ValueError("QA 报告的源 PDF 哈希不一致")
    if report.get("translated_sha256") != manifest["rendered_sha256"]:
        raise ValueError("QA 报告的译文 PDF 哈希不一致")
    if manifest.get("layout_mode") in {"preserved", "paragraph"}:
        preservation = json.loads((root / "preservation_report.json").read_text(encoding="utf-8"))
        if (preservation.get("source_sha256") != manifest["source_sha256"] or
                preservation.get("translated_sha256") != manifest["rendered_sha256"] or
                preservation.get("layout_plan_sha256") != manifest.get("layout_plan_sha256")):
            raise ValueError("源版面保护报告与当前 PDF/计划不一致，不能验收")
    exported = None
    if export:
        # 核验当前候选的全部审校证据后才能写入正式输出。路径冲突时保留
        # 待验收状态，用户可以改名后继续确认同一份候选。
        reviewed_hash = manifest["rendered_sha256"]
        exported = export_run_pdf(root, expected_rendered_sha256=reviewed_hash, output_pdf=output_pdf)
        manifest = load_manifest(root)
        if manifest.get("rendered_sha256") != reviewed_hash or manifest["status"] != "qa_generated":
            raise ValueError("导出期间候选已变化，请重新查看当前运行")
    report["visual_accepted"] = True
    report["visual_reviewed_by"] = reviewed_by.strip()
    report["visual_reviewed_at"] = _utc_now()
    temporary = report_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(report_path)
    manifest["status"] = "accepted"
    manifest["accepted_by"] = reviewed_by.strip()
    save_manifest(root, manifest)
    return exported
