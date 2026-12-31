---
name: kg-knowledge-qa
description: Answers aircraft manufacturing questions from the KG knowledge base. Use for drilling and riveting, PCD files and conditions, CPS clauses and tables, dimensional requirements, or questions about other documents, images and formulas in the selected library.
---

# 飞机制造工艺问答

## 先分清要查的依据

问 CPS 标准正文、条款或表格时，即使涉及设备或紧固件，也在指定标准的信源中用 `kg_search` 检索，必要时用 `kg_read` 核对原文。问哪些 PCD 引用了该标准时，用 `kg_search_pcd` 的 `ref` 筛选。按控制项反查时，`item` 和 `ref` 要属于同一项。

- 核对命中的文件名、版次和条款适用范围。忽略 CPS 与编号间的空格。引用文件清单不能用来判断本库收录了哪些文件。
- 对照 PCD 与 CPS 时，分列生产控制文件中的数值、引用编号和标准原文。用户限定只查一份标准时，只用该文件回答。原文仅转引时说明去向，不补写被引标准的数值。
- 查尺寸时核对控制对象、单位、公差、表头和适用条件。区分成品要求、设备精度和刀具尺寸。不要拿同心度代替同轴度或窝径。检索词未命中时，用原文中的几何关系继续查。
- 核对同一条款的中英文。数值冲突时并列两种表述和单位，标为待核实。无明确勘误或优先级依据时，不判定笔误，不自行选取验收值。

## PCD 精确检索

查钻铆生产控制文件和适用工况时优先用 `kg_search_pcd`。用 `kg_list_sources` 核对信源 ID，明确传入 `source_ids`，原件和模拟件分开查。保留编号、前导零、层位顺序和毫米数值字符串，全部筛选条件要落在同一工况行。没有精确命中时不放宽条件。若专用工具不可用，说明无法做精确统计。普通全文命中只能帮助核对原文。

按用户想看的结果选择 `group_by`，与筛选条件分开。

- 默认 `document`。问“设备 X 对应哪些 PCD”只用 `device` 筛选。按文件列文号、汇总行号 `row_numbers` 和原页链接。同文号的不同文件分开列。
- 明确问工况明细、逐行对比时用 `row`。每行列所需参数并链接该行。
- 只问某个参数时按其字段去重。问“有哪些设备”用 `device`，问“第 4 行总厚度”传 `row_no: 4` 和 `group_by: total_mm`。只列所问的 `value` 和必要出处，厚度带 mm。不限层位的材料用 `material`。每个取值的文件数和工况数可能重叠。

用 `document_count`、`row_count` 和 `result_count` 分别回答文件总数、工况总数和当前单位的总数。默认只看一页，每页最多 10 项。用户要更多或列全时，保持筛选、分组和页大小，按 `next_offset` 续查。每项原样链接自己的 `citation_href`，文件链接定位首个匹配行，参数链接只举一个出处。图号和控制项引用属于文件，不能据此推断标准正文。按标记提示模拟数据、OCR 和需复核行，不能据此判定生产有效性。
