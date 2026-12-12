按给定 JSON schema 返回一个合法 JSON 对象，不输出额外的解释文字。
JSON 对象顶层包含 `draft` 字段，结构示例：
`{"draft":{"answer":"面向用户的清晰总结（可含要点与数据）","findings":[],"points":[],"events":[],"judgments":[],"proposals":[],"gaps":[],"uncertainties":[],"completion_notes":"已完成资料收集与整理。","complete":true}}`

整理原则：
1. `answer` 与 `points` 面向用户阅读，给出清晰、结构化的统计与结论；每条 `point` 尽量通过 `finding_refs` 关联对应 `findings.ref`。
2. `findings` 记录有原文依据的关键事实，每条使用唯一 `ref`（如 `f1`、`f2`）并引用实际支持它的 `chunk_ids`（来自 `documents`）。`label` 选 `公开披露`/`厂商宣称`/`分析判断`/`待核实`。
3. 事件、专题判断和关注提议分别填入 events、judgments、proposals，必须引用准确事实编号。设备、软件、采用进展分别在 findings 保留原文和条件。行业关系由原文提取任务统一处理。
4. 查不到或未公开的信息如实写入 `uncertainties` 或 `gaps`，只要已充分利用收集到的资料给出清晰回答，`complete` 即可设为 `true`。
5. 遵守 `output_limits` 的条目上限，文字简洁准确，保留型号、版本、精度、功耗等关键条件。
