from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .atlas import Kind
from .continuity import digest
from .industry import prompt

FACT_LABELS = {"公开披露", "厂商宣称"}

RULES = prompt("deep_rules")
PLANNING = RULES + "\n" + prompt("deep_plan")
SYNTHESIS = RULES + "\n" + prompt("deep_write")
PROMPT_VERSION = "research-" + digest([PLANNING, SYNTHESIS])[:16]


class StrictModel(BaseModel):
    # 忽略模型偶发附带的额外说明字段，避免无害字段触发整单校验失败。
    model_config = ConfigDict(extra="ignore")


class ExtractEntity(StrictModel):
    kind: Kind = "产品型号"
    brand: str = Field(default="", max_length=120)
    variant: str = Field(default="", max_length=100)
    name: str = Field(min_length=1, max_length=120)


class ExtractEvent(StrictModel):
    identity_key: str = Field(min_length=2, max_length=240)
    existing_event_id: int | None = Field(default=None, ge=1)
    version: str = Field(default="", max_length=80, description="资料明确提到的产品或软件版本")
    event_type: str = Field(min_length=1, max_length=80)
    tags: list[str] = Field(default_factory=list, max_length=3, description="附加事件分类标签，如同时属于产品发布与合作伙伴")
    title: str = Field(min_length=2, max_length=180)
    what_happened: str = Field(min_length=2, max_length=700)
    why_important: str = Field(default="", max_length=700)
    competitive_impact: str = Field(max_length=700, default="")
    occurred_at: str | None = None
    importance: int = Field(ge=1, le=5, default=2)
    background: bool = False
    claim_refs: list[str] = Field(default_factory=list, max_length=8)
    entities: list[ExtractEntity] = Field(default_factory=list, max_length=8)
    topic_ids: list[int] = Field(max_length=5, default_factory=list)

    @field_validator("claim_refs", mode="before")
    @classmethod
    def reference_texts(cls, value):
        return [str(item) for item in value] if isinstance(value, list) else []


class Finding(StrictModel):
    ref: str = Field(min_length=1, max_length=30)
    statement: str = Field(min_length=2, max_length=1000)
    label: Literal["公开披露", "厂商宣称", "分析判断", "待核实"] = "公开披露"
    chunk_ids: list[int] = Field(min_length=1, max_length=8)
    conditions: dict[str, str] = Field(default_factory=dict, description="影响事实适用范围的产品、版本、测试和部署条件")
    kind: Literal["事实", "术语", "部署条件", "软件条件", "商业进展"] = "事实"


class Point(StrictModel):
    category: Literal["来源陈述", "分析判断", "适用边界"] = "来源陈述"
    text: str = Field(min_length=2, max_length=1500)
    finding_refs: list[str] = Field(default_factory=list, max_length=10)


class JudgmentProposal(StrictModel):
    topic_id: int
    purpose: Literal["行业竞争", "部署决策"] = "行业竞争"
    conclusion: str = Field(min_length=2, max_length=800)
    status: Literal["初步判断", "得到加强", "需要修正", "存在争议", "待核实"] = "初步判断"
    boundaries: str = Field(default="", max_length=800)
    unresolved: str = Field(default="", max_length=800)
    reason: str = Field(default="根据收集到的公开资料更新判断", max_length=600)
    supporting_refs: list[str] = Field(default_factory=list, max_length=12)
    opposing_refs: list[str] = Field(default_factory=list, max_length=12)


class WatchProposal(StrictModel):
    kind: Literal["company", "topic"]
    name: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=2, max_length=500)
    question: str = Field(default="", max_length=500)
    finding_ref: str = ""


class Gap(StrictModel):
    question: str = Field(min_length=2, max_length=500)
    reason: str = Field(default="", max_length=600)
    completion: str = Field(default="", max_length=600)
    priority: int = Field(ge=1, le=5, default=3)
    target_kind: Literal["domain", "topic", "entity"] = "domain"
    target_id: int | None = None
    finding_refs: list[str] = Field(default_factory=list, max_length=8)
    existing_gap_id: int | None = None


class Draft(StrictModel):
    answer: str = Field(default="", max_length=16000)
    findings: list[Finding] = Field(default_factory=list, max_length=40)
    points: list[Point] = Field(default_factory=list, max_length=12)
    events: list[ExtractEvent] = Field(default_factory=list, max_length=12)
    judgments: list[JudgmentProposal] = Field(default_factory=list, max_length=12)
    proposals: list[WatchProposal] = Field(default_factory=list, max_length=9)
    gaps: list[Gap] = Field(default_factory=list, max_length=8)
    uncertainties: list[str] = Field(default_factory=list, max_length=20)
    completion_notes: str = Field(default="已基于收集到的资料完成整理。", max_length=1000)
    complete: bool = True

    @model_validator(mode="after")
    def one_judgment_per_purpose(self):
        deduped = []
        seen = set()
        for item in self.judgments:
            key = (item.topic_id, item.purpose)
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        self.judgments = deduped
        return self


class DraftSubmission(StrictModel):
    draft: Draft


class KnowledgeQuery(StrictModel):
    query: str = Field(min_length=1, max_length=1000)
    include_history: bool = False


class WebQuery(StrictModel):
    query: str = Field(min_length=1, max_length=128)
    reuse_query_key: str | None = None


class ReadSource(StrictModel):
    url: str = Field(min_length=8, max_length=8192)


class DocumentQuery(StrictModel):
    document_id: int = Field(gt=0)
    version_id: int | None = Field(default=None, gt=0)
    query: str = Field(min_length=1, max_length=1000)


class ReadEvidence(StrictModel):
    chunk_ids: list[int] = Field(min_length=1, max_length=12)


class InspectTopic(StrictModel):
    topic_id: int


class Finish(StrictModel):
    reason: str = Field(min_length=1, max_length=600)
    complete: bool = True
    needs_input: str = Field(default="", max_length=1000)


TOOLS = {
    "search_knowledge": (KnowledgeQuery, "检索本机保存的完整资料、历史证据及相关原文；返回带 chunk_id 的片段。"),
    "search_web": (WebQuery, "检索公开网络资料。使用明确查询，可含 site:、after:、before: 和英文产品名。每次检索消耗一次云端请求。"),
    "read_source": (ReadSource, "读取原始网页、文本或文本型 PDF 并保存原文。remaining_web_pages 为 0 时，只能读取 reserved_web_urls 或本次前序搜索已计数的链接，例如尚待补全正文的摘要。"),
    "search_in_document": (DocumentQuery, "在指定本地文档或指定版本中检索全文，返回有编号的相关片段。"),
    "read_evidence": (ReadEvidence, "按给定 chunk_id 读取原文，检查详细条件或已存证据。"),
    "inspect_topic": (InspectTopic, "读取已有专题判断、支持和反对证据、相关事件与问题。"),
    "finish_research": (Finish, "证据足够或继续调查价值不足时结束探索；需要用户补充条件时填写 needs_input。"),
}


def tool_definitions():
    return [{"type": "function", "function": {"name": name, "description": description, "parameters": model.model_json_schema()}} for name, (model, description) in TOOLS.items()]
