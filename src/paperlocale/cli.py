"""PaperLocale 可验证学术 PDF 翻译命令行入口。"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

from . import __version__
from .chatgpt_web import (
    _load_existing_batch_manifest,
    export_chatgpt_web_batches,
    import_chatgpt_web_responses,
)
from .contracts import validate_translation, validate_translation_files
from .domains import load_domain_pack
from .evaluation import evaluate_provider, write_evaluation_report
from .pipeline import translate_segment_file
from .process_environment import local_helper_environment
from .providers import (
    REASONING_EFFORTS,
    AntigravityLocalProvider,
    CodexLocalProvider,
    GeminiAPIProvider,
    OpenAIAPIProvider,
    OpenAICompatibleProvider,
    QwenMTProvider,
)
from .providers.gemini_api import gemini_model_catalog
from .references import REFERENCE_POLICIES
from .workflow import (
    accept_run,
    apply_text_repair,
    apply_vector_repair,
    collect_run,
    confirm_passthrough_run,
    confirm_reference_run,
    export_run_pdf,
    initialize_run,
    load_manifest,
    prepare_reference_review_run,
    qa_run,
    render_run,
    restore_source_vectors,
    restore_reference_layout,
    rollback_last_repair,
    run_to_qa,
    translate_run,
    validate_run,
)

PROVIDER_CHOICES = ("codex-local", "antigravity-local", "openai-api", "gemini-api", "openai-compatible", "qwen-mt")
CLI_REASONING_EFFORTS = (*REASONING_EFFORTS, "minimal")
API_KEY_ENV_HELP = (
    "API key variable (default: OPENAI_API_KEY for openai-api, PAPERLOCALE_API_KEY for compatible APIs; "
    "GEMINI_API_KEY is reserved for gemini-api)"
)


def _domain_check(identifier: str) -> None:
    """加载领域包并用其自带案例验证术语门禁。"""

    pack = load_domain_pack(identifier)
    failures: list[str] = []
    for index, case in enumerate(pack.eval_cases, 1):
        errors = validate_translation(case["source"], case["target"], pack)
        if errors:
            failures.append(f"case {index}: {errors}")
    if failures:
        raise ValueError("领域包回归失败：" + "；".join(failures))
    print(
        f"领域包通过：{pack.pack_id} {pack.version}，"
        f"术语 {len(pack.glossary)} 条，案例 {len(pack.eval_cases)} 条"
    )


def _initialize_or_load_run(
    *,
    source_pdf: Path,
    run_dir: Path,
    source_language: str,
    target_language: str,
    pages: str | None,
) -> dict[str, object]:
    """新建运行或核对既有运行仍绑定同一源 PDF，禁止误续跑其他论文。"""

    source = source_pdf.expanduser().resolve()
    root = run_dir.expanduser().resolve()
    if (root / "run_manifest.json").is_file():
        manifest = load_manifest(root)
        if Path(str(manifest["source_pdf"])).resolve() != source:
            raise ValueError("--run-dir 已绑定另一份源 PDF；请使用新的运行目录")
        return manifest
    return initialize_run(
        source_pdf=source,
        run_dir=root,
        source_language=source_language,
        target_language=target_language,
        pages=pages,
    )


class _HelpfulArgumentParser(argparse.ArgumentParser):
    """参数错误也在当前终端给出原因、位置和可执行的帮助入口。"""

    def error(self, message: str) -> None:
        from .recovery import _message

        print(f"PaperLocale 参数错误\n原因：{_message(ValueError(message))}\n"
              f"位置：命令行参数（{self.prog}）\n"
              f"解决办法：执行 {self.prog} --help 核对参数后重试。",
              file=sys.stderr, flush=True)
        self.exit(2)


def build_parser() -> argparse.ArgumentParser:
    parser = _HelpfulArgumentParser(prog="paperlocale", description=__doc__)
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    domain = subparsers.add_parser("domain-check", help="验证内置或外部领域包")
    domain.add_argument("domain")

    provider_models = subparsers.add_parser("provider-models", help="显示 Provider 支持的模型与档位，无需连接 API")
    provider_models.add_argument("--provider", choices=("gemini-api",), required=True)
    provider_models.add_argument("--json", action="store_true", help="输出模型目录 JSON")

    provider_eval = subparsers.add_parser(
        "provider-eval",
        help="用领域案例生成 Provider 合同与人工语义复核报告",
    )
    provider_eval.add_argument("--domain", default="atmospheric-science")
    provider_eval.add_argument(
        "--provider",
        choices=PROVIDER_CHOICES,
        required=True,
    )
    provider_eval.add_argument("--model")
    provider_eval.add_argument("--reasoning-effort", choices=CLI_REASONING_EFFORTS)
    provider_eval.add_argument("--codex-bin")
    provider_eval.add_argument("--agy-bin", help="显式指定 Antigravity CLI (agy) 路径")
    provider_eval.add_argument("--base-url")
    provider_eval.add_argument("--api-key-env", help=API_KEY_ENV_HELP)
    provider_eval.add_argument("--api-key-csv", type=Path, help="Qwen-MT：读取CSV中唯一完整sk-密钥字段；优先于环境变量")
    provider_eval.add_argument("--output", type=Path, required=True)

    validate = subparsers.add_parser("validate-segments", help="验证片段与译文 JSONL")
    validate.add_argument("--segments", type=Path, required=True)
    validate.add_argument("--translations", type=Path, required=True)
    validate.add_argument("--domain")

    translate = subparsers.add_parser("translate-segments", help="调用一个明确 Provider 翻译片段")
    translate.add_argument("--segments", type=Path, required=True)
    translate.add_argument("--translations", type=Path, required=True)
    translate.add_argument("--domain", default="atmospheric-science")
    translate.add_argument(
        "--provider",
        choices=PROVIDER_CHOICES,
        required=True,
    )
    translate.add_argument("--model")
    translate.add_argument("--reasoning-effort", choices=CLI_REASONING_EFFORTS)
    translate.add_argument("--codex-bin")
    translate.add_argument("--agy-bin", help="显式指定 Antigravity CLI (agy) 路径")
    translate.add_argument("--base-url")
    translate.add_argument("--api-key-env", help=API_KEY_ENV_HELP)
    translate.add_argument("--api-key-csv", type=Path, help="Qwen-MT：读取CSV中唯一完整sk-密钥字段；优先于环境变量")
    translate.add_argument("--max-segments", type=int, default=200)
    translate.add_argument("--max-characters", type=int, default=30000)

    initialize = subparsers.add_parser("init-run", help="创建绑定源 PDF 的运行目录")
    initialize.add_argument("source_pdf", type=Path)
    initialize.add_argument("--run-dir", type=Path, required=True)
    initialize.add_argument("--source-language", default="en")
    initialize.add_argument("--target-language", default="zh-CN")
    initialize.add_argument("--pages")

    run = subparsers.add_parser("run", help="从当前断点推进到完整候选 PDF 和机器 QA")
    run.add_argument("source_pdf", type=Path)
    workspaces = run.add_mutually_exclusive_group()
    workspaces.add_argument("--run-dir", type=Path, help="指定已有或新建的单篇运行目录")
    workspaces.add_argument("--workspace-dir", type=Path, help="统一工作区根目录，默认 ~/paperlocale")
    run.add_argument("--source-language", default="en")
    run.add_argument("--target-language", default="zh-CN")
    run.add_argument("--pages")
    run.add_argument("--interactive-errors", action=argparse.BooleanOptionalAction, default=None,
                     help="错误时显示字母修复菜单；默认仅交互终端启用，无人值守不启用")
    run.add_argument("--no-qa", action="store_true",
                     help="源版面模式：省略输出后机器 QA，保留 rendered 状态，PDF 留在运行目录")
    run.add_argument("--no-export", action="store_true",
                     help="候选只保存在运行目录，检查通过后可另行验收导出")
    run.add_argument("--domain", default="atmospheric-science")
    run.add_argument("--layout-mode", choices=("paragraph", "preserved", "legacy"),
                     help="新运行默认段落框模式；既有运行保持原模式")
    run.add_argument("--import-cache-from", type=Path, help="从同一源 PDF 的旧段落运行导入合格缓存，可显式更换模型")
    run.add_argument("--font-file", type=Path, help="源版面模式使用的中文字体")
    run.add_argument("--min-font-size", type=float, help="显式允许缩小正文的字号下限")
    run.add_argument("--wait-on-error", action=argparse.BooleanOptionalAction, default=None,
                     help="默认出错保存断点并等待；--no-contract-repair 默认保留首错退出行为")
    for command in (translate, run):
        command.add_argument("--contract-repair", action=argparse.BooleanOptionalAction,
                             default=True, help="内容校验失败后使用同一模型修复一次；--no-contract-repair 首错即停")
    run.add_argument(
        "--reference-policy",
        choices=REFERENCE_POLICIES,
        default="preserve",
    )
    run.add_argument(
        "--provider", choices=PROVIDER_CHOICES
    )
    run.add_argument("--output-pdf", type=Path, help="译文 PDF 保存位置；续跑默认沿用已记录位置，不覆盖无关文件")
    run.add_argument("--model", help="Codex 默认 gpt-6-sol；Gemini 用 provider-models，Antigravity 用 agy models；续跑沿用已记录的模型")
    run.add_argument("--reasoning-effort", choices=CLI_REASONING_EFFORTS,
                     help="Codex 新运行默认 medium；Gemini 查看 provider-models；续跑沿用原档位")
    run.add_argument("--codex-bin")
    run.add_argument("--agy-bin", help="显式指定 Antigravity CLI (agy) 路径")
    run.add_argument("--base-url")
    run.add_argument("--api-key-env", help=API_KEY_ENV_HELP)
    run.add_argument("--api-key-csv", type=Path, help="Qwen-MT：读取CSV中唯一完整sk-密钥字段；优先于环境变量")
    run.add_argument("--max-segments", type=int, default=200)
    run.add_argument("--max-characters", type=int, default=30000)
    run.add_argument("--pdf2zh-bin")
    run.add_argument("--dpi", type=int, default=144)
    run.add_argument("--pdftoppm-bin")
    run.add_argument(
        "--restore-source-vectors",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="默认在 QA 仅有矢量减少时恢复一次并重跑 QA；可用 --no-restore-source-vectors 禁用",
    )
    run.add_argument(
        "--unattended",
        action="store_true",
        help=(
            "自动采用确定性参考文献和片段安全结果，"
            "无人交互地生成完整候选 PDF 与机器 QA"
        ),
    )

    collect = subparsers.add_parser("collect", help="收集 PDF 待译片段")
    collect.add_argument("--run-dir", type=Path, required=True)
    collect.add_argument("--pdf2zh-bin")

    reference_review = subparsers.add_parser(
        "reference-review",
        help="生成参考文献片段人工复核清单",
    )
    reference_review.add_argument("--run-dir", type=Path, required=True)

    confirm_references = subparsers.add_parser(
        "confirm-references",
        help="确认自动匹配结果并补充参考文献片段 ID",
    )
    confirm_references.add_argument("--run-dir", type=Path, required=True)
    confirm_references.add_argument(
        "--segment-id",
        action="append",
        default=[],
        help="补充一个未自动匹配的参考文献片段 ID；可重复使用",
    )
    confirm_references.add_argument(
        "--exclude-segment-id",
        action="append",
        default=[],
        help="排除一个经人工复核的自动误匹配 ID；可重复使用",
    )
    confirm_references.add_argument("--confirmed-by", required=True)

    confirm_passthrough = subparsers.add_parser(
        "confirm-passthrough",
        help="人工确认无需翻译且必须原样保留的片段 ID",
    )
    confirm_passthrough.add_argument("--run-dir", type=Path, required=True)
    confirm_passthrough.add_argument(
        "--segment-id",
        action="append",
        required=True,
        help="确认一个无需翻译的片段 ID；同一原因可重复使用",
    )
    confirm_passthrough.add_argument("--reason", required=True)
    confirm_passthrough.add_argument("--confirmed-by", required=True)

    chatgpt_export = subparsers.add_parser(
        "chatgpt-web-export",
        help="导出供 ChatGPT 网页端普通 Chat 人工翻译的哈希绑定批次",
    )
    chatgpt_export.add_argument("--run-dir", type=Path, required=True)
    chatgpt_export.add_argument("--domain", default="atmospheric-science")
    chatgpt_export.add_argument(
        "--reference-policy",
        choices=REFERENCE_POLICIES,
        default="preserve",
    )
    chatgpt_export.add_argument("--max-segments", type=int, default=20)
    chatgpt_export.add_argument("--max-characters", type=int, default=12000)

    chatgpt_import = subparsers.add_parser(
        "chatgpt-web-import",
        help="导入并验证从 ChatGPT 网页端普通 Chat 保存的 JSON 回复",
    )
    chatgpt_import.add_argument("--run-dir", type=Path, required=True)
    chatgpt_import.add_argument("--domain", default="atmospheric-science")
    chatgpt_import.add_argument(
        "--reference-policy",
        choices=REFERENCE_POLICIES,
        default="preserve",
    )
    chatgpt_import.add_argument(
        "--model-label",
        required=True,
        help="按网页模型选择器原样记录的人工可见模型标签",
    )

    run_translate = subparsers.add_parser("translate", help="翻译一个已初始化运行")
    run_translate.add_argument("--run-dir", type=Path, required=True)
    run_translate.add_argument("--domain", default="atmospheric-science")
    run_translate.add_argument(
        "--reference-policy",
        choices=REFERENCE_POLICIES,
        default="preserve",
    )
    run_translate.add_argument(
        "--provider",
        choices=PROVIDER_CHOICES,
        required=True,
    )
    run_translate.add_argument("--model")
    run_translate.add_argument("--reasoning-effort", choices=CLI_REASONING_EFFORTS)
    run_translate.add_argument("--contract-repair", action=argparse.BooleanOptionalAction, default=True)
    run_translate.add_argument("--codex-bin")
    run_translate.add_argument("--agy-bin", help="显式指定 Antigravity CLI (agy) 路径")
    run_translate.add_argument("--base-url")
    run_translate.add_argument("--api-key-env", help=API_KEY_ENV_HELP)
    run_translate.add_argument("--api-key-csv", type=Path, help="Qwen-MT：读取CSV中唯一完整sk-密钥字段；优先于环境变量")
    run_translate.add_argument("--max-segments", type=int, default=200)
    run_translate.add_argument("--max-characters", type=int, default=30000)
    for command in (provider_eval, translate, run, run_translate):
        command.add_argument("--api-key-file", type=Path,
                             help="gemini-api：读取仅含一行密钥的本机文件；优先于 GEMINI_API_KEY")

    run_validate = subparsers.add_parser("validate", help="全量验证一个运行的译文")
    run_validate.add_argument("--run-dir", type=Path, required=True)
    run_validate.add_argument("--domain", default="atmospheric-science")

    render = subparsers.add_parser("render", help="用已验证译文重建 PDF")
    render.add_argument("--run-dir", type=Path, required=True)
    render.add_argument("--pdf2zh-bin")

    status = subparsers.add_parser("status", help="显示运行清单")
    status.add_argument("--run-dir", type=Path, required=True)

    qa = subparsers.add_parser("qa", help="执行 PDF 结构检查并生成逐页对照图")
    qa.add_argument("--run-dir", type=Path, required=True)
    qa.add_argument("--dpi", type=int, default=144)
    qa.add_argument("--pdftoppm-bin")

    repair = subparsers.add_parser(
        "apply-vector-repair",
        help="导入只增加矢量绘图的候选 PDF，并记录修复历史",
    )
    repair.add_argument("--run-dir", type=Path, required=True)
    repair.add_argument("--repaired-pdf", type=Path, required=True)
    repair.add_argument("--description", required=True)

    reference_layout = subparsers.add_parser(
        "restore-reference-layout", help="按 preserve 策略从源 PDF 保留书目版面，并重置旧 QA"
    )
    reference_layout.add_argument("--run-dir", type=Path, required=True)
    reference_layout.add_argument("--regions-file", type=Path,
                                  help="可选：绑定当前源/译哈希和复核者的多段书目区域JSON")

    source_vector_repair = subparsers.add_parser(
        "restore-source-vectors",
        help="重放译文中按精确边界缺失的源 PDF 矢量路径",
    )
    source_vector_repair.add_argument("--run-dir", type=Path, required=True)
    source_vector_repair.add_argument("--description", required=True)

    rollback_repair = subparsers.add_parser(
        "rollback-last-repair",
        help="使用 repair_history 绑定备份回滚最后一次 PDF 修复",
    )
    rollback_repair.add_argument("--run-dir", type=Path, required=True)
    rollback_repair.add_argument("--reason", required=True)

    text_repair = subparsers.add_parser(
        "apply-text-repair",
        help="在明确页面矩形内替换或删除文字，并记录修复历史",
    )
    text_repair.add_argument("--run-dir", type=Path, required=True)
    text_repair.add_argument(
        "--page",
        type=int,
        required=True,
        help="从 1 开始的页码",
    )
    text_repair.add_argument(
        "--rect",
        type=float,
        nargs=4,
        required=True,
        metavar=("X0", "Y0", "X1", "Y1"),
        help="PyMuPDF PDF 点坐标：左、上、右、下",
    )
    text_repair.add_argument(
        "--replacement",
        required=True,
        help="替换文字；显式传入空字符串时只删除 rect 内文字",
    )
    text_repair.add_argument(
        "--font-file",
        type=Path,
        help="非空 replacement 必需；只删除模式不使用",
    )
    text_repair.add_argument(
        "--font-size",
        type=float,
        help="非空 replacement 必需；只删除模式不使用",
    )
    text_repair.add_argument(
        "--single-line",
        action="store_true",
        help="按字体实际宽高在浅矩形中写入一行，不自动换行",
    )
    text_repair.add_argument("--description", required=True)
    text_repair.add_argument("--min-font-size", type=float,
                             help="显式允许多行修复按0.1pt缩小到此下限；默认保持字号")

    accept = subparsers.add_parser("accept", help="可选：记录人工逐页视觉验收")
    accept.add_argument("--run-dir", type=Path, required=True)
    accept.add_argument("--reviewed-by", required=True)
    accept.add_argument("--expected-rendered-sha256", help="复核者实际审阅的候选 PDF 的 SHA-256")
    accept.add_argument("--output-pdf", type=Path, help="验收时将这份候选保存到指定的 PDF 文件")
    export = subparsers.add_parser("export", help="另存当前机器检查已通过的候选，不重新翻译或验收")
    export.add_argument("--run-dir", type=Path, required=True)
    export.add_argument("--expected-rendered-sha256", required=True)
    export.add_argument("--output-pdf", type=Path, required=True)
    inspect = subparsers.add_parser("repair-inspect", help="读取当前诊断和可用的修复操作")
    inspect.add_argument("--run-dir", type=Path, required=True)
    inspect.add_argument("--error-id", required=True)
    repair = subparsers.add_parser("repair-choice", help="应用当前错误的修复选项或回退（不自动启动模型）")
    repair.add_argument("--run-dir", type=Path, required=True)
    repair.add_argument("--error-id", required=True)
    repair.add_argument("--choice", choices=("r", "t", "f", "s", "b", "q", "e"), required=True)
    repair.add_argument("--edits-file", type=Path, help="人工修订的片段 ID 到译文 JSON 映射")
    repair.add_argument("--check-only", action="store_true", help="仅校验修订，不写缓存或调用模型")
    revision = subparsers.add_parser("manual-revision", help="定位、检查或采用已选版面区块的人工译文")
    revision.add_argument("--run-dir", type=Path, required=True)
    revision.add_argument("--page", type=int, required=True)
    revision_version = revision.add_mutually_exclusive_group(required=True)
    revision_version.add_argument("--error-id")
    revision_version.add_argument("--expected-rendered-sha256")
    revision.add_argument("--edit-file", type=Path, help="不提供时仅列出本页对应版面区块")
    revision.add_argument("--check-only", action="store_true", help="仅检查输入，并显示将采用的译文")
    journal = subparsers.add_parser("journal-info", help="显示 PDF 期刊归属及识别证据")
    journal.add_argument("source_pdf", type=Path)
    resume = subparsers.add_parser("resume-waiting", help="修正问题后通知等待进程继续")
    resume.add_argument("--run-dir", type=Path, required=True)
    return parser


def _gemini_api_key(key_file: Path | None) -> str:
    """从明确选择的文件或当前进程取得密钥，错误不包含路径和内容。"""
    if key_file is None:
        key = os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise ValueError("Set GEMINI_API_KEY or provide --api-key-file for Gemini API")
        return key
    try:
        path = key_file.expanduser()
        if not path.is_file():
            raise OSError
        with path.open("rb") as handle:
            key = handle.read(4097)
        if len(key) > 4096:
            raise ValueError
        return key.decode("ascii").removesuffix("\n").removesuffix("\r")
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Could not read a single Gemini API key from --api-key-file") from None


def _provider_from_args(args: argparse.Namespace):
    """根据明确命令行选择构造唯一 Provider，不做自动回退。"""

    key_csv = getattr(args, "api_key_csv", None)
    if key_csv is not None and args.provider != "qwen-mt":
        raise ValueError("--api-key-csv 只适用于 qwen-mt")
    key_file = getattr(args, "api_key_file", None)
    if key_file is not None and args.provider != "gemini-api":
        raise ValueError("--api-key-file 只适用于 gemini-api")
    # 其他服务可覆盖自定义变量，但不能读取 Gemini API 的专用密钥。
    if args.provider != "gemini-api" and getattr(args, "api_key_env", None) == "GEMINI_API_KEY":
        raise ValueError("GEMINI_API_KEY is reserved for gemini-api and cannot be used with --api-key-env")
    if getattr(args, "agy_bin", None) is not None and args.provider != "antigravity-local":
        raise ValueError("--agy-bin 只适用于 antigravity-local")
    if args.provider == "codex-local":
        return CodexLocalProvider(
            model=args.model or "gpt-6-sol",
            reasoning_effort=args.reasoning_effort or "medium",
            codex_bin=args.codex_bin,
        )
    if args.provider == "antigravity-local":
        if args.base_url is not None or args.api_key_env is not None:
            raise ValueError("antigravity-local 使用本机登录态，请移除 API 地址和密钥选项")
        return AntigravityLocalProvider(
            model=args.model, reasoning_effort=args.reasoning_effort, agy_bin=args.agy_bin,
        )
    if args.provider == "gemini-api":
        if args.base_url is not None or args.api_key_env is not None:
            raise ValueError("gemini-api uses the fixed Google endpoint and GEMINI_API_KEY or --api-key-file")
        if not args.model:
            raise ValueError("gemini-api requires --model; see paperlocale provider-models --provider gemini-api")
        return GeminiAPIProvider(api_key=_gemini_api_key(key_file), model=args.model,
                                 reasoning_effort=args.reasoning_effort)
    if args.reasoning_effort:
        raise ValueError("--reasoning-effort 只适用于 codex-local、antigravity-local 和 gemini-api")
    key_env = args.api_key_env or ("OPENAI_API_KEY" if args.provider == "openai-api" else "PAPERLOCALE_API_KEY")
    if args.provider == "openai-api":
        if args.base_url is not None:
            raise ValueError("openai-api uses the fixed official endpoint; --base-url is not supported")
        if not args.model or not args.model.strip():
            raise ValueError("openai-api requires --model")
        api_key = os.environ.get(key_env, "")
        if not api_key:
            raise ValueError(f"OpenAI API key variable {key_env} is empty")
        return OpenAIAPIProvider(api_key=api_key, model=args.model)
    if not args.base_url or not args.model:
        raise ValueError(f"{args.provider} 必须提供 --base-url 和 --model")
    if key_csv is not None:
        # 凭据是不透明完整字段；绝不用字符白名单正则截取，避免含标点的真实
        # 百炼密钥被截成短前缀。多个候选拒绝猜测，错误与运行元数据均不含密钥。
        with key_csv.expanduser().open(encoding="utf-8-sig", newline="") as handle:
            keys = {cell.strip() for row in csv.reader(handle) for cell in row
                    if cell.strip().startswith("sk-")}
        if len(keys) != 1 or any(any(char.isspace() for char in key) for key in keys):
            raise ValueError("Qwen 密钥 CSV 必须包含唯一、无内部空白的完整 sk-字段")
        api_key = keys.pop()
    else:
        api_key = os.environ.get(key_env, "")
    if not api_key:
        raise ValueError(f"环境变量 {key_env} 为空")
    provider_class = (
        QwenMTProvider if args.provider == "qwen-mt" else OpenAICompatibleProvider
    )
    return provider_class(
        base_url=args.base_url,
        api_key=api_key,
        model=args.model,
    )


def _enter_legacy_environment(args: argparse.Namespace) -> None:
    """整篇模式用主环境。旧任务连同翻译、QA 和修复在同版本兼容环境中继续。"""
    root = getattr(args, "run_dir", None)
    if root is None or args.command in {"status", "repair-inspect", "resume-waiting"}:
        return
    mode = getattr(args, "layout_mode", None)
    if mode is None:
        if not (root.expanduser() / "run_manifest.json").is_file():
            return
        # 引入 layout_mode 之前创建的清单均为旧模式。
        mode = load_manifest(root.expanduser()).get("layout_mode", "legacy")
    if mode != "legacy":
        return

    from importlib.metadata import version
    if version("PyMuPDF") == "1.25.2":
        return  # 已在旧排版环境，无需再次移交进程。
    from .workflow import _layout_python, _resolve_pdf2zh
    import subprocess
    interpreter = Path(sys.prefix) / "legacy-layout" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    if not interpreter.is_file():
        # 手动安装可以通过明确指定的旧引擎或 PATH 定位独立环境。
        interpreter = _layout_python(_resolve_pdf2zh(getattr(args, "pdf2zh_bin", None)))
    versions = subprocess.run(
        [str(interpreter), "-I", "-c", "from importlib.metadata import version; "
         "print(version('paperlocale'), version('PyMuPDF'))"],
        capture_output=True, text=True, timeout=30, check=False, env=local_helper_environment(),
    )
    if versions.returncode or versions.stdout.split() != [__version__, "1.25.2"]:
        raise RuntimeError(f"旧模式需要在独立环境安装 paperlocale[legacy-layout]=={__version__}：{interpreter}")
    # 重新执行同版本 PaperLocale，保留 PID、信号、参数及翻译续跑所需的环境。
    os.execv(str(interpreter), [str(interpreter), "-I", "-m", "paperlocale", *sys.argv[1:]])


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "run" and args.run_dir is None:
        from .workspaces import run_directory
        args.run_dir = run_directory(args.source_pdf, args.workspace_dir)
    from .recovery import print_error, run_waiting
    try:
        _enter_legacy_environment(args)
        if args.command == "run":
            interactive = args.interactive_errors
            if interactive is None:
                interactive = sys.stdin.isatty() and not args.unattended and args.contract_repair
            if interactive:
                from .repair_choices import interactive_run
                return interactive_run(lambda: _execute(args), args.run_dir)
            wait = args.contract_repair if args.wait_on_error is None else args.wait_on_error
            if wait:
                return run_waiting(lambda: _execute(args), args.run_dir)
        return _execute(args)
    except Exception as error:
        root = getattr(args, "run_dir", None)
        print_error(error, root)
        if root is not None and args.command not in {"repair-inspect", "repair-choice", "manual-revision"}:
            from .diagnostics import record_error, print_context
            report = record_error(error, root, command=args.command)
            print_context(report)
            print('PAPERLOCALE_ERROR ' + json.dumps(report, ensure_ascii=False), flush=True)
        return 1


def _apply_run_provider_defaults(args: argparse.Namespace, manifest: dict, is_new: bool) -> None:
    """新运行默认 Codex；已有官方 API 或本机 CLI 断点沿用记录的模型身份。"""
    recorded = manifest.get("translation_provider")
    if isinstance(recorded, dict) and recorded.get("provider") == "gemini-api":
        args.provider = args.provider or "gemini-api"
        if args.provider == "gemini-api":
            args.model = args.model or recorded.get("model")
            if args.reasoning_effort is None:
                args.reasoning_effort = recorded.get("reasoning_effort")
        return
    if isinstance(recorded, dict) and recorded.get("provider") == "openai-api":
        args.provider = args.provider or "openai-api"
        if args.provider == "openai-api":
            args.model = args.model or recorded.get("model")
        return
    if isinstance(recorded, dict) and recorded.get("provider") == "antigravity-local":
        args.provider = args.provider or "antigravity-local"
        if args.provider == "antigravity-local" and not args.model:
            args.model = recorded.get("model")
            args.reasoning_effort = args.reasoning_effort or recorded.get("reasoning_effort")
        return
    codex_recorded = isinstance(recorded, dict) and recorded.get("provider") == "codex-local"
    if args.provider is None and (is_new or manifest["status"] == "initialized" or codex_recorded):
        args.provider = "codex-local"
    if args.provider == "codex-local" and codex_recorded:
        args.model = args.model or recorded.get("model")
        args.reasoning_effort = args.reasoning_effort or recorded.get("reasoning_effort")


def _run_domain(identifier: str, manifest: dict, *, web_batch: dict | None = None):
    """按已绑定的词库内容续跑。尚未翻译的新运行选用当前版本。"""
    recorded = manifest.get("domain_pack") or {}
    fingerprint = (manifest.get("domain_sha256") or recorded.get("content_sha256")
                   or (web_batch or {}).get("domain_pack_sha256"))
    return load_domain_pack(identifier, recorded_sha256=fingerprint)


def _execute(args: argparse.Namespace) -> int:
    if args.command == "provider-models":
        catalog = gemini_model_catalog()
        if args.json:
            print(json.dumps(catalog, ensure_ascii=False))
        else:
            for model in catalog["models"]:
                print(f"{model['id']}  {', '.join(model['reasoning_efforts'])}")
        return 0
    if args.command == "journal-info":
        from .journals import identify_journal
        print(json.dumps(identify_journal(args.source_pdf.expanduser().resolve()), ensure_ascii=False, indent=2))
        return 0
    if args.command == "repair-inspect":
        from .diagnostics import inspect_repair
        print(json.dumps(inspect_repair(args.run_dir, args.error_id), ensure_ascii=False))
        return 0
    if args.command == "repair-choice":
        from .repair_choices import apply_choice
        edits = json.loads(args.edits_file.read_text()) if args.edits_file else None
        if args.check_only:
            from .repair_editor import check_edits
            checked = check_edits(args.run_dir, args.error_id, edits)
            valid = not any(row['errors'] for row in checked)
            print(json.dumps({'valid': valid, 'items': checked}, ensure_ascii=False))
            return 0 if valid else 1
        apply_choice(args.run_dir, args.choice, args.error_id, edits)
        print("修复选项已应用；回退不会自动重启模型，其他选项可从原断点继续。")
        return 0
    if args.command == "manual-revision":
        from .manual_revision import manual_revision
        if args.page < 1 or args.check_only and not args.edit_file:
            raise ValueError('请输入有效页码，预检还需提供待采用的译文。')
        edit = json.loads(args.edit_file.read_text(encoding="utf-8")) if args.edit_file else None
        if args.edit_file and edit is None:
            raise ValueError('修订文件缺少待采用的译文。')
        result = manual_revision(args.run_dir, page=args.page, error_id=args.error_id,
                                 expected_hash=args.expected_rendered_sha256, edit=edit, check_only=args.check_only)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get('valid', True) else 1
    if args.command == "resume-waiting":
        from .recovery import resume_waiting
        resume_waiting(args.run_dir)
        print("已发送恢复信号；完成状态仍以等待进程和 QA 结果为准")
        return 0
    if args.command == "domain-check":
        _domain_check(args.domain)
        return 0
    if args.command == "provider-eval":
        pack = load_domain_pack(args.domain)
        report = evaluate_provider(
            provider=_provider_from_args(args),
            provider_name=args.provider,
            model=args.model,
            domain=pack,
        )
        output = write_evaluation_report(args.output, report)
        print(
            f"Provider 评估完成：合同通过 {report['contract_passed_count']}/"
            f"{report['case_count']}，参考译文完全匹配 "
            f"{report['exact_reference_match_count']}/{report['case_count']}"
        )
        print(f"报告：{output}；语义准确性仍需逐条人工复核")
        return 1 if report["contract_failed_count"] else 0
    if args.command == "translate-segments":
        pack = load_domain_pack(args.domain)
        provider = _provider_from_args(args)
        reused, translated = translate_segment_file(
            segments_path=args.segments.expanduser().resolve(),
            translations_path=args.translations.expanduser().resolve(),
            provider=provider,
            domain=pack,
            contract_repair=args.contract_repair,
            max_segments=args.max_segments,
            max_characters=args.max_characters,
        )
        print(f"片段翻译完成：复用 {reused}，新译 {translated}")
        return 0
    if args.command == "init-run":
        manifest = initialize_run(
            source_pdf=args.source_pdf,
            run_dir=args.run_dir,
            source_language=args.source_language,
            target_language=args.target_language,
            pages=args.pages,
        )
        print(f"运行已初始化：{manifest['source_sha256']}")
        return 0
    if args.command == "run":
        root = args.run_dir.expanduser().resolve()
        # 开始尝试时旧弹窗立即失效，避免另一个前端套用过期的失败片段。
        (root / "error_report.json").unlink(missing_ok=True)
        is_new = not (root / "run_manifest.json").is_file()
        manifest = _initialize_or_load_run(
            source_pdf=args.source_pdf,
            run_dir=root,
            source_language=args.source_language,
            target_language=args.target_language,
            pages=args.pages,
        )
        _apply_run_provider_defaults(args, manifest, is_new)
        from .workflow import save_manifest
        if args.no_qa and (args.layout_mode or manifest.get("layout_mode", "paragraph" if is_new else "legacy")) == "legacy":
            raise ValueError("--no-qa 只支持 paragraph / preserved 模式")
        recorded_mode = manifest.get("layout_mode", "paragraph" if is_new else "legacy")
        mode = args.layout_mode or recorded_mode
        if mode != recorded_mode and manifest["status"] != "initialized":
            raise ValueError("不能在已开始的运行中切换版面模式")
        # 路径单独记录，恢复时无需重复填写；不会改变翻译模型或缓存身份。
        if args.output_pdf is not None:
            output = args.output_pdf.expanduser().absolute()
            if output.suffix.lower() != ".pdf" or output.resolve() == args.source_pdf.expanduser().resolve():
                raise ValueError("输出位置必须为另一个 .pdf 文件，不能覆盖源 PDF")
            manifest["output_pdf"] = str(output)
        manifest["layout_mode"] = mode
        save_manifest(root, manifest)
        domain = _run_domain(args.domain, manifest)
        if mode in {"paragraph", "preserved"}:
            from .preserved_workflow import run_preserved
            if args.reference_policy != "preserve":
                raise ValueError("源版面模式固定保留参考文献，不能翻译标题")
            result = run_preserved(
                root, provider=_provider_from_args(args) if args.provider and manifest["status"] not in {"rendered", "qa_generated", "accepted"} else None,
                domain=domain, plan_path=None,
                font_file=args.font_file, paragraph=mode == "paragraph",
                import_cache_from=args.import_cache_from,
                min_font_size=args.min_font_size, contract_repair=args.contract_repair,
                dpi=args.dpi, pdftoppm_bin=args.pdftoppm_bin,
                max_segments=args.max_segments, max_characters=args.max_characters,
                generate_qa=not args.no_qa)
            from .progress import emit_progress
            if (root / 'translation_coverage.json').exists():
                coverage = json.loads((root / 'translation_coverage.json').read_text())
                skipped = coverage.get('user_skipped_segments', []) + coverage.get('user_skipped_blocks', [])
                if skipped:
                    print(f"注意：用户选择保留原文的片段有 {len(skipped)} 个；这是部分翻译，详见 translation_coverage.json。")
            # 改稿通过机器检查后仍保存在运行目录，供用户选择导出位置，避免覆盖已导出的译文。
            keep_local = args.no_export or bool(result.get('manual_revisions'))
            if result["status"] == "rendered" and args.no_qa:
                from .workflow import _verify_rendered_pdf
                rendered = (export_run_pdf(root, require_qa=False) if manifest.get("output_pdf") and not keep_local
                            else _verify_rendered_pdf(result))
                print(f"候选 PDF：{rendered}；按明确选择未运行输出后机器 QA，尚未验收")
                emit_progress("完成（未运行 QA）", 1)
                return 0
            if keep_local:
                from .workflow import _verify_rendered_pdf
                translated = _verify_rendered_pdf(result)
            else:
                translated = export_run_pdf(root)
            print(f"翻译完成，机器检查通过。译文 PDF：{translated}")
            emit_progress("完成", 1)
            return 0
        if args.import_cache_from:
            raise ValueError("缓存导入只支持段落模式")
        needs_provider = manifest["status"] in {"initialized", "collected"}
        if needs_provider and args.provider is None:
            raise ValueError("运行尚未翻译；请提供 --provider 后重试")
        final_manifest = run_to_qa(
            run_dir=root,
            provider=_provider_from_args(args) if needs_provider else None,
            domain=domain,
            pdf2zh_bin=args.pdf2zh_bin,
            dpi=args.dpi,
            pdftoppm_bin=args.pdftoppm_bin,
            reference_policy=args.reference_policy,
            max_segments=args.max_segments,
            max_characters=args.max_characters,
            unattended=args.unattended,
            restore_vectors=args.restore_source_vectors,
            contract_repair=args.contract_repair,
        )
        if final_manifest["status"] in {"qa_generated", "accepted"}:
            from .progress import emit_progress
            from .workflow import _verify_rendered_pdf

            translated = (
                _verify_rendered_pdf(final_manifest)
                if args.no_export else export_run_pdf(root)
            )
            print(f"翻译完成，机器检查通过。译文 PDF：{translated}")
            emit_progress("完成", 1)
        else:
            print(f"运行当前状态：{final_manifest['status']}")
        return 0
    if args.command == "collect":
        collect_run(args.run_dir, args.pdf2zh_bin)
        print("PDF 片段收集完成")
        return 0
    if args.command == "reference-review":
        summary = prepare_reference_review_run(args.run_dir)
        print(
            f"参考文献复核清单：{summary['review_jsonl']}；"
            f"确定性自动匹配 {len(summary['automatic_reference_segment_ids'])} 个片段"
        )
        return 0
    if args.command == "confirm-references":
        mapping = confirm_reference_run(
            args.run_dir,
            additional_segment_ids=args.segment_id,
            confirmed_by=args.confirmed_by,
            excluded_automatic_segment_ids=args.exclude_segment_id,
        )
        print(
            "参考文献映射已确认："
            f"{len(mapping['reference_segment_ids'])} 个片段"
        )
        return 0
    if args.command == "confirm-passthrough":
        mapping = confirm_passthrough_run(
            args.run_dir,
            segment_ids=args.segment_id,
            reason=args.reason,
            confirmed_by=args.confirmed_by,
        )
        print(f"人工透传映射已确认：{len(mapping['entries'])} 个片段")
        return 0
    if args.command == "chatgpt-web-export":
        root = args.run_dir.expanduser().resolve()
        manifest = load_manifest(root)
        batch_manifest = export_chatgpt_web_batches(
            run_dir=root,
            domain=_run_domain(args.domain, manifest, web_batch=_load_existing_batch_manifest(root, manifest)),
            max_segments=args.max_segments,
            max_characters=args.max_characters,
            reference_policy=args.reference_policy,
        )
        print(
            f"ChatGPT Web 批次已导出：{batch_manifest['batch_count']} 批，"
            f"{batch_manifest['segment_count']} 个片段；请逐个保存网页 JSON 回复"
        )
        return 0
    if args.command == "chatgpt-web-import":
        root = args.run_dir.expanduser().resolve()
        manifest = load_manifest(root)
        reused, translated = import_chatgpt_web_responses(
            run_dir=root,
            domain=_run_domain(args.domain, manifest, web_batch=_load_existing_batch_manifest(root, manifest)),
            model_label=args.model_label,
            reference_policy=args.reference_policy,
        )
        print(f"ChatGPT Web 回复导入完成：复用 {reused}，新译 {translated}")
        return 0
    if args.command == "translate":
        manifest = load_manifest(args.run_dir.expanduser().resolve())
        if args.provider == "gemini-api":
            _apply_run_provider_defaults(args, manifest, is_new=False)
        pack = _run_domain(args.domain, manifest)
        reused, translated = translate_run(
            run_dir=args.run_dir,
            provider=_provider_from_args(args),
            domain=pack,
            contract_repair=args.contract_repair,
            max_segments=args.max_segments,
            max_characters=args.max_characters,
            reference_policy=args.reference_policy,
        )
        print(f"运行翻译完成：复用 {reused}，新译 {translated}")
        return 0
    if args.command == "validate":
        pack = _run_domain(args.domain, load_manifest(args.run_dir.expanduser().resolve()))
        validate_run(args.run_dir, pack)
        print("运行译文全量门禁通过")
        return 0
    if args.command == "render":
        print(f"PDF 已重建：{render_run(args.run_dir, args.pdf2zh_bin)}")
        return 0
    if args.command == "status":
        print(json.dumps(load_manifest(args.run_dir.resolve()), ensure_ascii=False, indent=2))
        return 0
    if args.command == "qa":
        report = qa_run(
            args.run_dir,
            dpi=args.dpi,
            pdftoppm_bin=args.pdftoppm_bin,
        )
        print(
            f"机器 QA 通过：{report['translated_pages']} 页；"
            "请检查 comparisons/ 后再执行 accept"
        )
        return 0
    if args.command == "apply-vector-repair":
        repaired = apply_vector_repair(
            args.run_dir,
            repaired_pdf=args.repaired_pdf,
            description=args.description,
        )
        print(f"矢量修复已导入并记录历史：{repaired}；请重新执行 qa 和 accept")
        return 0
    if args.command == "restore-source-vectors":
        repaired = restore_source_vectors(
            args.run_dir,
            description=args.description,
        )
        print(f"缺失源矢量已重放并记录：{repaired}；请重新执行 qa 和 accept")
        return 0
    if args.command == "rollback-last-repair":
        restored = rollback_last_repair(
            args.run_dir,
            reason=args.reason,
        )
        print(f"最后一次修复已回滚并记录：{restored}；请重新执行 qa")
        return 0
    if args.command == "apply-text-repair":
        repaired = apply_text_repair(
            args.run_dir,
            page_number=args.page,
            rectangle=tuple(args.rect),
            replacement=args.replacement,
            font_file=args.font_file,
            font_size=args.font_size,
            description=args.description,
            single_line=args.single_line,
            min_font_size=args.min_font_size,
        )
        print(
            f"文字修复已应用并记录历史：{repaired}；"
            "请重新执行 qa 和 accept"
        )
        return 0
    if args.command == "restore-reference-layout":
        print(f"参考文献版面处理完成：{restore_reference_layout(args.run_dir, regions_file=args.regions_file)}；请重新 QA")
        return 0
    if args.command == "accept":
        from .diagnostics import clear_save_conflict
        exported = accept_run(
            args.run_dir, reviewed_by=args.reviewed_by, expected_rendered_sha256=args.expected_rendered_sha256,
            export=True, output_pdf=args.output_pdf,
        )
        clear_save_conflict(args.run_dir)
        print(f"人工视觉验收已记录：{exported}")
        return 0
    if args.command == "export":
        from .diagnostics import clear_save_conflict
        exported = export_run_pdf(args.run_dir, expected_rendered_sha256=args.expected_rendered_sha256,
                                  output_pdf=args.output_pdf)
        clear_save_conflict(args.run_dir)
        print(f"当前候选已保存到：{exported}")
        return 0
    pack = load_domain_pack(args.domain) if args.domain else None
    validate_translation_files(
        args.segments.expanduser().resolve(),
        args.translations.expanduser().resolve(),
        pack,
    )
    print("片段与译文合同通过")
    return 0
