# 앱 DB(SQLite) 저장소 — RiskStore(stdlib sqlite3 + Lock), PRAGMA user_version 마이그레이션(v1 = plan §5.2.2 rr_* 41표 DDL 전문), 살림 표 _schema_migrations·_user_credentials·_user_prefs
from __future__ import annotations

import fcntl
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app import config
from app.errors import AppError

log = logging.getLogger("hwax_risk.store")

# owner_sub 컬럼의 값은 heax 사용자 이메일(소문자)이다. 원천은 identity.py 의 heax `GET /api/v1/auth/me` 되묻기(plan §5.2.1·§8.2.8)이며
# X-Heax-User-* 헤더는 service 모드 앱에 복사되지 않고 위조 가능하므로 원천으로 쓰지 않는다.
# 아래 DDL 은 plan §5.2.2 A~H 의 ```sql 블록 8개(rr_ 41표·인덱스 58)를 바이트 그대로 옮긴 것이다 — 블록 경계의 빈 줄
# 하나 말고는 문장이 문서와 같다(고치려면 plan 을 먼저 고친다).
_DDL_V1_SQL = """\
CREATE TABLE IF NOT EXISTS rr_projects (
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  code TEXT NOT NULL, name TEXT, stage TEXT,
  predecessor_project_id TEXT,                  -- 계보(UI 입력) → RA revision_of
  adh_team TEXT, adh_group TEXT,                -- 사용자 확인값, 자동 채움 금지
  ra_entity_id INTEGER, adh_character_record_id TEXT,
  character_status TEXT CHECK(character_status IN ('seed','panel','confirmed')) DEFAULT 'seed',
  classification TEXT NOT NULL CHECK(classification IN ('internal','confidential')) DEFAULT 'confidential',  -- §5.2.5 (3) 반출 경계, 등록 화면 필수 선택
  lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','shipped','cancelled','archived')) DEFAULT 'active',
  closed_at INTEGER,                            -- lifecycle 이 active 를 떠난 시각
  corpus_excluded INTEGER NOT NULL DEFAULT 0,   -- 1 = 학습·통계·회수에서 제외(§0.6 코퍼스 필터)
  excluded_reason TEXT,                         -- 'fixture' | 'misregistered' | 'duplicate' | 'user' — corpus_excluded=1 이면 필수
  status TEXT NOT NULL CHECK(status IN ('active','purged')) DEFAULT 'active',
  mcp_visibility TEXT NOT NULL CHECK(mcp_visibility IN ('private','org')) DEFAULT 'private',  -- §5.1 원칙 9 투영·MCP 노출 토글(소유자만). private 면 RA 객체 미생성(external_sync.ra='withheld')·MCP 읽기 404 not_visible
  mcp_visibility_by TEXT, mcp_visibility_at INTEGER,   -- 토글 주체·시각(rr_audit(action='project.mcp_visibility') 동반)
  purged_at INTEGER, purge_report_json TEXT,    -- §5.2.6 회수 결과(층별 성공·불가 사유)
  merged_into TEXT,                             -- 중복 등록 병합 대상 project_id(§8.2.3 POST /projects/{id}/merge, P4)
  product_code TEXT,                            -- 대표 제품 코드(§7.6 라벨 경로 4 VOC 조회 키). 없으면 NULL 이고 경로 4 는 그 과제를 건너뛴다
  product_refs_json TEXT,                       -- [{kind: 'ra_model'|'product_code', value, ra_entity_id}] 다중 제품 연결(§7.6 경로 1·2 의 (a) 항)
  predecessor_product_code TEXT,                -- 계보 과제의 product_code(전작 VOC 를 이 과제 브리프에 실을 때의 조회 키)
  created_at INTEGER, updated_at INTEGER,
  UNIQUE(owner_sub, code));
CREATE INDEX IF NOT EXISTS ix_rr_projects_corpus ON rr_projects(status, corpus_excluded);
CREATE INDEX IF NOT EXISTS ix_rr_projects_product ON rr_projects(product_code);
CREATE INDEX IF NOT EXISTS ix_rr_projects_mcpvis ON rr_projects(mcp_visibility, status);

CREATE TABLE IF NOT EXISTS rr_requirements (                   -- §2.8b 요구 규격·치수 한계·필수 시나리오. 과제에 붙고 스냅샷에 복사되지 않는다
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('dim_limit','scenario','standard')),
  name TEXT NOT NULL,                           -- dim_limit: rr_dim_vocab.name · scenario: 시나리오 이름 · standard: 규격 번호
  op TEXT CHECK(op IN ('lte','gte','between')), -- dim_limit 전용, 그 밖에는 NULL
  value_json TEXT,                              -- dim_limit: 스칼라 또는 [lo,hi] · scenario: {taxonomy_key, required} · standard: {clause, title}
  unit TEXT,                                    -- dim_limit 전용. rr_dim_vocab.unit 과 다르면 등록 시 400 unit_mismatch
  source_ref TEXT,                              -- 요구의 출처 문자열(card:·paper:·URL·문서명). standard 는 필수
  status TEXT NOT NULL CHECK(status IN ('candidate','confirmed','waived')) DEFAULT 'candidate',
  waive_reason TEXT,                            -- status='waived' 이면 필수(422)
  inherited_from TEXT,                          -- 승계 원본 rr_requirements.id(§2.8b (2))
  decided_by TEXT, decided_at INTEGER, created_at INTEGER, updated_at INTEGER,
  UNIQUE(project_id, kind, name));
CREATE INDEX IF NOT EXISTS ix_rr_req_project ON rr_requirements(project_id, kind, status);
-- 불변식: kind='dim_limit' 이면 op·value_json·unit 이 전부 NOT NULL 이고 name 이 rr_dim_vocab 에 있다. 요구 편집은 ir_hash 를 바꾸지 않고 rr_states 재계산만 트리거한다(§2.8b (1)).

CREATE TABLE IF NOT EXISTS rr_project_members (                -- §5.2.1 멤버십. 과제 생성 시 owner 행 자동 삽입
  project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,   -- 과제 owner 의 복제(§5.2.1 신원 앵커)
  email TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('owner','editor','viewer')),
  added_by TEXT, added_at INTEGER, updated_at INTEGER,
  PRIMARY KEY(project_id, email));
CREATE INDEX IF NOT EXISTS ix_rr_members_email ON rr_project_members(email, role);
-- 불변식: 과제마다 role='owner' 행이 정확히 1건이고 그 email == rr_projects.owner_sub. 이양은 두 행 UPDATE + rr_projects.owner_sub + 하위 표 owner_sub 를 한 트랜잭션에서.

CREATE TABLE IF NOT EXISTS rr_sources (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('mcad','dyna','dyna_result','ecad')),
  app_key TEXT, ref_json TEXT NOT NULL, ref_key TEXT NOT NULL,   -- ref_key = kind:app_key:정렬 ref 문자열
  bridge_declared INTEGER DEFAULT 0, probe_json TEXT, probe_at INTEGER,
  adapter_version TEXT, created_at INTEGER,
  UNIQUE(project_id, ref_key));
CREATE INDEX IF NOT EXISTS ix_rr_sources_refkey ON rr_sources(ref_key);   -- 타 과제 동일 원천 감지(§8.2.3 duplicate_of)

CREATE TABLE IF NOT EXISTS rr_snapshots (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  ir_version TEXT NOT NULL, ir_hash TEXT NOT NULL,
  ir_json TEXT NOT NULL,                        -- rr_ir 원본(유일)
  source_ids_json TEXT NOT NULL,                -- [{kind, app_key, ref, hash, tool_version, tol_params}]
  kinds_json TEXT NOT NULL,                     -- ['mcad','dyna',…]
  node_count INTEGER, edge_count INTEGER, missing_json TEXT, warnings_n INTEGER,
  degraded TEXT,                                -- degraded_json 의 첫 값(호환 컬럼) | null
  degraded_json TEXT,                           -- §2.2 degraded 코드 배열(소스별 목록의 합집합)
  primary_source TEXT CHECK(primary_source IN ('mcad','dyna','ecad')),   -- §2.2. ir_hash 입력은 아니고 조회·화면·게이트 분기 키다
  capture_partial INTEGER NOT NULL DEFAULT 0,   -- 1 = 선택 호출 실패 또는 예산 초과로 부분 캡처(§2.11.3)
  app_versions_json TEXT,                       -- {kind: {version, captured_via, extra}} — A 계획의 source_ids_json.tool_version 유령 필드를 대체한다
  adapter_versions_json TEXT, ra_entity_id INTEGER, adh_digest_record_id TEXT,
  job_id TEXT,                                  -- 이 스냅샷을 만든 rr_snapshot_jobs.id
  created_at INTEGER,
  UNIQUE(project_id, ir_hash));
CREATE INDEX IF NOT EXISTS ix_rr_snapshots_project ON rr_snapshots(project_id, created_at);

CREATE TABLE IF NOT EXISTS rr_snapshot_jobs (                 -- §2.11.3 스냅샷 동결 잡. 실패해도 행이 남아 무엇이 왜 실패했는지가 보인다
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  label TEXT, kinds_json TEXT NOT NULL, params_json TEXT,     -- params: {report_ids, detect_result_file_id, allow_large}
  state TEXT NOT NULL CHECK(state IN ('queued','running','done','partial','failed')) DEFAULT 'queued',
  snapshot_id TEXT,                             -- done|partial 이면 채워진다
  error_json TEXT,                              -- {stage, kind, tool, call_id, message} — 실패·부분의 지점
  budget_s INTEGER, elapsed_ms INTEGER, calls_n INTEGER, calls_failed_n INTEGER,
  started_at INTEGER, finished_at INTEGER, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_snapshot_jobs_project ON rr_snapshot_jobs(project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_rr_snapshot_jobs_state ON rr_snapshot_jobs(state, created_at);
-- 기동 시 state='running' 인 행은 'failed'(error_json.stage='restart')로 마감한다. 배치 패널 잡 표(rr_jobs)와 별개다 — 수명·상태 어휘·소유가 다르다.

CREATE TABLE IF NOT EXISTS rr_snapshot_calls (                -- 행 정의는 §2.11.4
  call_id TEXT PRIMARY KEY,                     -- '<job_id[:8]>-<seq:03d>' — 실패 잡에는 스냅샷이 없으므로 접두는 잡 id 다
  job_id TEXT NOT NULL, snapshot_id TEXT,       -- snapshot_id 는 NULL 허용(실패·부분 잡의 원문 보존, 30일 뒤 response_gz=NULL)
  owner_sub TEXT NOT NULL,
  seq INTEGER NOT NULL, source_kind TEXT NOT NULL, app_key TEXT,
  channel TEXT NOT NULL CHECK(channel IN ('mcp','rest')), tool TEXT NOT NULL,
  args_json TEXT, args_hash TEXT, ok INTEGER NOT NULL DEFAULT 1, http_status INTEGER,
  response_sha256 TEXT, response_gz BLOB, response_bytes INTEGER,
  contract_ok INTEGER,                          -- §2.13.1 response_contract 검사 결과(NULL = 계약 미정의)
  contract_missing_json TEXT,                   -- 빠진 JSON pointer 목록(위반 시)
  reused_from_call_id TEXT,                     -- §2.11.3 재요청 시 원문 재사용
  started_at INTEGER, duration_ms INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS ix_rr_calls_snapshot ON rr_snapshot_calls(snapshot_id, seq);
CREATE INDEX IF NOT EXISTS ix_rr_calls_job ON rr_snapshot_calls(job_id, seq);
CREATE INDEX IF NOT EXISTS ix_rr_calls_args ON rr_snapshot_calls(args_hash, ok);   -- 재사용 조회

CREATE TABLE IF NOT EXISTS rr_ir_nodes (
  snapshot_id TEXT NOT NULL, nid TEXT NOT NULL, owner_sub TEXT NOT NULL,
  kind TEXT, source_kind TEXT, name TEXT, name_norm TEXT,
  ckey TEXT, dn TEXT, geom_fp TEXT, asm_key TEXT, material_norm TEXT,
  size_sorted_json TEXT, volume REAL, attrs_json TEXT,
  PRIMARY KEY(snapshot_id, nid));
CREATE INDEX IF NOT EXISTS ix_rr_nodes_ckey ON rr_ir_nodes(ckey);
CREATE INDEX IF NOT EXISTS ix_rr_nodes_name ON rr_ir_nodes(name_norm);
CREATE INDEX IF NOT EXISTS ix_rr_nodes_fp ON rr_ir_nodes(geom_fp);

CREATE TABLE IF NOT EXISTS rr_ir_edges (
  snapshot_id TEXT NOT NULL, eid TEXT NOT NULL, owner_sub TEXT NOT NULL,
  kind TEXT NOT NULL, kind_family TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL,
  ck_a TEXT, ck_b TEXT, subject_key TEXT, status TEXT, attrs_json TEXT,
  PRIMARY KEY(snapshot_id, eid));
CREATE INDEX IF NOT EXISTS ix_rr_edges_subject ON rr_ir_edges(subject_key);
CREATE INDEX IF NOT EXISTS ix_rr_edges_kind ON rr_ir_edges(snapshot_id, kind);

CREATE TABLE IF NOT EXISTS rr_part_keys (
  ckey TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  status TEXT NOT NULL CHECK(status IN ('candidate','confirmed','merged')) DEFAULT 'candidate',
  merged_into TEXT, display_name TEXT,          -- §2.7.3 display_name(RA part 축 value)
  name_norm_canon TEXT NOT NULL, geom_bucket TEXT NOT NULL, material_norm TEXT NOT NULL,
  vocab_version TEXT,                           -- 이 행의 name_norm_canon 을 만든 rr_dim_vocab 버전(§2.7.1 재계산 — 메이저 승급 후 옛 행 식별)
  aliases_json TEXT,                            -- [{project_id, domain, label, local_key, name_norm}] 동의어 원장(§2.7.3)
  ra_part_entity_id INTEGER, first_project_id TEXT, first_snapshot_id TEXT, first_nid TEXT,
  n_projects INTEGER DEFAULT 1, n_snapshots INTEGER DEFAULT 1,
  merge_evidence_json TEXT,                     -- §2.7.3 자동 승계 근거 {method, score, base_snapshot_id, target_snapshot_id, base_nid, target_nid}(사람 병합은 NULL)
  created_by TEXT, decided_by TEXT, decided_at INTEGER, created_at INTEGER, updated_at INTEGER);   -- decided_by = 'code:pair_correspondence' | 사용자 sub
CREATE INDEX IF NOT EXISTS ix_rr_part_keys_canon ON rr_part_keys(name_norm_canon);
CREATE INDEX IF NOT EXISTS ix_rr_part_keys_merged ON rr_part_keys(merged_into);

CREATE TABLE IF NOT EXISTS rr_sameas (
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  scope TEXT NOT NULL CHECK(scope IN ('intra','pair','global')),   -- intra: 한 스냅샷 안 mcad↔dyna↔ecad, pair: base↔target, global: ckey 쌍(§2.6.2 1단계)
  pair_key TEXT NOT NULL,                       -- intra: project_id, pair: 정렬한 두 project_id '|' 결합, global: '-'
  a_stable TEXT NOT NULL, b_stable TEXT NOT NULL,   -- stable key(§2.6.2 1단계): mcad canon_key · dyna name_norm_canon+'@'+elem_class · ecad refdes · global 은 ckey
  method TEXT, score REAL, status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
  prev_status TEXT, prev_decided_by TEXT, prev_decided_at INTEGER,   -- §5.9.5 rekey — 뒤집힌 확정의 직전 값(번복 이력, 행 하나로 유지)
  evidence TEXT, decided_by TEXT, decided_at INTEGER, snapshot_id_at_decision TEXT,
  UNIQUE(scope, pair_key, a_stable, b_stable));

CREATE TABLE IF NOT EXISTS rr_iface_ledger (
  project_id TEXT NOT NULL, pair_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  kind_override TEXT, status TEXT NOT NULL CHECK(status IN ('confirmed','rejected','manual')),
  note TEXT, geom_fp_a TEXT, geom_fp_b TEXT, needs_review INTEGER DEFAULT 0,
  decided_by TEXT, decided_at INTEGER, snapshot_id_at_decision TEXT,
  PRIMARY KEY(project_id, pair_key));

CREATE TABLE IF NOT EXISTS rr_dim_vocab (                     -- 행 정의는 §2.8
  name TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('overall','thickness','gap','offset','count','param','result','other')),
  unit TEXT, description TEXT, synonyms_json TEXT, stop_tokens_json TEXT,
  tol_abs REAL, tol_rel REAL,                   -- §3.3.4 dims_named 변경 임계(없으면 0.02 mm · 1%)
  vocab_version TEXT, created_by TEXT, created_at INTEGER);

CREATE TABLE IF NOT EXISTS rr_dim_defs (                      -- 행 정의는 §2.8
  project_id TEXT NOT NULL, name TEXT NOT NULL, owner_sub TEXT NOT NULL,
  extractor TEXT NOT NULL,                      -- §2.8 제한 문법 문자열(node[ck=…].attr · edge[name=A|B].attr · dim(a)-dim(b) · const:…)
  created_by TEXT, created_at INTEGER, updated_at INTEGER,
  PRIMARY KEY(project_id, name));

CREATE TABLE IF NOT EXISTS rr_states (
  snapshot_id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  state_json TEXT NOT NULL, feature_json TEXT NOT NULL,
  rule_hits_json TEXT, character_seed_json TEXT, gates_json TEXT NOT NULL,
  summary_text TEXT, summary_status TEXT CHECK(summary_status IN ('ok','lint_failed')),   -- §3.2.7
  blocked INTEGER DEFAULT 0, state_version TEXT, rule_version TEXT, taxonomy_version TEXT, computed_at INTEGER);

CREATE TABLE IF NOT EXISTS rr_diffs (
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  base_snapshot_id TEXT NOT NULL, target_snapshot_id TEXT NOT NULL,
  base_project_id TEXT NOT NULL, target_project_id TEXT NOT NULL,
  pair_kind TEXT CHECK(pair_kind IN ('same_project_revision','cross_project')),
  diff_version TEXT NOT NULL, diff_json TEXT NOT NULL, summary_text TEXT NOT NULL,
  summary_status TEXT CHECK(summary_status IN ('ok','lint_failed')),
  stats_json TEXT, comparability_json TEXT, gates_json TEXT, diff_hash TEXT,
  ra_entity_id INTEGER, created_at INTEGER,
  UNIQUE(base_snapshot_id, target_snapshot_id));

CREATE TABLE IF NOT EXISTS rr_diff_events (
  diff_id TEXT NOT NULL, cid TEXT NOT NULL, owner_sub TEXT NOT NULL,
  layer TEXT NOT NULL CHECK(layer IN ('structural','parametric','semantic')),
  code TEXT NOT NULL, change_kind TEXT, subject_key TEXT, ckeys_json TEXT,
  magnitude REAL, unit TEXT, rel REAL,
  confidence TEXT CHECK(confidence IN ('high','medium','low')),
  design_relevant INTEGER DEFAULT 1, unconfirmed INTEGER DEFAULT 0, excluded_reason TEXT,
  text TEXT,                                    -- 정규 표기(§3.4.1)
  PRIMARY KEY(diff_id, cid));
CREATE INDEX IF NOT EXISTS ix_rr_events_code ON rr_diff_events(code);
CREATE INDEX IF NOT EXISTS ix_rr_events_kind ON rr_diff_events(change_kind);
CREATE INDEX IF NOT EXISTS ix_rr_events_subject ON rr_diff_events(subject_key);

CREATE TABLE IF NOT EXISTS rr_gate_acks (                     -- §3.2.2 게이트 레코드의 ack_by·ack_at·ack_reason 이 사는 곳
  snapshot_id TEXT NOT NULL, gate TEXT NOT NULL CHECK(gate IN ('G1','G2','G3','G4','G5','G6','G7')),
  owner_sub TEXT NOT NULL, diff_id TEXT,        -- G7·pair 게이트는 diff 스코프
  ack_by TEXT NOT NULL, ack_at INTEGER NOT NULL, ack_reason TEXT NOT NULL,   -- reason ≤300자, 빈 문자열 금지(422)
  gates_hash TEXT NOT NULL,                     -- ack 시점 gates_json 의 sha1[:12] — 게이트 재계산으로 상태가 바뀌면 ack 는 stale
  revoked_by TEXT, revoked_at INTEGER,          -- DELETE 는 행 삭제가 아니라 revoke 표기(§5.2.1 삭제 없음)
  PRIMARY KEY(snapshot_id, gate));
-- ack 가 붙어도 gates_json 의 pass 는 false 로 남는다(§3.2.2). G6 은 blocking 이라 ack 로 넘길 수 없다(422 gate_blocking).

CREATE TABLE IF NOT EXISTS rr_targets (
  target_key TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('snap','diff')), ref_id TEXT NOT NULL,
  project_id TEXT NOT NULL, base_project_id TEXT, ir_hash TEXT NOT NULL,
  principal_json TEXT, consent_at INTEGER, roster_frozen_at INTEGER,
  level TEXT NOT NULL DEFAULT 'C0',             -- C0 | C1 | C2 | C2(closed) | C3
  close_level TEXT,                             -- Settings risk_default_close_level 스냅샷(C2|C3)
  verdict_candidate TEXT, verdict_final TEXT CHECK(verdict_final IN ('go','conditional','no-go','undetermined')),
  verdict_note TEXT, verdict_by TEXT, verdict_at INTEGER,
  external_sync_json TEXT NOT NULL,             -- §5.5.3
  superseded_by TEXT, report_ids_json TEXT, planner_version TEXT,
  created_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_targets_project ON rr_targets(project_id, created_at);

CREATE TABLE IF NOT EXISTS rr_roster (                        -- §6.3
  target_key TEXT NOT NULL, agent_key TEXT NOT NULL, owner_sub TEXT NOT NULL, domain TEXT NOT NULL,
  relevance REAL, rank_in_domain INTEGER, ecad_dependent INTEGER DEFAULT 0, frozen_at INTEGER,
  role_sha TEXT, persona_rev TEXT,              -- 로스터 동결 시점의 좌석 원본 role 문자열 sha256[:12] 와 그 값의 사람이 읽는 판번호(§7.7 스탬프) — 페르소나가 바뀐 뒤 회수한 발췌를 E7 에서 [이전 정의] 로 표기하는 근거
  PRIMARY KEY(target_key, agent_key));

CREATE TABLE IF NOT EXISTS rr_coverage (                      -- §6.8.1
  target_key TEXT NOT NULL, agent_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  domain TEXT NOT NULL, tier TEXT, origin TEXT CHECK(origin IN ('primary','counter')),
  status TEXT NOT NULL CHECK(status IN ('pending','assigned','running','done','done_weak','abstain',
                                        'failed','skipped','deferred','carried')) DEFAULT 'pending',
  cycle INTEGER DEFAULT 1, retry INTEGER DEFAULT 0,
  panel_id TEXT, opinion_id TEXT, adh_record_id TEXT, ra_assessment_id INTEGER,
  carried_from_opinion_id TEXT, reason TEXT,
  status_source TEXT NOT NULL CHECK(status_source IN ('code','human')) DEFAULT 'code',
  decided_by TEXT, decided_at INTEGER,          -- 사람 전이(skipped·carried→pending)의 주체·시각, PUT /targets/{key}/coverage/{agent_key}
  model TEXT,                                   -- 종결 시 그 패널의 rr_panels.model_json.model 사본(진행판·통합 보고서 모델 혼합 표, D6)
  started_at INTEGER, finished_at INTEGER, updated_at INTEGER,
  PRIMARY KEY(target_key, agent_key));
-- 부분 유니크 인덱스 rr_cov_active(§6.8.1): 활성(assigned|running) 행만 담는 작은 인덱스로 편성기의 rowcount 선점 UPDATE 와 불변식 검사를 빠르게 한다.
-- 다른 타깃 동시 착석은 막지 않는다(Tier A 는 두 타깃이 같은 대표 15명을 원한다). '전문가 전역 동시 1석' 정책으로 바꾸려면 열을 (agent_key) 로 줄이는 마이그레이션 1건이다.
CREATE UNIQUE INDEX IF NOT EXISTS rr_cov_active ON rr_coverage(agent_key, target_key) WHERE status IN ('assigned','running');
CREATE INDEX IF NOT EXISTS ix_rr_cov_status ON rr_coverage(target_key, status);

CREATE TABLE IF NOT EXISTS rr_panels (
  id TEXT PRIMARY KEY, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  panel_no INTEGER NOT NULL, tier TEXT, seats_json TEXT NOT NULL,
  chair_template TEXT NOT NULL DEFAULT 'risk-review', modifiers_json TEXT, rounds INTEGER,
  engine TEXT CHECK(engine IN ('web','mcp')), tool_mode TEXT CHECK(tool_mode IN ('tools','evidence_only')),
  conv_id TEXT, report_id INTEGER,
  status TEXT NOT NULL CHECK(status IN ('planned','running','done','error')) DEFAULT 'planned',
  decision_text TEXT, risk_spec_json TEXT, risk_spec_parsed INTEGER DEFAULT 0,
  quality_json TEXT, llm_calls INTEGER, llm_calls_planned INTEGER,
  budget_json TEXT,                             -- §6.10.2 {S, R, T, est_low, est_high, cap, rounds_planned, tools_planned}
  evidence_refs_json TEXT,                      -- 이 패널 브리프에 실린 E0~E9 항목의 ref 목록(인용 추적)
  evidence_excluded_json TEXT,                  -- 사람이 RecallPreview·POST jobs 의 exclude_evidence 로 뺀 항목 키·ref 목록(§5.6, rr_audit 동반)
  brief_gz BLOB, brief_hash TEXT,               -- 이 패널이 실제로 받은 evidence 배열의 직렬화 전문 gzip 과 그 sha256[:12] — 브리프는 시변 조립물이라 원문이 없으면 quote·인용 재현이 불가하다(§5.6.1)
  brief_item_hashes_json TEXT,                  -- {E0:'<sha256[:12]>', E0c:…, …, M:…} 항목별 해시. 같은 타깃의 이전 패널과 비교해 quality_json.brief_drift[] 를 만든다
  brief_token_hash TEXT, brief_token_exp INTEGER,      -- §8.2.5 MCP `risk_get_brief` 대조용. UI·REST 가 발급한 1회용 토큰의 sha256[:32] 와 만료(발급 시각 + risk_brief_token_ttl_s). 토큰 원문은 저장하지 않는다
  model_json TEXT,                              -- D6 모델 출처 {runtime, provider, model, endpoint_host, captured ∈ health_snapshot|caller_reported|unavailable, engine_rev, chair_rev, seat_contract_rev, sampling{temperature, top_p, max_tokens, seed?}, model_end?}(§6.7.2 1·7단계, §6.11)
  retry INTEGER DEFAULT 0, error TEXT, started_at INTEGER, ended_at INTEGER, created_at INTEGER,
  UNIQUE(target_key, panel_no));

CREATE TABLE IF NOT EXISTS rr_jobs (
  id TEXT PRIMARY KEY, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL, tier TEXT,
  state TEXT NOT NULL CHECK(state IN ('queued','running','paused','cancelling','cancelled','completed','failed')),
  pause_reason TEXT CHECK(pause_reason IN ('diminishing','daily_cap','user')),
  concurrency INTEGER DEFAULT 1, params_json TEXT, progress_json TEXT,   -- params_json 에 user_memo·modifiers·exclude_evidence[] 보존
  state_by TEXT, state_at INTEGER,              -- pause/resume/cancel 주체·시각(자동 정지는 'code:diminishing'·'code:daily_cap')
  credential_email TEXT,                        -- 러너가 실제로 쓴 PAT 의 email(§0.1.6 (b) 후보 순서), 서비스 자격이면 'service'
  panels_done INTEGER DEFAULT 0, panels_total INTEGER, error TEXT, created_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_jobs_state ON rr_jobs(state, created_at);

CREATE TABLE IF NOT EXISTS rr_panel_calls (                   -- 패널 중 좌석 도구 호출 원문. 포털 conv_store 는 사본이고 이 표가 정본이다(§6.7.2 7단계)
  call_id TEXT PRIMARY KEY,                     -- '<panel_id[:8]>-<seq:03d>'
  panel_id TEXT NOT NULL, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  seq INTEGER NOT NULL, agent_key TEXT, round INTEGER,        -- agent_key 가 NULL 이면 좌석 귀속 불가(지정 도구·공용 주입)
  source TEXT NOT NULL CHECK(source IN ('sse','events','tool_inject')),   -- sse: 러너 직접 캡처 · events: POST /panels/{id}/complete 의 events[] · tool_inject: delib_opts.tools 결과
  tool TEXT NOT NULL, app_key TEXT, args_text TEXT,
  ok INTEGER NOT NULL DEFAULT 1,
  result_gz BLOB, result_bytes INTEGER, sha256 TEXT,          -- 원문 전문(절단 없음). sha256 은 gzip 해제본의 해시
  conv_id TEXT, activity_idx INTEGER,           -- 포털 대화 좌표(있을 때만) — 레거시 'tool:conv:<conv_id>#<idx>' 참조 해석 키
  started_at INTEGER, duration_ms INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS ix_rr_panel_calls_panel ON rr_panel_calls(panel_id, seq);
CREATE INDEX IF NOT EXISTS ix_rr_panel_calls_agent ON rr_panel_calls(agent_key, started_at);
CREATE INDEX IF NOT EXISTS ix_rr_panel_calls_conv ON rr_panel_calls(conv_id, activity_idx);

CREATE TABLE IF NOT EXISTS rr_seat_opinions (
  opinion_id TEXT PRIMARY KEY, target_key TEXT NOT NULL, panel_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  agent_key TEXT NOT NULL, domain TEXT NOT NULL, persona_rev TEXT,   -- 이 의견을 낸 시점의 좌석 페르소나 판번호(rr_roster.persona_rev 사본) — E7 [이전 정의] 접두 판정
  origin TEXT CHECK(origin IN ('primary','counter','adversary','new')),   -- adversary·new 는 원장 미집계 의견(§6.7 8단계·§6.8.3 4)
  cycle INTEGER DEFAULT 1,
  opinion_json TEXT NOT NULL,                   -- seat_opinion 전체(§0.1.3)
  final_stance TEXT CHECK(final_stance IN ('agree','conditional','oppose','abstain')),
  tool_calls_n INTEGER, tool_calls_ok INTEGER, knowledge_hits_n INTEGER,
  cited_refs_json TEXT, quality_json TEXT, raised_finding_ids_json TEXT,
  excerpt_for_rag TEXT,                         -- ≤1500자, E7·AIDataHub 섹션 2 의 원천
  adh_record_id TEXT, ra_assessment_id INTEGER, created_at INTEGER,
  UNIQUE(target_key, agent_key, cycle));
CREATE INDEX IF NOT EXISTS ix_rr_opinions_agent ON rr_seat_opinions(agent_key, created_at);

CREATE TABLE IF NOT EXISTS rr_findings (
  finding_id TEXT PRIMARY KEY, claim_uid TEXT NOT NULL UNIQUE,   -- '<panel_id>#F1' | '#G1' | 사람은 '<target_key>#H<n>'(§0.2.2)
  origin TEXT NOT NULL CHECK(origin IN ('llm','human')) DEFAULT 'llm',
  author_sub TEXT,                              -- origin='human' 일 때 필수(작성자 이메일), llm 이면 NULL
  target_key TEXT NOT NULL, panel_id TEXT, opinion_id TEXT,      -- panel_id 는 origin='human' 에서만 NULL 허용(CHECK 로 강제하지 않고 파서·API 가 보장)
  project_id TEXT NOT NULL, snapshot_id TEXT, diff_id TEXT, owner_sub TEXT NOT NULL,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  direction TEXT NOT NULL CHECK(direction IN ('risk','improvement','neutral')),
  domain TEXT, mechanism TEXT, mechanism_detail TEXT, mechanism_free TEXT,
  change_kind TEXT, subject_key TEXT, ckeys_json TEXT, trigger_condition TEXT,
  severity TEXT CHECK(severity IN ('경미','중대','치명')), sev3 INTEGER,
  judgement TEXT CHECK(judgement IN ('OK','WARNING','FAIL','undetermined')),
  detectability TEXT, detect_tool TEXT,
  evidence_grade TEXT, precedent TEXT CHECK(precedent IN ('in_range','out_of_range','none')),
  requirement_ref TEXT,                         -- §2.8b (5) 이 finding 이 가리키는 요구 `req:<name>`(없으면 NULL). cites 와 별개로 '무슨 요구를 어겼나' 를 조인한다
  dangling INTEGER DEFAULT 0, cluster_key TEXT NOT NULL,      -- 삽입 시 동결. 조인은 resolve_cluster_key() 를 거친다(§4.3.2)
  finding_json TEXT NOT NULL,                   -- finding 전체 + feature_snapshot + precedent_refs + ref_aliases
  recall_eligible INTEGER NOT NULL DEFAULT 1,   -- 0 = suspect_text 적중(§3.4.1) 또는 actor_verified=false 패널 산출 → E5·E7 후보 제외(그 타깃 등록부·보고서에는 남는다)
  status TEXT NOT NULL CHECK(status IN ('open','rejected_in_panel','verified','dismissed','mitigated','superseded')) DEFAULT 'open',
  status_source TEXT NOT NULL CHECK(status_source IN ('code','label_auto','label_manual','human')) DEFAULT 'code',
  status_decided_by TEXT, status_decided_at INTEGER,
  status_reason TEXT, superseded_by TEXT,
  ra_entity_id INTEGER, adh_record_id TEXT,
  taxonomy_version TEXT, rule_version TEXT, ir_version TEXT, diff_version TEXT,
  created_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_findings_cluster ON rr_findings(cluster_key);
CREATE INDEX IF NOT EXISTS ix_rr_findings_req ON rr_findings(requirement_ref);
CREATE INDEX IF NOT EXISTS ix_rr_findings_origin ON rr_findings(origin, target_key);
CREATE INDEX IF NOT EXISTS ix_rr_findings_recall ON rr_findings(recall_eligible, status);
CREATE INDEX IF NOT EXISTS ix_rr_findings_subject ON rr_findings(subject_key);
CREATE INDEX IF NOT EXISTS ix_rr_findings_mech ON rr_findings(mechanism, mechanism_detail, change_kind);
CREATE INDEX IF NOT EXISTS ix_rr_findings_project ON rr_findings(project_id, status);

CREATE TABLE IF NOT EXISTS rr_registry (
  target_key TEXT NOT NULL, cluster_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  merged_json TEXT NOT NULL,                    -- 대표 finding + member finding_ids + resolving_checks 집합 + precedent_clusters + rejected_refs
  support INTEGER DEFAULT 1, contested INTEGER DEFAULT 0,
  rejected INTEGER DEFAULT 0,                   -- §4.7.1 status='rejected_in_panel' 원자 수(support 와 분리). support=0 AND rejected≥1 이면 행 status 도 rejected_in_panel
  family_key TEXT,                              -- §4.3.2 sha1(mechanism|mechanism_detail|change_kind)[:12] — subject 를 뺀 키. 근접 중복 클러스터 스캔의 묶음
  direction TEXT, mechanism TEXT, mechanism_detail TEXT, change_kind TEXT, subject_key TEXT,
  severity TEXT, sev3 INTEGER, judgement TEXT, evidence_grade TEXT, precedent TEXT,
  weak_subject INTEGER DEFAULT 0, priority REAL,   -- §4.3.2 · §4.7.1
  status TEXT NOT NULL CHECK(status IN ('open','rejected_in_panel','verified','dismissed','mitigated','superseded')) DEFAULT 'open',
  status_source TEXT NOT NULL CHECK(status_source IN ('code','label_auto','label_manual','human')) DEFAULT 'code',
  status_decided_by TEXT, status_decided_at INTEGER, status_note TEXT,
  status_basis_json TEXT,                       -- {evidence_ref?, label_id?, finding_ids[], support_at_decision, sev3_at_decision, grade_at_decision} — 재제기 비교의 기준선(§4.7.1)
  needs_review_json TEXT,                       -- {escalated: bool, since: <epoch>, by_target: '<T′>', delta: {sev3, grade, support}} — 사람이 닫은 행이 더 강한 근거로 재제기됐을 때
  verified_by_json TEXT, stale_json TEXT,       -- §4.8 {<T′>: {stale: bool, unraised: bool}}
  human_n INTEGER DEFAULT 0,                    -- §4.7.1 사람 finding 수(support 와 분리, 좌석으로 세지 않는다)
  superseded_by TEXT, ra_entity_id INTEGER, updated_at INTEGER,
  PRIMARY KEY(target_key, cluster_key));
CREATE INDEX IF NOT EXISTS ix_rr_registry_cluster ON rr_registry(cluster_key);
CREATE INDEX IF NOT EXISTS ix_rr_registry_subject ON rr_registry(subject_key, status);
CREATE INDEX IF NOT EXISTS ix_rr_registry_family ON rr_registry(family_key, status);

CREATE TABLE IF NOT EXISTS rr_cluster_alias (                 -- §4.3.2 cluster_key 생명주기. 옛 키 → 새 키의 유일한 자리
  old_cluster_key TEXT PRIMARY KEY, new_cluster_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  reason TEXT NOT NULL CHECK(reason IN ('taxonomy_major','ckey_merge','iface_alias','dim_rename','cluster_merge')),
  evidence_json TEXT,                           -- {from, to, subject_before, subject_after, score?, vocab_version?, taxonomy_version?}
  decided_by TEXT NOT NULL, decided_at INTEGER NOT NULL,
  revoked_by TEXT, revoked_at INTEGER);         -- revoke 는 행 삭제가 아니라 표기(§5.2.1) — resolve_cluster_key() 가 건너뛴다
CREATE INDEX IF NOT EXISTS ix_rr_cluster_alias_new ON rr_cluster_alias(new_cluster_key);
-- 불변식: resolve_cluster_key() 체인 ≤5홉이고 순환 0(야간 잡이 rr_metrics(dimension=global, metric=nightly_cluster_alias_cycle) 로 건수를 남긴다).

CREATE TABLE IF NOT EXISTS rr_registry_status_log (           -- append-only. 등록부·finding status 의 전이 이력(§4.7.1, §7.6)
  id TEXT PRIMARY KEY, target_key TEXT NOT NULL, cluster_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  seq INTEGER NOT NULL,                         -- (target_key, cluster_key) 안에서 1부터 증가, 응답 status_log_seq
  from_status TEXT, to_status TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('code','label_auto','label_manual','human')),
  decided_by TEXT, decided_at INTEGER NOT NULL,
  evidence_ref TEXT, note TEXT, label_id TEXT,
  basis_json TEXT,                              -- 그 시점 support·sev3·evidence_grade·member finding_ids
  applied INTEGER NOT NULL DEFAULT 1,           -- 0 = 우선순위 규칙에 막혀 status 를 바꾸지 못한 시도(§7.6 conflict_with_human) — 시도도 남긴다
  UNIQUE(target_key, cluster_key, seq));
CREATE INDEX IF NOT EXISTS ix_rr_status_log_cluster ON rr_registry_status_log(cluster_key, decided_at);

CREATE TABLE IF NOT EXISTS rr_claim_refs (
  claim_uid TEXT NOT NULL, ref_type TEXT NOT NULL, ref TEXT NOT NULL, quote TEXT,
  owner_sub TEXT NOT NULL, target_key TEXT NOT NULL, dangling INTEGER DEFAULT 0,
  PRIMARY KEY(claim_uid, ref_type, ref));
CREATE INDEX IF NOT EXISTS ix_rr_claim_refs_ref ON rr_claim_refs(ref);

CREATE TABLE IF NOT EXISTS rr_character (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  facet TEXT NOT NULL CHECK(facet IN ('intent','constraint','anomaly','lineage','vulnerability','strength','tradeoff','unknown')),
  tag TEXT, tags_json TEXT,                     -- tag = 대표 태그(통제 어휘 첫 항목, 없으면 NULL — 병합 키), tags_json = 전체 태그 배열(§4.6.4 2)
  statement TEXT NOT NULL, polarity TEXT, cites_json TEXT, by_json TEXT,   -- by_json = 좌석 키 배열(§4.6.1 by)
  variants_json TEXT, dissent_json TEXT,        -- §4.6.4 2 후속 문장·상반 polarity 축어 보존
  first_target_key TEXT, support_panels INTEGER DEFAULT 1, support_targets INTEGER DEFAULT 1, confidence REAL,
  recall_eligible INTEGER NOT NULL DEFAULT 1,   -- 0 = suspect_text 적중 또는 actor_verified=false 패널 산출 → E6 후보 제외(§3.4.1)
  needs_review INTEGER DEFAULT 0,               -- §4.8 5
  status TEXT NOT NULL CHECK(status IN ('seed','panel','confirmed','superseded')),
  superseded_by TEXT, decided_by TEXT, decided_at INTEGER, created_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_character_project ON rr_character(project_id, facet, status);
CREATE INDEX IF NOT EXISTS ix_rr_character_tag ON rr_character(tag);

CREATE TABLE IF NOT EXISTS rr_iface_alias (
  alias_key TEXT PRIMARY KEY,                   -- '<ckey_a>|<ckey_b>' 정렬
  canonical_a TEXT NOT NULL, canonical_b TEXT NOT NULL, owner_sub TEXT NOT NULL,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  aliases_json TEXT NOT NULL,                   -- [{name_a, name_b, asm_key_a, asm_key_b, project_id, snapshot_id}]
  source TEXT NOT NULL CHECK(source IN ('auto','human')), score REAL,
  status TEXT NOT NULL CHECK(status IN ('active','revoked')) DEFAULT 'active',   -- §5.9.5 rekey — 사람이 별칭을 되돌리면 revoked 로 표기(행 삭제 없음)하고 영향 finding 의 subject_key·cluster_key 를 재계산한다
  revoked_by TEXT, revoked_at INTEGER,
  ra_alias_ids_json TEXT, n_targets INTEGER DEFAULT 0, created_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_alias_a ON rr_iface_alias(canonical_a);
CREATE INDEX IF NOT EXISTS ix_rr_alias_b ON rr_iface_alias(canonical_b);

CREATE TABLE IF NOT EXISTS rr_delta_priors (
  change_kind TEXT NOT NULL, mechanism TEXT NOT NULL, mechanism_detail TEXT NOT NULL,
  n_raised INTEGER DEFAULT 0, n_targets INTEGER DEFAULT 0, n_verified INTEGER DEFAULT 0, n_dismissed INTEGER DEFAULT 0,
  n_improvement INTEGER DEFAULT 0, sev_hist_json TEXT, top_resolving_checks_json TEXT,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private', stats_version TEXT, updated_at INTEGER,
  PRIMARY KEY(change_kind, mechanism, mechanism_detail));
-- rr_delta_priors 의 n_raised·n_targets·n_improvement·sev_hist_json·top_resolving_checks_json 은 아래 기여 표의 합으로만 쓴다(§4.7.1, 증분 += 없음).

CREATE TABLE IF NOT EXISTS rr_delta_contrib (                 -- §4.7.1 타깃별 기여(등록부 병합마다 UPSERT, 멱등)
  change_kind TEXT NOT NULL, mechanism TEXT NOT NULL, mechanism_detail TEXT NOT NULL, target_key TEXT NOT NULL,
  owner_sub TEXT NOT NULL,
  n_raised INTEGER DEFAULT 0, n_improvement INTEGER DEFAULT 0,
  n_raised_human INTEGER DEFAULT 0,             -- §4.7.1 사람 finding 기여(좌석 n_raised 와 분리, priors 합산은 §0.5.3 risk_prior_include_human)
  sev_hist_json TEXT, resolving_checks_json TEXT, updated_at INTEGER,
  PRIMARY KEY(change_kind, mechanism, mechanism_detail, target_key));
CREATE INDEX IF NOT EXISTS ix_rr_delta_contrib_target ON rr_delta_contrib(target_key);

CREATE TABLE IF NOT EXISTS rr_labels (
  id TEXT PRIMARY KEY, finding_id TEXT NOT NULL, pattern_id TEXT, project_id TEXT, owner_sub TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('incident','test_run','voc','sim','expert_review','manual')),
  outcome TEXT NOT NULL CHECK(outcome IN ('confirmed','refuted','inconclusive')),
  severity_observed TEXT, matched_by TEXT NOT NULL CHECK(matched_by IN ('auto','manual')),
  match_score REAL, evidence_ref TEXT NOT NULL, evidence_note TEXT, occurred_at INTEGER,
  labeled_by TEXT, labeled_at INTEGER,
  UNIQUE(finding_id, source, evidence_ref));
CREATE INDEX IF NOT EXISTS ix_rr_labels_finding ON rr_labels(finding_id);
CREATE INDEX IF NOT EXISTS ix_rr_labels_pattern ON rr_labels(pattern_id);

CREATE TABLE IF NOT EXISTS rr_patterns (
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  cluster_key_norm TEXT NOT NULL,               -- subject 를 별칭 수준으로 정규화한 cluster_key
  mechanism TEXT, mechanism_detail TEXT, change_kind TEXT, subject_class TEXT,
  status TEXT NOT NULL CHECK(status IN ('candidate','known','rule','predictor','deprecated','suspended')),
  n_findings INTEGER, n_targets INTEGER, n_projects INTEGER, n_experts INTEGER,
  n_confirmed INTEGER DEFAULT 0, n_refuted INTEGER DEFAULT 0, precision REAL,
  merged_into TEXT,                             -- §4.3.2 4 — cluster_key_norm 이 별칭으로 합쳐졌을 때 대표 패턴 id(행 삭제 없음, 체인 ≤5)
  feature_ranges_json TEXT, card_record_id TEXT, design_trait_tag TEXT,
  curated_by TEXT, promoted_at INTEGER, suspended_reason TEXT, created_at INTEGER, updated_at INTEGER,
  UNIQUE(cluster_key_norm));
CREATE INDEX IF NOT EXISTS ix_rr_patterns_status ON rr_patterns(status);

CREATE TABLE IF NOT EXISTS rr_rules (
  id TEXT PRIMARY KEY, pattern_id TEXT, rule_version TEXT NOT NULL,
  mechanism TEXT, mechanism_detail TEXT, change_kind TEXT,
  condition_json TEXT NOT NULL, severity TEXT NOT NULL CHECK(severity IN ('경미','중대','치명')),
  why_it_matters TEXT NOT NULL, fix_hint TEXT, backtest_json TEXT,
  source TEXT NOT NULL CHECK(source IN ('seed','pattern')),
  status TEXT NOT NULL CHECK(status IN ('draft','active','retired')) DEFAULT 'draft',
  activated_by TEXT, activated_at INTEGER, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_rules_status ON rr_rules(status);

CREATE TABLE IF NOT EXISTS rr_metrics (
  period TEXT NOT NULL, dimension TEXT NOT NULL CHECK(dimension IN ('expert','domain','mechanism','pattern','project','global')),
  key TEXT NOT NULL, metric TEXT NOT NULL, value REAL, n INTEGER, computed_at INTEGER,
  visibility TEXT CHECK(visibility IN ('private','org')) DEFAULT 'private',
  PRIMARY KEY(period, dimension, key, metric));

CREATE TABLE IF NOT EXISTS rr_curation_queue (
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('unclassified_code','pattern_candidate','label_match','x_tag_promote','suspect_text','cluster_merge')),
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('open','done','rejected')) DEFAULT 'open',
  decision_json TEXT, decided_by TEXT, decided_at INTEGER, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_queue ON rr_curation_queue(kind, status, created_at);

CREATE TABLE IF NOT EXISTS rr_audit (                         -- append-only. 사람 행위 한정(자동 전이는 각 표의 *_source 로 구분, §0.6)
  id TEXT PRIMARY KEY, owner_sub TEXT NOT NULL,
  actor TEXT NOT NULL, actor_verified INTEGER NOT NULL DEFAULT 1,   -- MCP 경로의 actor 는 0(§6.11)
  channel TEXT NOT NULL CHECK(channel IN ('web','rest','mcp','import')),
  scope TEXT NOT NULL CHECK(scope IN ('project','snapshot','diff','target','registry','coverage','job','panel','finding','member')),
  subject_id TEXT NOT NULL,                     -- project_id · snapshot_id · target_key · '<target_key>#<cluster_key>' · job_id …
  project_id TEXT,                              -- 조회 환원용(멤버십 판정·GET /projects/{id}/audit)
  action TEXT NOT NULL,                         -- 'member.put' 'project.transfer' 'project.lifecycle' 'project.purge' 'gate.ack' 'gate.ack.revoke'
                                                -- 'coverage.skip' 'coverage.uncarry' 'job.pause|resume|cancel' 'brief.exclude'
                                                -- 'registry.status' 'verdict.final' 'finding.add|edit|delete' 'import.conflict'
                                                -- 'project.classification' 'project.mcp_visibility'(§5.1 원칙 9 노출 토글) 'recall.approve' 'curation.decide' 'rekey'
  before_json TEXT, after_json TEXT, reason TEXT,
  at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_rr_audit_subject ON rr_audit(scope, subject_id, at);
CREATE INDEX IF NOT EXISTS ix_rr_audit_project ON rr_audit(project_id, at);
CREATE INDEX IF NOT EXISTS ix_rr_audit_actor ON rr_audit(actor, at);
-- 열람(GET) 로그는 남기지 않는다 — §10 #29 결정 항목이고 기본값은 '남기지 않음' 이다.

CREATE TABLE IF NOT EXISTS rr_id_map (
  portal_kind TEXT NOT NULL CHECK(portal_kind IN ('project','snapshot','diff','opinion','registry','character','pattern','expert','trait')),
  portal_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  ra_entity_id INTEGER, ra_type_slug TEXT, adh_record_id TEXT, adh_external_id TEXT,
  ra_synced_at INTEGER, adh_synced_at INTEGER,
  PRIMARY KEY(portal_kind, portal_id));
CREATE INDEX IF NOT EXISTS ix_rr_id_map_ra ON rr_id_map(ra_entity_id);
CREATE INDEX IF NOT EXISTS ix_rr_id_map_adh ON rr_id_map(adh_record_id);
"""


def _split_statements(sql: str) -> list[str]:
    """DDL 텍스트를 sqlite3.complete_statement 로 문장 단위로 나눈다(주석·줄바꿈 보존)."""
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return out


_DDL_V1: list[str] = _split_statements(_DDL_V1_SQL)

# v2 — 브리프 조립이 부른 외부 도구의 응답 원문(§5.6.2 E10). rr_panel_calls 에 넣지 않는 이유는 셋이다 —
# 그 표는 panel_id NOT NULL 이고(브리프는 패널 편성 전에도 돈다), record_panel_calls 가 패널 시작 때
# `DELETE WHERE panel_id = ?` 로 지우며(브리프 원문이 사라진다), E10 결과는 패널이 아니라 **타깃 단위로 24 h
# 공유**된다. 정본 §5.6.2 는 `rr_panel_calls(source_kind='brief')` 라 적지만 그 표의 열은 `source` 이고
# CHECK 어휘 확장은 마이그레이션 허용 연산 밖이라, 구조가 맞는 별도 표로 둔다(context-notes D18).
_DDL_V2_SQL = """
CREATE TABLE IF NOT EXISTS rr_brief_calls (                   -- 브리프 조립이 부른 외부 도구 응답 원문(§5.6.2 E10)
  call_id TEXT PRIMARY KEY,                     -- 'b-<sha256(target_key|tool|args_hash)[:24]>' — 키 하나당 한 행(§5.6.2)
  target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  tool TEXT NOT NULL, app_key TEXT,
  args_json TEXT NOT NULL, args_hash TEXT NOT NULL,           -- 24 h 재사용 판정 키는 (target_key, tool, args_hash)
  ok INTEGER NOT NULL DEFAULT 1,
  result_gz BLOB, result_bytes INTEGER, sha256 TEXT,          -- 원문 전문(절단 없음). voc:·paper: 참조 해석의 원장
  fetched_at INTEGER NOT NULL,                  -- 재사용 창(24 h) 판정 기준 시각
  duration_ms INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS ix_rr_brief_calls_reuse ON rr_brief_calls(target_key, tool, args_hash, fetched_at);
"""
_DDL_V2: list[str] = _split_statements(_DDL_V2_SQL)

# v3 — 엔진이 돌려준 패널 결과 원문(WP1 R-2). 종전에는 결정문·발언·이벤트가 원장 저장과 같은 트랜잭션 안에서만 적혀,
# 저장이 한 번 터지면 몇 시간짜리 엔진 결과가 메모리와 함께 사라졌다. 러너는 엔진이 끝난 직후 이 세 열에 먼저 적고
# (`runner.save_panel_result`), 저장이 실패하면 패널을 persist_error 로 닫아 `POST /api/panels/{id}/repersist` 로 다시
# 앉힌다. 모양은 `{"v": 1, "job_id", "job_credential", <엔진 결과 키>, "frozen", "model_json"}` 의 canonical_json gzip 이다.
# 반출에는 싣지 않는다(export._EXPORT_SKIP_COLUMNS — 받은 쪽은 다시 저장할 일이 없다).
_DDL_V3_SQL = """
ALTER TABLE rr_panels ADD COLUMN result_gz BLOB;            -- 엔진 결과 원문의 canonical_json gzip(위 모양)
ALTER TABLE rr_panels ADD COLUMN result_hash TEXT;          -- 해제본 sha256[:12]
ALTER TABLE rr_panels ADD COLUMN result_saved_at INTEGER;   -- 적은 시각(epoch 초)
"""
_DDL_V3: list[str] = _split_statements(_DDL_V3_SQL)

# v4 — 리스크 심사 재설계 M2 의 한 블록(PLAN 4절 C-2 — 마일스톤마다 버전 하나, M2.md 5절 #2). 검토 단위(WP2) 표 둘과
# 타깃의 방식 열, 셀 원장(WP3b) 표 다섯과 잡의 보류 열 넷·finding 의 출처 열 넷이다. rr_roster.input_gaps_json 은 넣지
# 않는다(M2 에 읽는 곳이 없다 — M3 의 v5). 어휘 열에는 제약을 걸지 않는다(C-3) — 허용 연산이 CREATE·ADD COLUMN·INDEX
# 뿐이라 한 번 건 제약은 어휘를 늘릴 수 없게 만든다(rr_jobs.pause_reason 이 그 예다). 어휘는 열 옆 주석에 적고 코드
# 상수·전이 함수가 지킨다. rr_card_packs 는 owner_sub 가 없는 박스 지역 사본이라 반출·들여오기에서 뺀다
# (export.LOCAL_ONLY_TABLES). dev 배선 리허설(M2 단계 D)을 통과하고 2026-10-12 에 push 했다 — 이제 고치지 않는다(바꿀 것은
# v5 로, tests/test_store.py 의 PUSHED_DDL_SHA256[4] 가 지킨다).
_DDL_V4_SQL = """
CREATE TABLE IF NOT EXISTS rr_unit_builds (                   -- 검토 단위 빌드 머리. 한 번 쓰고 고치지 않는다 — 활성 빌드는 status 가 ok·empty·oversize 인 가장 큰 rev
  target_key TEXT NOT NULL, rev INTEGER NOT NULL, owner_sub TEXT NOT NULL,
  status TEXT NOT NULL,                         -- ok | empty | oversize | failed
  builder_version TEXT NOT NULL DEFAULT '', input_hash TEXT NOT NULL DEFAULT '', source_hash TEXT NOT NULL DEFAULT '',
  caps_json TEXT NOT NULL DEFAULT '{}',         -- 그 빌드의 단위 크기 상한(줄 수)
  blocked_by TEXT,                              -- 'G2' | 'capture_partial' | NULL
  stats_json TEXT NOT NULL DEFAULT '{}', invariants_json TEXT NOT NULL DEFAULT '{}',
  unit_ids_json TEXT NOT NULL DEFAULT '[]',     -- 이 rev 의 [unit_id, seq] — 활성 단위와 순번은 여기서 읽는다
  reason TEXT, error TEXT, built_by TEXT, built_at INTEGER NOT NULL,
  PRIMARY KEY(target_key, rev));

CREATE TABLE IF NOT EXISTS rr_units (                         -- 검토 단위. (target_key, unit_id) 내용 주소라 처음 쓴 것이 남고 고치지 않는다(M2.md 4.6.1)
  target_key TEXT NOT NULL, unit_id TEXT NOT NULL, owner_sub TEXT NOT NULL, project_id TEXT NOT NULL,
  rev_first INTEGER NOT NULL,                   -- 이 단위를 처음 쓴 빌드 rev
  kind TEXT NOT NULL,                           -- bundle | boundary | global | excluded
  reviewable INTEGER NOT NULL DEFAULT 1,        -- 0 = 제외 단위(검토하지 않는다 — 사유는 줄에 있다)
  scope_key TEXT, title TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',              -- 목록 글(훑기 목록에 싣는다)
  unit_hash TEXT NOT NULL, cids_json TEXT NOT NULL,           -- 소유 참조(정렬)
  n_changes INTEGER NOT NULL DEFAULT 0, n_parts INTEGER NOT NULL DEFAULT 0,
  context_json TEXT, flags_json TEXT,           -- 문맥(다른 단위가 소유한 줄·이웃) · 표지
  lines_gz BLOB, summary_gz BLOB, summary_sha TEXT, summary_chars INTEGER,
  evidence_gz BLOB, evidence_sha TEXT, evidence_chars INTEGER,  -- 동결 발췌(근거 줄) — 단위를 처음 쓸 때 함께 얼린다
  evidence_status TEXT,                         -- ok | failed | none
  evidence_json TEXT,
  builder_version TEXT NOT NULL, created_at INTEGER NOT NULL,
  PRIMARY KEY(target_key, unit_id));

CREATE TABLE IF NOT EXISTS rr_expert_reports (                -- (타깃 × 전문가) 검토 머리와 전문가 보고서. 계획 때 만들고 마감 때 채운다
  target_key TEXT NOT NULL, agent_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  domain TEXT NOT NULL, rank_in_domain INTEGER, tier TEXT,
  review_order INTEGER,                         -- planner.review_order 의 사본
  review_id TEXT NOT NULL,                      -- hex32 합성 id — 의견·finding 의 패널 자리와 claim_uid 머리에 쓴다
  state TEXT NOT NULL DEFAULT 'planned',        -- planned | running | ready | partial | blocked
  lease_owner TEXT, claimed_at INTEGER,         -- 선점 '<boot_id>:<uuid>' — 선점마다 새 값이라 늦은 쓰기를 버린다
  run_id TEXT,                                  -- rr_jobs.id
  not_before INTEGER,                           -- 백오프 — 이 시각 전에는 다시 집지 않는다
  pack_hash TEXT,                               -- 얼린 묶음 rr_card_packs(agent_key, pack_key) 의 pack_key(앱의 내용 주소 — 엔진 pack_hash 가 아니다)
  pack_status TEXT NOT NULL DEFAULT 'todo',     -- todo | ok | empty | error
  pack_error TEXT, pack_attempts INTEGER NOT NULL DEFAULT 0, pack_frozen_at INTEGER,
  card_basis TEXT,                              -- cards | background | none
  plan_json TEXT, limits_rev TEXT,              -- 엔진 plan 응답과 그 판
  sweep_state TEXT NOT NULL DEFAULT 'todo',     -- todo | done | skipped | failed
  sweep_json TEXT,
  cells_total INTEGER NOT NULL DEFAULT 0,
  report_gz BLOB, report_hash TEXT, report_bytes INTEGER,     -- 보고서 JSON gzip · sha256[:12] · 바이트
  summary_md TEXT,                              -- 1500자 안. 의견 행 excerpt_for_rag 의 원천
  revision INTEGER NOT NULL DEFAULT 0,          -- 마감할 때마다 내용이 바뀌었으면 +1
  opinion_id TEXT, findings_n INTEGER, coverage_status TEXT,  -- 마감이 원장에 적은 값의 사본
  model TEXT, prompt_rev TEXT, norm_rev TEXT, verify_rev TEXT,
  stats_json TEXT, error TEXT,
  finalized_at INTEGER, created_at INTEGER, updated_at INTEGER,
  PRIMARY KEY(target_key, agent_key));
CREATE INDEX IF NOT EXISTS ix_rr_expert_reports_state ON rr_expert_reports(target_key, state, review_order);
CREATE INDEX IF NOT EXISTS ix_rr_expert_reports_review ON rr_expert_reports(review_id);

CREATE TABLE IF NOT EXISTS rr_review_cells (                  -- (타깃 × 단위 × 전문가) 셀 원장. 격자는 늘 로스터 × 검토 대상 단위다
  target_key TEXT NOT NULL, unit_id TEXT NOT NULL, agent_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  domain TEXT NOT NULL, unit_seq INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'pending',        -- pending | running | reviewed | na_irrelevant | no_input | failed | skipped
  route TEXT, route_forced TEXT, route_json TEXT,              -- 훑기 뒤의 분류 · 강제 사유 · 그 신호값
  basis TEXT,                                   -- cards | background | role_only — 이 셀을 무엇으로 봤나
  run_id TEXT, lease_owner TEXT, heartbeat_at INTEGER, priority INTEGER NOT NULL DEFAULT 0,
  tries INTEGER NOT NULL DEFAULT 0,             -- 낸 호출 수(기다림 제외)
  charged INTEGER NOT NULL DEFAULT 0,           -- 내용 탓 실패 수(한도에 닿으면 failed)
  infra_streak INTEGER NOT NULL DEFAULT 0,      -- 연속 인프라 실패(성공하면 0, 백오프 지수)
  not_before INTEGER,                           -- 백오프 시각
  error_code TEXT, error_class TEXT, error TEXT, knob TEXT, credential_kind TEXT, model TEXT,
  llm_calls INTEGER NOT NULL DEFAULT 0, tokens_in INTEGER, tokens_out INTEGER, elapsed_ms INTEGER,
  truncated INTEGER,                            -- 1 · 0 · NULL = 모름(0 으로 치지 않는다)
  rows_expected INTEGER, rows_missing INTEGER, stamp INTEGER NOT NULL DEFAULT 0, soft_over INTEGER NOT NULL DEFAULT 0,
  cards_expected INTEGER, cards_judged INTEGER, -- 점검 카드 수 · 실효 판정이 있는 카드 수
  n_fail INTEGER NOT NULL DEFAULT 0, n_warning INTEGER NOT NULL DEFAULT 0, n_ok INTEGER NOT NULL DEFAULT 0,
  n_na INTEGER NOT NULL DEFAULT 0, n_undetermined INTEGER NOT NULL DEFAULT 0, n_disputed INTEGER NOT NULL DEFAULT 0,
  n_flipped INTEGER NOT NULL DEFAULT 0, n_offcard INTEGER NOT NULL DEFAULT 0,
  offcard_state TEXT NOT NULL DEFAULT 'todo',   -- todo | done | none | skipped
  offcard_capped INTEGER NOT NULL DEFAULT 0,
  quote_ok INTEGER NOT NULL DEFAULT 0, quote_n INTEGER NOT NULL DEFAULT 0,   -- 카드 인용: 앱 재대조 통과 수 / 인용이 있던 행 수
  refs_ok INTEGER NOT NULL DEFAULT 0, refs_n INTEGER NOT NULL DEFAULT 0,     -- 변경 줄 참조: 그 단위 소속 통과 수 / 참조가 있던 행 수
  bg_full_n INTEGER NOT NULL DEFAULT 0, bg_title_only_n INTEGER NOT NULL DEFAULT 0,   -- 카드 밖 호출에 본문으로 · 제목만 실린 배경 카드 수
  unit_hash TEXT, pack_hash TEXT,
  input_hash TEXT,                              -- unit_hash | evidence_sha | pack_hash | prompt_rev | limits_rev 의 해시
  prompt_rev TEXT, verify_rev TEXT,
  extras_json TEXT, mechs_json TEXT, handoffs_json TEXT, sample_json TEXT,
  status_source TEXT NOT NULL DEFAULT 'code',   -- code | human
  decided_by TEXT, decided_at INTEGER, decide_note TEXT, reopened_n INTEGER NOT NULL DEFAULT 0,
  started_at INTEGER, finished_at INTEGER, created_at INTEGER, updated_at INTEGER,
  PRIMARY KEY(target_key, unit_id, agent_key));
CREATE INDEX IF NOT EXISTS ix_rr_cells_state ON rr_review_cells(target_key, state);
CREATE INDEX IF NOT EXISTS ix_rr_cells_agent ON rr_review_cells(target_key, agent_key, unit_seq);

CREATE TABLE IF NOT EXISTS rr_card_verdicts (                 -- 카드 × 단위 판정. 한 (셀, 카드)에 변형마다 한 행이고 그중 하나가 실효다
  target_key TEXT NOT NULL, unit_id TEXT NOT NULL, agent_key TEXT NOT NULL,
  record_id TEXT NOT NULL, variant TEXT NOT NULL,             -- fwd | rev | solo
  owner_sub TEXT NOT NULL,
  alias TEXT NOT NULL, card_id TEXT, section_id TEXT, text_sha TEXT NOT NULL,
  applies TEXT NOT NULL,                        -- yes | no | unknown
  judgement TEXT NOT NULL,                      -- OK | WARNING | FAIL | undetermined | na
  cq TEXT,                                      -- 카드 본문에서 복사한 문구(원문 그대로 — 얼린 팩으로 다시 대조한다)
  cq_chars INTEGER,                             -- cq 원문의 글자 수. NULL 이면 cq 가 원문이다 — 반출이 cq 를 200자로 줄일 때 적는다
  lines_json TEXT, refs_json TEXT,              -- 변경 줄 별칭 · 서버가 되돌린 참조
  why TEXT, need TEXT,
  sev TEXT, mech TEXT, mech_free TEXT, path TEXT, check_kind TEXT, check_text TEXT,   -- 단독 재질의가 채운다. sev: 경미 | 중대 | 치명
  conds_json TEXT, checks_json TEXT,            -- 조건별 대조 줄 · 서버가 실어 준 검사 결과
  quote_ok INTEGER,                             -- 앱이 얼린 팩으로 다시 대조한 값 — 1 실재 · 0 불일치 · NULL 인용 없음
  refs_ok INTEGER,                              -- 참조가 전부 그 단위의 것인가 — NULL 참조 없음
  check_disagree INTEGER NOT NULL DEFAULT 0,    -- 서버의 인용 검사와 앱의 재대조가 다르다
  grade TEXT,                                   -- 문헌·규격 | 경험칙
  is_effective INTEGER NOT NULL DEFAULT 0,
  agree INTEGER,                                -- fwd ↔ rev 일치 — 1 · 0 · NULL 한쪽뿐
  split INTEGER NOT NULL DEFAULT 0,             -- 변형 사이에 걸림·통과가 갈려 실효를 undetermined 로 둔 카드
  revised_from TEXT,                            -- 엔진 보충이 (applies, judgement) 를 바꿨으면 첫 답
  deck_id TEXT, call_id TEXT NOT NULL, created_at INTEGER,
  updated_at INTEGER,                           -- 행을 고쳐 쓴 시각(is_effective·agree·split 을 고칠 때마다 올린다 — since 반출이 본다). NULL 이면 created_at
  PRIMARY KEY(target_key, unit_id, agent_key, record_id, variant));
CREATE INDEX IF NOT EXISTS ix_rr_verdicts_eff ON rr_card_verdicts(target_key, agent_key, is_effective, judgement);
CREATE INDEX IF NOT EXISTS ix_rr_verdicts_unit ON rr_card_verdicts(target_key, unit_id, is_effective);

CREATE TABLE IF NOT EXISTS rr_card_packs (                    -- 전문가별 카드 묶음 동결본. 내용 주소이고 owner_sub 가 없는 박스 지역 사본이다(반출·들여오기 제외, C-9)
  agent_key TEXT NOT NULL,
  pack_key TEXT NOT NULL,                       -- 앱의 내용 주소 — 휘발 칸(fetched_at·credential·source)을 뺀 팩 본문 canonical_json 의 sha256
  pack_hash TEXT NOT NULL,                      -- 엔진 pack 응답의 pack_hash(엔진이 카드 칸 일부로 센 값이라 열쇠로 쓰지 않는다)
  norm_rev TEXT NOT NULL, role_sha TEXT NOT NULL,
  cards_total INTEGER NOT NULL, checkable_n INTEGER NOT NULL, chars_total INTEGER NOT NULL,
  unrenderable_n INTEGER NOT NULL DEFAULT 0,
  manifest_json TEXT NOT NULL,                  -- 본문을 뺀 카드 목록
  pack_gz BLOB NOT NULL,                        -- pack 응답 전체(canonical_json gzip) — 호출마다 여기서 꺼내 그대로 보낸다
  source TEXT NOT NULL, fetched_at INTEGER NOT NULL,
  PRIMARY KEY(agent_key, pack_key));

CREATE TABLE IF NOT EXISTS rr_review_calls (                  -- 검토 호출 원장. 끝난 호출 하나가 한 행이고 서버의 result 프레임 전체를 남긴다
  call_id TEXT PRIMARY KEY,
  target_key TEXT NOT NULL, agent_key TEXT NOT NULL, unit_id TEXT, owner_sub TEXT NOT NULL,
  run_id TEXT,                                  -- rr_jobs.id
  kind TEXT NOT NULL,                           -- sweep | verdict | offcard
  variant TEXT, deck_id TEXT, page_no INTEGER,
  seq INTEGER NOT NULL DEFAULT 0,               -- 같은 논리 호출의 몇 번째 시도인가
  state TEXT NOT NULL,                          -- running | ok | infra_fail | content_fail | aborted
  outcome_class TEXT,                           -- wait | infra | content | job | cancelled
  cards_json TEXT,                              -- 이 호출에 실은 별칭 목록
  request_hash TEXT, input_sha TEXT,            -- 앱이 낸 본문의 해시 · 서버가 돌려준 meta.input_sha
  prompt_chars INTEGER, tokens_in INTEGER, tokens_out INTEGER,
  output_truncated INTEGER,                     -- 1 · 0 · NULL = 모름
  finish_reason TEXT, soft_over INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER, queued_ms INTEGER, llm_ms INTEGER,        -- 서버 안 보충 횟수 · 자리 대기 · LLM 시간 합
  rows_expected INTEGER, rows_missing INTEGER, bad_lines INTEGER, stamp INTEGER NOT NULL DEFAULT 0,
  dropped_over_cap INTEGER, bg_dropped INTEGER,
  model TEXT, prompt_rev TEXT, norm_rev TEXT, limits_rev TEXT, credential_kind TEXT,
  result_gz BLOB, result_sha256 TEXT, quality_json TEXT,      -- result 프레임 gzip(반출 제외)
  error_code TEXT, error_infra INTEGER, error_retryable INTEGER, error TEXT,
  started_at INTEGER, duration_ms INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_review_calls_cell ON rr_review_calls(target_key, agent_key, unit_id, started_at);
CREATE INDEX IF NOT EXISTS ix_rr_review_calls_run ON rr_review_calls(run_id, started_at);

ALTER TABLE rr_targets ADD COLUMN flow TEXT NOT NULL DEFAULT 'panels';   -- panels | cells(C-5). 옛 행은 panels 로 읽힌다
ALTER TABLE rr_jobs ADD COLUMN mode TEXT;                   -- NULL = panels · panels · reviews
ALTER TABLE rr_jobs ADD COLUMN hold_code TEXT;              -- 코드 보류의 사유(review_ops 보류 코드표)
ALTER TABLE rr_jobs ADD COLUMN hold_until INTEGER;          -- 자동 재개 시각(NULL = 자동 재개 없음)
ALTER TABLE rr_jobs ADD COLUMN hold_n INTEGER NOT NULL DEFAULT 0;      -- 연달은 보류 수(재개 간격의 지수)
ALTER TABLE rr_findings ADD COLUMN unit_id TEXT;            -- 카드 대조가 올린 finding 의 검토 단위
ALTER TABLE rr_findings ADD COLUMN source_kind TEXT;        -- NULL = 패널 · card_review
ALTER TABLE rr_findings ADD COLUMN source_id TEXT;          -- 출처 id(카드 대조는 rr_expert_reports.review_id)
ALTER TABLE rr_findings ADD COLUMN agent_key TEXT;          -- 그 finding 을 낸 전문가
ALTER TABLE rr_claim_refs ADD COLUMN quote_chars INTEGER;   -- 인용 원문 글자 수. NULL 이면 quote 가 원문이다 — 반출이 카드 인용을 200자로 줄일 때 적는다
"""
_DDL_V4: list[str] = _split_statements(_DDL_V4_SQL)

# v5 — 리스크 심사 재설계 M3(쟁점·종합·완결 + 근거 꾸러미 실호출). 한 블록 · 한 커밋이고(M3.md 4.2) 주인은 쟁점·종합 걸음 S3-1 이다 —
# 셀 꾸러미의 rr_unit_live(걸음 C3-1)도 이 블록 안에 있고, 블록을 고치는 것은 주인뿐이다. 새 표 다섯(rr_issues · rr_summaries ·
# rr_reports · rr_close_acks · rr_unit_live) · 새 열 열셋(rr_jobs 1 · rr_panels 2 · rr_registry 7 · rr_targets 3) · 새 색인 다섯.
# 새 표는 전부 owner_sub·target_key 가 있고 박스 지역 표(export.LOCAL_ONLY_TABLES)는 없다. 어휘 열에는 제약을 걸지 않는다(C-3).
# 끝에 rr_cluster_alias 를 소유자별 열쇠(owner_sub, old_cluster_key)로 다시 짓는다(조합 검토 M7 · D-52) — 클러스터 키는 내용
# 해시라 소유자를 가로질러 같은데 v1 표는 옛 키 하나가 열쇠라, 남이 같은 키에 세운 별칭이 주인의 병합을 접고 주인의 별칭을 막았다.
# 허용 연산(CREATE · ADD COLUMN · CREATE INDEX) 밖의 단 하나다 — 새 표를 만들고 옛 행을 그 owner_sub 의 별칭으로 옮긴 뒤 옛 표를
# 지우고 이름을 돌려준다(한 트랜잭션 · 이행 전 사본). v1 의 reason 어휘 제약은 코드(registry.ALIAS_REASONS)가 지킨다.
# rr_jobs.mode 어휘는 이제 NULL = panels · panels · reviews · issues · synth 다(runner.JOB_MODES) — v4 의 열 주석은 굳은 블록이라
# 여기에 적는다. 넣지 않는 것 — v4 주석이 미뤄 둔 input_gap_json·route_det·route_llm·audit_kind·audit_result·ix_rr_cells_reuse 와
# rr_roster.input_gaps_json(M3.md 5절 #43), rr_cell_audits·rr_post_runs, rr_reports.ra_*(M4 의 v6), rr_summaries.n_rows_omitted.
# 2026-10-15 main 에 올라 굳었다(M3 단계 D 리허설 뒤) — tests/test_store.py 의 PUSHED_DDL_SHA256[5] 가 지킨다. 바꿀 것은 v6 에.
_DDL_V5_SQL = """
ALTER TABLE rr_jobs ADD COLUMN chain_json TEXT;          -- {root_job_id, prev_job_id, stage, round, cells_hash, registry_hash, scope_open, reason}

ALTER TABLE rr_panels ADD COLUMN kind TEXT NOT NULL DEFAULT 'coverage';   -- coverage | issue
ALTER TABLE rr_panels ADD COLUMN issue_id TEXT;          -- kind='issue' 이면 rr_issues.issue_id
CREATE INDEX IF NOT EXISTS ix_rr_panels_kind ON rr_panels(target_key, kind, status);

ALTER TABLE rr_registry ADD COLUMN support_experts INTEGER;   -- 서로 다른 제기 전문가 수(쟁점 패널 원자·반대석·사람 제외)
ALTER TABLE rr_registry ADD COLUMN support_domains INTEGER;   -- 그 전문가들의 로스터 영역 수
ALTER TABLE rr_registry ADD COLUMN support_units INTEGER;     -- 서로 다른 unit_id 수(NULL 은 세지 않는다)
ALTER TABLE rr_registry ADD COLUMN support_verified INTEGER;  -- 검증된 인용이 1건 이상인 원자를 낸 전문가 수
ALTER TABLE rr_registry ADD COLUMN attention TEXT;            -- A | B | C | D (읽는 순서 — 판정이 아니다)
ALTER TABLE rr_registry ADD COLUMN issue_id TEXT;
ALTER TABLE rr_registry ADD COLUMN issue_state TEXT;          -- NULL | queued | planned | running | upheld | downgraded | escalated | rejected | undetermined | untried_cap | skipped | withdrawn
CREATE INDEX IF NOT EXISTS ix_rr_registry_attention ON rr_registry(target_key, attention, priority);

ALTER TABLE rr_targets ADD COLUMN level_label TEXT;      -- 완결 표기(잔여 포함). 맨 레벨 이름은 잔여 0 일 때만
ALTER TABLE rr_targets ADD COLUMN closure_json TEXT;     -- closure.cell_counts·잔여의 캐시(진행판 5초 폴링이 원장을 다시 세지 않게)
ALTER TABLE rr_targets ADD COLUMN closure_at INTEGER;

CREATE TABLE IF NOT EXISTS rr_issues (                   -- 쟁점. 등록부 클러스터 하나에 하나
  issue_id TEXT PRIMARY KEY,                             -- 'iss-' + sha1(target_key|anchor_cluster_key)[:12]
  target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  anchor_cluster_key TEXT NOT NULL,                      -- .imp 없는 base 키 — resolve_cluster_key 를 지난 값
  unit_id TEXT,                                          -- 대표 원자의 단위
  types_json TEXT NOT NULL,                              -- ["held_fail","solo_severe","split_verdict"] 가운데 걸린 것 전부
  p_class TEXT NOT NULL,                                 -- P1 | P2 | P3
  priority REAL NOT NULL, rank INTEGER,                  -- 선정 순서(1부터, 결정론)
  basis_json TEXT NOT NULL,                              -- {raisers[], opposers[], claimed{}, distribution{}, registry_before{}, refs[]} — 편성 때 동결
  basis_hash TEXT NOT NULL,                              -- 제기자·반대자 집합과 주장값의 해시 — 바뀌면 다시 고른다
  seats_json TEXT,                                       -- 패널을 만들 때 동결 [{key, domain, origin, rank_in_domain, issue_role}]
  state TEXT NOT NULL DEFAULT 'queued',                  -- queued | planned | running | resolved | inconclusive | untried_cap | withdrawn | skipped
  state_reason TEXT,                                     -- cap | engine_fail | chain_cancelled | spec_parse_failed | no_decision | no_matching_atom | human
  outcome TEXT,                                          -- upheld | downgraded | escalated | rejected | undetermined
  outcome_json TEXT,                                     -- {panel_id, atom_finding_ids[], severity_after, judgement_after, grade_after, contest_note}
  panel_id TEXT,                                         -- 지금 그 쟁점의 패널 — resolve_issue 는 이것과 같은 패널의 결과만 쓴다
  attempts INTEGER NOT NULL DEFAULT 0, charged INTEGER NOT NULL DEFAULT 0,
  selected_round INTEGER NOT NULL DEFAULT 1, cells_hash TEXT,   -- 고를 때의 마감 범위 셀 지문
  reraised_json TEXT,                                    -- 닫힌 뒤 새 영역이 다시 제기했을 때의 표기(자동 재토의 없음)
  status_source TEXT NOT NULL DEFAULT 'code', decided_by TEXT, decided_at INTEGER, reason TEXT,
  created_at INTEGER, updated_at INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ux_rr_issues_anchor ON rr_issues(target_key, anchor_cluster_key);
CREATE INDEX IF NOT EXISTS ix_rr_issues_state ON rr_issues(target_key, state, rank);

CREATE TABLE IF NOT EXISTS rr_summaries (                -- 영역 요약·과제 종합의 LLM 서술과 코드 대조 결과
  summary_id TEXT PRIMARY KEY,                           -- 'sm-' + sha1(target_key|scope_kind|scope_key|input_hash)[:16]
  target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  scope_kind TEXT NOT NULL, scope_key TEXT NOT NULL,     -- domain '<영역 코드>' | target '-'
  input_hash TEXT NOT NULL, input_chars INTEGER, n_rows INTEGER,
  state TEXT NOT NULL DEFAULT 'pending',                 -- pending | running | done | code_only
  state_reason TEXT,                                     -- no_rows | content_fail | infra_exhausted | ctx_too_small | checks_failed
  output_json TEXT, checks_json TEXT,                    -- 객체로 옮긴 출력 · {missing[], nums_unsourced[], refs_outside[], retried}
  attempts INTEGER NOT NULL DEFAULT 0, charged INTEGER NOT NULL DEFAULT 0,
  infra_streak INTEGER NOT NULL DEFAULT 0, not_before INTEGER,
  run_id TEXT, call_id TEXT, model TEXT, prompt_rev TEXT, error_code TEXT, error TEXT,
  created_at INTEGER, finished_at INTEGER, updated_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_summaries_scope ON rr_summaries(target_key, scope_kind, scope_key, created_at);

CREATE TABLE IF NOT EXISTS rr_reports (                  -- 종합 보고서 판(앱 사본이 정본 — RA 투영은 M4)
  report_uid TEXT PRIMARY KEY,                           -- 'rp-' + sha1(target_key|version_no)[:16]
  target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  version_no INTEGER NOT NULL,
  trigger TEXT NOT NULL,                                 -- reviews_partial | reviews_closed | issues_closed | synth_done | ack | manual | level_up
  flow TEXT NOT NULL, level TEXT NOT NULL, level_label TEXT NOT NULL,
  narrative_state TEXT NOT NULL,                         -- none | partial | full — 서술이 붙은 정도
  title TEXT NOT NULL,
  counts_json TEXT NOT NULL,                             -- 그 판을 만들 때의 closure 수(보고서 머리와 같은 값)
  closure_hash TEXT NOT NULL, cells_hash TEXT NOT NULL, registry_hash TEXT NOT NULL,
  summary_ids_json TEXT,
  pages_gz BLOB NOT NULL, pages_n INTEGER NOT NULL,      -- gzip(JSON [{page_no, kind, title, blocks{background[], results[], recommendation[], minutes[]}}])
  content_hash TEXT NOT NULL,                            -- 직전 판과 같으면 새 판을 만들지 않는다
  created_at INTEGER NOT NULL,
  UNIQUE(target_key, version_no));

CREATE TABLE IF NOT EXISTS rr_close_acks (               -- 완결 잔여의 사람 확인. 재확인 이력을 남긴다
  target_key TEXT NOT NULL, item TEXT NOT NULL, ack_at INTEGER NOT NULL,
  owner_sub TEXT NOT NULL,
  ack_by TEXT NOT NULL, ack_reason TEXT NOT NULL,        -- 300자 안, 빈 문자열이면 422
  basis_n INTEGER NOT NULL, basis_hash TEXT NOT NULL,    -- 확인 시점 잔여 수와 그 행 집합의 sha256[:12] — 집합이 바뀌면 낡은 확인이다
  revoked_by TEXT, revoked_at INTEGER,                   -- 취소는 행을 지우지 않고 표기한다
  PRIMARY KEY(target_key, item, ack_at));                -- 유효한 확인 = 그 item 의 revoked_at 이 NULL 인 가장 늦은 행

CREATE TABLE IF NOT EXISTS rr_unit_live (                -- 검토 단위의 실호출 근거(B 층). 단위마다 한 번 얼리고 고치지 않는다
  target_key TEXT NOT NULL, unit_id TEXT NOT NULL, owner_sub TEXT NOT NULL,
  status TEXT,                                           -- NULL(아직) | ok | partial | none | skipped(셀이 이미 돈 단위)
  plan_json TEXT NOT NULL DEFAULT '[]',                  -- 결정적 호출 계획 [{tool, args, call_id, state, code}]
  lines_gz BLOB, live_sha TEXT, live_chars INTEGER,      -- 렌더한 근거 줄([{ref:'tool:b-…', text}]) gzip
  credential_kind TEXT, credential_email TEXT,           -- 부른 자격(사용자 PAT 만)
  gaps_json TEXT,                                        -- 못 받은 호출과 사유
  attempts INTEGER NOT NULL DEFAULT 0, not_before INTEGER,  -- 인프라 실패 재시도
  frozen_at INTEGER, created_at INTEGER NOT NULL, updated_at INTEGER,
  PRIMARY KEY(target_key, unit_id));

CREATE TABLE rr_cluster_alias__v5 (                      -- rr_cluster_alias 다시 짓기(소유자별 열쇠) — 위 주석
  old_cluster_key TEXT NOT NULL, new_cluster_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  reason TEXT NOT NULL, evidence_json TEXT,
  decided_by TEXT NOT NULL, decided_at INTEGER NOT NULL,
  revoked_by TEXT, revoked_at INTEGER,
  PRIMARY KEY(owner_sub, old_cluster_key));
INSERT INTO rr_cluster_alias__v5(old_cluster_key, new_cluster_key, owner_sub, reason, evidence_json, decided_by, decided_at,
  revoked_by, revoked_at)
  SELECT old_cluster_key, new_cluster_key, owner_sub, reason, evidence_json, decided_by, decided_at, revoked_by, revoked_at
  FROM rr_cluster_alias ORDER BY rowid;
DROP TABLE rr_cluster_alias;
ALTER TABLE rr_cluster_alias__v5 RENAME TO rr_cluster_alias;
CREATE INDEX IF NOT EXISTS ix_rr_cluster_alias_owner_new ON rr_cluster_alias(owner_sub, new_cluster_key);
"""
_DDL_V5: list[str] = _split_statements(_DDL_V5_SQL)

# v6 — 과제 인사이트 그래프 M2b(포털 docs/project-insight-graph contracts §9 · PLAN §4.7). 2026-11-02 main 에 올라 굳었다 — tests/test_store.py 의 PUSHED_DDL_SHA256[6] 가 지킨다. 바꿀 것은 v7 에. 과제의 SP 허브 과제 key 한 칸과 그 색인이다 —
# 값은 리스크 앱이 그 사람의 PAT 로 스스로 부른 풀이(find_plm_task)의 결과 행에서만 적는다(PUT /api/projects/{id}/sp-subject · 일반 PATCH
# 칸 밖). 차수는 새 칸 없이 stage 를 읽을 때 정규화한다(app/sp_subject.py). 재설계 M4 가 v6 에 두기로 적었던 rr_reports.ra_* 는 v9 로 간다(v7 은
# F2 단면 자리 찾기, v8 은 판정표 원장 — 아래).
_DDL_V6_SQL = """
ALTER TABLE rr_projects ADD COLUMN sp_task TEXT;          -- SP 허브 plm_task key(운영 허브는 과제명 — 과제코드가 아니다). 모르면 NULL
CREATE INDEX IF NOT EXISTS ix_rr_projects_sp_task ON rr_projects(sp_task);
"""
_DDL_V6: list[str] = _split_statements(_DDL_V6_SQL)

# v7 — F2 단면 자리 찾기('CAD 그림을 보고서로' 긴급 11-02 · docs/f2-locate-for-section.md). 2026-11-02 main 에 올라 굳었다 —
# tests/test_store.py 의 PUSHED_DDL_SHA256[7] 이 지킨다. 바꿀 것은 v8 뒤 판에(재설계 M4 의 rr_reports.ra_* 는 v9 — v8 은 판정표 원장이 먼저 썼다).
# 보드 ↔ CAD 변환 등록부(과제마다 (ODB 보드, StepForge 과제) 한 행 — 원점 · 뒤집기 · 면과 등록 때 읽은 보드 몸체 z, 이 박스의 검증)와 리스크
# 항목(finding · 등록부 묶음)의 위치 한 칸이다. 검증 칸(status · error_mm · verify_json · reason)은 이 박스의 일이라 반출 · 들여오기에 없다
# (app/export.py — 들여온 행은 status 가 NULL 이고 위치 찾기가 쓰지 않는다).
_DDL_V7_SQL = """
CREATE TABLE IF NOT EXISTS rr_board_transforms (          -- 보드 ↔ CAD 좌표 변환 등록부. 과제마다 (ODB 보드, StepForge 과제) 한 행
  project_id TEXT NOT NULL, odb_job_id TEXT NOT NULL, stepforge_project_id TEXT NOT NULL,
  owner_sub TEXT NOT NULL,                       -- 과제 주인의 복제(하위 표 규약 §5.2.1)
  board_body_path TEXT NOT NULL,                 -- CAD 보드 몸체 경로(StepForge 트리 경로)
  mirror_x INTEGER NOT NULL, mirror_y INTEGER NOT NULL,   -- 1 이면 그 축을 뒤집는다(x_CAD = offset_x − x_ODB)
  offset_x REAL NOT NULL, offset_y REAL NOT NULL,         -- mm
  top_face TEXT NOT NULL,                        -- ODB top 면이 닿는 CAD 보드 몸체 면 — zmax(위 면) · zmin(아래 면)
  board_z_min REAL NOT NULL, board_z_max REAL NOT NULL,   -- 등록 때 읽은 보드 몸체의 z 범위(mm) — 부품 면의 z
  source TEXT NOT NULL,                          -- manual · proposed
  status TEXT,                                   -- verified · forced — 이 박스의 검증(들여온 행은 NULL)
  error_mm REAL, verify_json TEXT, reason TEXT,  -- 검증 오차 · 근거 전부 · 강제 사유
  created_by TEXT, created_at INTEGER, updated_by TEXT, updated_at INTEGER,
  PRIMARY KEY(project_id, odb_job_id, stepforge_project_id));
ALTER TABLE rr_findings ADD COLUMN location_json TEXT;    -- 항목 위치 {part, point{x, y, z, unit}, set_by, set_at} — 없으면 NULL
ALTER TABLE rr_registry ADD COLUMN location_json TEXT;    -- 등록부 묶음의 위치(같은 꼴)
"""
_DDL_V7: list[str] = _split_statements(_DDL_V7_SQL)

# v8 — 판정표 원장(HWAXPortal docs/request-1117 RK-01 ~ RK-05 · contracts.md). 칸 정의 · facts 틀 · 결정 칸 대응은 대상마다 판을 매긴 데이터로
# 등록한다(과제 고유 칸을 코드에 박지 않는다 — context-notes R-2). 판정표 판 = 기준 판 + 덮어쓰기 층(차례대로 덮고 덮은 앞 값을 칸마다 남긴다),
# 행 열쇠는 코드다. 근거 묶음 · 숫자 원장 · 금지값 · 내보내기 기록이 함께 선다. 모든 표가 대상 열쇠(target_key)에 매달려 반출 · 들여오기 · 회수가
# 대상의 과제를 따른다(export._select · _refusal). 재설계 M4 의 rr_reports.ra_* 는 v9 로 간다(context-notes R-3). main 에 오르는 날
# tests/test_store.py 의 PUSHED_DDL_SHA256[8] 이 굳는다(해시는 판을 더하는 이 커밋이 같이 적는다).
_DDL_V8_SQL = """
CREATE TABLE IF NOT EXISTS rr_ledger_templates (          -- 판정표 틀의 판 — 칸 정의(columns) · facts 틀(facts) · 결정 칸 대응(decision_map)
  target_key TEXT NOT NULL, kind TEXT NOT NULL,           -- 종류 낱말은 app/ledger.py TEMPLATE_KINDS(CHECK 없음 — 어휘 확장이 허용 연산 안)
  version INTEGER NOT NULL, owner_sub TEXT NOT NULL,      -- 종류마다 1, 2, … 판 · 대상 주인의 복제(§5.2.1)
  body_json TEXT NOT NULL, body_hash TEXT NOT NULL,       -- 정규 JSON 과 그 sha256 — 같은 몸이면 새 판을 세우지 않는다
  created_by TEXT, created_at INTEGER,
  PRIMARY KEY(target_key, kind, version));
CREATE TABLE IF NOT EXISTS rr_ledger_layers (             -- 덮어쓰기 층 — 판을 지을 때 차례(layer_order)대로 덮는다(큰 차례가 이긴다)
  layer_id TEXT PRIMARY KEY, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  name TEXT NOT NULL, layer_order INTEGER NOT NULL, source_file TEXT,
  origin TEXT NOT NULL,                                   -- manual · decision(결정 반영 — RK-03)
  colset_version INTEGER NOT NULL,                        -- 칸 이름을 대조한 칸 정의 판
  rows_json TEXT NOT NULL, rows_hash TEXT NOT NULL,       -- {코드: {칸: 값}} 정규 JSON 과 그 지문
  meta_json TEXT,                                         -- 결정 반영의 칸별 상태 · 표결 · 합의 문장 대조(origin=decision)
  created_by TEXT, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_ledger_layers_target ON rr_ledger_layers(target_key, created_at);
CREATE TABLE IF NOT EXISTS rr_ledger_versions (           -- 판정표 판 — 기준 판 + 층들의 결과(행은 rr_ledger_rows, 덮은 칸은 rr_ledger_cells)
  target_key TEXT NOT NULL, version INTEGER NOT NULL, owner_sub TEXT NOT NULL,
  based_on INTEGER,                                       -- 기준 판(빈 표에서 지었으면 NULL)
  colset_version INTEGER NOT NULL, notice TEXT NOT NULL,  -- 칸 정의 판 · 내보내기 첫 줄의 보안 문구
  layers_json TEXT NOT NULL,                              -- 덮은 차례 [{layer_id, name, order, source_file, rows, cells, changed}]
  inputs_hash TEXT NOT NULL,                              -- (기준 판, 층 차례, 칸 정의 판)의 지문 — 같으면 새 판을 세우지 않는다
  rows_n INTEGER NOT NULL, rows_hash TEXT NOT NULL, grade_changed_n INTEGER,
  created_by TEXT, created_at INTEGER,
  PRIMARY KEY(target_key, version));
CREATE TABLE IF NOT EXISTS rr_ledger_rows (               -- 판정표 판의 행 — 열쇠는 코드(참조번호는 리비전마다 바뀐다)
  target_key TEXT NOT NULL, version INTEGER NOT NULL, code TEXT NOT NULL, owner_sub TEXT NOT NULL,
  cells_json TEXT NOT NULL,                               -- {칸: 값}
  PRIMARY KEY(target_key, version, code));
CREATE TABLE IF NOT EXISTS rr_ledger_cells (              -- 판을 지을 때 층이 덮은 칸 하나하나 — 덮어쓰기 차례와 덮은 앞 값의 기록
  target_key TEXT NOT NULL, version INTEGER NOT NULL, seq INTEGER NOT NULL, owner_sub TEXT NOT NULL,
  layer_id TEXT NOT NULL, layer_name TEXT NOT NULL, layer_order INTEGER NOT NULL, source_file TEXT,
  code TEXT NOT NULL, col TEXT NOT NULL,
  value_json TEXT, prev_json TEXT,                        -- 덮은 값 · 그 앞 값(없던 칸이면 NULL)
  PRIMARY KEY(target_key, version, seq));
CREATE TABLE IF NOT EXISTS rr_evidence_bundles (          -- 심의 근거 묶음(RK-02) — evidence 는 엔진 근거 항목 그대로이고 맨 앞이 색인이다
  bundle_id TEXT PRIMARY KEY, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  version INTEGER NOT NULL, colset_version INTEGER NOT NULL,
  inputs_hash TEXT NOT NULL, template_json TEXT NOT NULL, codes_json TEXT NOT NULL,
  evidence_gz BLOB NOT NULL, fingerprint TEXT NOT NULL,   -- 정규 JSON 의 gzip · contracts §1 지문
  items_n INTEGER NOT NULL, total_chars INTEGER NOT NULL, per_field_json TEXT NOT NULL, masked_n INTEGER NOT NULL,
  created_by TEXT, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_evidence_bundles_target ON rr_evidence_bundles(target_key, created_at);
CREATE TABLE IF NOT EXISTS rr_ledger_numbers (            -- 숫자 원장(RK-04) — 이름 · 값 · 단위 · 정의 · 리비전 · 출처 · 줄 · 지표 키
  target_key TEXT NOT NULL, name TEXT NOT NULL, revision TEXT NOT NULL, owner_sub TEXT NOT NULL,   -- 리비전이 없으면 ''
  value_text TEXT NOT NULL, unit TEXT, definition TEXT, source_file TEXT, line INTEGER, metric_key TEXT,
  updated_by TEXT, updated_at INTEGER,
  PRIMARY KEY(target_key, name, revision));
CREATE TABLE IF NOT EXISTS rr_ledger_forbidden (          -- 코드별 금지값(RK-04) — code '*' 는 모든 코드
  target_key TEXT NOT NULL, code TEXT NOT NULL, value_text TEXT NOT NULL, owner_sub TEXT NOT NULL,
  unit TEXT, reason TEXT NOT NULL, updated_by TEXT, updated_at INTEGER,
  PRIMARY KEY(target_key, code, value_text));
CREATE TABLE IF NOT EXISTS rr_ledger_exports (            -- 판정표 내보내기 · 보고 묶음 기록(RK-01 · RK-05) — 누가 어느 판을 어떤 꼴로 냈나
  export_id TEXT PRIMARY KEY, target_key TEXT NOT NULL, owner_sub TEXT NOT NULL,
  version INTEGER NOT NULL, kind TEXT NOT NULL,           -- csv · json · report_bundle
  template_version INTEGER, rows_n INTEGER, sha256 TEXT, actor TEXT, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_rr_ledger_exports_target ON rr_ledger_exports(target_key, created_at);
"""
_DDL_V8: list[str] = _split_statements(_DDL_V8_SQL)

# v9 — 종합 보고서 판을 Report Archive 초안으로 보낸 기록(사용자 결정 2026-11-21 — 문만 짓고 기본은 끈다, docs/ra-report-draft.md). 재설계 M4 가
# v6 에 두기로 적었던 rr_reports.ra_* 다(v6 ~ v8 은 다른 일이 먼저 썼다). 설계서(spec-wp4 2.3)의 자동 전송 칸(ra_attempts · ra_next_at)은 없다 —
# 저절로 보내지 않고 사람이 부를 때만 그 사람의 자격으로 보낸다. 한 판에 초안 하나다. 이 박스의 RA · 보낸 사람의 개인 공간의 번호라 반출 ·
# 들여오기에 싣지 않는다(app/export.py REPORT_RA_COLUMNS). main 에 오르는 날 tests/test_store.py 의 PUSHED_DDL_SHA256[9] 가 굳는다.
_DDL_V9_SQL = """
ALTER TABLE rr_reports ADD COLUMN ra_state TEXT;          -- NULL(보낸 적 없다) · sending(보내는 중 — 결과를 모르는 시도도) · partial(초안은 섰고 쪽이 남았다) · sent
ALTER TABLE rr_reports ADD COLUMN ra_report_id INTEGER;   -- RA 초안 번호 — 보낸 사람의 RA 개인 공간에 있다
ALTER TABLE rr_reports ADD COLUMN ra_url TEXT;            -- RA 가 준 주소(/w/<공간>/reports/<번호>)
ALTER TABLE rr_reports ADD COLUMN ra_pages_sent INTEGER;  -- RA 에 실린 쪽 수
ALTER TABLE rr_reports ADD COLUMN ra_pages_total INTEGER; -- 보낼 쪽 수(앱의 쪽을 RA 의 항목 상한으로 다시 나눈 것)
ALTER TABLE rr_reports ADD COLUMN ra_template TEXT;       -- 쓴 템플릿 '<id>@<판>'
ALTER TABLE rr_reports ADD COLUMN ra_by TEXT;             -- 보낸 사람(email) — 그 사람의 자격으로만 보낸다
ALTER TABLE rr_reports ADD COLUMN ra_at INTEGER;          -- 마지막으로 보내기를 시작한 시각(sending 이 낡았는지 본다)
ALTER TABLE rr_reports ADD COLUMN ra_error TEXT;          -- 마지막 실패의 까닭('<낱말>: <글>')
"""
_DDL_V9: list[str] = _split_statements(_DDL_V9_SQL)

# 버전 오름차순. 한 버전 = 한 트랜잭션. 허용 연산은 CREATE TABLE IF NOT EXISTS · ADD COLUMN · CREATE INDEX IF NOT EXISTS 뿐(plan §5.2.5 (6)).
# 한 번 나간 버전의 문장은 고치지 않는다 — tests/test_store.py 가 버전마다 DDL 해시를 못 박는다.
MIGRATIONS: list[tuple[int, list[str]]] = [(1, _DDL_V1), (2, _DDL_V2), (3, _DDL_V3), (4, _DDL_V4), (5, _DDL_V5),
                                           (6, _DDL_V6), (7, _DDL_V7), (8, _DDL_V8), (9, _DDL_V9)]

# ---------------------------------------------------------------- 이행 안전(WP5a R3 · 반대 검토 X2-01·X2-02)
# 이행 전체(버전 읽기 → 사본 → 버전별 트랜잭션 → 사본 정리)를 감싸는 파일 잠금. 기다린다 — HEAXHub 는 헬스가 안 오면 같은
# 데이터 디렉터리 위에 서버를 하나 더 띄우는데, 둘째가 첫째의 이행이 끝나기 전에 같은 버전을 다시 돌리면 ADD COLUMN 이
# `duplicate column` 으로 죽고 DB 전체 사본을 하나 더 뜬다. 러너 잠금(runner.lock)과 다른 파일이다 — 러너는 기다리지 않는다.
MIGRATE_LOCK_FILENAME = "migrate.lock"
# 사본은 갈래(pre-migrate · pre-merge)마다 가장 새것 둘만 남긴다. pre-merge 는 cae00 의 appdata-merge-from-drive.sh 가
# update-all 마다 `<db>.pre-merge-<UTC 시각>` 으로 남기고 지우지 않는 사본이다 — 앱이 제 데이터 디렉터리를 정리한다.
BACKUP_KEEP = 2
# 사본을 뜨기 전 여유 공간 ≥ DB 크기 × 이 값. 모자라면 복사도 이행도 하지 않는다(반쯤 쓴 사본으로 디스크를 채우지 않는다).
BACKUP_SPACE_FACTOR = 1.2
# 같은 출발 버전의 사본이 있고 그 뒤로 DB 가 바뀌지 않았으면(크기 같고 수정 시각이 이만큼 안) 다시 뜨지 않는다. 실패하는
# 이행을 허브가 45초마다 다시 띄워도 사본이 하나로 남는다. 파일시스템의 시각 단위가 굵어도 같게 보도록 2초를 준다.
BACKUP_SAME_MTIME_NS = 2_000_000_000
# 같은 DB 를 다른 프로세스가 쓰는 순간의 대기(초) — 허브가 같은 데이터 디렉터리에 서버를 하나 더 띄우면 두 연결이 같은
# 파일을 쓴다. 파이썬 기본(5초)이면 둘째의 짧은 쓰기 하나가 첫째의 패널 저장을 `database is locked` 로 떨어뜨린다(WP5a R1).
BUSY_TIMEOUT_S = 30
_PRE_MIGRATE_RE = re.compile(r"\.pre-migrate-(?:v(?P<version>\d+)-)?(?P<stamp>\d+)$")
_PRE_MERGE_RE = re.compile(r"\.pre-merge-(?P<stamp>[0-9TZ:-]+)$")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """`path` 를 fcntl.flock(LOCK_EX) 으로 잡는다(기다린다). 닫으면 풀린다 — 파일은 지우지 않는다(지우면 다음 프로세스가
    새 inode 를 잡아 둘이 동시에 쥔다)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _backups(db_path: Path) -> dict[str, list[tuple[Any, int | None, Path]]]:
    """그 DB 의 사본을 갈래별로 — [(정렬 열쇠, 출발 버전 또는 None, 경로)] 오래된 것부터."""
    out: dict[str, list[tuple[Any, int | None, Path]]] = {"pre-migrate": [], "pre-merge": []}
    head = db_path.name
    for path in db_path.parent.glob(f"{head}.pre-*"):
        tail = path.name[len(head):]
        migrate = _PRE_MIGRATE_RE.fullmatch(tail)
        if migrate is not None:
            version = migrate.group("version")
            out["pre-migrate"].append((int(migrate.group("stamp")), int(version) if version else None, path))
            continue
        merge = _PRE_MERGE_RE.fullmatch(tail)
        if merge is not None:
            out["pre-merge"].append((merge.group("stamp"), None, path))
    for items in out.values():
        items.sort(key=lambda item: (item[0], item[2].name))
    return out


def prune_backups(db_path: Path | str, *, keep: int = BACKUP_KEEP, protect_version: int | None = None) -> list[str]:
    """`<db>.pre-migrate-*` · `<db>.pre-merge-*` 를 갈래마다 가장 새것 keep 개만 남기고 지운다. 지운 파일 이름을 돌려준다.

    `protect_version` 을 주면 그 버전에서 출발한 pre-migrate 사본은 몇 개든 지우지 않는다 — 이제 막 그 버전을 올리려는
    참이라 그 사본이 유일하게 옛 코드와 맞는 것이다. 다 쓰지 못한 사본(`.pre-migrate-*.tmp`)은 죽은 복사의 찌꺼기라 지운다
    (부르는 곳은 migrate.lock 안이라 쓰는 중인 다른 복사가 없다). 지우지 못한 것은 건너뛴다 — 기동을 막지 않는다.
    """
    db_path = Path(db_path)
    removed: list[str] = []
    doomed = list(db_path.parent.glob(f"{db_path.name}.pre-migrate-*.tmp"))
    for items in _backups(db_path).values():
        survivors = {path for _, _, path in (items[-keep:] if keep > 0 else [])}
        doomed += [path for _, version, path in items
                   if path not in survivors and not (protect_version is not None and version == protect_version)]
    for path in doomed:
        try:
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            log.warning("사본 %s 를 지우지 못했다(건너뛴다): %s", path.name, exc)
    if removed:
        log.info("오래된 DB 사본 %d개를 지웠다 — %s", len(removed), ", ".join(sorted(removed)))
    return removed

# 살림 표 3개 — rr_ 접두가 아니고 export 대상이 아니다(plan §5.2.5 (6)·§8.2.7). 버전 밖에서 항상 CREATE TABLE IF NOT EXISTS.
# _user_credentials 열 정의는 plan §8.2.7 전문 그대로다 — 평문 열 portal_pat 은 폐기고 값은 portal_pat_enc(BLOB) 하나에만 있다.
# _user_prefs 는 사람별 포털 PAT 자동 등록의 스위치와 마지막 자동 등록·실패다(리스크 앱 사람 자격 R1) — 버전 밖이라 v5 가 필요 없다.
_HOUSEKEEPING_DDL: list[str] = [
    "CREATE TABLE IF NOT EXISTS _schema_migrations(version INTEGER PRIMARY KEY, applied_at INTEGER, app_version TEXT)",
    "CREATE TABLE IF NOT EXISTS _user_credentials(owner_sub TEXT PRIMARY KEY, portal_pat_enc BLOB NOT NULL, "
    "pat_sub TEXT, pat_email TEXT, pat_groups_json TEXT, pat_scopes_json TEXT NOT NULL, pat_jti TEXT NOT NULL, "
    "pat_exp INTEGER, revoked_at INTEGER, revoked_seen_at INTEGER, registered_at INTEGER)",
    "CREATE TABLE IF NOT EXISTS _user_prefs(owner_sub TEXT PRIMARY KEY, portal_pat_auto INTEGER NOT NULL DEFAULT 1, "
    "auto_source TEXT, auto_at INTEGER, auto_error TEXT, auto_error_kind TEXT, auto_error_at INTEGER)",
]
# 자동 등록 실패의 갈래 — transient(잠깐 안 닿음·5xx: 짧게 쉬고 다시 바란다) · final(사람이 고쳐야 한다: 손잡이만큼 쉰다).
AUTO_ERROR_KINDS: tuple[str, ...] = ("transient", "final")
# 자동 등록 실패 글의 상한(자) — 이 글은 안내문(pat_unavailable·rr_jobs.error·risk_next_step)에 그대로 박힌다.
AUTO_ERROR_MAX = 500


def plain_note(value: Any, limit: int = AUTO_ERROR_MAX) -> str:
    """다른 글에 박히는 한 줄 — 제어·서식 문자(Cc·Cf: 줄바꿈·ESC·방향 바꿈 등)를 빈칸으로 바꿔 공백을 하나로 접고 `limit` 자에서
    자른다. 자동 등록 실패 글을 적는 유일한 자리(`RiskStore.note_portal_pat_error`)가 이것을 지난다."""
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf") else ch for ch in str(value))
    return " ".join(text.split())[:limit]


class RiskStore:
    """앱 프로세스 하나가 소유하는 SQLite 저장소. REST·MCP·러너가 같은 인스턴스와 Lock 을 공유한다."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        # RLock 이다 — tx() 안에서 execute·query 를 다시 부르는 같은 스레드가 자기 락에 막히면 안 된다.
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._existed = False
        self._tx_depth = 0
        # 마지막 migrate() 가 본 버전 — 헬스가 락 없이 읽는다(이행은 기동 때만 일어난다). None = 아직 이행 전.
        self.known_version: int | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise AppError("E300", "저장소가 열려 있지 않습니다 — open() 을 먼저 호출하세요.")
        return self._conn

    def open(self) -> None:
        """연결을 연다(멱등). WAL 켜고 외래키는 끈다(외래키는 문자열 계약, DB 제약으로 강제하지 않는다)."""
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._existed = self.db_path.is_file() and self.db_path.stat().st_size > 0
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=BUSY_TIMEOUT_S)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=OFF")
        self._conn = conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def migrate(self) -> int:
        """PRAGMA user_version(정본) 보다 높은 버전만 순서대로 적용한다(멱등). 이력은 _schema_migrations 에 남긴다.

        전체를 데이터 디렉터리의 migrate.lock 안에서 돈다 — 겹쳐 뜬 둘째 프로세스는 첫째가 끝날 때까지 기다렸다가 다시
        읽은 버전으로 판정한다. 기존 DB 에 적용할 버전이 있으면 적용 직전 `<db>.pre-migrate-v<출발 버전>-<ts>` 사본을
        남긴다(plan §5.2.5 (6)). 같은 출발 버전의 사본이 있고 그 뒤로 DB 가 바뀌지 않았으면 다시 뜨지 않는다(X2-01).
        DB 버전이 코드 최대 버전보다 높으면 예외(기동 실패). 끝나면 사본을 갈래마다 둘만 남기고 살림 표 셋을 만든다.
        """
        with self._lock, _file_lock(self.db_path.parent / MIGRATE_LOCK_FILENAME):
            conn = self.conn
            current = self._schema_version_unlocked()
            latest = MIGRATIONS[-1][0]
            if current > latest:
                raise AppError(
                    "E300",
                    f"DB 스키마 버전({current})이 앱 코드({latest})보다 높습니다 — 앱을 갱신하세요.",
                )
            if self._existed and current < latest:
                prune_backups(self.db_path, protect_version=current)
                self._backup_once_unlocked(current)
            conn.execute(_HOUSEKEEPING_DDL[0])
            conn.commit()
            for version, statements in MIGRATIONS:
                if version <= current:
                    continue
                try:
                    # IMMEDIATE 로 쓰기 잠금을 먼저 잡고 그 안에서 버전을 다시 읽는다 — 파일 잠금이 듣지 않는 자리
                    # (다른 박스의 같은 NFS 디렉터리 등)에서도 이미 올라간 버전을 두 번 돌리지 않는다.
                    conn.execute("BEGIN IMMEDIATE")
                    if self._schema_version_unlocked() >= version:
                        conn.rollback()
                        continue
                    for sql in statements:
                        conn.execute(sql)
                    conn.execute(
                        "INSERT INTO _schema_migrations(version, applied_at, app_version) VALUES (?, ?, ?)",
                        (version, int(time.time()), config.APP_VERSION),
                    )
                    conn.execute(f"PRAGMA user_version = {int(version)}")
                    conn.commit()
                except sqlite3.Error as exc:
                    conn.rollback()
                    raise AppError("E300", f"마이그레이션 v{version} 실패: {exc}") from exc
            for sql in _HOUSEKEEPING_DDL:
                conn.execute(sql)
            conn.commit()
            prune_backups(self.db_path)
            self.known_version = self._schema_version_unlocked()
            return self.known_version

    def _backup_once_unlocked(self, current: int) -> Path:
        """출발 버전 `current` 의 이행 전 사본을 뜬다 — 이미 같은 내용의 사본이 있으면 그것을 돌려준다.

        WAL 을 체크포인트한 뒤 `<사본>.tmp` 로 복사하고 다 쓰면 이름을 바꾼다(반쯤 쓴 사본이 완성본처럼 남지 않는다).
        여유 공간이 DB 크기 × BACKUP_SPACE_FACTOR 보다 작거나 복사가 실패하면 E300 이다 — 이행하지 않는다.
        """
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        live = self.db_path.stat()
        for _, version, path in reversed(_backups(self.db_path)["pre-migrate"]):
            if version != current:
                continue
            try:
                copy = path.stat()
            except OSError:
                continue
            if copy.st_size == live.st_size and abs(copy.st_mtime_ns - live.st_mtime_ns) < BACKUP_SAME_MTIME_NS:
                log.info("이행 전 사본 %s 가 이미 있다(그 뒤로 DB 가 바뀌지 않았다) — 다시 뜨지 않는다", path.name)
                return path
        wal = self.db_path.with_name(f"{self.db_path.name}-wal")
        need = int((live.st_size + (wal.stat().st_size if wal.is_file() else 0)) * BACKUP_SPACE_FACTOR)
        free = shutil.disk_usage(self.db_path.parent).free
        if free < need:
            raise AppError(
                "E300",
                f"이행 전 사본을 뜰 여유 공간이 없다 — 남은 {free}바이트 < 필요 {need}바이트(DB × {BACKUP_SPACE_FACTOR})."
                f" v{current} 에서 올리지 않고 기동을 멈춘다. 데이터 디렉터리({self.db_path.parent})를 비운 뒤 다시 띄운다.",
            )
        target = self.db_path.with_name(f"{self.db_path.name}.pre-migrate-v{current}-{int(time.time())}")
        tmp = target.with_name(target.name + ".tmp")
        try:
            shutil.copy2(self.db_path, tmp)
            os.replace(tmp, target)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise AppError("E300", f"이행 전 사본을 뜨지 못했다({exc}) — v{current} 에서 올리지 않고 기동을 멈춘다.") from exc
        log.info("이행 전 사본 %s 를 떴다(v%s)", target.name, current)
        return target

    def _schema_version_unlocked(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def schema_version(self) -> int:
        """PRAGMA user_version 의 스키마 버전(미적용이면 0, plan §5.2.5 (6))."""
        with self._lock:
            return self._schema_version_unlocked()

    @contextmanager
    def try_lock(self) -> Iterator[bool]:
        """저장소 락을 기다리지 않고 잡아 본다 — 잡았으면 True 를 내고(블록 안의 query 는 같은 스레드라 곧바로 돈다)
        블록이 끝나면 놓는다. 다른 스레드가 쥐고 있으면 False 다. 헬스처럼 늦어지면 안 되는 읽기가 쓴다."""
        got = self._lock.acquire(blocking=False)
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def tables(self) -> list[str]:
        """rr_ 접두 표 이름(정렬)."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'rr\\_%' ESCAPE '\\' ORDER BY name"
            ).fetchall()
        return [r["name"] for r in rows]

    # ------------------------------------------------------------ 원시 도구(모듈들이 자기 SQL 을 이 위에서 돌린다)
    # 각 모듈은 sqlite3.connect 를 따로 열지 않고 여기 넷만 쓴다. 'select *' 대신 컬럼을 명시해 뒤에 붙는 열에 깨지지 않게 한다.
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE 트랜잭션. 정상 종료면 commit, 예외면 rollback 하고 예외를 그대로 올린다.

        재진입 안전 — 이미 열린 트랜잭션 안에서 다시 부르면 새 BEGIN 없이 같은 트랜잭션에 합류하고,
        가장 바깥 블록이 끝날 때 한 번만 commit 한다. 안쪽에서 난 예외는 바깥까지 전파되므로 전체가 rollback 된다.
        """
        with self._lock:
            if self._tx_depth > 0:
                self._tx_depth += 1
                try:
                    yield self.conn
                finally:
                    self._tx_depth -= 1
                return
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            else:
                conn.commit()
            finally:
                self._tx_depth = 0

    def query(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> list[sqlite3.Row]:
        """SELECT 결과 전부(sqlite3.Row 리스트). row['col'] 로 읽고 dict(row) 로 바꿀 수 있다."""
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> sqlite3.Row | None:
        """첫 행 또는 None."""
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> int:
        """문장 하나를 돌리고 rowcount 를 돌려준다. tx() 밖이면 바로 commit, 안이면 그 트랜잭션에 맡긴다."""
        with self._lock:
            cur = self.conn.execute(sql, params)
            if self._tx_depth == 0:
                self.conn.commit()
            return cur.rowcount

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any] | Mapping[str, Any]]) -> int:
        """같은 문장을 여러 파라미터로 돌리고 rowcount 를 돌려준다. commit 규칙은 execute 와 같다."""
        with self._lock:
            cur = self.conn.executemany(sql, seq_of_params)
            if self._tx_depth == 0:
                self.conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------ 살림 표 _user_credentials(러너 자격 (b), plan §8.2.7)
    def get_credential(self, owner_sub: str) -> dict | None:
        """owner_sub 의 행(dict) 또는 None. 값은 응답·로그에 그대로 싣지 않는다(plan §8.2.7).

        저장 열은 `portal_pat_enc`(BLOB) 하나이고 평문 열은 없다. 저장소는 그 값을 해석하지 않는다 —
        Fernet 암복호(`HWAXRISK_CRED_KEY`)는 identity 쪽 몫이라 여기서는 BLOB 을 문자열로 되돌려
        `portal_pat` 키로 넘기기만 한다.
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT owner_sub, portal_pat_enc, pat_sub, pat_email, pat_groups_json, pat_scopes_json, pat_jti,"
                " pat_exp, revoked_at, revoked_seen_at, registered_at"
                " FROM _user_credentials WHERE owner_sub = ?", (owner_sub,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        blob = out.pop("portal_pat_enc")
        out["portal_pat"] = bytes(blob).decode("utf-8") if blob is not None else ""
        return out

    def upsert_credential(self, owner_sub: str, portal_pat: str, pat_sub: str | None, pat_email: str | None,
                          pat_groups_json: str, pat_exp: int | None,
                          pat_scopes_json: str = "[]", pat_jti: str = "") -> None:
        """등록·재등록(UPSERT). 넘어온 값은 `portal_pat_enc` BLOB 으로만 들어간다(평문 열 없음)."""
        with self._lock:
            self.conn.execute(
                "INSERT INTO _user_credentials(owner_sub, portal_pat_enc, pat_sub, pat_email, pat_groups_json,"
                " pat_scopes_json, pat_jti, pat_exp, registered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(owner_sub) DO UPDATE SET "
                "portal_pat_enc=excluded.portal_pat_enc, pat_sub=excluded.pat_sub, pat_email=excluded.pat_email, "
                "pat_groups_json=excluded.pat_groups_json, pat_scopes_json=excluded.pat_scopes_json, "
                "pat_jti=excluded.pat_jti, pat_exp=excluded.pat_exp, registered_at=excluded.registered_at, "
                # 재등록은 폐기 표기를 지운다 — 지우지 않으면 credential_pat 이 계속 None 이라 영구 강등된다.
                "revoked_at=NULL, revoked_seen_at=NULL",
                (owner_sub, portal_pat.encode("utf-8"), pat_sub, pat_email, pat_groups_json,
                 pat_scopes_json, pat_jti, pat_exp, int(time.time())),
            )
            if self._tx_depth == 0:                 # tx() 안이면 바깥 트랜잭션에 맡긴다(execute 와 같은 규칙).
                self.conn.commit()

    def delete_credential(self, owner_sub: str) -> int:
        """삭제한 행 수(0 또는 1)."""
        with self._lock:
            cur = self.conn.execute("DELETE FROM _user_credentials WHERE owner_sub = ?", (owner_sub,))
            if self._tx_depth == 0:
                self.conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------ 살림 표 _user_prefs(포털 PAT 자동 등록, 리스크 앱 사람 자격 R1)
    def get_user_prefs(self, owner_sub: str) -> dict:
        """owner_sub 의 자동 등록 설정 — 행이 없으면 기본값(자동 켜짐, 기록 없음)이다. 읽기는 행을 만들지 않는다."""
        with self._lock:
            row = self.conn.execute(
                "SELECT owner_sub, portal_pat_auto, auto_source, auto_at, auto_error, auto_error_kind, auto_error_at"
                " FROM _user_prefs WHERE owner_sub = ?", (owner_sub,)).fetchone()
        if row is None:
            return {"owner_sub": owner_sub, "portal_pat_auto": 1, "auto_source": None, "auto_at": None,
                    "auto_error": None, "auto_error_kind": None, "auto_error_at": None}
        return dict(row)

    def set_portal_pat_auto(self, owner_sub: str, enabled: bool) -> None:
        """자동 등록 스위치(PUT /api/me/portal-pat-auto). 꺼져 있던 것을 켜면 마지막 자동 등록 실패와 그 쉼을 지운다 — 다시 켠 사람은
        곧바로 다시 바란다(R3-1). 그 밖의 기록 칸(마지막 성공)은 그대로 둔다."""
        cleared = "".join(f", {col} = CASE WHEN _user_prefs.portal_pat_auto = 0 AND excluded.portal_pat_auto = 1 THEN NULL"
                          f" ELSE _user_prefs.{col} END" for col in ("auto_error", "auto_error_kind", "auto_error_at"))
        self._upsert_prefs(owner_sub, "portal_pat_auto = excluded.portal_pat_auto" + cleared,
                           (owner_sub, 1 if enabled else 0, None, None, None, None, None))

    def note_portal_pat_registered(self, owner_sub: str, source: str, *, at: int | None = None) -> None:
        """등록 성공 — 출처(web·manual·gateway-exchange)와 시각을 적고 지난 실패를 지운다(지난 글이 성공 뒤에도 남지 않게)."""
        now = int(time.time()) if at is None else int(at)
        self._upsert_prefs(owner_sub, "auto_source = excluded.auto_source, auto_at = excluded.auto_at,"
                                      " auto_error = NULL, auto_error_kind = NULL, auto_error_at = NULL",
                           (owner_sub, 1, str(source), now, None, None, None))

    def note_portal_pat_error(self, owner_sub: str, error: str, *, kind: str = "final", at: int | None = None) -> None:
        """자동 등록 실패 — 글은 제어 문자를 지우고 AUTO_ERROR_MAX 자에서 자른다(plain_note). 글은 앱이 고른 것이어야 한다 —
        게이트웨이가 보낸 글은 받지 않는다(routes.auto_error_text). `kind` 는 AUTO_ERROR_KINDS 하나다(다시 바라기까지의 쉼을 가른다).
        등록된 PAT·지난 성공 기록은 건드리지 않는다."""
        if kind not in AUTO_ERROR_KINDS:
            raise ValueError(f"자동 등록 실패 갈래는 {AUTO_ERROR_KINDS} 하나다 — {kind!r}")
        now = int(time.time()) if at is None else int(at)
        self._upsert_prefs(owner_sub, "auto_error = excluded.auto_error, auto_error_kind = excluded.auto_error_kind,"
                                      " auto_error_at = excluded.auto_error_at",
                           (owner_sub, 1, None, None, plain_note(error), kind, now))

    def _upsert_prefs(self, owner_sub: str, update_sql: str, values: tuple) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO _user_prefs(owner_sub, portal_pat_auto, auto_source, auto_at, auto_error, auto_error_kind,"
                f" auto_error_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(owner_sub) DO UPDATE SET {update_sql}", values)
            if self._tx_depth == 0:
                self.conn.commit()


# ---------------------------------------------------------------- 프로세스 단일 인스턴스
# REST 핸들러·MCP 도구·러너가 같은 인스턴스를 쓴다. DB 경로가 바뀌면(테스트가 HWAXRISK_DATA_DIR 를 바꾼 경우) 다시 연다.
_store: RiskStore | None = None
_store_lock = threading.Lock()


def get_store() -> RiskStore:
    """현재 설정의 DB 경로에 대한 열린·마이그레이션된 RiskStore 를 돌려준다."""
    global _store
    db_path = config.settings.db_path
    with _store_lock:
        if _store is None or _store.db_path != db_path:
            if _store is not None:
                _store.close()
            store = RiskStore(db_path)
            store.open()
            store.migrate()
            _store = store
        return _store


def close_store() -> None:
    """프로세스 단일 인스턴스를 닫는다(lifespan 종료용)."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
            _store = None
