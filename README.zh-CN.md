# PaperLocale

[![tests](https://github.com/hazugi2004/paperlocale/actions/workflows/tests.yml/badge.svg)](https://github.com/hazugi2004/paperlocale/actions/workflows/tests.yml)
[![release](https://img.shields.io/github/v/release/hazugi2004/paperlocale)](https://github.com/hazugi2004/paperlocale/releases/latest)
[![license](https://img.shields.io/github/license/hazugi2004/paperlocale)](LICENSE)

PaperLocale 是一个面向学术论文的可验证保版翻译工具。它的目标不是笼统承诺“原格式完全不变”，而是在明确、可测试的边界内保留页数、页面尺寸、栏位、图片、表格和公式，并在科学信息被破坏时拒绝生成候选 PDF。

![PaperLocale 可验证工作流](docs/assets/workflow.svg)

下方演示由 PaperLocale 自有的一页双栏合成 PDF 生成，其中包含公式文本、矢量表格和嵌入图片，不会再分发任何受版权限制的论文。

![PaperLocale 原文、译文与全页 QA 演示](docs/assets/demo.gif)

## 当前目标

第一条正式生产路径固定为：

1. 从 PDF 版面引擎收集待译片段；
2. 由用户选择翻译 Provider，未指定时使用本机 Codex；
3. 对公式、富文本、数字、单位、缩写、URL、DOI 和领域术语执行硬门禁；
4. 仅使用通过门禁的译文重建 PDF；
5. 渲染全部页面并生成可复核的质量报告。

中文与英文长度不同，因此逐行断行不可能完全相同。PaperLocale 的可检验承诺是：页面结构和受保护科学信息保持闭合；一旦不闭合，就在渲染前失败。

## 已实现能力

- `codex-local`：调用用户本机已登录的 Codex，仅用于可信本地环境；
- `antigravity-local`：调用本机已登录的 Antigravity CLI；
- `openai-api`：使用自备密钥和显式指定的模型调用 OpenAI 官方 Responses API；
- `gemini-api`：使用自备密钥调用 Google Gemini Developer API，可选模型及该模型支持的思考强度；
- `openai-compatible`：使用自备密钥连接兼容 Chat Completions 的接口；
- `chatgpt-web` 人工桥接：把哈希绑定批次粘贴到 ChatGPT 网页端普通 Chat，再导入
  严格 JSON 回复；项目不登录、抓取或自动点击网页；
- `qwen-mt`：由用户自备百炼 API Key，按 Qwen-MT 专用翻译接口的单片段语义调用；
- `atmospheric-science`：内置 18 条大气科学固定术语和 5 个回归案例；
- `ecology`：内置生态学固定术语和 5 个回归案例；
- `collect -> translate -> validate -> render -> qa -> accept`：有清单、有断点、不可跳步的单向工作流；
- 页数、MediaBox、CropBox、图片对象、矢量表格/图形、空白页和内部占位符机器检查；
- 所有页面的原文—译文并排 PNG，必须显式记录人工视觉验收。

项目不会读取、复制或记录 `~/.codex/auth.json`。Codex 会员额度不会被包装成公共 API。

`paperlocale provider-models --provider gemini-api` 可离线查看随 CLI 提供的 Gemini 模型及档位。实际请求由 Google Gemini Developer API 按项目权限和配额处理。
在 macOS 翻译设置选择「Gemini API」，或在 `paperlocale run` 中指定
`--provider gemini-api --model gemini-4-hydrogen --reasoning-effort medium`。
密钥可由启动环境的 `GEMINI_API_KEY` 提供，也可用
`--api-key-file /path/to/gemini-key.txt` 指定单行文本文件。密钥用于 Google
官方接口的 HTTPS 请求头鉴权，运行清单和诊断均省略密钥。

## 领域包

当前内置领域包包括 `atmospheric-science` 和 `ecology`，每个包都包括固定术语、保护规则、翻译约束和回归案例。后续医学、地学等领域只需新增领域包，不修改翻译核心。

可以用真实 Provider 翻译全部公开案例并生成参考译文—候选译文报告：

```bash
paperlocale provider-eval \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science \
  --output provider-eval.json
```

报告只自动判定内容硬合同和是否与参考译文逐字一致，不把字符串相似度冒充语义准确率；每条候选仍明确要求领域人员人工复核。

## 安装

整篇翻译采用 Python 3.11–3.13、BabelDOC 0.8.1 和 PyMuPDF 1.28.2。PDF 检查还需要 Poppler 的 `pdftoppm`：macOS 可执行 `brew install poppler`，Ubuntu 可执行 `sudo apt-get install poppler-utils`。
PaperLocale 稳定版本通过带数字 attestation 的 Trusted Publishing 发布到 PyPI；
维护者发布流程与公开核验证据见 [PyPI 发布手册](docs/PYPI_PUBLISHING.zh-CN.md)。
PaperLocale 0.4.2 增加下文所述的 `--unattended` 与可审计修复命令；运行
当前检出请使用普通非 editable 安装：`python -m pip install ".[layout]"`。
v0.4.0 网页桥接的操作与额度边界见
[ChatGPT 网页端人工翻译桥接](docs/CHATGPT_WEB_MANUAL.zh-CN.md)。

可按以下方式安装精确公开版本：

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install "paperlocale[layout]==0.8.20"
paperlocale --version
paperlocale domain-check atmospheric-science
```

当前源码的 `layout` 依赖组用于整篇翻译。旧模式的安装方法见下方兼容环境说明。

PaperLocale 0.8.20 支持 Antigravity CLI 和 Gemini Developer API，Gemini 可按模型选择思考强度。整篇保版改进数学符号、原生链接、表注及窄栏排版，保留原有图表。新任务加载大气科学术语库 2.1.30。[发行说明](docs/releases/v0.8.20.md) · [macOS 安装步骤](macos/README.md)

从当前源码安装时，使用 `python -m pip install ".[layout]"`。

## 开始翻译

新运行默认采用段落框模式（`--layout-mode paragraph`），翻译标题、摘要、正文（含方法）和图注/表注。先按原文缩进、行距与标题样式拆分自然段，再将跨页、跨栏或被图片分隔的同一段联合翻译，写回对应物理框。中文连续换行，不分散到每条旧英文行，不插入汉字间空格。行内引文和已支持的数学字形使用原字体随正文移动，链接目标保留、点击区域同步移动。

图中文字、表内文字、独立公式、作者与机构、出版商声明及参考文献保留原文；致谢、数据可用性等研究文本和图表外部题注译为中文。为容纳完整内容，每段字号最多缩小到原字号的80%；可用 `--min-font-size` 明确指定下限。既有 `preserved` 和 `legacy` 运行继续使用原模式及缓存。

```bash
paperlocale run paper.pdf --run-dir runs/paper
```

本机已登录 Codex 后，可明确选择订阅模型，并把断点和译文都放到来源目录之外：

```bash
paperlocale run /path/to/paper.pdf --run-dir runs/paper \
  --output-pdf output/paper.zh.pdf --layout-mode paragraph \
  --provider codex-local --model gpt-6-astra --reasoning-effort high \
  --domain atmospheric-science --unattended --no-wait-on-error
```

中断后重复同一命令可复用兼容断点。`codex-local` 要求 POSIX 系统及本机账号拥有所选模型的访问权限。

无需核对或修改版面计划。全部正文通过内容、排版、保护区和回读检查后才生成完整候选；错误会保存断点并保持等待，不生成有缺口的 PDF。外部问题修正后，执行 `paperlocale resume-waiting --run-dir runs/paper` 继续。瞬时网络故障最多自动重试一次，已有翻译与精炼答复继续复用，不切换模型。

新运行默认使用 `codex-local`、`gpt-6-sol` 和 `medium`；显式参数可覆盖，已有断点沿用记录的模型与档位。机器 QA 通过后，候选译文同时写到原 PDF 所在目录，文件名为 `原文件名_translated_by_paperlocale.pdf`。若同名文件不属于当前运行，程序拒绝覆盖。报错时当前命令行窗口立即显示原因、位置和处理办法，即使任务保持等待也无需先搜索 JSON。通过机器检查即完成翻译。如需记录人工复核，可另行执行 `paperlocale accept`。

段落和保版模式在最终完整性检查前无损压缩页面内容流，并清理输出 PDF 中未使用的对象。

状态 `qa_generated` 表示译文通过机器检查并可导出。扫描件、旋转正文和无法通过安全检查的版面会保持等待。详细范围、恢复方式与验收证据见[源版面翻译](docs/PRESERVED_LAYOUT.zh-CN.md)。

### OpenAI 官方 API

在进程环境中设置 `OPENAI_API_KEY`，并指定 API 项目有权使用、支持结构化输出的模型。

```bash
paperlocale run paper.pdf --run-dir runs/paper-openai \
  --provider openai-api --model gpt-5.4
```

程序向 `https://api.openai.com/v1/responses` 发送待译文本，请求关闭响应存储。OpenAI API 按用量单独计费。每次最多发送 10 段及 4000 个源文字符，超过字符上限的单段保持完整并独立发送。HTTP 或连接故障会保留断点，修正后用相同的服务和模型继续。译文未通过内容校验时，修复流程可额外调用一次同一模型，GPT-5.4 在这次返修中使用低强度推理。使用 `--no-contract-repair` 可在首次内容校验失败时停止。

## 旧引擎工作流

以下教程适用于 `--layout-mode legacy`。既有断点自动沿用原引擎。macOS 安装脚本会创建兼容环境，内含 pdf2zh-next 2.9.0、BabelDOC 0.6.2 和 PyMuPDF 1.25.2。源码安装时，先在虚拟环境安装 `.[layout]`，激活该环境后运行以下命令。

```bash
python -m venv "$VIRTUAL_ENV/legacy-layout"
"$VIRTUAL_ENV/legacy-layout/bin/python" -m pip install ".[legacy-layout]"
```

主 CLI 会将旧任务连同 QA 和 PDF 修复移交给该环境。若断点使用其他引擎，可通过 `--pdf2zh-bin` 明确指定。手动安装且没有上述子环境时，应在该引擎所在环境安装同一版本的 `paperlocale[legacy-layout]`。单独安装旧模式时也可使用 Python 3.10。


如果希望输入一条命令后直接得到整篇候选 PDF，使用 `--unattended`。
`codex-local` 会在后台调用结构化的 `codex exec --ephemeral`，不打开、
不等待任何 Codex 对话窗口：

```bash
codex login
paperlocale run paper.pdf --layout-mode legacy \
  --run-dir runs/paper \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science \
  --unattended
```

命令会连续完成初始化、片段收集、确定性参考文献映射、必要的版面
安全透传、全文翻译、内容门禁、PDF 重建和全页机器 QA。成功后直接
打印原 PDF 同目录候选 PDF 的精确路径。默认
`preserve` 策略仍保留参考文献；被确定性判定为不能安全独立翻译的
碎片也会原样保留并在清单中留痕。因此“完整候选 PDF”表示所有页面和
片段都已闭合，不表示参考文献、公式或碎片会被强行改成中文。

无人值守翻译通过机器检查后进入 `qa_generated`，可以直接导出。如果 Provider、内容合同或机器 QA 失败，默认保存断点并保持等待；
使用 `--no-wait-on-error` 才会报错退出。不会静默切换 Provider。

以下是需要人工复核参考文献边界的受监督模式。

0.5.1 的 Codex Provider 不再要求模型复写长哈希，而是填充必填短键对象。
原始片段哈希留在本地，严格校验短键后恢复绑定；既有合格缓存继续复用。
该修复从传输结构上避免哈希漏抄，不做模糊匹配或盲目重试；其它 Provider
接口、内容合同及 PDF 验收门禁保持不变。

0.5.0 的 `run` 默认执行一次有界矢量恢复，无需额外记忆修复开关；
可用 `--no-restore-source-vectors` 禁用。恢复只消费当前源/译 PDF 哈希绑定的
纯矢量减少错误，保留备份并重新执行完整 QA；其他错误仍须明确处理。
路径匹配同时比较形状、样式和重复次数，保留透明度 0，并保护原有文字位置及图形。

`preserve` 策略现在直接复制可确定的源参考文献区域，保留原字形、行距和双栏
布局，避免书目被再次排版、混译或相互覆盖。没有唯一标题的区域不会被猜测。
旧运行的书目映射不会静默重写；可用 `restore-reference-layout --run-dir runs/paper`
修复已生成候选，然后重新 `qa` 和逐页复核。跨栏说明续文的识别已修正。
源文字存在但未被引擎正确收集、图注的公式对象错位、扫描件/OCR 与复杂公式
仍需专门核验；本版本不宣称任意未知版式均可无损自动完成。
机器 QA 成功后进入 `qa_generated` 并完成翻译。

使用同一条可断点续跑命令推进初始化、片段收集、翻译、内容门禁、PDF 重建和全页 QA。使用本机 Codex 登录态：

```bash
codex login
paperlocale run paper.pdf --layout-mode legacy \
  --run-dir runs/paper \
  --provider codex-local \
  --model gpt-5.6-sol \
  --reasoning-effort high \
  --domain atmospheric-science
```

默认参考文献策略是 `preserve`。首次运行会在收集片段后生成
`reference_review.jsonl` 并明确停止，不会根据片段顺序、作者年份或 DOI 密度
猜测参考文献。检查清单后，把没有被确定性匹配、但经你确认属于参考文献的
片段 ID 逐个补充：

```bash
paperlocale confirm-references \
  --run-dir runs/paper \
  --segment-id 需要补充的片段ID \
  --segment-id 另一个片段ID \
  --confirmed-by "你的名字"
```

已经确定性匹配的 ID 会自动纳入，不需要重复填写；没有额外片段时可省略所有
`--segment-id`。若栏布局或 References 后续章节造成经人工确认的自动误匹配，
可在 `confirm-references` 中重复使用 `--exclude-segment-id ID`；它只能排除
当次自动集合中的 ID，且每项排除都会记入映射。确认后重新执行原来的
`paperlocale run` 命令即可继续。映射会
绑定源 PDF 与 `segments.jsonl` 的哈希，翻译开始后不能静默修改。

如需只翻译参考文献中的作品标题，在原运行命令中显式添加
`--reference-policy translate-titles`。作者、年份、期刊、卷期页码、DOI 和 URL
仍受保留约束，参考文献不会套用正文专业术语门禁。

当前已发布 BabelDOC 仍可能对“译文等于原文”的参考文献重新排版。对象级修复已
提交到上游 [Issue #610](https://github.com/funstory-ai/BabelDOC/issues/610) 和
[PR #611](https://github.com/funstory-ai/BabelDOC/pull/611)；等待上游审查期间，
PaperLocale 不用本地 PDF 区域覆盖伪装成真正的 preserve。

使用 OpenAI-compatible 接口时，`--base-url` 应包含服务的 API 版本前缀，省略末尾的 `/chat/completions`。

```bash
export PAPERLOCALE_API_KEY="你的密钥"
paperlocale run paper.pdf --layout-mode legacy \
  --run-dir runs/paper \
  --provider openai-compatible \
  --base-url https://api.example.com/v1 \
  --model your-model \
  --domain atmospheric-science
```

远程端点必须使用 HTTPS，避免 API Key 经明文网络发送。只有
`localhost`、`127.0.0.1` 和 `::1` 等本机 loopback 服务可以使用 HTTP。

如需使用阿里云百炼 Qwen-MT 专用翻译模型，密钥仍只放在环境变量中，
`--base-url` 填 API 版本前缀，不要包含 `/chat/completions`：

```bash
export PAPERLOCALE_API_KEY="你的-DashScope-Key"
paperlocale run paper.pdf --layout-mode legacy \
  --run-dir runs/paper \
  --provider qwen-mt \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --model qwen-mt-plus \
  --domain atmospheric-science
```

0.6.2 为 GPT 和 Qwen 同时增加数值与单位配对校验，允许已登记的单位别名
及等价复合写法，拒绝遗漏、倍率改变及配对交换。Qwen 的有界恢复保护完整
原文量值；新门禁发现的失效缓存先归档再单独重译。详见[发布说明](docs/releases/v0.6.2.md)。

0.6.0 对 URL（含版面断行）、公式、数字和科学缩写按出现位置保护。若整段
返回缺少标记或还原后仍不满足内容合同，仅进行一次原文间隙分段翻译，并由
本地保留受保护项的位置；分段及整段仍通过原有门禁。分段修复会增加 API
调用数，也可能影响句子流畅度，候选 PDF 仍须视觉和语义复核。未知、重复或改写的
保护标记会使整份候选作废，并触发同一次原文间隙恢复；恢复请求再次返回
异常标记时立即停止，不自动放宽数字、术语或公式检查。

请求默认至少间隔 1.1 秒（同一 Provider 实例内），对明确的 `limit_requests`
限流最多等待 60 秒并重试一次；跨进程共享账户配额仍可能触发限流。401 等
业务错误不重试。此行为遵循[百炼限流说明](https://www.alibabacloud.com/help/en/model-studio/rate-limit)。

若密钥存在 CSV 中，可在上述命令加 `--api-key-csv /path/to/key.csv`。该选项
仅适用于 qwen-mt，读取唯一完整的 `sk-` 字段并优先于环境变量；不会用正则
截取密钥字符，也不输出或写入清单。含多个不同密钥或内部空白时拒绝猜测。

Qwen-MT 每次只接收一个源片段；PaperLocale 从领域包读取语言、学科提示和
术语干预，每条译文通过门禁后立即原子保存，再调用下一条。API Key 只放在
Authorization header，不写入运行清单。

打开 `runs/paper/qa/comparisons/` 逐页核对。确认页面结构、表格、图片、公式和中文断行可接受后，记录验收：

```bash
paperlocale accept --run-dir runs/paper --reviewed-by "你的名字"
paperlocale status --run-dir runs/paper
```

运行中断后，重新执行同一条 `paperlocale run` 命令即可：清单会从最后完成的阶段继续，已通过门禁的译文会从 `translations.jsonl` 复用。同批个别译文失败时，其他合格结果仍会原子保存，失败候选和具体原因写入 `rejected_translations.jsonl`。翻译完成后的续跑可以省略 `--provider` 和 API 凭据。`run` 在机器核验通过后以 `qa_generated` 完成。已有运行沿用清单记录的 Provider。

如果失败片段确实不是可翻译正文，例如纯公式或作者姓名串，不要添加“公式：”
等虚构中文，也不要放宽全局中文门禁。人工检查原文和失败候选后，显式确认透传：

```bash
paperlocale confirm-passthrough \
  --run-dir runs/paper \
  --segment-id 已确认无需翻译的片段ID \
  --reason "纯公式，没有可翻译正文" \
  --confirmed-by "你的名字"
```

`passthrough_map.json` 会绑定源 PDF 和 `segments.jsonl` 哈希，并逐条记录原因、
确认人和时间。透传片段必须与原文逐字相同、不会发送给 Provider；部分批次失败后
补充确认时，已保存的其他译文仍会复用。

每次调用 Provider 前，PaperLocale 还会把片段与源 PDF 的精确可见页文本比较。
若片段首尾落在同一个 ASCII 单词内部（例如固定 `Figu` + 待译 `re…perio` +
固定 `d`），或短 ASCII 片段完全不在可见页文本中，运行会把证据写入
`segment_safety_review.jsonl` 并停止。逐条检查后，用上面的
`confirm-passthrough` 确认清单中全部 ID。v0.3.2 选择原样保留这些对象；完整翻译
需要上游提供相邻对象上下文或合并能力，不能靠提示词猜测。

schema 4 运行清单会记录 PaperLocale 版本、领域包内容哈希、Provider、模型、推理强度、Codex CLI
版本与断点间的 CLI 版本历史、collect/render 使用的版面引擎版本，以及人工透传映射的哈希。`codex-local`
因此要求显式提供 `--model`；没有填写推理强度时会如实记录为空，不伪造实际设置。

若机器 QA 报告矢量对象减少，报告会列出缺失对象的页码、边界框和面积，并在对照图两侧用红框标出位置。若这些位置应保留源 PDF 的原始路径，可使用 PaperLocale 内置的受控重放：

```bash
paperlocale restore-source-vectors \
  --run-dir runs/paper \
  --description "恢复机器 QA 确认缺失的源矢量路径"
```

该命令要求当前 QA 报告的源/译哈希与 manifest 一致，并且只检查 QA 中
`source_vector_drawings > translated_vector_drawings` 的页面；随后仅重放按
0.01 PDF 点边界缺失的源路径，仍拒绝文字、页尺寸或图片变化，备份原候选并
写入 `repair_history`。完成独立文件形式的其他矢量修复后，仍可使用受控导入命令：

```bash
paperlocale apply-vector-repair \
  --run-dir runs/paper \
  --repaired-pdf repaired-paper.pdf \
  --description "恢复第 1 页链接矢量图标"
```

该命令拒绝改变文字、页尺寸或图片数量的候选，备份修复前 PDF 并写入 `repair_history`；导入后必须重新执行 `qa` 和 `accept`。

若逐页视觉复核发现无法在片段层修复的损坏图注，可只替换一个已经人工确认的页面
矩形：

```bash
paperlocale apply-text-repair \
  --run-dir runs/paper \
  --page 27 \
  --rect 40 120 500 160 \
  --replacement "图5 农业干旱评估" \
  --font-file /path/to/NotoSansCJKsc-Regular.otf \
  --font-size 9.5 \
  --single-line \
  --description "修复跨对象碎裂图注"
```

坐标采用 PyMuPDF 的 PDF 点坐标（左、上、右、下）。命令会先确认字体包含全部替换
字形和文字能够放入矩形，只删除矩形内文字，并核对页尺寸、图片、链接、既有矢量及
矩形外文字没有受损。外部字体必须在嵌入前独立完成子集化，不会顺带重写 PDF 已有
字体程序；清单记录原字体与子集哈希、子集前后字节、修复前后文字、矩形、PDF 哈希
和旧 PDF 备份。完成后仍必须重新执行 `qa` 和 `accept`。字体须由用户在本机合法
取得，不能提交到仓库；TTF/OTF 通常比字体集合产生更干净的抽取元数据，但任何
CMap 警告和最终视觉效果仍由同一 QA 流程检查。`--single-line` 会按子集字体
实际宽度、升部和降部验证一行能否放入浅矩形；若不应禁止自动换行，则不要传入该参数。

若损坏对象只是已确认的孤立残片（例如固定首字母与可译对象切分后遗留
`limate`），可显式传入空 replacement：

```bash
paperlocale apply-text-repair \
  --run-dir runs/paper \
  --page 2 \
  --rect 120 29 144 39 \
  --replacement '' \
  --description "删除已核对的孤立英文残片"
```

只删除模式不需要 `--font-file` 或 `--font-size`，不会嵌入空字体子集；
清单以 `text-removal` 独立记录。只包含空格的 replacement 仍会被拒绝。

所有已记录的 PDF 修复都只能从当前修复链尾逆序回滚：

```bash
paperlocale rollback-last-repair \
  --run-dir runs/paper \
  --reason "移除最后一次审计修复并重新生成 QA"
```

命令要求当前 PDF 匹配链尾 `after_sha256`，绑定备份匹配 `before_sha256`；
恢复后把该项从 `repair_history` 移入 `repair_rollback_history`，将运行退回
`rendered`，并解除旧 QA 与人工验收绑定。它不能跳过更新的修复；回滚后必须
重新执行机器 QA 和完整逐页视觉验收。

需要逐阶段控制时，仍可使用同一生产路径的 `init-run -> collect -> reference-review/confirm-references -> 可选 confirm-passthrough -> translate -> validate -> render -> qa -> accept` 命令序列。

## 领域包扩展

领域包是一个不执行代码的目录，包含：

```text
your-domain/
├── manifest.json
├── prompt.txt
├── glossary.tsv
└── eval_cases.jsonl
```

复制 `src/paperlocale/packs/atmospheric-science/` 后修改内容，再运行：

```bash
paperlocale domain-check /path/to/your-domain
```

四个文件的原始字节与文件名共同生成内容 SHA-256；只修改内容而不提高版本号，也不会绕过运行清单的续跑身份检查。字段、门禁和贡献要求见 [领域包指南](docs/DOMAIN_PACKS.zh-CN.md)。实施进度见 [路线图](docs/ROADMAP.md)，申请证据边界见 [Codex for Open Source 准备清单](docs/CODEX_FOR_OSS_READINESS.zh-CN.md) 与 [申请草稿](docs/CODEX_FOR_OSS_APPLICATION_DRAFT.zh-CN.md)，安全与订阅边界见 [安全策略](SECURITY.md)。

## 引用与社区规范

在研究或教学中使用本项目时，可通过 [`CITATION.cff`](CITATION.cff) 获取机器可读
引用元数据；合并到默认分支后，GitHub 仓库侧栏也会显示 “Cite this repository”。
参与 Issue、PR 和评审须遵守 [PaperLocale Code of Conduct](CODE_OF_CONDUCT.md)。

## 当前证据边界

- 离线单元测试覆盖内容合同、Provider 接口（包括模拟的 Antigravity CLI 和 Gemini API）、ChatGPT 网页人工桥接、单片段批处理边界、Provider 评估、无人值守与受监督断点续跑、Codex CLI 版本漂移审计、受控源矢量重放与链尾回滚、双栏参考文献空间边界、自动误匹配显式排除、参考文献与透传映射、碎词安全审查、领域包身份、PDF 哈希绑定、图片/矢量对象门禁、受控单行/多行文字修复、页面 QA、隔离环境入口和演示产物；
- 本地已用 `pdf2zh-next 2.9.0` 跑通合成 A4 双栏 PDF 的收集、查表重建和逐页 QA；
- 版面兼容性夹具包含公式占位、矢量表格与嵌入图片；源文/译文均为 1 个图片对象和 8 次矢量绘制；
- v0.3.3 两页中文文字修复夹具将 23,278,008 字节原始字体独立子集化为 22,912 字节，最终 PDF 为 19,594 字节；机器 QA 为 0 errors / 0 warnings，并已逐页视觉验收。两类夹具均为项目自有，不提交任何受版权限制的论文；
- “保版”不等于像素完全一致。中文长度变化会改变行内断行，因此最终候选必须人工逐页核对。

## 开发与版面兼容性检查

单元测试不调用模型，也不要求安装版面引擎：

```bash
python -m pip install -e ".[test]"
python -m unittest discover -s tests -v
```

上游版面引擎升级后，用自有合成 PDF 跑完整闭环：

```bash
python -m pip install -e ".[legacy-layout,test]"
python scripts/layout_smoke.py \
  --output tmp/layout-smoke-001 \
  --demo-gif tmp/layout-smoke-001.gif
```

脚本不会自动执行 `accept`。机器检查通过后仍应打开它打印的逐页对照图。
每周兼容性工作流使用固定的旧引擎及当前可解析的传递依赖，重复运行真实 CLI 闭环。这是对上游接口假设的持续验证，不代表上游已经作出稳定性承诺。

## 参与贡献

可以从已有的 [good first issues](https://github.com/hazugi2004/paperlocale/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) 开始，或阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。当前入口包括生态学领域包、Ubuntu 安装复核和大气科学 Provider 评估独立复核。

0.6.3 修复面积倍率与纯网址校验误判；两条 Provider 实现均未改动。 [Release notes](docs/releases/v0.6.3.md).

### 可控修复与首错即停（0.6.4）

`run` 增加 `--no-contract-repair`，与 `--no-restore-source-vectors` 一起使用时，遇到内容或矢量 QA 错误就停止，不执行可选模型/矢量修复。合格片段与失败证据先保存；不控制外部 Provider/CLI 内部的网络重试。`translate` 和 `translate-segments` 也支持关闭模型修复。作者姓名必须先核对原 PDF，再通过完整片段 ID 执行 `confirm-passthrough`，不放宽正文中文门禁。

`apply-text-repair` 使用实际嵌入字体预检中英混排换行；可显式指定 `--font-size 8.2 --min-font-size 7.5`，允许按 0.1 pt 缩小至下限。默认不缩小、不自动扩大矩形；放不下时保留原 PDF。修复后仍须 `qa -> 逐页视觉复核 -> accept`。标题拆分、残留英文与作者版面问题仍可能需要依据源 PDF 局部修复，结构 QA 通过不代表翻译完成。


### 0.7.4 补丁：恢复与局部 OCR

遇到旧运行的模型额度耗尽或新版分类变化，可用新的运行目录，增加
`--import-cache-from 旧运行目录` 并明确指定新 Provider、模型和推理档位。
只复用源文字及公式锚点一致、通过当前内容门禁的译文，拒收项与来源写入
`cache_handoff.json`，旧运行保持原样。

提取层遇到无法由源字形证据解释的控制码时，只裁剪异常的待译区域做本地 OCR。
已安装 Tesseract 时使用英文识别；macOS 可用 Swift 调用系统 Vision。
`local_ocr/` 中保留裁剪图、提取文本及识别建议；不会把 OCR 猜测直接写入原文。
`translation_coverage.json` 记录实际翻译范围，机器 QA 通过后仍需语义及逐页视觉复核。
详见 [0.7.4 说明](docs/releases/v0.7.4.md)。

### 0.7.5：完整标题、科学符号与编号段落

修复斜体标题漏译、科学符号乱码及编号段落内的大块空白。符号仅按已核验的原字体轮廓精确恢复；未知字形不猜测。旧运行使用新目录显式导入合格缓存。详见 [修复与限制](docs/releases/v0.7.5.md)。

## 0.7.7 与 macOS 应用

本版修复上下标拆散、异常减号、置信带重复叠画和图注边界误判。新增显式 `--no-qa`，不会把未检查 PDF 标记为通过。详见 [0.7.7 发布说明](docs/releases/v0.7.7.md)。

[macOS 原生前端测试版](macos/README.md) 支持选择 PDF、模型和推理强度，需要本机 CLI 及翻译依赖。Universal 2、macOS 13+；只有 ad-hoc 签名，没有 Apple 公证。

## 0.8.1

翻译失败弹窗和 CLI 直接显示片段编号、页码、逐条规则差异、原文及本次失败译文；详见 [更新说明](docs/releases/v0.8.1.md)。

## 0.8.0

自动识别期刊、原句/页码错误诊断、可回退修复菜单，以及 macOS 奶龙图标、滚动奶蛋进度和 PDF 拖放。详见 [使用范围和修复选项](docs/releases/v0.8.0.md)。

## 0.7.8

修复软连字符、同名字体子集和事件单位误判；App 新增服务选择与 PDF 保存位置。命令行可使用 `--output-pdf /路径/译文.pdf`。详见 [发布说明](docs/releases/v0.7.8.md)。
