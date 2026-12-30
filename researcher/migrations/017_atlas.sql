-- 原文提及与档案分别保存。历史记录只回填当时保存的档案名，不推测缺失的原文。
CREATE TABLE entity_mentions (
 fact_id INTEGER NOT NULL, claim_id INTEGER NOT NULL, chunk_id INTEGER NOT NULL,
 side TEXT NOT NULL CHECK(side IN ('subject','object')),
 name TEXT NOT NULL, kind TEXT NOT NULL, brand TEXT NOT NULL, variant TEXT NOT NULL,
 category TEXT NOT NULL DEFAULT '', historical INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(fact_id,claim_id,chunk_id,side),
 FOREIGN KEY(fact_id,claim_id,chunk_id) REFERENCES fact_evidence ON DELETE CASCADE
);
INSERT INTO entity_mentions(fact_id,claim_id,chunk_id,side,name,kind,brand,variant,historical)
 SELECT ev.fact_id,ev.claim_id,ev.chunk_id,s.side,e.name,e.kind,e.brand,e.variant,1
 FROM fact_evidence ev JOIN facts f ON ev.fact_id=f.id
 CROSS JOIN (SELECT 'subject' side UNION ALL SELECT 'object') s
 JOIN entities e ON e.id=CASE s.side WHEN 'subject' THEN f.subject ELSE f.object END;

CREATE INDEX facts_predicate ON facts(predicate,status,object);
CREATE INDEX revisions_entity ON fact_revisions(entity_id,action);
CREATE INDEX revisions_fact ON fact_revisions(fact_id,id);
CREATE VIEW live_evidence AS
 SELECT ev.*,v.document_id,v.id version_id,d.first_seen_at,d.published_at,c.excerpt
 FROM fact_evidence ev JOIN claims c ON c.id=ev.claim_id
 JOIN document_versions v ON v.id=c.document_version_id JOIN documents d ON d.id=v.document_id
 WHERE ev.verdict='支持' AND c.verification!='人工核对发现不符' AND v.content_hash=d.content_hash;

-- 使用主档案三元组标识关系。资格条件、证据与原始编号由成员记录保留。
CREATE VIEW relation_facts AS
 SELECT *,json_array(subject,predicate,object) relation_key FROM current_facts WHERE predicate!='规格';
CREATE VIEW canonical_relations AS
 SELECT relation_key,subject,predicate,object,min(id) id,json_group_array(id) facts,
        count(*) fact_count,count(DISTINCT details) condition_count
 FROM relation_facts GROUP BY subject,predicate,object;
CREATE VIEW software_releases AS
 SELECT subject software_id,object version_id,id fact_id FROM current_facts WHERE predicate='发布版本';
CREATE VIEW product_variants AS
 SELECT subject parent_id,object child_id,predicate,id fact_id FROM current_facts
 WHERE predicate IN ('具有变体','对应料号')
 UNION ALL SELECT object,subject,predicate,id FROM current_facts WHERE predicate IN ('属于型号','属于系列');
CREATE VIEW entity_identifiers AS
 SELECT id entity_id,kind,brand,name,variant,normalized_name FROM entities
 WHERE state='active' AND canonical_entity_id IS NULL;
CREATE TABLE entity_classifications (
 entity_id INTEGER PRIMARY KEY REFERENCES entities ON DELETE CASCADE,
 category TEXT NOT NULL, reason TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE review_cases (
 case_key TEXT PRIMARY KEY, entity_id INTEGER NOT NULL REFERENCES entities ON DELETE CASCADE,
 decision TEXT NOT NULL CHECK(decision IN ('dismissed','open','confirmed')),
 reason TEXT NOT NULL, updated_at TEXT NOT NULL
);
