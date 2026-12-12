CREATE TABLE topics (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, question TEXT NOT NULL,
 kind TEXT NOT NULL DEFAULT '专题', created_at TEXT NOT NULL,
 schedule TEXT NOT NULL DEFAULT 'manual', schedule_time TEXT NOT NULL DEFAULT '09:00',
 weekday INTEGER NOT NULL DEFAULT 0, next_run TEXT, last_checked TEXT
, research_state TEXT NOT NULL DEFAULT 'historical');
CREATE TABLE tasks (
 id INTEGER PRIMARY KEY, topic_id INTEGER REFERENCES topics(id),
 kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', prompt TEXT NOT NULL DEFAULT '',
 profile_id TEXT NOT NULL, profile_fingerprint TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
 created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, heartbeat TEXT,
 progress TEXT NOT NULL DEFAULT '等待后台执行', error TEXT NOT NULL DEFAULT '',
 cancel_requested INTEGER NOT NULL DEFAULT 0, result_text TEXT NOT NULL DEFAULT '',
 context_brief INTEGER, schedule_key TEXT UNIQUE
, job_json TEXT NOT NULL DEFAULT '{}', result_json TEXT NOT NULL DEFAULT '{}', session_id INTEGER REFERENCES research_sessions(id), automatic INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 0, request_limit INTEGER);
CREATE UNIQUE INDEX one_active_task ON tasks(topic_id) WHERE status IN ('queued','running');
CREATE TABLE sources (
 id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
 title TEXT NOT NULL, url TEXT NOT NULL, content TEXT NOT NULL DEFAULT '',
 extent TEXT NOT NULL, published_at TEXT, fetched_at TEXT NOT NULL,
 UNIQUE(task_id,url)
);
CREATE TABLE briefs (
 id INTEGER PRIMARY KEY, topic_id INTEGER NOT NULL REFERENCES topics(id),
 task_id INTEGER NOT NULL UNIQUE REFERENCES tasks(id), title TEXT NOT NULL,
 body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE messages (
 id INTEGER PRIMARY KEY, topic_id INTEGER NOT NULL REFERENCES topics(id),
 task_id INTEGER REFERENCES tasks(id), brief_id INTEGER REFERENCES briefs(id),
 role TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE artifacts (
 id INTEGER PRIMARY KEY, topic_id INTEGER NOT NULL REFERENCES topics(id),
 title TEXT NOT NULL, body TEXT NOT NULL, version INTEGER NOT NULL,
 parent_id INTEGER REFERENCES artifacts(id), origin_task INTEGER REFERENCES tasks(id),
 created_at TEXT NOT NULL
);
CREATE TABLE usage (
 id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
 profile_id TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
 operation TEXT NOT NULL, created_at TEXT NOT NULL, day TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'reserved', input_tokens INTEGER, output_tokens INTEGER,
 estimate REAL, price_note TEXT NOT NULL DEFAULT ''
, route TEXT NOT NULL DEFAULT '', evaluation_id INTEGER REFERENCES item_evaluations(id), reserved_estimate REAL, request_key TEXT, attempt_count INTEGER NOT NULL DEFAULT 1, estimated_input_tokens INTEGER, estimated_output_tokens INTEGER, auto_released_at TEXT);
CREATE INDEX usage_day ON usage(day);
CREATE TABLE runtime (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE documents (
 id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
 publisher TEXT NOT NULL DEFAULT '', published_at TEXT, first_seen_at TEXT NOT NULL,
 last_fetched_at TEXT NOT NULL, extent TEXT NOT NULL, content TEXT NOT NULL DEFAULT '',
 content_hash TEXT NOT NULL, verified_at TEXT, verification TEXT NOT NULL DEFAULT '未核验'
);
CREATE TABLE document_task_links (
 document_id INTEGER NOT NULL REFERENCES documents(id), task_id INTEGER NOT NULL REFERENCES tasks(id), recorded_version_id INTEGER REFERENCES document_versions(id),
 PRIMARY KEY(document_id,task_id)
);
CREATE TABLE document_versions (
 id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
 content_hash TEXT NOT NULL, content TEXT NOT NULL, extent TEXT NOT NULL,
 fetched_at TEXT NOT NULL, verified_at TEXT, verification TEXT NOT NULL,
 UNIQUE(document_id,content_hash)
);
CREATE TABLE entities (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
 name TEXT NOT NULL, normalized_name TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
 brand TEXT NOT NULL DEFAULT '', variant TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'candidate',
 followed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, canonical_entity_id INTEGER REFERENCES entities(id),
 UNIQUE(kind,normalized_name,brand,variant)
);
CREATE TABLE events (
 id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL,
 title TEXT NOT NULL, what_happened TEXT NOT NULL, why_important TEXT NOT NULL,
 competitive_impact TEXT NOT NULL DEFAULT '', occurred_at TEXT, published_at TEXT,
 importance INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT 'active',
 background INTEGER NOT NULL DEFAULT 0, followup_event_id INTEGER REFERENCES events(id),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
, canonical_event_id INTEGER REFERENCES events(id), product_version TEXT NOT NULL DEFAULT '', representative_document_id INTEGER REFERENCES documents(id), independent_source_count INTEGER NOT NULL DEFAULT 0, heat_score REAL NOT NULL DEFAULT 0, first_party_confirmed INTEGER NOT NULL DEFAULT 0, cluster_locked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE event_claims (
 event_id INTEGER NOT NULL REFERENCES events(id), claim_id INTEGER NOT NULL REFERENCES claims(id),
 PRIMARY KEY(event_id,claim_id)
);
CREATE TABLE event_entities (
 event_id INTEGER NOT NULL REFERENCES events(id), entity_id INTEGER NOT NULL REFERENCES entities(id), feed_only INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(event_id,entity_id)
);
CREATE TABLE event_topics (
 event_id INTEGER NOT NULL REFERENCES events(id), topic_id INTEGER NOT NULL REFERENCES topics(id),
 impact TEXT NOT NULL DEFAULT '', feed_only INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(event_id,topic_id)
);
CREATE TABLE judgments (
 id INTEGER PRIMARY KEY, topic_id INTEGER NOT NULL REFERENCES topics(id),
 purpose TEXT NOT NULL CHECK(purpose IN ('行业竞争','部署决策')),
 status TEXT NOT NULL DEFAULT '待核实', current_version_id INTEGER,
 UNIQUE(topic_id,purpose)
);
CREATE TABLE judgment_versions (
 id INTEGER PRIMARY KEY, judgment_id INTEGER NOT NULL REFERENCES judgments(id),
 version INTEGER NOT NULL, conclusion TEXT NOT NULL, status TEXT NOT NULL,
 boundaries TEXT NOT NULL DEFAULT '', unresolved TEXT NOT NULL DEFAULT '',
 reason TEXT NOT NULL, event_id INTEGER REFERENCES events(id), created_at TEXT NOT NULL,
 UNIQUE(judgment_id,version)
);
CREATE TABLE judgment_evidence (
 version_id INTEGER NOT NULL REFERENCES judgment_versions(id), claim_id INTEGER NOT NULL REFERENCES claims(id),
 stance TEXT NOT NULL CHECK(stance IN ('支持','反对')),
 PRIMARY KEY(version_id,claim_id,stance)
);
CREATE TABLE research_questions (
 id INTEGER PRIMARY KEY, target_kind TEXT NOT NULL, target_id INTEGER,
 purpose TEXT NOT NULL CHECK(purpose IN ('行业竞争','部署决策')),
 main_question TEXT NOT NULL, subquestions_json TEXT NOT NULL DEFAULT '[]',
 conditions_json TEXT NOT NULL DEFAULT '{}', selected_note_ids_json TEXT NOT NULL DEFAULT '[]',
 completion TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ready', task_id INTEGER REFERENCES tasks(id),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE task_steps (
 id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), stage TEXT NOT NULL,
 status TEXT NOT NULL, inputs_json TEXT NOT NULL DEFAULT '{}', outputs_json TEXT NOT NULL DEFAULT '{}',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(task_id,stage)
);
CREATE TABLE collection_runs (
 id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL UNIQUE REFERENCES tasks(id),
 window_start TEXT, window_end TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
 scope_json TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL,
 finished_at TEXT
);
CREATE TABLE coverage_checks (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES collection_runs(id),
 target TEXT NOT NULL, query TEXT NOT NULL, status TEXT NOT NULL, result_count INTEGER NOT NULL DEFAULT 0,
 details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE daily_issues (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL UNIQUE REFERENCES collection_runs(id),
 coverage_start TEXT, coverage_end TEXT NOT NULL, status TEXT NOT NULL,
 event_ids_json TEXT NOT NULL DEFAULT '[]', revision_ids_json TEXT NOT NULL DEFAULT '[]',
 next_questions_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL
);
CREATE TABLE annotations (
 id INTEGER PRIMARY KEY, target_kind TEXT NOT NULL, target_id INTEGER NOT NULL,
 body TEXT NOT NULL, origin_message_id INTEGER UNIQUE REFERENCES messages(id),
 archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE annotation_versions (
 id INTEGER PRIMARY KEY, annotation_id INTEGER NOT NULL REFERENCES annotations(id),
 version INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(annotation_id,version)
);
CREATE TABLE station_settings (
 id INTEGER PRIMARY KEY CHECK(id=1), watchlist_confirmed INTEGER NOT NULL DEFAULT 0,
 sources_confirmed INTEGER NOT NULL DEFAULT 0, auto_enabled INTEGER NOT NULL DEFAULT 0,
 schedule_time TEXT NOT NULL DEFAULT '09:00', next_run TEXT, last_attempt_at TEXT,
 last_success_at TEXT, last_status TEXT NOT NULL DEFAULT 'never', last_error TEXT NOT NULL DEFAULT '',
 last_visit_at TEXT, coverage_json TEXT NOT NULL DEFAULT '{}'
, last_feed_visible_at TEXT);
CREATE TABLE watchlist_proposals (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
 reason TEXT NOT NULL, document_id INTEGER REFERENCES documents(id),
 status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
 UNIQUE(kind,name)
);
CREATE INDEX events_published ON events(published_at);
CREATE INDEX event_topics_topic ON event_topics(topic_id);
CREATE INDEX annotations_target ON annotations(target_kind,target_id);
CREATE TABLE event_aliases (
 identity_key TEXT PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id)
);
CREATE TABLE research_sessions (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, purpose TEXT NOT NULL,
 scope_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ready',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE research_messages (
 id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES research_sessions(id),
 task_id INTEGER REFERENCES tasks(id), role TEXT NOT NULL, body TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE TABLE research_operations (
 id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
 operation_key TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
 inputs_json TEXT NOT NULL, outputs_json TEXT NOT NULL DEFAULT '{}',
 elapsed_ms INTEGER, error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(task_id,operation_key)
);
CREATE TABLE source_snapshots (
 id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL REFERENCES document_versions(id),
 content_type TEXT NOT NULL, content_hash TEXT NOT NULL, body BLOB NOT NULL,
 headers_json TEXT NOT NULL DEFAULT '{}', method TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(version_id,content_hash)
);
CREATE TABLE document_chunks (
 id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL REFERENCES document_versions(id),
 position INTEGER NOT NULL, start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
 page INTEGER, heading TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
 content_hash TEXT NOT NULL, created_at TEXT NOT NULL, processing_state TEXT NOT NULL DEFAULT 'pending',
 UNIQUE(version_id,position)
);
CREATE TABLE ingestion_queue (
 version_id INTEGER PRIMARY KEY REFERENCES document_versions(id), task_id INTEGER REFERENCES tasks(id),
 status TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
, extraction_state TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE claim_evidence (
 claim_id INTEGER NOT NULL REFERENCES claims(id), chunk_id INTEGER NOT NULL REFERENCES document_chunks(id),
 task_id INTEGER REFERENCES tasks(id), verdict TEXT NOT NULL, reason TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(claim_id,chunk_id)
);
CREATE TABLE knowledge_items (
 id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
 body TEXT NOT NULL, conditions_json TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL, topic_id INTEGER REFERENCES topics(id), entity_id INTEGER REFERENCES entities(id),
 revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
, canonical_item_id INTEGER REFERENCES knowledge_items(id), evidence_hash TEXT);
CREATE TABLE knowledge_versions (
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES knowledge_items(id),
 version INTEGER NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
 task_id INTEGER REFERENCES tasks(id), reason TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(item_id,version)
);
CREATE TABLE knowledge_evidence (
 item_id INTEGER NOT NULL REFERENCES knowledge_items(id), claim_id INTEGER NOT NULL REFERENCES claims(id),
 PRIMARY KEY(item_id,claim_id)
);
CREATE TABLE research_gaps (
 id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE, question TEXT NOT NULL,
 reason TEXT NOT NULL, completion TEXT NOT NULL, priority INTEGER NOT NULL,
 target_kind TEXT NOT NULL DEFAULT 'domain', target_id INTEGER,
 origin_task_id INTEGER REFERENCES tasks(id), task_id INTEGER REFERENCES tasks(id),
 evidence_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'open',
 attempts INTEGER NOT NULL DEFAULT 0, next_check_at TEXT NOT NULL,
 automatic_allowed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE research_feedback (
 id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES research_sessions(id),
 task_id INTEGER REFERENCES tasks(id), item_id INTEGER REFERENCES knowledge_items(id),
 kind TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE research_experiences (
 id INTEGER PRIMARY KEY, query_key TEXT NOT NULL UNIQUE, query TEXT NOT NULL,
 scope_json TEXT NOT NULL, document_ids_json TEXT NOT NULL DEFAULT '[]',
 useful_count INTEGER NOT NULL DEFAULT 0, failure_count INTEGER NOT NULL DEFAULT 0,
 last_result TEXT NOT NULL, last_used_at TEXT NOT NULL
);
CREATE INDEX chunks_version ON document_chunks(version_id);
CREATE INDEX evidence_chunk ON claim_evidence(chunk_id);
CREATE INDEX research_messages_session ON research_messages(session_id,id);
CREATE INDEX research_gaps_pending ON research_gaps(status,next_check_at,priority);
CREATE INDEX research_ops_task ON research_operations(task_id,status);
CREATE INDEX chunk_processing ON document_chunks(processing_state,version_id);
CREATE TABLE source_aliases (
 url TEXT PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id)
);
CREATE TABLE research_cache (
 cache_key TEXT PRIMARY KEY, kind TEXT NOT NULL, context_key TEXT NOT NULL,
 inputs_json TEXT NOT NULL, outputs_json TEXT NOT NULL DEFAULT '{}',
 task_id INTEGER NOT NULL REFERENCES tasks(id), status TEXT NOT NULL,
 checked_at TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX research_cache_context ON research_cache(kind,context_key,status,checked_at);
CREATE TABLE knowledge_facets (
 item_id INTEGER NOT NULL REFERENCES knowledge_items(id), facet_key TEXT NOT NULL,
 kind TEXT NOT NULL, conditions_json TEXT NOT NULL, topic_id INTEGER REFERENCES topics(id),
 entity_id INTEGER REFERENCES entities(id), PRIMARY KEY(item_id,facet_key)
);
CREATE TABLE knowledge_changes (
 task_id INTEGER NOT NULL REFERENCES tasks(id), item_id INTEGER NOT NULL REFERENCES knowledge_items(id),
 change_type TEXT NOT NULL, related_id INTEGER REFERENCES knowledge_items(id), reason TEXT NOT NULL,
 PRIMARY KEY(task_id,item_id,change_type)
);
CREATE TABLE evidence_processing (
 chunk_id INTEGER NOT NULL REFERENCES document_chunks(id), context_key TEXT NOT NULL,
 task_id INTEGER NOT NULL REFERENCES tasks(id), status TEXT NOT NULL,
 PRIMARY KEY(chunk_id,context_key)
);
CREATE TABLE "claims" (
 id INTEGER PRIMARY KEY, document_id INTEGER REFERENCES documents(id),
 document_version_id INTEGER REFERENCES document_versions(id),
 statement TEXT NOT NULL, excerpt TEXT NOT NULL DEFAULT '',
 label TEXT NOT NULL CHECK(label IN ('公开披露','厂商宣称','分析判断','待核实')),
 verification TEXT NOT NULL DEFAULT '待核实', created_at TEXT NOT NULL, verified_at TEXT,
 UNIQUE(document_version_id,statement,label)
);
CREATE INDEX claims_document ON claims(document_id);
CREATE TABLE feed_sources (
 id INTEGER PRIMARY KEY, source_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('rss','web_list','json_list','external')),
 tier TEXT NOT NULL CHECK(tier IN ('T1','T1.5','T2')), category TEXT NOT NULL DEFAULT '',
 url TEXT NOT NULL DEFAULT '', publisher_key TEXT NOT NULL, owner_entity_id INTEGER REFERENCES entities(id),
 config_json TEXT NOT NULL DEFAULT '{}', published_after TEXT, cursor_json TEXT NOT NULL DEFAULT '{}',
 enabled INTEGER NOT NULL DEFAULT 0, poll_minutes INTEGER NOT NULL DEFAULT 60,
 next_poll_at TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0,
 last_success_at TEXT, cadence_days REAL, cadence_stale INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1
, archived_at TEXT CHECK(archived_at IS NULL OR enabled=0));
CREATE INDEX feed_sources_schedule ON feed_sources(enabled,next_poll_at);
CREATE TABLE feed_runs (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES feed_sources(id),
 task_id INTEGER REFERENCES tasks(id), status TEXT NOT NULL DEFAULT 'running',
 fetched_count INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0,
 gated_count INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 started_at TEXT NOT NULL, finished_at TEXT, elapsed_ms INTEGER,
 UNIQUE(task_id,source_id)
);
CREATE INDEX feed_runs_source ON feed_runs(source_id,id DESC);
CREATE TABLE feed_items (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES feed_sources(id),
 canonical_url TEXT NOT NULL UNIQUE, original_url TEXT NOT NULL, title TEXT NOT NULL,
 summary TEXT NOT NULL DEFAULT '', published_at TEXT, discovered_at TEXT NOT NULL,
 is_backfill INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'discovered'
 CHECK(state IN ('discovered','pending_date','gated_archive','prefiltered_out','scored_out','selected','clustered','duplicate')),
 gate_reason TEXT NOT NULL DEFAULT '', next_attempt_at TEXT, error TEXT NOT NULL DEFAULT '',
 tier TEXT NOT NULL CHECK(tier IN ('T1','T1.5','T2')), category TEXT NOT NULL DEFAULT '',
 publisher_key TEXT NOT NULL, owner_entity_id INTEGER REFERENCES entities(id),
 document_id INTEGER REFERENCES documents(id), version_id INTEGER REFERENCES document_versions(id),
 event_id INTEGER REFERENCES events(id), score REAL CHECK(score BETWEEN 0 AND 100),
 manual_score REAL CHECK(manual_score BETWEEN 0 AND 100), manual_reason TEXT NOT NULL DEFAULT '',
 output_json TEXT NOT NULL DEFAULT '{}', cluster_candidates_json TEXT, updated_at TEXT NOT NULL
, event_visible_at TEXT, manual_release INTEGER NOT NULL DEFAULT 0 CHECK(manual_release IN (0,1)), manual_target_event_id INTEGER REFERENCES events(id), track_mode TEXT NOT NULL DEFAULT 'briefing' CHECK(track_mode IN ('briefing','history')));
CREATE INDEX feed_items_queue ON feed_items(state,next_attempt_at,id);
CREATE INDEX feed_items_event ON feed_items(event_id,published_at);
CREATE INDEX feed_items_document ON feed_items(document_id);
CREATE TABLE feed_observations (
 source_id INTEGER NOT NULL REFERENCES feed_sources(id), item_id INTEGER NOT NULL REFERENCES feed_items(id),
 seen_at TEXT NOT NULL, PRIMARY KEY(source_id,item_id)
);
CREATE TABLE item_evaluations (
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES feed_items(id),
 stage TEXT NOT NULL, prompt_version TEXT NOT NULL, route TEXT NOT NULL,
 task_id INTEGER NOT NULL REFERENCES tasks(id), status TEXT NOT NULL DEFAULT 'pending',
 score REAL, reason TEXT NOT NULL DEFAULT '', request_json TEXT NOT NULL, result_json TEXT NOT NULL DEFAULT '{}',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(item_id,stage,prompt_version)
);
CREATE TABLE event_cluster_decisions (
 id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES feed_items(id),
 candidates_json TEXT NOT NULL DEFAULT '[]', similarity REAL, relation TEXT NOT NULL
 CHECK(relation IN ('same_event','follow_up','new_event')),
 reviewed INTEGER NOT NULL DEFAULT 0, manual INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
 final_event_id INTEGER NOT NULL REFERENCES events(id), created_at TEXT NOT NULL
);
CREATE INDEX event_cluster_item ON event_cluster_decisions(item_id,id);
CREATE INDEX events_activity ON events(updated_at) WHERE state='active' AND canonical_event_id IS NULL;
CREATE TABLE daily_briefings (
 day TEXT PRIMARY KEY, created_at TEXT NOT NULL, event_ids_json TEXT NOT NULL,
 background_ids_json TEXT NOT NULL, revision_ids_json TEXT NOT NULL
, body TEXT NOT NULL DEFAULT '', polished TEXT NOT NULL DEFAULT '', evidence_hash TEXT NOT NULL DEFAULT '', polish_attempted TEXT);
CREATE INDEX usage_route_day ON usage(day,route);
CREATE INDEX usage_created ON usage(created_at);
CREATE INDEX usage_evaluation ON usage(evaluation_id);
CREATE TABLE source_checks (
 id INTEGER PRIMARY KEY, document_id INTEGER UNIQUE REFERENCES documents(id),
 version_id INTEGER REFERENCES document_versions(id), feed_source_id INTEGER UNIQUE REFERENCES feed_sources(id),
 checked_at TEXT NOT NULL, final_url TEXT NOT NULL,
 etag TEXT NOT NULL DEFAULT '', last_modified TEXT NOT NULL DEFAULT '',
 CHECK((document_id IS NOT NULL AND version_id IS NOT NULL AND feed_source_id IS NULL)
    OR (document_id IS NULL AND version_id IS NULL AND feed_source_id IS NOT NULL))
);
CREATE INDEX feed_observations_item ON feed_observations(item_id,source_id);
CREATE INDEX feed_items_visible ON feed_items(event_visible_at,event_id) WHERE state='clustered';
CREATE INDEX feed_items_source ON feed_items(source_id);
CREATE TABLE feed_source_lifecycle (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, source_key TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('archive','restore','delete')), changed_at TEXT NOT NULL
);
CREATE INDEX feed_source_lifecycle_source ON feed_source_lifecycle(source_id);
CREATE INDEX feed_source_lifecycle_deleted_key ON feed_source_lifecycle(source_key) WHERE action='delete';
CREATE TABLE topic_research_schedules (
 topic_id INTEGER PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
 frequency TEXT NOT NULL CHECK (frequency IN ('daily','weekly')),
 schedule_time TEXT NOT NULL,
 weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
 next_run TEXT
);
CREATE TABLE feed_manual_reviews (
 id INTEGER PRIMARY KEY,
 item_id INTEGER NOT NULL REFERENCES feed_items(id),
 action TEXT NOT NULL CHECK(action IN ('release','score','assignment')),
 reason TEXT NOT NULL,
 score REAL,
 event_id INTEGER REFERENCES events(id),
 created_at TEXT NOT NULL
);
CREATE INDEX feed_manual_reviews_item ON feed_manual_reviews(item_id,id);
CREATE INDEX entities_canonical ON entities(canonical_entity_id);
CREATE TABLE entity_aliases (
 normalized_name TEXT NOT NULL,
 name TEXT NOT NULL,
 entity_id INTEGER NOT NULL REFERENCES entities(id), PRIMARY KEY(normalized_name,entity_id)
);
CREATE TABLE document_fetch_failures (
 document_id INTEGER PRIMARY KEY REFERENCES documents(id),
 checked_at TEXT NOT NULL,
 error TEXT NOT NULL
);
CREATE INDEX usage_task ON usage(task_id,id);
CREATE INDEX usage_active_reservations ON usage(auto_released_at) WHERE status='reserved';
CREATE VIEW model_call_ledger AS
SELECT id,task_id,request_key,attempt_count,provider,model,operation,route,created_at,day,status,
       coalesce(estimate,reserved_estimate) AS estimated_cost,
       coalesce(input_tokens,estimated_input_tokens)+coalesce(output_tokens,estimated_output_tokens) AS tokens,
       input_tokens,output_tokens,estimated_input_tokens,estimated_output_tokens,auto_released_at
FROM usage;
CREATE TABLE topic_retry_quotas (
 task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
 topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
 attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
 status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','finished','expired')),
 auto_released_at TEXT NOT NULL
);
CREATE INDEX topic_retry_expiry ON topic_retry_quotas(auto_released_at) WHERE status='active';
CREATE TABLE content_cache (
 content_hash TEXT NOT NULL,
 namespace TEXT NOT NULL,
 value BLOB NOT NULL,
 PRIMARY KEY(content_hash,namespace)
) WITHOUT ROWID;
CREATE TABLE research_evidence_versions (
 target_kind TEXT NOT NULL CHECK(target_kind IN ('topic','event')),
 target_id INTEGER NOT NULL,
 request_hash TEXT NOT NULL,
 evidence_hash TEXT NOT NULL,
 task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
 PRIMARY KEY(target_kind,target_id,request_hash)
) WITHOUT ROWID;
CREATE TABLE event_tags (
 event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
 tag TEXT NOT NULL,
 PRIMARY KEY(event_id, tag)
);
CREATE INDEX event_tags_tag ON event_tags(tag);
INSERT INTO station_settings(id) VALUES(1);
CREATE TABLE taxonomy_terms (
  category TEXT NOT NULL, term TEXT NOT NULL, parent TEXT, PRIMARY KEY(category,term)
);
CREATE TABLE facts (
  id INTEGER PRIMARY KEY, subject INTEGER NOT NULL REFERENCES entities,
  predicate TEXT NOT NULL, object INTEGER NOT NULL REFERENCES entities,
  details TEXT NOT NULL CHECK(json_valid(details)), status TEXT NOT NULL CHECK(status IN ('published','pending','rejected')),
  reason TEXT NOT NULL, manual INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, UNIQUE(subject,predicate,object,details)
);
CREATE INDEX facts_reverse ON facts(object,predicate);
CREATE INDEX facts_review ON facts(status,updated_at);
CREATE TABLE fact_evidence (
  fact_id INTEGER NOT NULL REFERENCES facts, claim_id INTEGER NOT NULL REFERENCES claims,
  chunk_id INTEGER NOT NULL REFERENCES document_chunks, task_id INTEGER REFERENCES tasks,
  grade TEXT NOT NULL, verdict TEXT NOT NULL, PRIMARY KEY(fact_id,claim_id,chunk_id)
);
CREATE INDEX fact_claim ON fact_evidence(claim_id);
CREATE TABLE fact_revisions (
  id INTEGER PRIMARY KEY, fact_id INTEGER REFERENCES facts, entity_id INTEGER REFERENCES entities,
  action TEXT NOT NULL, snapshot TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE industry_queue (
  version_id INTEGER REFERENCES document_versions, rules TEXT NOT NULL,
  status TEXT NOT NULL, task_id INTEGER REFERENCES tasks, next_position INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '', PRIMARY KEY(version_id,rules)
);
CREATE TABLE industry_sources (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 0,
  interval_days INTEGER NOT NULL DEFAULT 7, next_check TEXT, last_check TEXT, message TEXT NOT NULL DEFAULT '',
  version_id INTEGER REFERENCES document_versions
);
CREATE VIEW current_facts AS
SELECT f.id, a.id subject,a.name source,a.kind source_kind,f.predicate,b.id object,b.name target,b.kind target_kind,
 f.details,f.revision,f.manual,f.updated_at
FROM facts f JOIN entities x ON x.id=f.subject JOIN entities y ON y.id=f.object
JOIN entities a ON a.id=coalesce(x.canonical_entity_id,x.id)
JOIN entities b ON b.id=coalesce(y.canonical_entity_id,y.id)
WHERE a.state!='archived' AND b.state!='archived' AND f.status='published' AND EXISTS (
 SELECT 1 FROM fact_evidence ev JOIN claims c ON ev.claim_id=c.id JOIN document_versions v ON v.id=c.document_version_id
 JOIN documents d ON d.id=v.document_id WHERE ev.fact_id=f.id AND ev.verdict='支持' AND c.verification!='人工核对发现不符'
 AND v.content_hash=d.content_hash
);
CREATE VIEW product_components AS SELECT * FROM current_facts WHERE predicate IN ('搭载芯片','包含组件');
CREATE VIEW deployment_components AS SELECT * FROM current_facts WHERE source_kind='部署方案';
CREATE VIEW software_compatibility AS SELECT * FROM current_facts WHERE predicate IN ('支持设备','支持模型','依赖软件');
CREATE VIEW adoption_participants AS SELECT * FROM current_facts WHERE source_kind='采用案例';
CREATE VIEW adoption_milestones AS SELECT * FROM current_facts WHERE predicate='商业进展';
CREATE VIEW entity_roles AS SELECT * FROM current_facts WHERE predicate='承担角色';
CREATE VIEW review_items AS SELECT * FROM facts WHERE status='pending';
