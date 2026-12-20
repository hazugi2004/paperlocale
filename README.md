# PaperLocale

[![tests](https://github.com/hazugi2004/paperlocale/actions/workflows/tests.yml/badge.svg)](https://github.com/hazugi2004/paperlocale/actions/workflows/tests.yml)
[![release](https://img.shields.io/github/v/release/hazugi2004/paperlocale)](https://github.com/hazugi2004/paperlocale/releases/latest)
[![PyPI](https://img.shields.io/pypi/v/paperlocale)](https://pypi.org/project/paperlocale/)
[![license](https://img.shields.io/github/license/hazugi2004/paperlocale)](LICENSE)

Verified, layout-preserving academic PDF translation with pluggable model providers and domain-specific terminology packs.

[中文说明](README.zh-CN.md)

![PaperLocale verified workflow](docs/assets/workflow.svg)

The demo below is generated from PaperLocale's own one-page, double-column PDF
fixture. It contains formula text, a vector table, and an embedded image; no
copyrighted paper is redistributed.

![PaperLocale source, translation, and all-page QA demo](docs/assets/demo.gif)

## Status

PaperLocale is under active development. The first release focuses on one strict pipeline:

1. collect translatable segments from a PDF layout engine;
2. translate them with one explicitly selected provider;
3. reject translations that lose formulas, style tags, numbers, units, abbreviations, URLs, DOIs, or required terminology;
4. rebuild the PDF without changing its page geometry;
5. render every page and produce a reviewable QA report.

The project does not promise bitwise-identical typography. Chinese text naturally changes line breaks. Its promise is narrower and testable: preserve the page structure and protected scientific content, and fail before rendering when that contract is broken.

## Implemented providers and gates

- `codex-local`: local-only translation through an authenticated Codex CLI session;
- `antigravity-local`: translation through your authenticated local Antigravity CLI;
- `openai-api`: OpenAI Responses API with your own API key and an explicitly selected model;
- `gemini-api`: Google Gemini Developer API with your own API key and model-specific thinking controls;
- `openai-compatible`: BYOK access to compatible Chat Completions endpoints;
- an auditable manual ChatGPT Web bridge that exports hash-bound prompts and imports
  strict JSON responses without browser login, scraping, or automation;
- `qwen-mt`: BYOK access to Qwen-MT's dedicated translation endpoint, with
  one-segment checkpoints and domain-pack terminology intervention;
- built-in `atmospheric-science` and `ecology` packs with terminology and evaluation cases;
- a resumable `collect -> translate -> validate -> render -> qa -> accept` workflow;
- page geometry, image-object, vector-drawing, blank-page, placeholder, and all-page visual checks.

PaperLocale never reads or copies Codex authentication files. ChatGPT-managed Codex access is for trusted local use only and is not exposed as a public translation API.

List supported Gemini API models and their thinking levels with
`paperlocale provider-models --provider gemini-api`. Select one model and level in the
macOS translation settings or use `--provider gemini-api --model gemini-4-hydrogen
--reasoning-effort medium` with `paperlocale run`. Set `GEMINI_API_KEY` in the launch
environment or pass `--api-key-file /path/to/gemini-key.txt` with a single-line key.
PaperLocale sends the key in the HTTPS authentication header to Google's Gemini API
and leaves it out of run metadata and diagnostics.

## Domain packs

The built-in packs are `atmospheric-science` and `ecology`. Each pack contains a manifest, glossary, prompt rules, and evaluation cases. New disciplines can be added without changing the translation pipeline.

```bash
python -m paperlocale domain-check atmospheric-science
python -m paperlocale domain-check ecology
python -m paperlocale validate-segments \
  --segments segments.jsonl \
  --translations translations.jsonl \
  --domain atmospheric-science
```

Evaluate a real Provider on every public domain case and save candidates next
to their references:

```bash
paperlocale provider-eval \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science \
  --output provider-eval.json
```

The report automatically evaluates only the hard content contract and exact
reference matches. It never treats string similarity as semantic accuracy;
every candidate remains marked for manual domain review.

## Install

Whole-paper translation uses Python 3.11–3.13, BabelDOC 0.8.1 and PyMuPDF 1.28.2. PDF QA also requires Poppler's `pdftoppm`.
Stable PaperLocale releases are published on PyPI through attested Trusted
Publishing. The audited maintainer procedure and release evidence are documented in
[docs/PYPI_PUBLISHING.zh-CN.md](docs/PYPI_PUBLISHING.zh-CN.md).
PaperLocale 0.4.2 adds `--unattended` and the audited repair commands documented
below. To run this checkout, use the normal non-editable install path
`python -m pip install ".[layout]"`.
The v0.4.0 manual ChatGPT Web bridge is documented in
[docs/CHATGPT_WEB_MANUAL.zh-CN.md](docs/CHATGPT_WEB_MANUAL.zh-CN.md) for its
copy/paste workflow and usage-limit boundary.

Version 0.6.2 checks numbers together with their units for both GPT and Qwen.
Registered aliases and equivalent compound notation are allowed; omitted units,
changed scales, and swapped associations fail. Qwen preserves complete source
quantities during its bounded repair. See [release details](docs/releases/v0.6.2.md).

Qwen-MT 0.6.0 protects identifiers by occurrence and uses one bounded source-gap
translation pass if normal output loses markers or violates the content contract.
Unknown, duplicate, or malformed markers invalidate the whole candidate and use
the same bounded recovery; markers returned during recovery still fail.
This may increase API calls and affect fluency; visual and semantic review remain
required. Requests share a 1.1-second minimum interval per provider instance; an
explicit request-rate limit gets at most one retry after a wait of up to 60 seconds.
Use `--api-key-csv /path/to/key.csv` to read a complete, unique `sk-` CSV field for
Qwen-MT without truncating punctuation. This explicit option overrides the key
environment variable and never writes credentials to run metadata.

Install the exact public release with:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install "paperlocale[layout]==0.8.20"
paperlocale --version
paperlocale domain-check atmospheric-science
```

PaperLocale 0.8.20 adds Antigravity CLI and the Gemini Developer API, including model-specific thinking controls. Whole-paper translation preserves verified mathematical glyphs, native PDF link destinations, and table and figure geometry while fitting Chinese captions and notes. New runs use atmospheric-science glossary 2.1.30. See the [release notes](docs/releases/v0.8.20.md) and [macOS setup instructions](macos/README.md). To install this checkout from source, use `python -m pip install ".[layout]"`.

## Quick start

New runs use paragraph frames (`--layout-mode paragraph`). The title, abstract,
main text and figure/table captions are translated. Natural paragraph boundaries
are detected inside PDF text blocks; a paragraph split across pages, columns or
figures is translated once and placed into its corresponding frames. Chinese lines
flow continuously, without artificial spaces or spreading short lines across the
old English lines. Inline citations and supported mathematical glyphs move with
the text using the original font programs; their link targets are preserved.

Figure labels, table cells, standalone formulas, author details, publisher notices
and references remain original. Research acknowledgements, availability statements
and external figure/table captions are translated. Fonts may shrink within each paragraph to 80% of the
source size to fit complete content; `--min-font-size` specifies an explicit floor.
Existing `preserved` and `legacy` runs retain their original engines and caches.

```bash
paperlocale run paper.pdf --run-dir runs/paper
```

To select subscribed local Codex explicitly and keep all output outside the source
directory, use the following command after authenticating Codex on this machine:

```bash
paperlocale run /path/to/paper.pdf --run-dir runs/paper \
  --output-pdf output/paper.zh.pdf --layout-mode paragraph \
  --provider codex-local --model gpt-6-astra --reasoning-effort high \
  --domain atmospheric-science --unattended --no-wait-on-error
```

Rerun the same command to resume compatible checkpoints. `codex-local` requires
a POSIX system and access to the explicitly selected model in the local account.

No manual layout-plan review is required. A complete candidate is created only
after all body translations, layout, protected content, and text readback pass.
Errors save progress and keep the process waiting. After correcting an external
problem, run `paperlocale resume-waiting --run-dir runs/paper`. Transient failures
receive at most one automatic retry; saved translations and refinement responses
are reused without changing the provider.

New runs default to `codex-local`, model `gpt-6-sol`, and reasoning effort
`medium`. Explicit options override these defaults; resumed runs retain their
recorded model. After machine QA passes, the candidate is also saved beside the
source as `paper_translated_by_paperlocale.pdf`. An existing unrelated file is
never overwritten. The terminal prints the error cause, location, and recovery
step immediately, including when a run remains waiting. Use the optional
`paperlocale accept` command if you want to record human visual review.

Paragraph and preserved modes compress the final PDF's page content streams
losslessly and discard unused PDF objects before the final preservation checks.

`qa_generated` marks completion after machine checks. Scanned pages, rotated
body text, and other layouts that fail the preservation checks remain waiting.
See the detailed
[scope and recovery guide](docs/PRESERVED_LAYOUT.zh-CN.md).

### OpenAI API

Set `OPENAI_API_KEY` in the process environment and choose a model available to
your API project that supports Structured Outputs.

```bash
paperlocale run paper.pdf --run-dir runs/paper-openai \
  --provider openai-api --model gpt-5.4
```

The provider sends text segments to `https://api.openai.com/v1/responses` with
response storage disabled. OpenAI API usage is billed separately from ChatGPT.
Long papers are split into requests of at most 10 segments and 4,000 source
characters. A single longer paragraph stays intact in its own request.
An HTTP or connection failure stops at the checkpoint. Rerun with the same
provider and model to resume. The existing one-time correction for rejected
translation content can make an additional request. GPT-5.4 uses low reasoning
effort for this correction. Use `--no-contract-repair` to stop on the first
content error.

## Legacy workflow

The examples below select `--layout-mode legacy`. Existing runs retain their engine.
The macOS installer provides a second environment for pdf2zh-next 2.9.0,
BabelDOC 0.6.2 and PyMuPDF 1.25.2. To set up both modes from this checkout,
install `.[layout]` in a virtual environment, activate it, then run:

```bash
python -m venv "$VIRTUAL_ENV/legacy-layout"
"$VIRTUAL_ENV/legacy-layout/bin/python" -m pip install ".[legacy-layout]"
```

The CLI runs a legacy job in that environment, including QA and PDF repairs.
An explicit `--pdf2zh-bin` selects the checkpoint's engine. Without the managed
environment, install the same PaperLocale version with `[legacy-layout]` next to
that executable. A standalone legacy environment also supports Python 3.10.


For a single non-interactive command that produces a complete candidate PDF,
use `--unattended`. The `codex-local` provider invokes structured
`codex exec --ephemeral` in the background; it does not open or wait for a Codex
conversation window:

```bash
paperlocale run paper.pdf --layout-mode legacy --run-dir runs/paper \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science \
  --unattended
```

The command automatically adopts only deterministic reference matches and
deterministic layout-safety passthroughs, then translates, validates, rebuilds,
and generates all-page machine QA. On success it prints the exact candidate PDF
path under `runs/paper/render_output/`. References remain unchanged under the
default `preserve` policy, and unsafe split layout objects remain byte-for-byte
unchanged with an audit record. A "complete candidate PDF" therefore means that
all pages and collected segments are closed, not that formulas, references, or
unsafe fragments are forcibly converted to Chinese.

A successful unattended run finishes in `qa_generated`. Provider,
content-contract, or machine-QA failures save
progress and keep the process waiting by default. Use `--no-wait-on-error` for
explicit failure exits. PaperLocale never silently switches providers.

The supervised workflow remains available when reference boundaries should be
reviewed manually:

0.5.1 makes Codex return a required short-key object instead of copying long
segment hashes. Hashes stay local; every response key is validated before the
original IDs are restored. Existing validated caches remain reusable. This
prevents hash-transcription failures without fuzzy matching or blind retries.
Other providers retain their existing interfaces; content and PDF checks remain.

In 0.5.0, `run` performs one bounded vector restoration by default; use
`--no-restore-source-vectors` to disable it. Recovery verifies both PDF hashes,
retains a backup, and reruns full QA. Other failures remain explicit. Matching
checks path geometry, style and multiplicity; zero opacity, existing drawings
and text positions are protected.

With `preserve`, deterministic reference regions are copied with their original
glyphs and layout instead of being typeset again. This prevents overlapping or
partially translated bibliographies. Ambiguous or missing reference headings
are not guessed. Existing maps are never silently rewritten; repair a candidate
with `restore-reference-layout --run-dir runs/paper`, then rerun QA and review.
Cross-column publisher continuations are no longer treated as bibliography.
This release does not guarantee lossless output for every unknown layout:
OCR/scans, uncollected source text, formula placement and caption formatting
still require review. Successful machine QA completes the translation in `qa_generated`.

Use the same resumable command to initialize the run, collect layout segments,
translate, validate, rebuild, and generate all-page QA:

```bash
# Uses the authenticated Codex CLI session on this trusted local machine.
paperlocale run paper.pdf --layout-mode legacy --run-dir runs/paper \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science

# The first invocation stops after collection for reference review.
paperlocale confirm-references --run-dir runs/paper \
  --segment-id manually-confirmed-reference-segment-id \
  --confirmed-by "Your name"

# Rerun the original paperlocale run command after confirmation.
paperlocale run paper.pdf --layout-mode legacy --run-dir runs/paper \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science

# Inspect every image under runs/paper/qa/comparisons/ before acceptance.
paperlocale accept --run-dir runs/paper --reviewed-by "Your name"
```

If a stage fails, rerun the same `paperlocale run` command. The manifest resumes
from the last completed stage and every accepted segment is reused, including
valid rows from a batch that also produced rejected candidates. Those candidates
and their contract errors are stored in `rejected_translations.jsonl`.
The command completes in `qa_generated` after machine checks. Resume commands
can omit `--provider` and API credentials once translation is complete.

If a rejected segment is genuinely non-translatable, such as a pure formula or
an author-name list, confirm it explicitly instead of adding artificial Chinese
text or weakening the global CJK gate:

```bash
paperlocale confirm-passthrough --run-dir runs/paper \
  --segment-id confirmed-nontranslatable-segment-id \
  --reason "Pure formula with no translatable prose" \
  --confirmed-by "Your name"
```

The audited map binds the source PDF and `segments.jsonl` hashes. Confirmed
segments must remain byte-for-byte equal to their source, never reach the
Provider, and can safely resolve a rejected partial batch without repeating
already accepted model calls.

Before any Provider call, PaperLocale also compares collected segments with
the source PDF's exact visible page text. A segment that starts or ends inside
the same ASCII word (for example `Figu` + `re ... perio` + `d`), or a short
ASCII segment absent from visible page text, is written to
`segment_safety_review.jsonl` and blocks translation. Inspect that local file,
then confirm every listed ID with `confirm-passthrough`. v0.3.2 deliberately
keeps these objects unchanged; full translation requires upstream adjacent-
object context or merge support.

The default reference policy is `preserve`. PaperLocale writes every segment to
`reference_review.jsonl`, automatically selects only long segments that match
the source PDF's exact `REFERENCES` region, and requires explicit confirmation
before any model call. Automatically matched IDs do not need to be repeated;
omit `--segment-id` when no manual additions are needed. If page columns or
post-reference sections cause a reviewed false positive, repeat
`--exclude-segment-id ID` on `confirm-references`; only IDs from the current
automatic set can be excluded, and every exclusion is recorded in the bound
map. The confirmed map is bound to the source PDF and `segments.jsonl` hashes. Use
`--reference-policy translate-titles` to translate work titles only; reference
rows do not use body-domain glossary gates.

The current released BabelDOC may still re-typeset an unchanged reference
paragraph. The object-level fix is proposed upstream in
[BabelDOC #610](https://github.com/funstory-ai/BabelDOC/issues/610) and
[PR #611](https://github.com/funstory-ai/BabelDOC/pull/611); PaperLocale does
not carry a local PDF overlay workaround while that review is pending.

The schema 4 run manifest binds the domain-pack content hash, provider, model,
reasoning effort, Codex CLI version history, collect/render layout-engine versions,
and any human-confirmed passthrough map. A Codex run therefore requires an explicit
`--model`.

When vector objects disappear, QA records their page, bounding box, and area,
and draws red boxes at the expected locations in both comparison panels. When
the original source paths should remain at those locations, replay only the
exactly missing paths through PaperLocale's controlled command:

```bash
paperlocale restore-source-vectors --run-dir runs/paper \
  --description "Restore source vectors confirmed missing by machine QA"
```

The command requires a current QA report whose source and translated hashes
match the manifest. It only inspects pages where QA records
`source_vector_drawings > translated_vector_drawings`, matches missing paths at
0.01 PDF-point precision, rejects text, page-geometry, or image changes, backs
up the candidate, and records `repair_history`. Other independently repaired
candidates can still use the audited import path:

```bash
paperlocale apply-vector-repair --run-dir runs/paper \
  --repaired-pdf repaired-paper.pdf \
  --description "Restore page 1 link vector icons"
```

The command rejects candidates that alter text, page geometry, or image counts,
backs up the previous PDF, appends `repair_history`, and requires QA and human
acceptance to run again.

If visual review finds a broken caption that cannot be repaired at segment
level, replace only an explicitly reviewed page rectangle:

```bash
paperlocale apply-text-repair --run-dir runs/paper \
  --page 27 \
  --rect 40 120 500 160 \
  --replacement "Figure 5 corrected caption" \
  --font-file /path/to/NotoSansCJKsc-Regular.otf \
  --font-size 9.5 \
  --single-line \
  --description "Repair a split-token figure caption"
```

The command verifies that the font contains every replacement glyph, removes
text only inside the rectangle while preserving page geometry, images, links,
existing vectors, and outside text, and rejects overflow. It subsets the
repair font before embedding it without rewriting existing PDF font programs,
and records the font and subset hashes, byte reduction, before/after text,
geometry, PDF hashes, and backup in `repair_history`. QA and human acceptance
must then run again. Use a locally licensed font and do not commit it to the
repository; a TTF/OTF usually produces cleaner extraction metadata than a font
collection, but every result still goes through the same QA warnings and visual
review. `--single-line` measures the subset font's actual width, ascender, and
descender and rejects a shallow rectangle before modification if the line does
not fit; omit it when normal textbox wrapping is intended.

For a reviewed fragment that must only be removed, pass an explicit empty
replacement and omit the font options:

```bash
paperlocale apply-text-repair --run-dir runs/paper \
  --page 2 --rect 120 29 144 39 --replacement '' \
  --description "Remove a reviewed split-token fragment"
```

Removal mode embeds no font, records `text-removal` in `repair_history`, and
still enforces the same rectangle, outside-text, page, image, link, vector,
backup, QA, and human-acceptance gates. Whitespace-only replacements are
rejected.

Every recorded PDF repair can be reversed from the current chain tail only:

```bash
paperlocale rollback-last-repair --run-dir runs/paper \
  --reason "Remove the last audited repair before rebuilding QA"
```

The command requires the current PDF to match the tail `after_sha256` and its
backup to match `before_sha256`. It restores that exact backup, moves the entry
from `repair_history` to `repair_rollback_history`, returns the run to
`rendered`, and invalidates the old QA and visual-acceptance binding. It cannot
skip newer repairs; run machine QA and full visual review again after rollback.

For a BYOK OpenAI-compatible endpoint:

```bash
export PAPERLOCALE_API_KEY="your-key"
paperlocale run paper.pdf --layout-mode legacy --run-dir runs/paper \
  --provider openai-compatible \
  --base-url https://api.example.com/v1 \
  --model your-model \
  --domain atmospheric-science
```

Remote compatible endpoints must use HTTPS. Plain HTTP is accepted only for
loopback services on `localhost`, `127.0.0.1`, or `::1`.

For Alibaba Cloud Bailian's dedicated Qwen-MT endpoint, keep the API key in an
environment variable and select the explicit provider. The base URL is the API
version prefix and must not include `/chat/completions`:

```bash
export PAPERLOCALE_API_KEY="your-DashScope-key"
paperlocale run paper.pdf --layout-mode legacy --run-dir runs/paper \
  --provider qwen-mt \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen-mt-plus \
  --domain atmospheric-science
```

Qwen-MT receives only one source segment per request. PaperLocale derives its
language codes, domain instruction, and glossary terms from the selected
domain pack, validates every returned segment, and saves each accepted result
before starting the next request. API keys are sent only in the Authorization
header and are never written to the run manifest.

For explicit stage-by-stage control, the same production path remains available
as `init-run -> collect -> reference-review/confirm-references -> optional
confirm-passthrough -> translate -> validate -> render -> qa -> accept`.

See the detailed [Chinese guide](README.zh-CN.md), [ROADMAP](docs/ROADMAP.md), [ARCHITECTURE](docs/ARCHITECTURE.md), [domain-pack guide](docs/DOMAIN_PACKS.zh-CN.md), [Codex for Open Source readiness](docs/CODEX_FOR_OSS_READINESS.zh-CN.md), and [PROVENANCE](docs/PROVENANCE.md).

## Citation and community

Research and teaching users can cite the software through
[`CITATION.cff`](CITATION.cff); GitHub exposes the same metadata through its
“Cite this repository” control. Participation in issues, pull requests, and
reviews follows the [PaperLocale Code of Conduct](CODE_OF_CONDUCT.md).

## Development

Unit tests do not call a model or require the layout engine:

```bash
python -m pip install -e ".[test]"
python -m unittest discover -s tests -v
```

After layout-engine upgrades, run the deterministic full-path smoke test:

```bash
python -m pip install -e ".[legacy-layout,test]"
python scripts/layout_smoke.py \
  --output tmp/layout-smoke-001 \
  --demo-gif tmp/layout-smoke-001.gif
```

The script intentionally stops before visual acceptance and prints the comparison image to inspect.
The scheduled compatibility workflow repeats this real CLI check weekly against
the pinned legacy engine and its current transitive dependencies.

For a local collection of publisher PDFs, run the source-layer preflight without
calling a translation model:

```bash
python scripts/preflight_corpus.py /path/to/source-pdfs \
  --output /path/to/preflight-results --workers 2
```

Each PDF has a resumable result bound to its source hash, implementation, and
MuPDF version. The check exercises layout classification, inline font binding,
actual body-text deletion, and preservation of fixed characters. A nonzero exit
means at least one document needs attention; see `summary.json` and the per-file
evidence. This is not a translation, final pixel check, or visual acceptance.
Normal paragraph translation now performs the same actual-deletion check before
requesting any translation and reuses the validated source layer for rendering.

## Contributing

Start with the scoped [good first issues](https://github.com/hazugi2004/paperlocale/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22), or read [CONTRIBUTING.md](CONTRIBUTING.md). Current entry points cover an ecology domain pack, Ubuntu installation verification, and independent review of the atmospheric-science Provider evaluation.

## License

GNU Affero General Public License v3.0 only. This choice is aligned with the AGPL-licensed PDF layout engines the project is designed to integrate.

0.6.3 fixes scaled-area and URL-only validation without changing either provider implementation. [Release notes](docs/releases/v0.6.3.md).

### Controlled repair and fail-fast runs (0.6.4)

Use `--no-contract-repair --no-restore-source-vectors` with `run` to stop before optional model or vector repair. Successful segments and rejection evidence remain resumable; this does not override retries inside an external provider/CLI. Author names are not prose: inspect the source PDF before using `confirm-passthrough` with the full segment ID.

`apply-text-repair` now preflights Chinese wrapping using the embedded font. `--font-size 8.2 --min-font-size 7.5` explicitly permits shrinking in 0.1 pt steps to the requested floor; without the floor, size stays fixed. The rectangle never grows automatically. Overflow changes no PDF. Re-run `qa`, inspect every page, then `accept` after any repair. Split headings and residual English can still need source-backed local repair even when structural QA passes.


### 0.7.4: explicit cache handoff and local OCR

Use a new run directory with `--import-cache-from OLD_RUN` to reuse validated paragraph
translations while explicitly selecting a new provider/model. Source and anchor identity
are checked; imported provenance and rejected rows are recorded. Old runs are not edited.
Unresolved extraction codes generate local OCR crops and suggestions (installed Tesseract,
or macOS Vision via Swift); OCR never silently rewrites source scientific text.
See [validation and limitations](docs/releases/v0.7.4.md).

### 0.7.5: headings, scientific symbols and numbered paragraphs

See [changes, validation and limits](docs/releases/v0.7.5.md). Existing runs use a new directory with explicit cache import.

## 0.7.7 and the macOS frontend

Fixes split inline subscripts, a reviewed C0-encoded minus, duplicate confidence-band drawing, and caption detection edges. Adds explicit `--no-qa` without claiming acceptance. See the [release notes](docs/releases/v0.7.7.md).

The experimental [macOS native frontend](macos/README.md) selects PDFs, models and reasoning effort. It requires an installed CLI and layout dependencies. Universal 2, macOS 13+; ad-hoc signed, not Apple notarized.

## 应用内修复与统一工作区

新运行默认使用 `~/paperlocale`，可用 `--workspace-dir <目录>` 指定根目录，或用 `--run-dir <已有运行>` 精确续跑。App 支持选择根目录和打开已有运行。

修复台内嵌源 PDF，按页展示规则差异及固定公式标记，支持编辑失败译文、本地校验、保存继续和快照回退。CLI 对应 `repair-choice --choice e --edits-file <片段ID到译文的JSON> --check-only`；省略 `--check-only` 才写入修订。内容门禁通过仍需实际排版、机器 QA 和视觉检查。

## 0.8.2

新增应用内 PDF 对照与译文修订、分类诊断、可配置统一工作区，以及严格缓存恢复、正文识别和图表精度修复。详见 [更新与验证范围](docs/releases/v0.8.2.md)。

## 0.8.1

翻译失败弹窗和 CLI 直接显示片段编号、页码、逐条规则差异、原文及本次失败译文；详见 [更新说明](docs/releases/v0.8.1.md)。

## 0.8.0

自动识别期刊、原句/页码错误诊断、可回退修复菜单，以及 macOS 奶龙图标、滚动奶蛋进度和 PDF 拖放。详见 [使用范围和修复选项](docs/releases/v0.8.0.md)。

本地鲁棒性修复增加模型请求前的实际正文删除与固定字形检查，修正含填充空格的页眉及首页混合栏式排序。原字形重排支持经资源/GID核验的 Type 1/PFA、水平等比 CFF、CID-CFF 和 TrueType；部分未嵌入字体可沿用源 PDF 已使用的字体资源和经字宽消歧的原编码。未知绑定仍明确报错。

新增原字形证据驱动的空白/数学编码处理、零宽合字与重音删除、旋转页可见坐标与链接保持、显式背景水印恢复，以及出版社错误 ActualText 公式占位标签处理。只恢复经过核验的语义，不猜测未知科学字形；原 PDF 不写回。批量预检支持 `--failed-from <summary.json>` 按失败清单续查，断点同时绑定代码和源文件哈希。预检通过仍不代表全文翻译、最终排版或人工验收通过。

## 0.7.8

Soft-hyphen, font-subset and event-unit repairs; macOS provider selection and custom PDF save paths. See [release notes](docs/releases/v0.7.8.md).
