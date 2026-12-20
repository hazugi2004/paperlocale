"""面向修复台的稳定分类。分类说明不代替原始校验原因，也不放宽内容合同。"""

from subprocess import TimeoutExpired

LAYOUT_CAPACITY_GUIDANCE = (
    '请保留网址、数值和单位。长网址附近可先调整标点或语序，也可在保持原意的前提下精炼译文。'
    '采用修订后会重新检查实际排版。'
)

RULES = {
    'preservation.pixels': ('source.pixels', '保护区像素差异', '查看 PDF 中高亮的实际差异范围；重新分析版面后仍须重新通过保护检查，不能直接忽略该错误。'),
    'preservation.readback': ('source.readback', '译文写入与回读差异', '比较应写入文本和实际回读文本；多出字符可能是另一段重叠，不能仅删除原文来消除报错。'),
    'character': ('content.character', '不可见控制字符', '查看字符码点和上下文；若源文不存在，纠正模型插入的字符；若源文也存在，先核对 PDF 字形，不能猜测科学符号。'),
    'formula': ('content.anchor', '固定公式或引用锚点', '按原文顺序保留全部 {vN} 标记；在 PDF 对照中核对其对应公式或引用，不猜测标记位置。'),
    'restored_content unexpected placeholder': ('content.anchor', '多余占位符', '对照原文，将多余标记所在处恢复为正常译文，并保留原文已有的固定标记。'),
    'restored_content': ('content.anchor', '锚点及还原后的句子结构', '核对锚点顺序和还原后的括号；编辑失败译文时不要重复添加锚点已经包含的括号。'),
    'figure_panel': ('content.figure_panel', '分图编号', '在相应科学对象的图注中恢复缺失的分图字母，逐组保留原文中的编号。'),
    'caption_label': ('content.caption_label', '图表题标签', '只翻译标题标签一次，保留图表的类型、修饰和编号。'),
    'number': ('content.number', '数字保留', '逐项对照缺失数字和原句；核对年代、阈值、精度及正负号后修改译文。'),
    'quantity_review': ('content.quantity_review', '统计分母待核对', '比较原句影响统计范围的限定语，逐项核对这一处分母与对应数值。'),
    'quantity': ('content.quantity', '数值与单位配对', '保持数值与对应单位相邻且含义一致；单位不能串到另一处数字上，也不能自行换算。'),
    'unit': ('content.quantity', '单位保留', '对照源 PDF 核对单位及上下标，保留数值和单位的对应关系。'),
    'abbreviation': ('content.abbreviation', '缩写保留', '保留指出的缩写及出现次数；即使展开为中文全称，仍需在对应位置保留原缩写。'),
    'scientific_literal': ('content.expression', '科学表达式', '逐字核对表达式中的字母、运算符、小数点及下标，不能凭语义猜补。'),
    'style': ('content.structure', '样式标记顺序', '保持原文样式标记成对且顺序一致，只编辑标记之间的译文。'),
    'url': ('content.identifier', '网址保留', '将原文网址完整保留，勿翻译、断词或改变链接字符。'),
    'doi': ('content.identifier', 'DOI 保留', '逐字保留原文 DOI。'),
    '领域术语缺失': ('content.terminology', '领域术语', '按提示使用当前领域包指定的术语，保留原文科学含义。'),
    '长正文片段缺少中文译文': ('content.language', '缺少中文正文', '输入完整中文译文；若实际为无需翻译的作者或出版信息，核对 PDF 后明确保留原文。'),
    '编号小节标题缺少中文译文': ('content.language', '缺少中文标题', '翻译小节标题中的普通词，保留编号和真实科学缩写。'),
    '译文为空': ('content.empty', '空译文', '填写完整译文并保留全部固定标记。'),
}


def rule_detail(message: str) -> dict:
    if '字体缺少字形' in message:
        return {'code': 'layout.font', 'title': '字体字形覆盖', 'message': message,
                'guidance': '查看原 PDF 中的真实符号；若属于原生公式，使用重新分析版面；若是译文字符，选择覆盖该字符的字体或纠正错误输入。不能猜换数学符号。'}
    if '无法放入段落框' in message:
        return {'code': 'layout.capacity', 'title': '段落容量', 'message': message,
                'guidance': LAYOUT_CAPACITY_GUIDANCE}
    key = next((key for key in RULES if message.startswith(key)), None)
    code, title, guidance = RULES.get(key, ('content.other', '内容校验', '结合原文、失败译文和具体规则修订；校验通过后仍会检查实际排版。'))
    return {'code': code, 'title': title, 'message': message, 'guidance': guidance}


def classify(error: Exception, category: str) -> dict:
    message = str(error).lower()
    if category == 'cache' or message == '缓存领域包不一致':
        values = ('cache.incompatible', '旧译文缓存无法导入', '可跳过这次旧缓存导入，从当前断点继续。已核验并写入当前运行的译文仍可复用。')
    elif category == 'translation':
        values = ('content.validation', '译文内容校验', '可在本窗口编辑失败译文并校验；合格片段继续复用。')
    elif category == 'layout' and '字体缺少字形' in message:
        values = ('layout.font', '中文字体缺字', '核对缺少的具体字符，纠正译文控制字符或在应用设置选择包含该字形的中文字体；缩小字号无效。')
    elif category == 'layout':
        values = ('layout.capacity', '译文放不进原段落框', LAYOUT_CAPACITY_GUIDANCE)
    elif category in {'extraction', 'source-glyph', 'preservation'}:
        values = ('source.'+category, '源 PDF 提取或保护', '先到原文查看异常。可唯一定位到待译区块时，可保留该区块原文并继续；结果会标为部分翻译。')
    elif any(t in message for t in ('源 pdf 不存在', '源 pdf 在运行初始化后发生变化', '已绑定另一份源 pdf')):
        values = ('source.identity', '源 PDF 缺失或已更改', '重新打开原来的 PDF 可恢复其断点。若要翻译修改过的文件，请为它新建运行。')
    elif any(t in message for t in ('与复核者刚审阅的版本不同', '译文 pdf 在 render 后发生变化', 'rendered_pdf 不存在')):
        values = ('candidate.changed', '候选 PDF 已更改', '重新查看当前运行和候选；若该候选已删除或手工改写，可重新分析同一源 PDF。')
    elif any(t in message for t in ('qa 报告', '机器 qa 与当前', '源版面保护报告与当前')):
        values = ('candidate.review', '候选检查记录需要更新', '在审校面板重新运行机器检查；确认当前候选后再验收。')
    elif any(t in message for t in ('版面计划', '旧计划', '回读译文', '像素改变')):
        values = ('source.plan' if '计划' in message else 'source.preservation', '版面计划或输出一致性', '核对原页和具体区域；提取规则更新后可在应用内重新分析并导入合格缓存。无法证明内容完整时保留断点，不能绕过保护。')
    elif isinstance(error, PermissionError):
        values = ('file.permission', '路径不可写或不可读', '在应用内更换可写工作区或保存位置，或选择可读取的 PDF。')
    elif isinstance(error, FileExistsError):
        values = ('file.output_conflict', '输出文件冲突', '在应用内选择新的保存文件名；不覆盖来源不明的已有文件。')
    elif isinstance(error, FileNotFoundError):
        values = ('environment.missing', '文件或依赖缺失', '核对所示路径；在应用设置中重新选择 PDF、CLI 或中文字体后继续。')
    elif '获取中文字体失败' in message or '获取中文粗体字体失败' in message:
        values = ('environment.missing', '中文字体资源不可用', '检查字体资源连接，或在翻译设置选择本机的中文字体后继续。')
    elif category == 'provider' and isinstance(error.__cause__, TimeoutExpired):
        # CLI 的超时异常包含 --output-schema 参数；它没有交付可校验的 JSON 响应。
        values = ('service.timeout', '模型请求超时', '已通过的译文可从断点复用。可减小请求批次，核对运行环境后再继续。')
    elif category == 'provider' or any(t in message for t in ('401', '403', '429', 'timeout', 'timed out', 'connection', '无法连接', 'api 密钥', 'api_key', 'api key', 'provider', 'codex', '模型')):
        if message.startswith('openai api http 404.'):
            values = ('service.connection', 'OpenAI 模型不可用', '核对 API 项目是否有权使用已选模型。若需更换模型，请新建运行并选择可用模型。')
        elif any(t in message for t in ('401', '403', 'api 密钥', 'api_key', 'api key', 'unauthorized', 'authentication')):
            values = ('service.authentication', '服务授权', '在应用设置更新 API 密钥或完成服务登录，再从断点继续。')
        elif any(t in message for t in ('429', 'quota', 'rate limit', '额度')):
            values = ('service.quota', '服务额度或限流', '检查服务额度，等待恢复后再重试；反复立即重试不会修复额度问题。')
        elif any(t in message for t in ('短键', 'json', '顺序', 'schema')):
            values = ('service.response', '模型响应格式', '从断点重试；若仍失败，减小请求批次。原有合格译文保留。')
        else:
            values = ('service.connection', '模型连接或配置', '在应用设置核对服务地址、模型和运行环境，再重试；不要在原断点混用不同模型。')
    else:
        values = ('operation.other', '其他运行错误', '保留诊断和断点，核对下方原因。不能安全自动修复的未知错误不会被标为成功。')
    return dict(zip(('code', 'title', 'guidance'), values))
