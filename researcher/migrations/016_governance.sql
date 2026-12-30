ALTER TABLE artifacts RENAME TO old_artifacts;
CREATE TABLE artifacts (
 id INTEGER PRIMARY KEY, topic_id INTEGER REFERENCES topics(id),
 title TEXT NOT NULL, body TEXT NOT NULL, version INTEGER NOT NULL,
 parent_id INTEGER REFERENCES artifacts(id), origin_task INTEGER REFERENCES tasks(id),
 created_at TEXT NOT NULL
);
INSERT INTO artifacts SELECT * FROM old_artifacts;
DROP TABLE old_artifacts;
ALTER TABLE entity_aliases RENAME TO old_entity_aliases;
CREATE TABLE entity_aliases (
 normalized_name TEXT NOT NULL, name TEXT NOT NULL, entity_id INTEGER NOT NULL REFERENCES entities(id),
 brand TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(normalized_name,entity_id,brand,origin)
);
INSERT INTO entity_aliases SELECT a.normalized_name,a.name,a.entity_id,e.brand,''
 FROM old_entity_aliases a JOIN entities e ON e.id=a.entity_id;
DROP TABLE old_entity_aliases;
ALTER TABLE industry_sources ADD COLUMN alternative TEXT NOT NULL DEFAULT '';
ALTER TABLE fact_revisions ADD COLUMN state TEXT CHECK(state IN ('open','resolved','dismissed'));
UPDATE fact_revisions SET state='open' WHERE action='提取异常';
CREATE TABLE fact_conflicts (
 earlier INTEGER REFERENCES facts ON DELETE CASCADE, later INTEGER REFERENCES facts ON DELETE CASCADE,
 PRIMARY KEY(earlier,later)
);
CREATE VIEW active_conflicts AS
 SELECT earlier fact, later peer FROM fact_conflicts JOIN facts a ON a.id=earlier JOIN facts b ON b.id=later
 WHERE a.status!='rejected' AND b.status!='rejected'
 UNION ALL
 SELECT later,earlier FROM fact_conflicts JOIN facts a ON a.id=earlier JOIN facts b ON b.id=later
 WHERE a.status!='rejected' AND b.status!='rejected';
CREATE INDEX conflict_later ON fact_conflicts(later);
CREATE INDEX revision_state ON fact_revisions(state,id);
CREATE INDEX facts_by_chunk ON fact_evidence(chunk_id);
CREATE INDEX queue_state ON industry_queue(status,version_id);
CREATE INDEX artifact_origin ON artifacts(origin_task,id);
DROP VIEW product_components;
DROP VIEW deployment_components;
DROP VIEW software_compatibility;
DROP VIEW adoption_milestones;
DROP VIEW entity_roles;
CREATE INDEX tasks_status_id ON tasks(status, id);
CREATE INDEX tasks_session_id ON tasks(session_id, id) WHERE session_id IS NOT NULL;
CREATE INDEX tasks_queue ON tasks(priority DESC, id) WHERE status='queued' AND cancel_requested=0;
CREATE INDEX questions_task ON research_questions(task_id);
CREATE INDEX documents_by_task ON document_task_links(task_id, document_id);
CREATE INDEX artifacts_by_topic ON artifacts(topic_id, id);

UPDATE research_questions AS q
SET status=t.status, updated_at=coalesce(t.finished_at, q.updated_at)
FROM tasks AS t
WHERE t.id=q.task_id AND t.status IN ('cancelled','interrupted','failed') AND q.status!=t.status;

-- 排队、恢复与终止可以来自不同进程。回答是否完整由研究流程在保存结果时判定。
CREATE TRIGGER question_task_status AFTER UPDATE OF status ON tasks
WHEN NEW.kind='question' AND OLD.status!=NEW.status
 AND NEW.status IN ('queued','running','cancelled','interrupted','failed')
BEGIN
  UPDATE research_questions
  SET status=CASE WHEN NEW.status IN ('queued','running') THEN 'running' ELSE NEW.status END,
      updated_at=coalesce(NEW.finished_at,strftime('%Y-%m-%dT%H:%M:%S+00:00','now'))
  WHERE task_id=NEW.id;
END;

CREATE TRIGGER task_closed AFTER UPDATE OF status ON tasks
WHEN OLD.status IN ('queued','running') AND NEW.status NOT IN ('queued','running')
BEGIN
 UPDATE topic_retry_quotas SET status='finished' WHERE task_id=NEW.id AND status='active';
 UPDATE industry_queue SET status='failed',reason=coalesce(nullif(NEW.error,''),NEW.status)
 WHERE task_id=NEW.id AND status='ready' AND NEW.status IN ('failed','cancelled','interrupted');
 UPDATE industry_sources SET message=coalesce(nullif(NEW.error,''),NEW.status),
 next_check=strftime('%Y-%m-%dT%H:%M:%S+00:00','now','+6 hours')
 WHERE NEW.kind='industry' AND NEW.status IN ('failed','cancelled','interrupted')
 AND id=json_extract(NEW.job_json,'$.source');
END;
