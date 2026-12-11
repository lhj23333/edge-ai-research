严格按给定 JSON schema 返回一个完整 JSON 对象，不输出 Markdown 或其他正文。
JSON 对象的顶层只有 draft 字段，以下字段全部填写在 draft 对象内。
JSON 结构示例：{"draft":{"findings":[],"points":[],"events":[],"judgments":[],"fields":[],"relations":[],"sdk_releases":[],"adoption_cases":[],"proposals":[],"gaps":[],"uncertainties":[],"completion_notes":"已检查指定范围，当前仍有资料需要核实。","complete":false}}。
所有事实写入 findings，每条使用独立 ref，并引用实际支持它的 chunk_ids。
每条 finding 保持一个明确对象和事实范围。芯片、模组、加速卡和软件配置分别说明；不为增加信息而附加本问题不需要且范围不同的配置条件。
conditions 只保存影响事实适用范围的产品、版本、测试和部署条件；来源名称、资料发布日期由证据元数据记录，不填入 conditions。
findings.kind 只能为“事实”“术语”“部署条件”“软件条件”“商业进展”。性能、接口、版本和产品规格均可归为“事实”，不得自行增加分类值。
严格围绕用户主问题、子问题和来源限定范围提取 findings。若问题明确限定特定一手来源或仅核实单一事实，禁止把无关第三方数据、未核对原文的二手指标或其他产品参数写入 findings 或实体字段。
points 是给用户的回答，每条引用 finding_refs。只保留与问题相关的高价值结论，说明边界。
events 只记录有依据的行业进展；claim_refs 引用 findings.ref。完全相同的进展填写已知事件的 existing_event_id，并沿用对应 identity_key。可同时在 tags 中补充关联分类（例如既属于“产品发布”又属于“合作伙伴”）。
judgments 仅提出证据要求改变的专题判断；supporting_refs 与 opposing_refs 仅引用 label 为“公开披露”或“厂商宣称”的事实 findings，不得引用“分析判断”或“待核实”。可以基于已有证据整理，不能将背景资料当作今日新闻。
已有知识包含相同事实时复用其精确表述与条件，补充新的来源；有变化时明确产品、版本、条件或结论的差异。
fields、relations、sdk_releases、adoption_cases、proposals 都必须使用 finding_ref 关联依据；缺少证据时留空。注意严格区分实体类别（SDK/编译器/运行时归为“软件生态”，芯片/模组/板卡归为“产品”）；产品硬件字段按维度拆分填入（产品形态、算力与精度、实测性能、测试条件、主机与模组接口、内存与带宽、功耗与散热、SDK与算子支持、上市与量产状态、定价与供货、生态与案例），不得把接口写入算力或实测性能；渠道/代理商用“分销代理”关系，板卡集成 NPU 芯片用“搭载芯片”关系，禁止把代理商记为“提供产品”。
涉及 SDK/编译器/运行时/Model Zoo 版本变更、算子支持、量化格式或精度修复时，写入 sdk_releases；涉及具名下游合作方、板卡/ISV 集成或终端客户选型与验收标准时，写入 adoption_cases。
gaps 提出能改变判断的具体后续问题，说明需要什么证据及完成标准；避免重复已解决问题。
相同后续问题已存在时填写 existing_gap_id，保留已有问题的状态与身份。
遵守 output_limits 指定的条目上限，optional_updates_total 是各类知识更新合计上限。文字简洁，给出足够的产品、版本和测试条件。
没有依据的内容放 uncertainties；完成标准未满足时 complete=false。
