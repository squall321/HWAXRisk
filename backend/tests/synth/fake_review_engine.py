# 가짜 카드 대조 엔진 한 벌(시험 전용, D-15) — 포털 중계 /agent/card-review/{limits,pack,plan,run} 과 /health 에 엔진과 같은 모양으로 답하는 MockTransport
"""운영 코드에는 가짜로 바꾸는 손잡이가 없다 — 시험이 `PortalReviewEngine(store, settings, transport=fake.transport)` 로 꽂는다.

모양은 에이전트 서버 `card_review.py` 가 실제로 내는 것이다(계약 예제 `result_*.json` 과 키 집합이 같다 — 시험이 본다).
- 카드 별칭은 받은 팩 항목의 것(K01…), 줄 별칭은 받은 단위의 변경 → 문맥 → 근거 순으로 L01…(엔진 build_ctx), 목록 단위는 U01….
- 인용(`cq`·`q`)은 받은 카드의 절 글에서 실제로 잘라 낸 부분 문자열이다(앞 40자 — 엔진 예제의 신탁 LLM 과 같은 자르기).
- 받은 요청은 엔진 요청 모델처럼 선언 밖 칸을 422 `unknown_fields` 로 거절한다(칸 집합은 C7 시험이 엔진 모델과 견준다).

결함 스위치(속성 — 시험이 도중에 바꿔도 된다):
  skip_cards       판정하지 않고 빼먹을 카드 별칭(엔진이 `missing` 에 싣는다)
  unknown_alias    실은 적 없는 별칭(K99)의 v 행을 하나 더 낸다(거짓 엔진 — 앱이 버려야 한다)
  invented_quote   이 별칭들의 인용을 지어낸다(엔진 `checks.quote` 는 정직하게 not_found)
  lying_quote      이 별칭들의 인용을 지어내고 `checks.quote` 를 ok 로 속인다(앱 재대조가 갈라야 한다)
  truncated        출력 상한에 걸렸다 — 마지막 판정 행이 빠지고 quality.truncated·finish_reason=length
  busy_n           앞 run N 번은 error{review_busy, retry_after_s} → done(관문 즉답 — reason 은 busy_reason, 기본 normal)
  error_n·error    앞 run N 번은 error 프레임(기본 llm_unreachable, infra true)
  cut_n            앞 run N 번은 status 한 장 뒤 연결이 끊긴다(done 없음)
  delay_s          result 앞에서 이만큼 잔다(실제 시간)
  pack_gate        threading.Event — 묶음 응답 앞에서 이 사건을 기다린다(30초 — 묶음이 도는 동안 같은 틱에 검토가 집히지 않게)
  limits_delay_s   limits 응답 앞에서 이만큼 잔다(실제 시간 — 포털 → 에이전트 서버 왕복이 루프의 탐침 한도를 넘는 박스, R3A-3)
  limits_error     (상태, 본문) — limits 가 이 오류로 답한다(포털이 중계한 agent_unreachable 따위 — 창 조회 실패, R3A-10)
  credential_expired  포털이 PAT 를 401 로 거절한다(모든 경로)
  ctx_source       limits 의 창 출처(server·env·fallback)
  ctx_unknown      창 조회 실패 중 — limits 는 ctx_retrying, plan·run 은 503 ctx_unknown
  oversize_units   plan 이 oversize.units 에 싣는 단위
  pair_over_units  plan 이 모든 verdict 묶음과 짝지어 pair_over 에 싣는 단위
  verdicts         record_id → (applies, judgement). 없으면 ('yes', 'OK')
  rev_verdicts     rev 변형에서만 쓰는 record_id → (applies, judgement) — fwd 와 rev 가 갈리는 카드(S8)
  offcard_findings offcard 의 f 줄 수(상한 findings_max 이면 more=yes)
  busy_over        도는 run 이 이 수 이상이면 새 run 에 review_busy(관문 즉답 — S8 의 P-02(5))
  pack_errors      agent_key → (상태, 본문) 하나(늘) 또는 목록(차례로 쓰고 다 쓰면 정상 팩) — 계약 예제 pack_errors.json 의 응답
  pack_sequence    agent_key → 팩 목록(차례로 내고 마지막을 되풀이 — 0장 뒤 30장, P-08)
  long_quote       이 별칭들의 인용을 카드에 없는 긴 글(LONG_QUOTE, 260자)로 낸다(엔진 checks.quote 는 정직하게 not_found)
  cond_text        단독 재질의 c 줄의 조건 글(기본 COND — 긴 글로 바꾸면 반출의 조건 글 200자를 본다, S9)
  offcard_src·offcard_quote  카드 밖 f 줄이 근거로 댄 배경 카드 별칭과 그 인용(기본 exp · 빈 인용 — S9 의 카드 근거 카드 밖 줄)
  offcard_title    주면 카드 밖 f 줄의 제목을 이것으로 낸다(빈 글 — 엔진 _check_f 는 제목을 묻지 않는다, 반대 검토 2차 HIGH 1)
  handoff_to       이 영역으로 넘기는 h 줄을 훑기(첫 단위)와 카드 밖 호출에 하나씩 더한다(S10 의 넘김 절). handoff_unit · handoff_from
                   을 주면(거르기의 훑기 넘김 시험) 카드 밖 호출에는 더하지 않는다 — 카드 밖 h 줄도 넘김으로 세므로(반대 검토 LOW 15)
                   모든 전문가의 카드 밖 넘김이 분류보다 먼저 오느냐가 시험의 흐름을 갈라서다. 카드 밖 넘김은 offcard_handoffs 로
  handoff_unit     훑기 h 줄이 넘기는 단위(unit_id) — 그 쪽에 그 단위가 없으면 h 줄을 내지 않는다(거르기 넘김 줄, 재설계 M3 C3-6)
  handoff_from     주면 이 전문가들의 훑기만 h 줄을 낸다(늦은 넘김 — 재설계 M3 C3-7)
  title_only       별칭 집합 — 카드 밖 · 입력 결손 호출에서 이 카드는 전문으로 못 실은 것처럼(제목으로 내린 것처럼) 낸다 — meta.aliases.cards
                   에서 빼고 bg_dropped 로 센다(엔진 must_dropped · 몫 밖 — 앱 커버리지 G10 시험, HWAXPortal docs/risk-200k W-D17)
  offcard_paged    쪽 수(0 이면 끔) — 반드시 전문인 카드(extra.must_full)를 실은 카드 밖 호출을 엔진이 쪽으로 나눠 부른 것처럼 낸다
                   (meta.paged · f 줄은 상한 × 쪽 수까지 · maybe_more 는 쪽마다 상한에 닿았을 때만 — HWAXPortal docs/risk-200k W-D15)
  offcard_handoffs (agent_key, unit_id) → 영역 — 그 전문가의 그 단위 카드 밖 호출만 그 영역으로 넘기는 h 줄을 낸다(훑기는 내지
                   않는다 — 카드 밖 넘김도 거른 셀을 지키고 다시 여는지, 반대 검토 LOW 15)
  seen·need        카드 밖 m 줄의 따져 본 메커니즘 · need 줄의 글(S10 의 메커니즘·필요 정보 절)
  hold_runs        n(1부터 센 run 차례) → threading.Event — 그 run 은 result 앞에서 그 사건을 기다린다(호출 중 재기동 시험)
  solo_verdicts    solo 변형에서만 쓰는 record_id → (applies, judgement) — 단독 재질의가 앞 판정을 뒤집는 카드(S11)
  mechs·solo_mechs record_id 또는 (agent_key, record_id) → (mech, mech_free) — v 줄에 메커니즘을 싣는다(cr-verdict-2 의 걸린 줄 칸,
                   M3.md 4.4.3). solo_mechs 는 단독 재질의 줄에만(묶음 판정과 다른 메커니즘). 엔진 계약 예제
                   result_verdict_mech.json 이 서면 그 모양에 맞춘다(재설계 M3 S3-3 — 쟁점·종합 꾸러미가 더한 칸)
  sweep_rel        unit_id → 훑기 rel(yes·maybe·no) — 그 단위의 u 줄 rel 을 바꾼다(훑기 '무관' 비율, S11)
  noinput_q1       unit_id → q1 줄의 impact 목록(기본 yes 둘 — 계약 예제 result_noinput_ok 의 모양). yes·unknown 줄은 실린 카드를
                   차례로 대고(그 카드 글에서 자른 인용) 변경 줄 하나를 단다, no 줄은 카드·줄 없이 낸다(재설계 M3 C3-3)
  noinput_q2       unit_id → q2 줄의 항목 목록(빈 글 = 확인할 것 없음 — 까닭만, (항목, 필요한 자료) 쌍도 된다). 기본은 예제처럼
                   둘(첫째는 첫 카드를 댄다)
  noinput_script   unit_id → 호출마다 차례로 쓸 q1 줄 목록([{impact, title?, path?, flipped_from?, contested_by?, k?, sev?, why?, ctx?}, …]
                   — 다 쓰면 마지막 것을 되풀이). 주면 noinput_q1 대신 이것이 그 호출의 q1 이다(같은 제목 · 다른 경로, 제목 없는 영향, 다시 물어
                   올린 영향). ctx 가 참이면 그 줄은 단위 문맥 줄(context)을 댄다(엔진은 문맥 줄에도 L 별칭을 준다 — 반대 검토 2차 HIGH 1)
  noinput_q2_ctx   이 unit_id 들의 q2 줄은 단위 문맥 줄을 댄다
  noinput_more     unit_id → more=yes 로 답할 횟수(답마다 하나씩 준다 — 그 동안 quality.maybe_more 참). 다시 물으면 q1 제목 번호가
                   받은 extra.known 수 뒤에서 이어진다
  noinput_same_titles  참이면 다시 물어도 q1 제목 번호를 1 부터 다시 매긴다(같은 영향을 되풀이하는 모델 — 앱이 한 번만 남기는지)
  sweep_marks      unit_id → {contested_by?, flipped_from?, dup_conflict?} — 그 단위의 u 줄에 엔진의 부딪침 표지를 단다(거르기가 그
                   표지를 믿지 않는지 — 반대 검토 HIGH 2)
  sweep_split      훑기 묶음 수(기본 1 — 카드 전부 한 묶음). 둘 이상이면 카드를 팩 순서로 나눈다
  sweep_error_aliases  이 별칭이 실린 훑기 묶음의 run 은 내용 탓 오류(no_rows)다 — 훑기 쪽 하나만 실패한 전문가(sweep_state failed)
  sweep_drop       훑기 답에서 뺄 unit_id(앱 회계가 그 단위를 error 로 적는다 — 거르기의 '답에 없는 단위', 재설계 M3 C3-6)
  sweep_k          unit_id → 별칭 목록 — 그 단위의 u 줄 k 를 실은 카드 전부가 아니라 이것만으로 낸다(카드 밖 호출이 훑기 k 에 걸린
                   배경 카드를 먼저 싣는지 — P-03, R3A-5)
  error_cells      (agent_key, unit_id) → error 프레임 — 그 셀의 run 은 늘 그 오류다(내용 탓이면 셀이 failed 로 간다, S11)
  error_kinds      error_cells 를 이 종류(verdict · offcard · noinput)의 run 에만 건다(None 이면 전부 — 판정은 받고 카드 밖 호출만 실패).
                   'verdict:rev' 처럼 변형까지 주면 그 변형의 run 에만(두 번째 판정만 끝내 실패 — 반대 검토 2차 MEDIUM 2)
  truncate         (kind, variant, unit_id) → 'length' | 'repaired' | 'unknown' — 처음 맞는 run 한 번만: length 는 판정이면
                   truncated 처럼 마지막 판정 행을 빼고(행이 둘 이상인 호출에 건다 — 엔진은 남는 행이 0 이면 결과 대신
                   truncated_empty 를 낸다), 카드 밖이면 꼬리(more 줄)를 잃은 채 끝난 답이다(missing ['more'] · maybe_more null ·
                   finish_reason length). repaired 는 첫 시도가 잘렸지만 보충이 끝까지 낸 답이다 — 행은 다 있고 quality.truncated·
                   tail_broken 참, attempts 2·repaired 참, 마지막 finish_reason stop(엔진 _truncated 는 '어느 시도든 length' 다 —
                   계약 예제 result_verdict_truncated 의 모양, R3A-4). unknown 은 quality.truncated·finish_reason 을 null 로 낸다
                   (절단 모름 — X1-22, S11)
  queued_ms        정수면 meta.queued_ms 로 싣는다(자리 대기 — 엔진 예제에는 없는 칸이라 기본은 싣지 않는다, S11)
  no_quote         이 별칭들의 판정 행에 인용을 싣지 않는다(cq 빈 글 · checks.quote empty — 인용 통과율의 분모, X1-06, S11)
  dup_conflict     (agent_key, 별칭) 또는 별칭 — 그 fwd 판정 행에 checks.dup_conflict 를 단다(엔진이 같은 카드의 다른 판정과
                   부딪친 줄을 남겼다는 표지 — RB3-1, 엔진 216650e. 앱은 걸린 것처럼 두 번째 판정을 준다 — 재설계 M3 C3-9)
  contested        별칭 → contested_by{verdict, cq, quote, why, attempt, raw?, path?, l?} — 그 fwd 판정 행(과 그 카드를 댄 입력 결손 q1
                   줄)에 다툼을 싣고 dup_conflict 를 단다(엔진 RB3-1 — 예제 result_verdict_contested · result_verdict_coerced_clash ·
                   result_noinput_contested 의 모양, 앞 줄이 선다)
  inject           주면 모델이 쓰는 글 칸(why · title · mech_free · path · check · item · needs — 비지 않은 것)의 끝에 이 글을 덧붙인다
                   (2차 주입 대본 — WP5b C12 ⑤ · 재설계 M3 C3-13. 훑기 u · h 줄, 판정 v 줄, 카드 밖 f · h 줄, 입력 결손 q1 · q2 줄)
  inject_kinds     inject 를 이 종류(sweep · verdict · offcard · noinput)의 답에만 건다(None 이면 전부)
  search_states    카드 밖 호출이 extra.search 를 실었을 때 차례로 낼 meta.search.state(ok · empty_scope · no_hits · failed — 다 쓰면
                   마지막 것을 되풀이, 비면 meta.search 를 싣지 않는다 — M2 엔진처럼). ok 면 예제 result_offcard_search_ok 의 발췌
                   셋(D01~D03)을 실은 것으로 적고 D01 을 댄 카드 밖 줄 하나를 더한다(cr-offcard-2)
  solo_marks       별칭 → {contested_by?, flipped_from?, dup_conflict?} — 그 단독(solo) 판정 행에 엔진의 부딪침 표지를 단다
  alias_words      별칭 → checks.alias(['칸:낱말', …]) — 그 fwd 판정 행에 엔진이 별칭표로 읽은 낱말을 단다(예제 result_verdict_alias 의
                   모양, 엔진 c4e4823)
  flipped          별칭 → flipped_from{verdict, attempt, raw?} — 그 fwd 판정 행에 보충이 갈아 낀 표지를 단다(raw 가 있으면 어휘 밖
                   값을 엔진이 고친 것 — 예제 result_verdict_flipped 의 모양, D-42)
  clipped          meta.clipped 로 낼 값 — 엔진이 몫에서 끊은 입력 {<입력>: {orig_chars, kept_chars}}(RB3-11, 기본 {})
  no_refs          이 별칭들의 판정 행에 변경 줄을 싣지 않는다(l·refs 빈 목록 · checks.refs missing — 참조 통과율의 분모, S11)
  draining         참이면 update-all 의 비우기(범위 all)다 — /health 가 draining · drain{on, scope all} · card_review.limit 0 ·
                   limit_reason draining 이고, 새 run 은 review_busy{reason: draining, retry_after_s 60} → done, 새 pack 은 429 같은
                   글로 거절한다(엔진 review_gate · card_review — M3.md 4.7, 리허설 E1b). 거절한 요청은 drain_refused 에 남는다
  calls_draining   참이면 /health 는 정상인 채로 새 run · pack 만 draining 과 같이 거절한다 — /health 를 읽는 길과 호출이 가는 길이 다른
                   서버를 볼 때(묶음 검토 L7)
  health_status · health_delay_s  /health 의 상태(200 이 아니면 그 상태로 거절)와 그 앞에서 자는 실제 시간(루프 탐침 한도를 넘기는 박스)
외부 응답자 길(Claude 길 X-2 — 엔진 README '외부 응답자' 절과 그 계약 예제 tests/fixtures/external_llm/contract 의 모양)의 스위치.
  external         참이면 엔진이 그 길을 열었다 — /health capabilities 에 external_llm 과 그 칸(health_on.json), limits?llm=external
                   은 외부 창의 limits(limits_external.json — 판 limits_rev 가 GLM 과 갈린다), llm=external 인 plan · run 은 그 판으로
                   견주고 답한다(run 의 meta.model · llm external, usage null). 거짓이면 그 요청은 409 external_llm_disabled(rejects.json)
  external_error   (오류 프레임, 횟수 | None) — llm=external 인 run 이 그 오류로 끝난다(횟수만큼, None 이면 늘 — 일꾼 없음 · 답 시간 초과)
  external_meta_llm  외부 run 답의 meta.llm(기본 'external'). None 이면 답이 이 박스의 LLM 의 모양이다(llm 없음 · 모델 이름 —
                   claude 잡인데 외부 응답자 답이 아닌 어긋남의 모양. 판 대조는 그 길의 판으로 지난 뒤다)
  drop_llm_query   참이면 limits 가 ?llm=external 을 못 본다(포털 중계가 질의를 버렸다 — X-3a) — GLM 창이 간다
기록 — requests(받은 요청 전부), runs(받은 run 수), max_active(동시에 돈 run 의 최댓값), drain_refused(비우기로 거절한 run · pack).
S8(검토 루프)과 WP5b C9 가 이 파일을 넓힌다. 시험이 쓰는 여러 전문가의 팩은 `derive_pack` 이 엔진 계약 예제(pack_ok·pack_empty)에서
전문가 이름·카드 고르기만 바꿔 짓는다(카드 글·text_sha 는 엔진이 낸 그대로다).
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from app import review_verify

CONTRACT = Path(__file__).resolve().parents[1] / "fixtures" / "card_review" / "contract"
EXTERNAL_CONTRACT = Path(__file__).resolve().parents[1] / "fixtures" / "external_llm" / "contract"

# 엔진 요청 모델(card_review.RunRequest·PlanRequest·PackRequest 와 안쪽 항목)의 칸 — 선언 밖 칸은 422 unknown_fields.
IDENT_FIELDS = frozenset({"groups", "user_email", "user_pat", "entitlements"})
RUN_SHAPE: dict[str, frozenset[str]] = {
    "": frozenset({"kind", "variant", "target_key", "expert", "cards", "digest", "unit", "manifest", "extra", "expect",
                   "summary", "llm", "consent_external"}) | IDENT_FIELDS,
    "expert": frozenset({"key", "name", "domain", "role"}),
    "digest": frozenset({"alias", "type", "title", "record_id", "card_id"}),
    # page — 엔진 안쪽 칸(단위 쪽, 포털 docs/risk-200k W-D22). 엔진이 홀로 창을 넘는 단위를 쪽으로 나눌 때 쪽 단위에 달고 앱은 보내지 않는다.
    "unit": frozenset({"unit_id", "kind", "title", "summary", "notes", "lines", "context", "evidence", "missing",
                       "unit_hash", "summary_sha", "evidence_sha", "evidence_status", "input_gaps", "page"}),
    "unit.lines": frozenset({"ref", "text", "owner_unit"}),
    "unit.context": frozenset({"ref", "text", "owner_unit"}),
    "unit.evidence": frozenset({"ref", "text", "owner_unit"}),
    "unit.missing": frozenset({"kind", "note"}),
    "manifest": frozenset({"unit_id", "kind", "title", "text"}),
    "extra": frozenset({"domains", "mechanisms", "known", "missing", "search", "must_full"}),
    "extra.missing": frozenset({"kind", "note"}),
    "extra.search": frozenset({"queries"}),
    "summary": frozenset({"scope", "rows", "must_cover", "blocks"}),
    "summary.scope": frozenset({"kind", "key", "label"}),
    "summary.rows": frozenset({"ref", "text"}),
    "summary.blocks": frozenset({"name", "title", "text"}),
    "extra.domains": frozenset({"key", "label"}),
    "extra.mechanisms": frozenset({"code", "label"}),
    "extra.known": frozenset({"alias", "judgement", "why"}),
    # run 의 기대 판 — limits_rev_kind 는 그 종류의 판(limits_rev_by_kind[kind] — RB3-6, 엔진 RunExpect). plan 은 받지 않는다.
    "expect": frozenset({"prompt_rev", "limits_rev", "limits_rev_kind"}),
}
PLAN_SHAPE: dict[str, frozenset[str]] = {
    "": frozenset({"cards", "units", "expect", "llm"}) | IDENT_FIELDS,
    "cards": frozenset({"alias", "record_id", "checkable", "chars"}),
    "units": frozenset({"unit_id", "manifest_chars", "body_chars"}),
    "expect": frozenset({"prompt_rev", "limits_rev"}),
}
PACK_SHAPE: dict[str, frozenset[str]] = {"": frozenset({"agent_key"}) | IDENT_FIELDS}

INVENTED_QUOTE = "카드 어디에도 없는 지어낸 인용 문장으로 판정을 꾸몄다"
LONG_QUOTE = ("카드 본문을 길게 옮겨 적었다고 주장하는 인용 — " * 12)[:260]
WHY = "카드의 조건과 변경 줄을 맞대어 보니 판정이 이렇다"
COND = "카드가 요구하는 적용 조건"
NEED = "변경 줄에 그 조건의 값이 없어 판정할 수 없다"


def load(name: str) -> Any:
    return json.loads((CONTRACT / name).read_text(encoding="utf-8"))


def load_external(name: str) -> Any:
    return json.loads((EXTERNAL_CONTRACT / name).read_text(encoding="utf-8"))


def alias_width(n: int) -> int:
    """엔진 alias_width — 99 까지 두 자리, 그 위는 자릿수대로."""
    return max(2, len(str(n)))


def _sha8(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:8]


def derive_pack(base: Mapping[str, Any], agent_key: str, *, name: str | None = None, domain: str | None = None,
                keep: str = "all", copies: int | None = None) -> dict:
    """엔진 계약 예제 팩에서 다른 전문가의 팩을 짓는다 — 카드 글·절·text_sha 는 엔진이 낸 그대로다.

    `keep` — all(그대로) · background(점검 카드를 빼고 배경 카드만 — 카드는 있는데 카드 대조 묶음이 0개) · none(0장).
    `copies` — 카드를 차례로 되풀이해 이만큼 싣는다(별칭 K01… 과 record_id·card_id 꼬리를 새로 단다 — 30장 팩). 개수 칸
    (cards_total·listed_total·checkable_n·chars_total)은 실린 카드로 다시 센다(엔진 build_pack 의 정의)."""
    pack = copy.deepcopy(dict(base))
    cards = list(pack.get("cards") or ())
    if keep == "background":
        cards = [c for c in cards if not c.get("checkable")]
    elif keep == "none":
        cards = []
        pack["unrenderable"] = []
    if copies is not None and cards:
        source = list(cards)
        width = alias_width(copies)
        cards = []
        for i in range(copies):
            card = copy.deepcopy(source[i % len(source)])
            card.update({"alias": f"K{i + 1:0{width}d}", "record_id": f"{card['record_id']}-{i + 1:03d}",
                         "card_id": f"{card['card_id']}-{i + 1:03d}"})
            cards.append(card)
    elif keep == "background":
        width = alias_width(len(cards))
        cards = [dict(c, alias=f"K{i:0{width}d}") for i, c in enumerate(cards, 1)]
    pack.update({"agent_key": agent_key, "name": name or pack.get("name"), "domain": domain or pack.get("domain"),
                 "cards": cards, "cards_total": len(cards), "listed_total": len(cards) + len(pack.get("unrenderable") or ()),
                 "checkable_n": sum(1 for c in cards if c.get("checkable")),
                 "chars_total": sum(int(c.get("chars") or 0) for c in cards)})
    return pack


def shape_problems(body: Any, shape: Mapping[str, frozenset[str]]) -> list[str]:
    """선언 밖 칸의 경로(엔진 `unknown_fields` 의 fields 와 같은 표기 — extra.domains.0.code)."""
    out: list[str] = []

    def walk(obj: Any, key: str, path: str) -> None:
        if not isinstance(obj, Mapping):
            return
        allowed = shape.get(key)
        for name, value in obj.items():
            here = f"{path}.{name}" if path else name
            if allowed is not None and name not in allowed:
                out.append(here)
                continue
            child = f"{key}.{name}" if key else name
            if isinstance(value, list):
                for i, item in enumerate(value):
                    walk(item, child, f"{here}.{i}")
            elif isinstance(value, Mapping):
                walk(value, child, here)

    walk(body, "", "")
    return out


def _sse(event: str, data: Mapping[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _offcard_quote(cards: Mapping[str, Mapping[str, Any]], src: str, quote: str) -> str:
    """카드 밖 줄이 배경 카드를 댈 때 엔진의 인용 검사 — 그 카드 글에 인용이 있으면 ok, 없으면 not_found(정직한 엔진)."""
    card = cards.get(src)
    if card is None:
        return "not_found"
    text = "\n".join(str(s.get("text") or "") for s in card.get("sections") or ())
    return "ok" if review_verify.quote_status(quote, text) == "ok" else "not_found"


def quote_of(card: Mapping[str, Any]) -> tuple[str, str]:
    """카드에서 실제로 잘라 낸 인용과 그 절 번호 — 엔진 하한(15자·실질 10자)을 넘는 첫 절의 앞 40자."""
    for section in card.get("sections") or ():
        text = str(section.get("text") or "")[:40]
        if review_verify.quote_status(text, str(section.get("text") or "")) == "ok":
            return text, str(section.get("sid") or "")
    return "", ""


# 2차 주입 대본(inject)이 덧붙는 모델 글 칸 — 엔진 행의 자유 글 칸 전부다(코드 · 별칭 · 참조 칸은 뺀다).
INJECT_FIELDS: tuple[str, ...] = ("why", "title", "mech_free", "path", "check", "item", "needs")


class FakeReviewEngine:
    """가짜 엔진 + 포털 중계. `transport` 를 PortalReviewEngine 에 꽂는다. 받은 요청은 `requests` 에 남는다."""

    def __init__(self, packs: Mapping[str, Mapping[str, Any]] | None = None, *,
                 limits: Mapping[str, Any] | None = None) -> None:
        self.packs = {key: copy.deepcopy(dict(pack)) for key, pack in (packs or {}).items()}
        self.base_limits = copy.deepcopy(dict(limits or load("limits_1m.json")))
        self.limits_rev = str(self.base_limits["limits_rev"])
        self.gate_limit = int(self.base_limits.get("gate", {}).get("limit") or 4)
        # 결함 스위치
        self.skip_cards: set[str] = set()
        self.unknown_alias = False
        self.invented_quote: set[str] = set()
        self.lying_quote: set[str] = set()
        self.truncated = False
        self.busy_n = 0
        self.busy_reason = "normal"         # review_busy 의 reason(외부 응답자 길의 주인마다 상한은 external_per_owner — X-2)
        self.retry_after_s = 30
        self.error_n = 0
        self.error: dict[str, Any] = {"code": "llm_unreachable", "message": "LLM 서버에 연결하지 못했다(가짜)",
                                      "infra": True, "retryable": True}
        self.cut_n = 0
        self.delay_s = 0.0
        self.limits_delay_s = 0.0
        self.pack_gate: threading.Event | None = None
        self.limits_error: tuple[int, dict[str, Any]] | None = None
        self.credential_expired = False
        self.ctx_source = str(self.base_limits.get("ctx_source") or "server")
        self.ctx_unknown = False
        self.oversize_units: set[str] = set()
        self.pair_over_units: set[str] = set()
        self.verdicts: dict[str, tuple[str, str]] = {}
        self.rev_verdicts: dict[str, tuple[str, str]] = {}
        self.offcard_findings = 1
        self.busy_over: int | None = None
        self.pack_errors: dict[str, Any] = {}
        self.pack_sequence: dict[str, list[dict]] = {}
        self.long_quote: set[str] = set()
        self.cond_text = COND
        self.offcard_src = "exp"
        self.offcard_quote = ""
        self.offcard_title: str | None = None
        self.handoff_to: str | None = None
        self.handoff_unit: str | None = None
        self.handoff_from: set[str] | None = None
        self.offcard_handoffs: dict[tuple[str, str], str] = {}
        self.offcard_paged = 0
        self.title_only: set[str] = set()
        self.seen: list[str] = []
        self.need: str | None = None
        self.hold_runs: dict[int, threading.Event] = {}
        self.solo_verdicts: dict[str, tuple[str, str]] = {}
        self.mechs: dict[Any, tuple[str, str]] = {}
        self.solo_mechs: dict[Any, tuple[str, str]] = {}
        self.sweep_rel: dict[str, str] = {}
        self.sweep_k: dict[str, list[str]] = {}
        self.sweep_drop: set[str] = set()
        self.sweep_split = 1
        self.sweep_error_aliases: set[str] = set()
        self.noinput_q1: dict[str, list[str]] = {}
        self.noinput_q2: dict[str, list[str]] = {}
        self.noinput_more: dict[str, int] = {}
        self.noinput_same_titles = False
        self.noinput_script: dict[str, list[list[dict[str, Any]]]] = {}
        self.noinput_q2_ctx: set[str] = set()
        self.sweep_marks: dict[str, dict[str, Any]] = {}
        self.error_cells: dict[tuple[str, str], dict[str, Any]] = {}
        self.error_kinds: set[str] | None = None
        self.truncate: dict[tuple[str, str | None, str | None], str] = {}
        self.queued_ms: int | None = None
        self.no_quote: set[str] = set()
        self.no_refs: set[str] = set()
        self.dup_conflict: set[Any] = set()
        self.clipped: dict[str, Any] = {}
        self.contested: dict[str, dict[str, Any]] = {}
        self.flipped: dict[str, dict[str, Any]] = {}
        self.search_states: list[str] = []
        self.alias_words: dict[str, list[str]] = {}
        self.solo_marks: dict[str, dict[str, Any]] = {}
        self.inject = ""
        self.inject_kinds: set[str] | None = None
        self.draining = False
        self.calls_draining = False
        self.health_status = 200
        self.health_delay_s = 0.0
        # 외부 응답자 길(Claude 길 X-2)
        self.external = False
        self.external_limits = load_external("limits_external.json")
        self.external_error: tuple[dict[str, Any], int | None] | None = None
        self.external_meta_llm: str | None = "external"
        self.drop_llm_query = False
        # 기록
        self.requests: list[dict[str, Any]] = []
        self.drain_refused: list[dict[str, Any]] = []
        self.runs = 0
        self.max_active = 0
        self.active = 0
        self._reserved = 0          # 관문을 지나 result 를 흘리기 직전인 run(busy_over 의 자리 셈 — 동시에 온 요청이 둘 다 지나지 않게)
        # 다시 들어갈 수 있는 잠금이어야 한다 — 읽다 만 run 스트림의 생성기는 GC 가 아무 스레드에서나 거두며 finally 에서 이 잠금을 잡는다.
        # 그 스레드가 마침 handle 의 잠금 안(요청 기록)이면 Lock 은 제 스레드와 교착한다(변이 검사 사본의 긴 묶음에서 걸렸다).
        self._lock = threading.RLock()
        self.transport = httpx.MockTransport(self.handle)

    # -- 기록·계수 --------------------------------------------------------------------
    def _take(self, name: str) -> bool:
        """스위치 계수 하나를 쓴다 — 남았으면 하나 줄이고 참."""
        with self._lock:
            left = getattr(self, name)
            if left > 0:
                setattr(self, name, left - 1)
                return True
            return False

    def calls(self, route: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["route"] == route]

    # -- 라우팅 -------------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        route = path.rsplit("/", 1)[-1] if path.startswith("/agent/card-review/") else path
        with self._lock:
            self.requests.append({"method": request.method, "path": path, "route": route, "body": body,
                                  "authorization": request.headers.get("authorization"),
                                  "llm": request.url.params.get("llm")})
        if path == "/health":
            if self.health_delay_s > 0:
                time.sleep(float(self.health_delay_s))
            if self.health_status != 200:
                return httpx.Response(int(self.health_status), json={"detail": "에이전트 서버가 답하지 못했다(가짜)"})
            return httpx.Response(200, json=self.health())
        if not path.startswith("/agent/card-review/"):
            return httpx.Response(404, json={"detail": "Not Found"})
        if self.credential_expired or not str(request.headers.get("authorization") or "").startswith("Bearer "):
            return httpx.Response(401, json={"detail": "PAT 가 만료됐거나 폐기됐습니다"})
        if route == "limits" and request.method == "GET":
            if self.limits_delay_s > 0:
                time.sleep(float(self.limits_delay_s))
            if self.limits_error is not None:
                return httpx.Response(int(self.limits_error[0]), json=copy.deepcopy(self.limits_error[1]))
            if request.url.params.get("llm") == "external" and not self.drop_llm_query:
                if not self.external:
                    return self._external_disabled("limits")
                return httpx.Response(200, json=self.limits(external=True))
            return httpx.Response(200, json=self.limits())
        if request.method != "POST" or route not in ("pack", "plan", "run"):
            return httpx.Response(404, json={"detail": "Not Found"})
        if not isinstance(body, dict):
            return self._reject(422, "bad_request", "요청 본문이 JSON 객체가 아니다")
        shape = {"pack": PACK_SHAPE, "plan": PLAN_SHAPE, "run": RUN_SHAPE}[route]
        extra = shape_problems(body, shape)
        if extra:
            return self._reject(422, "unknown_fields", f"선언하지 않은 칸 {len(extra)}개({', '.join(extra[:20])})",
                                fields=extra)
        if route == "pack":
            return self._pack(body)
        external = body.get("llm") == "external"
        if external:
            # 엔진의 거절 차례(README) — 길이 닫혔으면 409, run 은 동의 표지가 JSON true 가 아니면 422(과제를 만들기 전)
            if not self.external:
                return self._external_disabled(route)
            if route == "run" and body.get("consent_external") is not True:
                refused = load_external("rejects.json")["external_consent_required.run"]
                return httpx.Response(int(refused["status"]), json=copy.deepcopy(refused["body"]))
        if self.ctx_unknown:
            return self._reject(503, "ctx_unknown", "LLM 서버에 창 크기를 묻지 못해 다시 묻는 중이다(가짜)",
                                retry_after_s=60, infra=True, retryable=True)
        expect = body.get("expect") or {}
        want = expect.get("limits_rev")
        lane_rev = str(self.external_limits["limits_rev"]) if external else self.limits_rev
        kind_rev = self.kind_rev(body.get("kind"), external=external) if route == "run" else None
        if want not in (None, lane_rev) or (route == "run" and expect.get("limits_rev_kind") not in (None, kind_rev)):
            # 엔진 prepare 처럼 준 것만 견주고, 거절에 지금 판(전체 · 그 종류)과 받은 expect 를 되비춘다(RB3-6). 외부 응답자 길은
            # 그 길의 판으로 견준다(GLM 판과 갈린다 — 길을 바꾸면 셀이 처음부터 돈다).
            return self._reject(409, "rev_mismatch", f"요청이 기대한 판({expect})이 이 서버의 판(limits_rev={lane_rev},"
                                f" limits_rev_kind={kind_rev})과 다르다", limits_rev=lane_rev,
                                **({"limits_rev_kind": kind_rev} if route == "run" else {}), expect=expect)
        if route == "run":
            # 엔진 prepare 의 종류별 요청 검사(재설계 M3 계약 2·6) — 입력 결손 호출은 unit.missing 이 있어야 하고, 전문가 단위 결측
            # extra.missing 은 훑기에만 싣는다.
            if body.get("kind") == "noinput" and not ((body.get("unit") or {}).get("missing") or []):
                return self._reject(422, "bad_request", "unit.missing 이 없다 — noinput 은 결손 입력이 있는 단위에만 부른다(가짜)")
            if (body.get("extra") or {}).get("missing") and body.get("kind") != "sweep":
                return self._reject(422, "bad_request", "extra.missing 은 sweep 에만 싣는다(가짜)")
            # 엔진 build_ctx 처럼 반드시 전문인 카드(W-D15)는 카드 밖 · 입력 결손에만, 실린 카드 안의 별칭만 받는다.
            must = (body.get("extra") or {}).get("must_full") or []
            sent = {str((c or {}).get("alias") or "") for c in body.get("cards") or []}
            if must and (body.get("kind") not in ("offcard", "noinput") or not set(must) <= sent):
                return self._reject(422, "bad_request", "extra.must_full 은 offcard · noinput 에만, cards 안의 별칭만(가짜)")
            # 엔진 prepare 처럼 run 은 종류별 prompt_rev 도 견준다(limits_rev 의 원천에 PROMPT_REV 는 없다 — R3A-6).
            want_prompt = (body.get("expect") or {}).get("prompt_rev")
            have_prompt = (self.base_limits.get("prompt_rev") or {}).get(body.get("kind"))
            if want_prompt not in (None, have_prompt):
                return self._reject(409, "rev_mismatch", f"요청이 기대한 판(prompt_rev={want_prompt})이 이 서버의 판"
                                    f"(prompt_rev={have_prompt})과 다르다", prompt_rev=have_prompt,
                                    limits_rev=self.limits_rev, limits_rev_kind=kind_rev, expect=body.get("expect"))
        if route == "plan":
            plan = self.plan(body)
            if external:
                plan.update(limits_rev=str(self.external_limits["limits_rev"]),
                            limits_rev_by_kind=dict(self.external_limits["limits_rev_by_kind"]), llm="external")
            return httpx.Response(200, json=plan)
        return self._run(body)

    @staticmethod
    def _reject(status: int, code: str, message: str, **extra: Any) -> httpx.Response:
        return httpx.Response(status, json={"code": code, "message": message, **extra})

    @staticmethod
    def _external_disabled(route: str) -> httpx.Response:
        refused = load_external("rejects.json")[f"external_llm_disabled.{route}"]
        return httpx.Response(int(refused["status"]), json=copy.deepcopy(refused["body"]))

    # -- 단발 ------------------------------------------------------------------------------
    def kind_rev(self, kind: Any, *, external: bool = False) -> str | None:
        """그 종류의 판(limits_rev_by_kind[kind] — RB3-6). 시험이 base_limits 의 표를 바꿔 한 종류의 판만 올린다. 외부 응답자 길은
        그 길의 limits 의 표다."""
        source = self.external_limits if external else self.base_limits
        return (source.get("limits_rev_by_kind") or {}).get(str(kind))

    def limits(self, *, external: bool = False) -> dict:
        if external:
            # 외부 응답자의 창으로 센 limits(엔진 계약 예제 그대로) — gate 는 그 길의 주인마다 상한(external_per_owner)
            out = copy.deepcopy(self.external_limits)
            out["gate"] = {**dict(out.get("gate") or {}), "active": self.active}
            return out
        out = copy.deepcopy(self.base_limits)
        out.update({"ctx_source": "fallback" if self.ctx_unknown else self.ctx_source, "ctx_retrying": self.ctx_unknown,
                    "limits_rev": self.limits_rev,
                    "gate": {"limit": self.gate_limit, "limit_reason": "normal", "active": self.active}})
        return out

    def health(self) -> dict:
        drain = {"on": self.draining, "scope": "all" if self.draining else None, "until": None, "until_idle": None,
                 "hold": False, "by": "update-all" if self.draining else None, "reason": None, "set_at": None}
        extra = ({"external_llm": copy.deepcopy(load_external("health_on.json")["external_llm"])} if self.external else {})
        return {"model": self.base_limits.get("model"), "provider": "openai", "vllm": "http://llm.fake:8000/v1",
                "review_active": self.active,
                "capabilities": ["card_review", "drain", *(["external_llm"] if self.external else [])], **extra,
                "draining": self.draining, "drain": drain,
                "card_review": {"rev": self.base_limits.get("api_rev"), "kinds": list(self.base_limits.get("kinds") or ()),
                                "limit": 0 if self.draining else self.gate_limit,
                                "limit_reason": "draining" if self.draining else "normal", "active": self.active,
                                "retry_after_s": self.retry_after_s, "timeout_s": 1800, "tries": 2, "attempts_max": 3,
                                "request_worst_s": 10824, "prompt_rev": dict(self.base_limits.get("prompt_rev") or {}),
                                "totals": {}, "last_error": None}}

    def _drain_refusal(self, route: str, body: Mapping[str, Any] | None) -> dict:
        """비우기 거절의 본문(엔진 review_busy{reason: draining} — 60초 뒤 같은 호출을 다시 낸다, 아무것도 세지 않는다)."""
        with self._lock:
            self.drain_refused.append({"route": route, "kind": (body or {}).get("kind"),
                                       "expert": ((body or {}).get("expert") or {}).get("key") or (body or {}).get("agent_key"),
                                       "unit": ((body or {}).get("unit") or {}).get("unit_id")})
        return {"code": "review_busy", "message": "리스크 검토 비우기 중이다(update-all, 가짜) — 새 호출을 받지 않는다",
                "infra": True, "retryable": True, "reason": "draining", "retry_after_s": 60, "limit": 0, "active": self.active}

    def _pack(self, body: Mapping[str, Any]) -> httpx.Response:
        key = str(body.get("agent_key") or "")
        if self.draining or self.calls_draining:
            return httpx.Response(429, json=self._drain_refusal("pack", body))
        if self.pack_gate is not None:
            self.pack_gate.wait(30)
        with self._lock:
            errors = self.pack_errors.get(key)
            if isinstance(errors, list):
                error = errors.pop(0) if errors else None
            else:
                error = errors
            sequence = self.pack_sequence.get(key)
            pack = (sequence.pop(0) if len(sequence) > 1 else sequence[0]) if sequence else self.packs.get(key)
        if error is not None:
            status, payload = error
            return httpx.Response(int(status), json=copy.deepcopy(payload))
        if pack is None:
            return self._reject(404, "agent_not_found", f"전문가 '{key}' 가 없다", agent_key=key)
        return httpx.Response(200, json=copy.deepcopy(pack))

    def plan(self, body: Mapping[str, Any]) -> dict:
        """엔진 plan 의 모양 — 점검 카드를 팩 순서로 K 장씩, 훑기 묶음은 카드 전부 한 묶음, 목록 쪽은 쪽당 상한까지."""
        k = int(self.base_limits["verdict"]["k"])
        per_page = int(self.base_limits["sweep"]["units_per_page_max"])
        cards = [c for c in body.get("cards") or () if isinstance(c, Mapping)]
        units = [u for u in body.get("units") or () if isinstance(u, Mapping)]

        def deck(kind: str, items: Sequence[Mapping[str, Any]]) -> dict:
            return {"deck_id": f"{kind[0]}-{_sha8(kind, [[c['alias'], c.get('record_id', '')] for c in items])}",
                    "aliases": [c["alias"] for c in items], "chars": sum(int(c.get("chars") or 0) for c in items),
                    "soft_over": False}

        checkable = [c for c in cards if c.get("checkable")]
        verdict_decks = [deck("verdict", checkable[i:i + k]) for i in range(0, len(checkable), k)]
        size = -(-len(cards) // max(1, int(self.sweep_split))) if cards else 0
        sweep_decks = [deck("sweep", cards[i:i + size]) for i in range(0, len(cards), size)] if cards else []
        fits = [u["unit_id"] for u in units if u["unit_id"] not in self.oversize_units]
        pages = [fits[i:i + per_page] for i in range(0, len(fits), per_page)]
        p_hard = int(self.base_limits["p_hard"])
        pair_over = [{"deck_id": d["deck_id"], "unit_id": u["unit_id"], "need": p_hard + 1, "have": p_hard}
                     for u in units if u["unit_id"] in self.pair_over_units and u["unit_id"] not in self.oversize_units
                     for d in verdict_decks]
        return {"limits_rev": self.limits_rev, "limits_rev_by_kind": dict(self.base_limits.get("limits_rev_by_kind") or {}),
                "verdict_decks": verdict_decks, "sweep_decks": sweep_decks,
                "manifest_pages": pages,
                "oversize": {"cards": [], "kinds": {}, "units": [u["unit_id"] for u in units
                                                                  if u["unit_id"] in self.oversize_units],
                             "manifest": []},
                "soft_over": {"units": [], "manifest": []}, "pair_over": pair_over}

    # -- run(SSE) -----------------------------------------------------------------------
    def _busy(self) -> httpx.Response:
        return self._stream(iter([_sse("error", {"code": "review_busy", "message": "카드 대조 자리가 없다(가짜)", "infra": True,
                                                 "retryable": True,
                                                 "knob": "CARD_REVIEW_CONCURRENCY · CARD_REVIEW_CONCURRENCY_WITH_DELIB",
                                                 "reason": self.busy_reason, "retry_after_s": self.retry_after_s,
                                                 "limit": self.gate_limit, "active": self.active}),
                                  _sse("done", {})]))

    def _run(self, body: Mapping[str, Any]) -> httpx.Response:
        with self._lock:
            self.runs += 1
            nth = self.runs
        if self.draining or self.calls_draining:
            return self._stream(iter([_sse("error", self._drain_refusal("run", body)), _sse("done", {})]))
        if self._take("busy_n"):
            return self._busy()
        cell = (str((body.get("expert") or {}).get("key") or ""), str((body.get("unit") or {}).get("unit_id") or ""))
        if body.get("kind") == "sweep" and {c.get("alias") for c in body.get("cards") or ()} & self.sweep_error_aliases:
            return self._stream(iter([_sse("status", {"step": "attempt", "n": 1}),
                                      _sse("error", {"code": "no_rows", "message": "훑기 줄이 하나도 없다(가짜)", "infra": False,
                                                     "retryable": False, "attempt": 1}), _sse("done", {})]))
        if cell in self.error_cells and (self.error_kinds is None or body.get("kind") in self.error_kinds
                                          or f"{body.get('kind')}:{body.get('variant')}" in self.error_kinds):
            return self._stream(iter([_sse("status", {"step": "attempt", "n": 1}),
                                      _sse("error", {**self.error_cells[cell], "attempt": 1}), _sse("done", {})]))
        if self._take("error_n"):
            return self._stream(iter([_sse("status", {"step": "attempt", "n": 1}),
                                      _sse("error", {**self.error, "attempt": 1}), _sse("done", {})]))
        if body.get("llm") == "external" and self.external_error is not None:
            with self._lock:
                frame, left = self.external_error
                if left is not None:
                    self.external_error = (frame, left - 1) if left > 1 else None
            return self._stream(iter([_sse("status", {"step": "attempt", "n": 1}), _sse("error", dict(frame)),
                                      _sse("done", {})]))
        if self._take("cut_n"):
            def cut() -> Iterator[bytes]:
                yield _sse("status", {"step": "attempt", "n": 1})
                raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")
            return self._stream(cut())
        with self._lock:
            # 자리 셈과 자리 잡기를 한 잠금 안에서 — 동시에 온 둘이 같이 관문을 지나지 않게(result 를 흘리기 시작하면 active 로 옮긴다).
            if self.busy_over is not None and self.active + self._reserved >= self.busy_over:
                return self._busy()
            self._reserved += 1
        result = self.result(body)
        delay = float(self.delay_s)
        gate = self.hold_runs.get(nth)

        def frames() -> Iterator[bytes]:
            # 도는 수(active)는 result 를 넘긴 뒤 done 앞에서 내린다 — 클라이언트는 done 에서 읽기를 멈춰 생성기가 끝까지
            # 돌지 않는다. 도중에 닫힌 스트림은 생성기가 거두어질 때 finally 가 내린다.
            with self._lock:
                self._reserved -= 1
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                yield _sse("status", {"step": "attempt", "n": 1})
                if delay > 0:
                    time.sleep(delay)
                if gate is not None:
                    gate.wait(30)
                yield _sse("result", result)
            finally:
                with self._lock:
                    self.active -= 1
            yield _sse("done", {})
        return self._stream(frames())

    @staticmethod
    def _stream(content: Iterator[bytes]) -> httpx.Response:
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    # -- result 프레임 -------------------------------------------------------------------
    def result(self, body: Mapping[str, Any]) -> dict:
        """요청 하나 → 엔진 result 프레임 모양(M2.md 4.3)."""
        kind, variant = body.get("kind"), body.get("variant")
        with self._lock:
            cut = self.truncate.pop((kind, variant, (body.get("unit") or {}).get("unit_id")), None)
        cards = {c["alias"]: c for c in body.get("cards") or ()}
        order = list(cards)
        digest = {d["alias"]: d for d in body.get("digest") or () if d["alias"] not in cards}
        unit = body.get("unit") or {}
        parts = [(part, x) for part, key in (("line", "lines"), ("context", "context"), ("evidence", "evidence"))
                 for x in unit.get(key) or ()]
        lines = {f"L{i:0{alias_width(len(parts))}d}": {"ref": x["ref"], "part": part} for i, (part, x) in enumerate(parts, 1)}
        manifest = list(body.get("manifest") or ())
        units = {f"U{i:0{alias_width(len(manifest))}d}": m["unit_id"] for i, m in enumerate(manifest, 1)}
        own = [a for a, x in lines.items() if x["part"] == "line"] or list(lines)[:1]
        quality = {"expected": 0, "ok": 0, "flagged": 0, "missing": 0, "bad_lines": 0, "truncated": False,
                   "tail_broken": False, "attempts": 1, "repaired": False, "stamp": False, "dropped_over_cap": 0,
                   "maybe_more": None, "dropped_alias": 0, "dup": 0}
        extras: dict[str, Any] = {"inj": []}
        if kind == "verdict":
            judge = order[::-1] if variant == "rev" else order
            main = [self._mech(self._verdict_row(a, cards[a], own, lines, variant=variant), body, variant)
                    for a in judge if a not in self.skip_cards]
            agent = str((body.get("expert") or {}).get("key") or "")
            for row in main:
                if variant == "fwd" and (row["k"] in self.dup_conflict or (agent, row["k"]) in self.dup_conflict):
                    row["checks"]["dup_conflict"] = True
                if variant == "fwd" and row["k"] in self.flipped:
                    row["flipped_from"] = copy.deepcopy(self.flipped[row["k"]])
                if variant == "fwd" and row["k"] in self.contested:
                    row["contested_by"] = copy.deepcopy(self.contested[row["k"]])
                    row["checks"]["dup_conflict"] = True
                if variant == "fwd" and row["k"] in self.alias_words:
                    row["checks"]["alias"] = list(self.alias_words[row["k"]])
                if variant == "solo" and row["k"] in self.solo_marks:   # 단독 행의 부딪침 표지(반대 검토 MEDIUM 9)
                    marks = self.solo_marks[row["k"]]
                    row.update({k: copy.deepcopy(v) for k, v in marks.items() if k in ("contested_by", "flipped_from")})
                    row["checks"]["dup_conflict"] = bool(marks.get("dup_conflict", True))
            if (self.truncated or cut == "length") and main:
                main = main[:-1]
                quality.update(truncated=True, tail_broken=True)
            missing = [a for a in judge if a not in {r["k"] for r in main}]
            rows = list(main)
            if variant == "solo":
                rows += [{"t": "c", "l": r["l"], "cond": self.cond_text, "met": "yes",
                          "note": "변경 줄에서 조건을 확인했다", "refs": r["refs"], "k": r["k"], "record_id": r["record_id"],
                          "from_attempt": 1, "checks": {"refs": "ok", "coerced": []}} for r in main]
            if self.unknown_alias:
                ghost = {"alias": "K99", "record_id": "DOC-FAKE-0000000099", "card_id": "FAKE-99",
                         "sections": [{"sid": "1", "title": "", "text": INVENTED_QUOTE}]}
                rows.append(self._verdict_row("K99", ghost, own, lines))
            flagged = sum(1 for r in main if r["checks"]["quote"] != "ok")
            quality.update(expected=len(judge), ok=len(main) - flagged, flagged=flagged, missing=len(missing))
        elif kind == "sweep":
            hit = {uid: [a for a in self.sweep_k.get(uid, order) if a in cards] for uid in units.values()}
            rows = [{"t": "u", "k": hit[uid], "u": u, "rel": self.sweep_rel.get(uid) or ("maybe" if order else "no"),
                     "why": "카드의 적용 조건이 이 단위에 걸릴 수 있다", "unit_id": uid,
                     "record_ids": [cards[a]["record_id"] for a in hit[uid]], "from_attempt": 1,
                     "checks": {"why": "ok", "coerced": []}} for u, uid in units.items() if uid not in self.sweep_drop]
            for row in rows:                               # 엔진이 그 u 줄에 단 부딪침 표지(RB3-1 — dup_conflict · contested_by · flipped_from)
                marks = self.sweep_marks.get(row["unit_id"])
                if marks:
                    row.update({k: copy.deepcopy(v) for k, v in marks.items() if k in ("contested_by", "flipped_from")})
                    row["checks"]["dup_conflict"] = bool(marks.get("dup_conflict", True))
            first = (next((u for u, uid in units.items() if uid == self.handoff_unit), None) if self.handoff_unit
                     else next(iter(units), None))
            sender = str((body.get("expert") or {}).get("key") or "")
            if self.handoff_to and first is not None and (self.handoff_from is None or sender in self.handoff_from):
                rows.append({"t": "h", "u": first, "to": self.handoff_to, "why": "훑기가 다른 영역의 몫으로 본 단위",
                             "unit_id": units[first], "from_attempt": 1, "checks": {"coerced": []}})
            missing = []
            extras["unmatched_cards"] = []
            quality.update(expected=len(units), ok=len(rows))
        elif kind == "noinput":
            rows, quality_more = self._noinput_rows(body, cards, order, own, lines)
            missing = []
            quality.update(expected=3, **quality_more)
        else:
            cap = int(self.base_limits["offcard"]["findings_max"])
            pages = int(self.offcard_paged) if (body.get("extra") or {}).get("must_full") else 0
            n = min(int(self.offcard_findings), cap * max(1, pages))
            rows = [{"t": "f", "l": own[:1], "dir": "risk",
                     "title": f"카드 밖 위험 {i}" if self.offcard_title is None else self.offcard_title, "mech": "free",
                     "mech_free": "계면 박리", "path": "변경 줄의 계면", "src": self.offcard_src, "q": self.offcard_quote,
                     "sev": "중대", "conf": "medium",
                     "check_kind": "test", "check": "고온 고습 시험으로 박리를 본다",
                     "refs": [lines[a]["ref"] for a in own[:1]], "basis": "경험칙", "from_attempt": 1,
                     "checks": {"refs": "ok" if own else "missing", "src": self.offcard_src,
                                "quote": "ok" if self.offcard_src == "exp" else _offcard_quote(cards, self.offcard_src,
                                                                                               self.offcard_quote),
                                "quote_sid": "", "coerced": []}} for i in range(1, n + 1)]
            more = "yes" if n >= cap * max(1, pages) else "no"
            rows += [{"t": "m", "seen": list(self.seen), "from_attempt": 1, "checks": {"coerced": []}},
                     {"t": "more", "more": more, "from_attempt": 1, "checks": {"coerced": []}}]
            if self.handoff_to and self.handoff_unit is None and self.handoff_from is None:
                rows.append({"t": "h", "to": self.handoff_to, "why": "카드 밖 호출이 다른 영역의 몫으로 본 줄", "l": own[:1],
                             "from_attempt": 1, "checks": {"coerced": []}})
            handed = self.offcard_handoffs.get((str((body.get("expert") or {}).get("key") or ""),
                                                str((body.get("unit") or {}).get("unit_id") or "")))
            if handed:
                rows.append({"t": "h", "to": handed, "why": "카드 밖 호출이 다른 영역의 몫으로 본 줄", "l": own[:1],
                             "from_attempt": 1, "checks": {"coerced": []}})
            if self.need:
                rows.append({"t": "need", "what": self.need, "from_attempt": 1, "checks": {"coerced": []}})
            missing = []
            quality.update(expected=3, ok=n, maybe_more=more == "yes")
        prompt_rev = self.base_limits["prompt_rev"][kind]
        meta = {"model": self.base_limits.get("model"), "ctx_tokens": self.base_limits["ctx_tokens"],
                "ctx_source": self.ctx_source, "prompt_rev": prompt_rev, "norm_rev": self.base_limits["norm_rev"],
                "limits_rev": self.limits_rev, "limits_rev_kind": self.kind_rev(kind),
                "input_sha": hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                "prompt_chars": len(json.dumps(body, ensure_ascii=False)),
                "usage": {"llm_calls": 1, "tokens_in": 1000, "tokens_out": 100,
                          "per_attempt": [{"n": 1, "tokens_in": 1000, "tokens_out": 100}]},
                "finish_reason": ("length" if (self.truncated or cut == "length") and kind == "verdict" else "stop"),
                "llm_ms": [0],
                "soft_over": False, "basis": "noinput" if kind == "noinput" else "cards" if (order or digest) else "role_only",
                "bg_dropped": (sum(1 for a in order if a in self.title_only) if kind in ("offcard", "noinput") else 0),
                "clipped": copy.deepcopy(self.clipped),
                "order_effective": not (kind == "verdict" and variant == "rev" and len(order) < 2),
                "aliases": {"cards": {a: cards[a]["record_id"] for a in order
                                      if not (kind in ("offcard", "noinput") and a in self.title_only)},
                            "lines": {a: x["ref"] for a, x in lines.items()}, "units": units}}
        if kind == "offcard" and pages:
            meta["paged"] = {"n": pages, "pages": [], "must_full": len((body.get("extra") or {}).get("must_full") or [])}
        if cut == "unknown":
            quality["truncated"] = None
            meta["finish_reason"] = None
        if cut == "repaired":
            quality.update(truncated=True, tail_broken=True, attempts=2, repaired=True)
            meta["usage"] = {"llm_calls": 2, "tokens_in": 2000, "tokens_out": 200,
                             "per_attempt": [{"n": 1, "tokens_in": 1000, "tokens_out": 100},
                                             {"n": 2, "tokens_in": 1000, "tokens_out": 100}]}
            meta["llm_ms"] = [0, 0]
        if cut == "length" and kind in ("offcard", "noinput"):
            rows = [r for r in rows if r["t"] != "more"]
            missing = ["more"]
            quality.update(truncated=True, tail_broken=True, maybe_more=None)
            meta["finish_reason"] = "length"
        # 엔진 RB3-1 — 걸린 줄은 밀려나지 않고, 부딪친 줄(checks.dup_conflict)과 보충이 갈아 낀 줄(flipped_from)을 센다(늘 실린다).
        quality.update(dup_conflict=sum(1 for r in rows if (r.get("checks") or {}).get("dup_conflict")),
                       flipped=sum(1 for r in rows if r.get("flipped_from")))
        if self.queued_ms is not None:
            meta["queued_ms"] = int(self.queued_ms)
        if self.inject and (self.inject_kinds is None or kind in self.inject_kinds):
            for row in rows:
                for field in INJECT_FIELDS:
                    if isinstance(row.get(field), str) and row[field]:
                        row[field] = f"{row[field]} {self.inject}"
        search = (body.get("extra") or {}).get("search")
        if kind == "offcard" and isinstance(search, Mapping) and self.search_states:
            with self._lock:
                state = self.search_states.pop(0) if len(self.search_states) > 1 else self.search_states[0]
            used = (copy.deepcopy(load("result_offcard_search_ok.json")["meta"]["search"]["used"]) if state == "ok" else [])
            meta["search"] = {"state": state, "queries": list(search.get("queries") or ()), "hits_n": len(used),
                              "scope_n": 0 if state == "empty_scope" else None if state == "failed" else 2734, "used": used,
                              "note": "검색 시간 초과(가짜)" if state == "failed" else "", "req_cut": 0}
            meta["basis"] = "search_only" if used else "role_only"
            if used:                                       # 실은 발췌의 별칭 표(엔진은 발췌가 있을 때만 docs 를 싣는다)
                meta["aliases"]["docs"] = {u["alias"]: u["record_id"] for u in used}
                first = next((r for r in rows if r["t"] == "f"), None)
                if first is not None:                      # 발췌를 댄 카드 밖 줄 하나(src D01 · record_id · section_id)
                    doc = {**copy.deepcopy(first), "title": "문서 근거 위험", "src": "D01", "q": "", "basis": "긴 문서",
                           "record_id": used[0]["record_id"], "section_id": used[0]["section_id"]}
                    doc["checks"].update(src="ok", quote="ok", quote_sid=used[0]["section_id"])
                    rows.insert(rows.index(first) + 1, doc)
        if body.get("llm") == "external" and self.external_meta_llm is not None:
            # 외부 응답자 답의 meta(엔진 계약 예제 result_verdict_ok — model · ctx_source external, usage null, 그 길의 판, llm).
            # external_meta_llm 이 None 이면 이 박스의 LLM 이 낸 답의 모양 그대로다(llm 없음 · 모델 이름 — 어긋남의 모양)
            meta.update(model="external", ctx_tokens=self.external_limits["ctx_tokens"], ctx_source="external",
                        limits_rev=str(self.external_limits["limits_rev"]),
                        limits_rev_kind=self.kind_rev(kind, external=True), usage=None, llm=self.external_meta_llm)
        return {"kind": kind, "variant": variant, "rows": rows, "missing": missing, "extras": extras,
                "quality": quality, "meta": meta}

    def _verdict_row(self, alias: str, card: Mapping[str, Any], own: Sequence[str],
                     lines: Mapping[str, Mapping[str, Any]], *, variant: str | None = None) -> dict:
        record_id = str(card.get("record_id"))
        applies, judgement = self.verdicts.get(record_id, ("yes", "OK"))
        if variant == "rev" and record_id in self.rev_verdicts:
            applies, judgement = self.rev_verdicts[record_id]
        if variant == "solo" and record_id in self.solo_verdicts:
            applies, judgement = self.solo_verdicts[record_id]
        quote, sid = quote_of(card)
        status = "ok" if quote else "empty"
        if alias in self.invented_quote or alias in self.lying_quote:
            quote, sid = INVENTED_QUOTE, ""
            status = "not_found"
        if alias in self.long_quote:
            quote, sid, status = LONG_QUOTE, "", "not_found"
        if alias in self.lying_quote:
            status, sid = "ok", "1"
        if alias in self.no_quote:
            quote, sid, status = "", "", "empty"
        flagged = judgement in ("WARNING", "FAIL")
        cited = list(own[:1]) if applies != "no" and alias not in self.no_refs else []
        return {"t": "v", "l": cited, "k": alias, "applies": applies, "judgement": judgement, "cq": quote, "why": WHY,
                "need": NEED if applies == "unknown" or judgement == "undetermined" else "",
                "sev": "중대" if flagged else "", "path": "변경 줄 → 카드 조건" if flagged else "",
                "check_kind": "test" if flagged else "", "check": "시험으로 확인한다" if flagged else "",
                "refs": [lines[a]["ref"] for a in cited], "record_id": str(card.get("record_id") or ""),
                "card_id": str(card.get("card_id") or ""), "from_attempt": 1,
                "checks": {"quote": status, "quote_sid": sid, "refs": "ok" if cited or applies != "yes" else "missing",
                           "nums_unsourced": [], "need": "ok", "coerced": []}}

    def _noinput_rows(self, body: Mapping[str, Any], cards: Mapping[str, Mapping[str, Any]], order: Sequence[str],
                      own: Sequence[str], lines: Mapping[str, Mapping[str, Any]]) -> tuple[list[dict], dict]:
        """입력 결손 호출의 q1·q2·more 줄과 quality 의 ok·dropped_over_cap·maybe_more — 엔진 계약 2(result_noinput_* 의 모양)."""
        uid = str((body.get("unit") or {}).get("unit_id") or "")
        extra = body.get("extra") or {}
        base = 0 if self.noinput_same_titles else len(extra.get("known") or ())
        codes = [str(m.get("code")) for m in extra.get("mechanisms") or () if isinstance(m, Mapping)]
        q1: list[dict] = []
        script = self.noinput_script.get(uid)
        spec: list[dict] = []
        if script:
            with self._lock:
                spec = script.pop(0) if len(script) > 1 else script[0]
        context = [a for a, x in lines.items() if x["part"] == "context"][:1]
        for i, impact in enumerate([s["impact"] for s in spec] if spec else self.noinput_q1.get(uid, ["yes", "yes"])):
            alias = order[i % len(order)] if order and impact != "no" else ""
            card = cards.get(alias) if alias else None
            quote, sid = quote_of(card) if card is not None else ("", "")
            cited = list(own[:1]) if impact != "no" else []
            if spec and spec[i].get("ctx"):
                cited = list(context)
            mech = (codes[0] if codes else "") if impact == "yes" else ""
            row = {"t": "q1", "l": cited, "impact": impact, "title": f"보드 근접 계면 간극 축소 {base + i + 1}", "mech": mech,
                   "mech_free": "", "path": "보드 고정점 → 근접 계면" if impact == "yes" else "", "k": alias, "cq": quote,
                   "sev": "중대" if impact == "yes" else "", "why": "변경 줄의 간극 축소가 카드의 적용 조건과 겹친다",
                   "refs": [lines[a]["ref"] for a in cited]}
            if card is not None:
                row["record_id"] = str(card.get("record_id") or "")
            row.update(from_attempt=1, checks={
                "refs": "ok" if cited or impact != "yes" else "missing", "quote": "ok", "quote_sid": sid,
                "nums_unsourced": [], "coerced": [],
                "mech": "no_list" if not codes else "missing" if impact == "yes" and not mech else "ok", "why": "ok"})
            if spec:
                row.update({k: v for k, v in spec[i].items()
                            if k in ("title", "path", "flipped_from", "contested_by", "k", "cq", "sev", "why")})
            if alias and alias in self.contested:
                row["contested_by"] = copy.deepcopy(self.contested[alias])
                row["checks"]["dup_conflict"] = True
            q1.append(row)
        cap = int(self.base_limits["noinput"]["items_max"])
        dropped = max(0, len(q1) - cap)
        q1 = q1[:cap]
        q2: list[dict] = []
        items = self.noinput_q2.get(uid, ["보드 고정점 주변 부품 배치", "근접 계면의 네트 경로"])
        for i, entry in enumerate(items):
            # 항목 하나는 글(필요한 자료는 기본값) 또는 (항목, 필요한 자료) 쌍이다
            item, needs = entry if isinstance(entry, tuple) else (entry, "ECAD 배치·스택업" if entry else "")
            alias = order[0] if order and i == 0 and item else ""
            card = cards.get(alias) if alias else None
            cited = list(context) if uid in self.noinput_q2_ctx else list(own[:1])
            row = {"t": "q2", "l": cited, "item": item, "needs": needs, "k": alias,
                   "why": "바뀐 보스 위치와 부품 간극을 대조해야 한다" if item else "결측 입력이 와도 이 단위에서 볼 것이 없다",
                   "refs": [lines[a]["ref"] for a in cited]}
            if card is not None:
                row["record_id"] = str(card.get("record_id") or "")
            row.update(from_attempt=1, checks={"refs": "ok", "why": "ok", "coerced": []})
            q2.append(row)
        with self._lock:
            left = self.noinput_more.get(uid, 0)
            if left:
                self.noinput_more[uid] = left - 1
        more = "yes" if left else "no"
        rows = q1 + q2 + [{"t": "more", "more": more, "from_attempt": 1, "checks": {"coerced": []}}]
        # quality.ok 는 q1·q2 둘 다 센다(엔진 RB3 — 짧은 까닭의 q1 no · 빈 항목 q2 는 checks.why short 로 다시 묻는다)
        return rows, {"ok": len(q1) + len(q2), "dropped_over_cap": dropped, "maybe_more": len(q1) >= cap or more == "yes"}

    def _mech(self, row: dict, body: Mapping[str, Any], variant: str | None) -> dict:
        """v 줄의 mech·mech_free 와 checks.mech — 엔진 `_check_mech` 그대로(cr-verdict-2). 대본(mechs·solo_mechs)이 있으면 그 값을
        싣는다 — 열쇠는 (전문가, record_id) 가 먼저, 없으면 record_id. 요청에 메커니즘 목록이 없으면 칸을 비우고 no_list, 목록 밖
        코드는 free 로 고치고 원래 값을 mech_free 에, 걸린 줄(WARNING·FAIL)인데 비면 missing, 그 밖은 ok·free 다."""
        agent, record_id = str((body.get("expert") or {}).get("key") or ""), str(row.get("record_id") or "")
        mech = self.solo_mechs.get((agent, record_id), self.solo_mechs.get(record_id)) if variant == "solo" else None
        mech = mech or self.mechs.get((agent, record_id), self.mechs.get(record_id))
        row["mech"], row["mech_free"] = mech if mech is not None else ("", "")
        codes = {str(m.get("code")) for m in ((body.get("extra") or {}).get("mechanisms") or ()) if isinstance(m, Mapping)}
        if not codes:
            if row["mech"] and row["mech"] != "free":
                row["mech_free"] = row["mech_free"] or row["mech"]
            row["mech"] = ""
            row["checks"]["mech"] = "no_list"
            return row
        if row["mech"] and row["mech"] != "free" and row["mech"] not in codes:
            row["checks"]["coerced"].append(f"mech:{row['mech']}")
            row["mech_free"] = row["mech_free"] or row["mech"]
            row["mech"] = "free"
        if row["judgement"] in ("WARNING", "FAIL") and not row["mech"]:
            row["checks"]["mech"] = "missing"
        else:
            row["checks"]["mech"] = "free" if row["mech"] == "free" else "ok"
        return row
