CREATE TABLE spec_groups (
 key TEXT PRIMARY KEY, subject INTEGER NOT NULL REFERENCES entities ON DELETE CASCADE,
 representative INTEGER NOT NULL REFERENCES facts ON DELETE CASCADE,
 details TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX specs_subject ON spec_groups(subject);
CREATE TABLE spec_group_members (
 group_key TEXT REFERENCES spec_groups ON DELETE CASCADE,
 fact_id INTEGER REFERENCES facts ON DELETE CASCADE,
 PRIMARY KEY(group_key,fact_id)
);
CREATE INDEX specs_fact ON spec_group_members(fact_id);
CREATE TABLE spec_dirty(subject INTEGER PRIMARY KEY);
INSERT INTO spec_dirty SELECT DISTINCT subject FROM current_facts WHERE predicate='规格';
CREATE TRIGGER spec_new AFTER INSERT ON fact_evidence BEGIN
 INSERT OR IGNORE INTO spec_dirty SELECT subject FROM facts WHERE id=new.fact_id AND predicate='规格';
END;
CREATE TRIGGER spec_changed AFTER UPDATE ON fact_evidence BEGIN
 INSERT OR IGNORE INTO spec_dirty SELECT subject FROM facts WHERE id IN (new.fact_id,old.fact_id) AND predicate='规格';
END;
CREATE TRIGGER spec_removed AFTER DELETE ON fact_evidence BEGIN
 INSERT OR IGNORE INTO spec_dirty SELECT subject FROM facts WHERE id=old.fact_id AND predicate='规格';
END;
CREATE TRIGGER spec_revised AFTER UPDATE ON facts WHEN old.predicate='规格' OR new.predicate='规格' BEGIN
 INSERT OR IGNORE INTO spec_dirty VALUES(old.subject),(new.subject);
END;
CREATE TRIGGER spec_deleted BEFORE DELETE ON facts WHEN old.predicate='规格' BEGIN
 INSERT OR IGNORE INTO spec_dirty VALUES(old.subject);
END;
CREATE TRIGGER spec_alias AFTER UPDATE OF canonical_entity_id,state ON entities BEGIN
 INSERT OR IGNORE INTO spec_dirty VALUES(old.id),(coalesce(old.canonical_entity_id,old.id)),(coalesce(new.canonical_entity_id,new.id));
END;
CREATE TRIGGER spec_verified AFTER UPDATE OF verification ON claims BEGIN
 INSERT OR IGNORE INTO spec_dirty SELECT f.subject FROM facts f JOIN fact_evidence e ON f.id=e.fact_id
 WHERE e.claim_id=new.id AND f.predicate='规格';
END;
CREATE TRIGGER spec_version AFTER UPDATE OF content_hash ON documents WHEN old.content_hash!=new.content_hash BEGIN
 INSERT OR IGNORE INTO spec_dirty SELECT f.subject FROM claims c JOIN fact_evidence e ON c.id=e.claim_id
 JOIN facts f ON f.id=e.fact_id WHERE c.document_id=new.id AND f.predicate='规格';
END;
CREATE VIEW display_facts AS
 SELECT f.*, NULL spec_key,0 spec_conflict FROM current_facts f WHERE f.predicate!='规格'
 UNION ALL SELECT f.id,f.subject,f.source,f.source_kind,f.predicate,f.object,f.target,f.target_kind,
 g.details,f.revision,f.manual,f.updated_at,g.key,g.conflict
 FROM spec_groups g JOIN current_facts f ON f.id=g.representative AND f.subject=g.subject;

CREATE TABLE source_candidates (
 id INTEGER PRIMARY KEY,url TEXT UNIQUE NOT NULL,name TEXT NOT NULL,kind TEXT NOT NULL,
 publisher TEXT NOT NULL,config TEXT NOT NULL,proof TEXT NOT NULL,
 status TEXT NOT NULL,reason TEXT NOT NULL,checked_at TEXT NOT NULL,
 feed_id INTEGER REFERENCES feed_sources ON DELETE SET NULL,
 reference_id INTEGER REFERENCES industry_sources ON DELETE SET NULL
);
CREATE TABLE watch_source_links (
 target_kind TEXT NOT NULL,target_id INTEGER NOT NULL,candidate_id INTEGER REFERENCES source_candidates ON DELETE CASCADE,
 PRIMARY KEY(target_kind,target_id,candidate_id)
);
CREATE TABLE discovery_schedule (
 target_kind TEXT NOT NULL,target_id INTEGER NOT NULL,next_check TEXT NOT NULL,
 PRIMARY KEY(target_kind,target_id)
);
CREATE TABLE ingest_candidates (
 id INTEGER PRIMARY KEY, url TEXT NOT NULL, digest TEXT NOT NULL, policy TEXT NOT NULL,
 discovered_at TEXT NOT NULL, published_at TEXT, title TEXT NOT NULL,
 status TEXT NOT NULL, assessment TEXT NOT NULL DEFAULT '{}', reason TEXT NOT NULL DEFAULT '',
 version_id INTEGER REFERENCES document_versions ON DELETE SET NULL,
 UNIQUE(url,digest,policy)
);
CREATE INDEX candidates_digest ON ingest_candidates(digest,status);
CREATE TABLE processing_runs (
 id INTEGER PRIMARY KEY, candidate_id INTEGER NOT NULL REFERENCES ingest_candidates ON DELETE CASCADE,
 task_id INTEGER REFERENCES tasks ON DELETE CASCADE,item_id INTEGER REFERENCES feed_items ON DELETE SET NULL,
 stage TEXT NOT NULL,updated_at TEXT NOT NULL,detail TEXT NOT NULL DEFAULT '',
 UNIQUE(candidate_id,task_id)
);
CREATE TABLE candidate_batches (
 candidate_id INTEGER REFERENCES ingest_candidates ON DELETE CASCADE,
 batch_key TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(candidate_id,batch_key)
);
CREATE TABLE discoveries (
 id INTEGER PRIMARY KEY,identity TEXT NOT NULL UNIQUE,category TEXT NOT NULL,
 title TEXT NOT NULL,summary TEXT NOT NULL,score REAL NOT NULL,
 event_id INTEGER REFERENCES events ON DELETE CASCADE,
 fact_id INTEGER REFERENCES facts ON DELETE CASCADE,
 version_id INTEGER REFERENCES document_versions ON DELETE CASCADE,
 task_id INTEGER REFERENCES tasks ON DELETE SET NULL,
 discovered_at TEXT NOT NULL,published_at TEXT,available_at TEXT NOT NULL
);
CREATE INDEX discoveries_day ON discoveries(available_at,category);
ALTER TABLE daily_briefings ADD COLUMN discovery_ids_json TEXT NOT NULL DEFAULT '[]';
CREATE INDEX feed_by_version ON feed_items(version_id);
CREATE INDEX claim_fact_index ON fact_evidence(claim_id);
