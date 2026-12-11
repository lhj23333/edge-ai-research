CREATE TABLE event_tags (
 event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 tag TEXT NOT NULL,
 PRIMARY KEY(event_id, tag)
);
CREATE INDEX event_tags_tag ON event_tags(tag);
INSERT OR IGNORE INTO event_tags(event_id, tag) SELECT id, event_type FROM events;

CREATE TABLE sdk_releases (
 id INTEGER PRIMARY KEY,
 entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
 version TEXT NOT NULL,
 released_at TEXT,
 target_chips TEXT NOT NULL DEFAULT '',
 compiler_runtime TEXT NOT NULL DEFAULT '',
 operator_changes TEXT NOT NULL DEFAULT '',
 quantization_support TEXT NOT NULL DEFAULT '',
 model_coverage TEXT NOT NULL DEFAULT '',
 performance_notes TEXT NOT NULL DEFAULT '',
 claim_id INTEGER REFERENCES claims(id) ON DELETE SET NULL,
 event_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 UNIQUE(entity_id, version)
);
CREATE INDEX sdk_releases_entity ON sdk_releases(entity_id, released_at DESC, id DESC);

CREATE TABLE adoption_cases (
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
 updated_at TEXT NOT NULL,
 UNIQUE(partner_name, scenario, stage)
);
CREATE INDEX adoption_cases_vendor ON adoption_cases(vendor_entity_id, id DESC);
CREATE INDEX adoption_cases_topic ON adoption_cases(topic_id, id DESC);

ALTER TABLE feed_items ADD COLUMN track_mode TEXT NOT NULL DEFAULT 'briefing' CHECK(track_mode IN ('briefing','history'));
