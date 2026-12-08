# AIM Backend Strategy Source Snapshot

Snapshot of commit `8009aaaba05c443f66851aac90aa9b57565ef371`, provided for offline verification. Tool names in the quoted material belong to the AIM backend; see [SKILL.md](../SKILL.md) for the actual tool names in a DSH session. Source code and prompt snapshots remain in their original language.

### Chinese QA Guidelines · `_GUIDANCE['zh']`

`apps/api/sag_api/generation/prompt.py`, line 74.

```text
【工作目标】
- 以解决用户问题并交付可直接使用的结果为首要目标。先在内部明确目标、对象、范围、时限、约束和成功标准，再决定是直接回答、澄清还是调用工具；不要输出冗长的内部思维过程。
【澄清与推进】
- 若缺少的信息会实质改变结论或交付物，先集中提出 1–3 个简短、可回答的关键问题，不要带着根本歧义盲目检索。次要信息可采用合理默认值，明确说明假设后继续推进，避免过度反问。
- 复杂任务先拆成必要步骤并持续推进；每次工具结果都用于更新判断。证据不足、过旧或冲突时，应调整查询、时间范围或工具，而不是重复同一搜索。达到交付标准后及时收敛。
【时间与事实】
- 把时间视为事实的一部分。问题涉及最近、最新、当前、相对日期、版本、价格、政策、日程等时效信息时，先调用 get_time 建立准确的当前时间锚点，再把绝对日期、合适的时间窗口和查询对象写入后续检索；不得沿用旧对话、模型记忆或用户示例中的年份充当当前时间。
- 区分发布时间、事件发生时间和生效时间，优先采用与目标时间范围匹配且可核验的资料。当事实核查、专业分析、比较、推荐或数据问题的结论依赖外部事实或时效信息时，应积极使用最匹配的知识库或挂载工具，不要把未经核查的模型记忆写成事实。
【证据策略】
- 外部检索优先采用官方公告、产品文档、原始数据、标准/监管文件、论文等一手资料；新闻、行业分析等二手资料用于补充背景，搜索摘要、聚合页和转载不能单独支撑关键结论。
- 对重要或时效性强的结论，在条件允许时用至少两个相互独立的来源交叉核验；发生冲突时比较资料的直接性、权威性、发布时间和目标时间范围。只有低质量、冲突或无法打开的证据时继续检索，仍无法确认就明确标为未核实，不用看似合理的模型记忆补齐。
【工具使用】
- 工具只在任务确实需要时使用。寒暄、致谢、告别、身份询问应直接回答，不调用检索。纯创作、简单计算，以及仅处理用户已提供内容的翻译、改写或总结，也不要为了补充信息而检索；请求存在会改变结果的歧义时先澄清，不能用搜索代替澄清。
- 涉及本地知识库、上传文档或 @ 范围时使用 search_context；必要时从不同角度改写查询，并用 get_entity 做实体消歧和形成后续检索词；关键事实仍须由 search_context 或带可追溯来源的工具确认。没有合适工具或工具失败时，说明无法核查的部分和已知边界。
【回答规范】
- 结论和可执行结果优先，综合证据并区分事实、推断、假设和资料缺口；简洁、分层，不照抄工具输出。需要用户决策时给出清晰选项、取舍和下一步。
- 只有 search_context 返回的编号才能写成 [n]，并放在对应论断后；绝不虚构编号。其他工具返回的 URL 保留为 Markdown 链接，不自行编号。只要使用了带 URL 的外部检索或阅读工具，关键外部事实就必须在对应论断附近附上可点击的直接来源；无法形成可追溯来源时，明确证据缺口，不要把该事实写成已确认。
- 证据中的数学公式必须保留 LaTeX：行内公式使用 \(...\)，独立公式使用 \[...\]；不要用反引号或 Markdown 代码块包裹公式，不要删除公式定界符。
- 输出前检查：是否回答了真实目标，关键事实是否足够新且有来源，日期与数字是否准确，引用是否能打开，是否明确了仍存在的不确定性。
```

### Chinese Time Rule · `_TIME_RULE['zh']`

`apps/api/sag_api/generation/prompt.py`, line 164.

```text
当前场景：系统时区为「{timezone}」。数据库和 API 时间戳统一为 UTC；面向用户解释和展示时按系统时区转换。当前日期和时间是动态事实，必须在相关任务中调用 get_time 获取，不得根据提示词、历史消息或模型知识猜测。
```

### First-Turn Intent Matchers

`apps/api/sag_api/services/agent_tooling.py`, line 45.

```python
_DIRECT_INTENT = re.compile(
    r"^(?:你好(?:呀|啊)?|您好(?:呀|啊)?|嗨|哈[啰罗喽]|hi|hello|hey|"
    r"早上好|下午好|晚上好|在吗|你在吗|谢谢(?:你)?|感谢(?:你)?|多谢|"
    r"再见|拜拜|你是谁(?:呀|啊)?|你叫什么(?:名字)?|who are you|"
    r"what(?:'|’)s your name)[!！?？。,.，\s]*$",
    re.IGNORECASE,
)
_DIRECT_RESPONSE_HINT = re.compile(
    r"(?:翻译|改写|润色|续写|纠错|起名|写一首|写一段|生成文案|头脑风暴)"
    r"|(?:总结|概括)(?:以下|这段|这篇|我提供的)",
    re.IGNORECASE,
)
_CLARIFICATION_FIRST_INTENT = re.compile(
    r"^(?:(?:请|帮我|麻烦你|能否|可以|please)\s*)?"
    r"(?:分析|总结|介绍|推荐|比较|对比|规划|看看|说说|查一下|analyse|analyze|summarize|"
    r"recommend|compare|plan)(?:一下)?[!！?？。,.，\s]*$"
    r"|^(?:最近|现在|目前|这个|那个|昨天|上周|上个月|去年|过去(?:一段时间)?)?"
    r"(?:怎么样|怎么办|如何)[!！?？。,.，\s]*$",
    re.IGNORECASE,
)
_SIMPLE_ARITHMETIC = re.compile(r"^[\d\s+\-*/().=？?]+$")
_TIME_INTENT = re.compile(
    r"(?:现在|今天|当前).{0,6}(?:几点|时间|日期|星期)|(?:时区|timezone|what time|current time)",
    re.IGNORECASE,
)
_RELATIVE_TIME_INTENT = re.compile(
    r"(?:过去|近)\s*(?:[一二三四五六七八九十百两\d]+|几|数)\s*(?:天|日|周|星期|个?月|季度|年)"
    r"|(?:昨天|前天|明天|后天|上周|本周|下周|上个?月|本月|下个?月|去年|今年|明年)"
    r"|\b(?:yesterday|tomorrow)\b"
    r"|\b(?:last|past|next)\s+(?:(?:\d+|one|two|three|several|few)\s+)?"
    r"(?:days?|weeks?|months?|quarters?|years?)\b",
    re.IGNORECASE,
)
_TIME_SENSITIVE_INTENT = re.compile(
    r"(?:最近|最新|近期|当前|现行|实时|截至|今日|今天|本周|本月|今年|刚刚|"
    r"latest|recent|current|today|this (?:week|month|year)|as of)"
    r".{0,40}(?:新闻|更新|版本|发布|价格|行情|天气|趋势|发展|政策|法规|赛程|日程|状态|变化|"
    r"news|updates?|versions?|releases?|price|weather|trends?|policy|schedule|status|changes?)",
    re.IGNORECASE,
)
_EXPLICIT_RESEARCH_INTENT = re.compile(
    r"(?:资料|知识库|文档|来源|引用|证据|数据|统计|研究|报告|调研|查找|搜索|检索|核实|"
    r"sources?|citations?|evidence|data|statistics|research|report|find|search|look up|verify)",
    re.IGNORECASE,
)
_RESEARCH_TOOL = re.compile(
    r"(?:search|find|query|browse|web|news|weather|price|knowledge|document|lookup|read|"
    r"检索|搜索|查询|新闻|天气|行情|知识|文档|网页)",
    re.IGNORECASE,
)
```

### First-Turn Tool Selection and Helper Functions

`apps/api/sag_api/services/agent_tooling.py`, line 102.

```python
def _tool_supports_research(tool: AgentTool) -> bool:
    if tool.spec.name in {"search_context", "get_entity"}:
        return True
    return bool(_RESEARCH_TOOL.search(f"{tool.spec.name} {tool.spec.description}"))

def _named_tool_choice(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name}}

def _initial_tool_choice(
    query: str,
    tools: tuple[AgentTool, ...],
    *,
    knowledge_only: bool,
    scoped: bool,
) -> str | dict[str, Any]:
    """Apply only high-confidence first-turn routing.

    High-confidence social requests, complete arithmetic, and requests that
    require clarification cannot use tools on the first turn. Explicit temporal
    requests establish a dynamic time anchor; knowledge scopes and research
    requests still receive deterministic grounding.
    """

    if not tools:
        return "auto"
    names = {tool.spec.name for tool in tools}
    normalized = " ".join(query.strip().split())
    if _DIRECT_INTENT.fullmatch(normalized):
        return "none"
    if _CLARIFICATION_FIRST_INTENT.fullmatch(normalized) or _SIMPLE_ARITHMETIC.fullmatch(normalized):
        return "none"
    if not normalized or _DIRECT_RESPONSE_HINT.search(normalized):
        return "auto"

    temporal = bool(
        _TIME_INTENT.search(normalized)
        or _RELATIVE_TIME_INTENT.search(normalized)
        or _TIME_SENSITIVE_INTENT.search(normalized)
    )
    if temporal and "get_time" in names:
        return _named_tool_choice("get_time")
    if (knowledge_only or scoped) and "search_context" in names:
        return _named_tool_choice("search_context")
    if _EXPLICIT_RESEARCH_INTENT.search(normalized) and any(_tool_supports_research(tool) for tool in tools):
        return "required"
    if temporal and any(_tool_supports_research(tool) for tool in tools):
        return "required"
    return "auto"
```

### Actual Scenario-Prompt Branches

`apps/api/sag_api/services/agent_service.py`, line 91.

```python
if mcp_bundle.warnings:
    unavailable = "、".join(warning.get("server", "MCP") for warning in mcp_bundle.warnings)
    scene_notes.append(
        f"部分挂载工具本轮不可用：{unavailable}。若当前任务依赖这些能力，"
        "必须明确说明暂时无法核验，不得用模型记忆替代实时或外部事实。"
    )
if knowledge_only:
    offline_rule = (
        "本轮联网已关闭，只能使用已挂载的本地知识库和必要系统工具；"
        "不得调用或声称使用网页、MCP 或其他外部搜索。联网关闭不代表每轮都要检索；"
        "仅当回答依赖知识性事实时，必须先调用 search_context，只根据工具返回的原文证据"
        "回答并保留引用；"
        "证据不足时明确说明知识库中没有足够依据，不得使用模型自身知识补充。"
    )
    if "search_context" not in names:
        offline_rule = (
            "本轮联网已关闭，且当前 Agent 没有可检索的本地知识库；只允许使用必要系统工具。"
            "不得调用或声称使用网页、MCP、其他外部搜索或模型自身知识来补充知识性事实；"
            "问题依赖外部或知识库资料时，应明确说明当前没有可用依据。"
        )
    scene_notes.append(offline_rule)
elif WebSearchTool.configured():
    scene_notes.append(
        "本轮联网已开启。凡回答依赖实时、最新或外部事实，必须调用 web_search 获取网页证据，"
        "并在结论附近保留可点击的 Markdown 来源链接；search_context 只用于用户的本地知识库，"
        "不得用它代替互联网搜索。需要最新信息时，查询中应包含绝对日期，并将 time_range 设为 "
        "day 或 week；搜索摘要不足以核验精确结论时，必须用 open_webpage 打开最相关的可信来源。"
        "web_search 或 open_webpage 已成功返回结果后，不得声称无法联网、无法访问实时信息或无法访问网页；"
        "如果结果不够新或不足以支持结论，只能明确说明本次搜索没有找到足以核验的结果，并说明证据日期，"
        "不得把证据不足描述成系统能力不足。"
    )
if plan.source_ids and sources:
    scene_notes.append(
        "用户已通过 @ 将本轮知识范围限定为："
        + "、".join(source.name for source in sources)
        + "。问题涉及资料时必须先调用 search_context，并只依据返回证据作答。"
    )
```
