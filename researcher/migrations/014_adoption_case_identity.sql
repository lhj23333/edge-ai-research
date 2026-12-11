CREATE TABLE adoption_cases_new (
 id INTEGER PRIMARY KEY,
 topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
 vendor_entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
 product_entity_id INTEGER REFERENCES entities(id) ON DELETE SET NULL,
 partner_name TEXT NOT NULL,
 partner_role TEXT NOT NULL DEFAULT '',
 scenario TEXT NOT NULL DEFAULT '',
 stage TEXT NOT NULL CHECK(stage IN ('演示Demo','开发套件','模组板卡集成','客户试点','批量量产','待核实')),
 evaluation_criteria TEXT NOT NULL DEFAULT '',
 evidence_grade TEXT NOT NULL CHECK(evidence_grade IN ('一手官方','合作方确认','独立实测','媒体转述','待核实')),
 summary TEXT NOT NULL,
 claim_id INTEGER REFERENCES claims(id) ON DELETE SET NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
INSERT INTO adoption_cases_new(id,topic_id,vendor_entity_id,product_entity_id,partner_name,partner_role,scenario,stage,evaluation_criteria,evidence_grade,summary,claim_id,created_at,updated_at)
SELECT id,topic_id,vendor_entity_id,product_entity_id,partner_name,partner_role,scenario,stage,evaluation_criteria,evidence_grade,summary,claim_id,created_at,updated_at
FROM adoption_cases;
DROP TABLE adoption_cases;
ALTER TABLE adoption_cases_new RENAME TO adoption_cases;
CREATE UNIQUE INDEX adoption_cases_identity ON adoption_cases(coalesce(vendor_entity_id, 0), coalesce(product_entity_id, 0), partner_name, scenario, stage);
CREATE INDEX adoption_cases_vendor ON adoption_cases(vendor_entity_id, id DESC);
CREATE INDEX adoption_cases_topic ON adoption_cases(topic_id, id DESC);
