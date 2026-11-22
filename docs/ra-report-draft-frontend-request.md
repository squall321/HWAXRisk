<!-- 종합 보고서 → RA 초안 화면 요청서 — 화면은 포털 창구를 부른다(이 앱의 REST 가 아니다). 응답 칸과 화면이 보일 것(화면 세션 몫, 백엔드는 화면을 짓지 않았다) -->
# 화면 요청 — 종합 보고서를 Report Archive 초안으로

백엔드 가지 `wt1121/risk`(이 앱) · `wt1121/riskra`(포털)가 낸 것이다. 화면은 짓지 않았다(CLAUDE.md — `frontend/` 는 화면 세션 몫). 설계 · 계약은
[ra-report-draft.md](ra-report-draft.md). **이 문은 박스에서 기본 꺼짐이다** — 꺼진 박스에서는 아래 어느 것도 보이지 않아야 한다.

**바뀐 것(사용자 결정 2026-11-22).** RA 에 쓰는 것은 포털이다. 화면은 이 앱의 REST 가 아니라 **포털 창구**를 부른다. 11-21 판 요청서의
`POST /api/targets/{key}/report/ra-draft` 는 없어졌다(`ra_pat_absent` · `ra_pat_read_only` · `ra_send_failed` 도 없다).

## 청할 것

1. **보일지 말지** — 종합 보고서 화면이 `GET /api/targets/{key}/report` 답에 `ra` 칸이 **있는지**로 정한다(값이 null 이어도 칸이 있으면 문이
   켜진 박스다. 꺼진 박스의 답에는 칸 자체가 없다). `GET /api/meta/runtime` 은 관리자만 읽으므로 그것으로 가르지 않는다.
2. **단추 「RA 초안으로 보내기」** — 편집자 이상에게만. 누르면 **포털**의 `POST /agent/risk-report/ra-draft` 본문 `{target_key, version}`(화면이 보고
   있는 판의 `version`).
   - 포털과 같은 출처다(허브 앱은 포털 주소 아래 `/apps/hwax_risk/` 로 뜬다) — 절대 경로 `/agent/risk-report/ra-draft` 로 부른다. 포털 세션 쿠키가
     함께 간다.
   - **CSRF** — 쿠키 `hwax_csrf`(JS 가 읽을 수 있다 · 경로 `/`)의 값을 머리 `X-CSRF-Token` 에 싣는다. 없으면 403 이다.
   - **세션 만료** — 401 이면 포털 `POST /auth/refresh`(같은 `X-CSRF-Token`)를 한 번 부른 뒤 다시 보낸다(포털 화면의 `apiFetch` 와 같은 규칙).
     그래도 401 이면 「포털에 다시 로그인」 을 안내한다.
   - 쪽이 많으면 수십 초가 걸린다 — 도는 동안 단추를 잠그고 진행 표시를 둔다. 도는 동안 `GET /api/targets/{key}/report` 의 `ra.pages_sent` /
     `ra.pages_total` 을 몇 초마다 읽어 「7/19쪽」 처럼 보일 수 있다(포털이 쪽마다 원장에 진행을 적는다). 창을 닫아도 보내기는 끝까지 간다 — 다시
     열면 `ra` 로 상태를 본다.
3. **포털의 답**.
   - 성공(200) — `{ok: true, state: "sent", already, created, report_id, url, pages_sent, pages_total, warnings[], orphan_possible}`.
     `already: true` 면 이미 보낸 판이다(다시 만들지 않았다). `url` 은 RA 가 준 경로다(`/w/<공간>/reports/<번호>` — RA 오리진을 붙여 연다. 꼴이
     맞지 않으면 null 이다 — 그때는 번호만 보인다).
   - 실패 — `{ok: false, error, detail, …}` 와 맞는 HTTP 상태. `detail` 은 포털이 정한 글이라 그대로 보여도 된다. `report_id` · `pages_sent` ·
     `pages_total` 이 함께 오면(붙이다 멈춤) 「#<번호> 에 <n>/<m>쪽까지 실림 — 다시 누르면 이어 보낸다」 를 보인다.

     | error | HTTP | 화면 |
     |---|---|---|
     | `risk_ra_draft_off` | 409 | 꺼진 박스 — 단추를 숨긴다(1 의 판정이 맞으면 오지 않는다) |
     | `no_ra_connection` | 400 · 502 | 「포털 › 개인 토큰 › 외부 연결에서 RA 토큰을 등록」 링크(`/tokens?tab=connect`) |
     | `not_editor` · `target_not_found` · `risk_forbidden` | 403 · 404 | 글만 |
     | `report_version_moved` | 409 | 보고서를 다시 읽는다 |
     | `ra_report_withheld` | 409 | 「비공개 과제는 RA 에 올리지 않는다 — 조직 공개로 바꾼 뒤」 |
     | `ra_report_in_progress` · `ra_report_other_author` | 409 | 글 + 4 의 상태 줄 |
     | `ra_template_mismatch` · `ra_template_not_found` | 409 | 글 + `warnings` · `template`(운영자가 고칠 일이다) |
     | `ra_outcome_unknown` | 502 | 글(「RA 의 내 공간을 확인 — 15분쯤 뒤 다시」) |
     | `ledger_unrecorded` | 502 | 글 + `report_id`(초안은 RA 에 있다) |
     | `ra_error` · `ra_unreachable` · `report_locked` · `ra_draft_gone` · `ra_rejected` · `ra_forbidden` · `ra_token_rejected` | 4xx · 502 | 글 |
     | 그 밖(`gateway_unreachable` · `risk_not_delegated` · `risk_refused` · `risk_bad_material` · `no_person_token`) | 502 | 글 |
4. **상태 줄** — 보고서 읽기 답의 `ra` 가 있으면(null 이 아니면) 보인다.
   - `state: sent` — 「RA 초안 #<report_id> · <by> 가 만듦 · <pages_sent>쪽」 과 RA 로 가는 링크. **초안은 `by` 의 RA 개인 공간에 있다** — 보는 사람이
     `by` 가 아니면 「<by> 의 개인 공간에 있어 열리지 않을 수 있다」 를 곁에 적는다.
   - `state: partial` — 「<pages_sent>/<pages_total>쪽까지 실림 — <by> 가 이어 보내야 한다」 와 `error`. 보는 사람이 `by` 면 단추가 「이어 보내기」.
   - `state: sending` — 「보내는 중 <pages_sent>/<pages_total>」(또는 결과를 모르는 시도 — `error` 가 있으면 그 글과 「15분 뒤 다시 보낼 수 있다」).
   - `state: null` 인데 `error` 가 있으면 직전 시도가 거절된 까닭이다.
5. **`orphan_possible`** — 포털의 답에 이 칸이 참이면 「앞 시도가 RA 에 초안을 남겼을 수 있다 — RA 의 내 공간에 같은 제목의 초안이 둘이면 하나를
   지운다」 를 한 번 보인다.
6. **이력 탭 이름표** — 감사 행위 `report.ra_draft` → 「종합 보고서를 RA 초안으로」(`after` 의 `ra_report_id` · `pages_sent`/`pages_total` ·
   `state`). 이름표가 서면 `backend/tests/test_audit_action_labels.py` 의 `LABEL_PENDING` 에서 그 줄을 뺀다.
7. **폐기 보고서** — `remaining` 에 `layer: ra_report_drafts` 줄이 오면(초안 번호 · 만든 사람) 다른 줄과 같이 보인다.

## 화면이 하지 않는 것

- 게시 · 태그 달기 단추를 두지 않는다 — RA 에서 사람이 한다.
- 자격을 화면이 넘기지 않는다 — 포털이 그 사람의 RA 연결을 스스로 쓴다. 토큰을 싣는 칸이 없다.
- 이 앱의 두 MCP 창구(`risk_report_ra_material` · `risk_report_ra_record`)를 화면이 부르지 않는다 — 포털의 창구다.
