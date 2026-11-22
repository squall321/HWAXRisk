<!-- 종합 보고서를 Report Archive 초안으로 내보내는 문 — 스위치 · 두 창구의 계약 · 원장 · 포털이 쓰는 차례 · 박스에서 켜는 법(사용자 결정 2026-11-21 · 11-22, 기본 꺼짐) -->
# 종합 보고서 → Report Archive 초안

카드 대조 대상(flow `cells`)의 종합 보고서 판(`rr_reports` — 앱 사본이 정본)을 누른 사람 이름의 RA 초안으로 내보낸다.

- 사용자 결정 2026-11-21 — 문만 짓고 기본은 끈다(포털 `docs/leftovers-1121/context-notes.md` L21-5 ③ — 10-31 A7 「M3 실주행 뒤」 를 다시 열었다).
- 사용자 결정 2026-11-22 — **RA 에 쓰는 것은 포털이다**(그 사람 명의 · 챗 `/보고서` 와 같은 길 — 같은 문서 L21-17 ④). **이 앱에 쓰기 토큰을 두지
  않는다.** 앱은 쪽 · 제목 · 태그를 내주고 원장만 적는다. 11-21 에 지었던 「앱이 그 사람의 등록 PAT 로 게이트웨이에 쓰는 길」 은 걷었다 — 그 PAT 는
  읽기 전용이라 게이트웨이가 쓰기를 늘 거절한다.

꼴은 재설계 설계서(포털 `docs/risk-review-redesign/reference/spec-wp4-issues-synthesis.md` 3.8.4 · 3.8.5)를 따른다. 결정 기록은 포털
`docs/risk-review-redesign/context-notes.md` D-59 · 이 리포 context-notes L21R-5 ~ L21R-7.

## 1. 스위치

| 손잡이 | 기본 | 뜻 |
|---|---|---|
| `HWAXRISK_RA_REPORT_DRAFT` | 끔 | 문을 연다(두 창구를 등록한다) |
| `HWAXRISK_RA_REPORT_TEMPLATE` | `deliberation` | RA 템플릿 id(박스가 RA 에 스스로 등록한 형식이면 `sys.<system>.<kind>`) |
| `HWAXRISK_RA_REPORT_TEMPLATE_VERSION` | `1` | 그 템플릿의 판 |

`$DATA_DIR/knobs.env` 에 적고 앱을 다시 띄운다(환경변수가 그보다 먼저다). `GET /api/meta/runtime` 의 `knobs` 에 값과 출처가 보인다.

- **스위치는 이것 하나다.** 포털에는 따로 스위치가 없다 — 꺼진 박스는 두 도구를 등록하지 않아 게이트웨이가 `unknown tool:` 로 답하고, 포털은
  그것을 「꺼져 있다」 는 글로 옮긴다.
- **꺼져 있으면** 종전과 같다 — MCP 도구 목록에 두 창구가 없다. 보고서 읽기 답에 `ra` 칸이 없다. (`/api/meta/runtime` 의 `knobs` 에 위 세 줄이
  더해지는 것만 다르다.)
- **켜도 저절로 보내지 않는다.** 동기 틱 · 종합 잡 · 판 조립 어디서도 부르지 않는다. 사람이 포털 화면에서 눌렀을 때만 포털이 두 창구를 부른다.
- **템플릿 id · 판의 정본은 이 앱의 위 두 손잡이다.** 재료에 실어 주고 포털은 그대로 쓴다. 포털 · 게이트웨이 · 에이전트 서버는 심의 형식을 박스
  파일(`HWAXPortal/infra/ra-formats.local.json` — 없으면 `deliberation` 1)에서 고르는데, 이 앱은 SIF 안에서 돌아 그 파일을 읽지 못한다 — **박스가
  그 파일로 형식을 바꿨으면 `knobs.env` 의 두 값을 같은 것으로 적는다.**

## 2. 두 창구(MCP — 켠 박스에서만 등록)

| 도구 | 무엇 | 문 |
|---|---|---|
| `risk_report_ra_material(target_key, version?)` | 재료를 내주고 「보내는 중」 을 잡는다 | 그 과제의 편집자 이상 · 게이트웨이 위임으로 확인된 사람 |
| `risk_report_ra_record(target_key, report_uid, report_id?, url?, pages_sent?, error_reason?, error_text?, outcome_unknown?)` | RA 에 쓴 결과를 원장에 적는다 | 같은 문 + 재료를 받아 간 그 사람만 |

두 창구는 **RA 도 게이트웨이도 부르지 않는다** — 원장(`rr_reports.ra_*`)만 읽고 쓴다. 쓰기 문(`_editable_target`)이 스위치보다 먼저다(남은 없는
대상과 같은 `E404`, 보기는 `role_insufficient`). REST 로는 두지 않았다 — 3절.

**내주기의 답.**

```json
{"target_key": "snap:…", "report_uid": "rp-…", "version": 3, "already": false,
 "title": "심의 — [리스크심사 <과제코드> snap:…] 종합 보고서 v3 [C2 · 잔여 1]",
 "tags": ["리스크심사", "종합보고서", "hwax:target:snap:…"],
 "template": {"id": "deliberation", "version": 1},
 "pages": [{"background": ["…"], "results": ["…"], "recommendation": ["…"], "minutes": ["…"]}, {"results": ["…"]}],
 "pages_total": 19,
 "ra": {"state": "sending", "report_id": null, "url": null, "pages_sent": null, "pages_total": 19,
        "template": "deliberation@1", "by": "someone@example.com", "at": 1795300000, "error": null}}
```

- `already: true` 면 이미 다 실린 판이다 — 재료가 없고 `ra`(초안 번호 · 만든 사람)만 온다. 아무것도 잡지 않는다. **한 판에 초안 하나다.**
- `ra.report_id` 가 null 이면 1쪽으로 초안을 만들 차례고, 있으면 그 초안의 `ra.pages_sent` 다음 쪽부터 붙일 차례다.
- `orphan_possible: true`(있을 때만) — 낡은 「보내는 중」 을 다시 잡았는데 초안 번호가 없다. 앞 시도가 RA 에 초안을 남겼을 수 있다.
- `version` 을 주면 지금 판과 같을 때만 내준다(다르면 `report_version_moved` — 본 것과 다른 판을 보내지 않는다).
- **답이 크다**(보고서 전체 쪽) — 다른 도구의 MCP 결과 상한(2만 5천 자)을 지키지 않는다. 포털의 창구이고 Claude 에서 손으로 부르는 도구가 아니다.

**적기** — 사실만 준다. 상태는 앱이 정한다(4절). 답은 `{target_key, report_uid, version, created, ra}`.

| 주는 것 | 뜻 |
|---|---|
| `report_id` | RA 가 준 초안 번호 — 만든 직후 먼저 적는다. 이미 적힌 번호와 다르면 `ra_report_id_conflict` |
| `url` | RA 가 준 주소 — 꼴(`/w/<공간>/reports/<번호>`)이 맞고 그 번호일 때만 적힌다 |
| `pages_sent` | RA 에 실린 쪽 수 — 줄지 않고 `pages_total` 을 넘지 않는다. 초안 번호 없이는 적지 못한다 |
| `error_reason` · `error_text` | 멈춘 까닭(낱말 40자 · 글 300자) |
| `outcome_unknown` | 초안을 만드는 호출의 결과를 모른다 — 참이면 번호가 없어도 「보내는 중」 으로 남긴다 |

**거절**(앱이 MCP 로 눕히는 봉투 `{error, message, detail?}`).

| error | 뜻 |
|---|---|
| `delegation_required` | 위임으로 확인된 사람이 아니다(게이트웨이가 이 앱에 사람별 위임으로 붙어 있지 않다) |
| `E404` · `role_insufficient` | 없는 대상(또는 구성원이 아니다) · 보기 권한 |
| `ra_report_off` | 문이 꺼져 있다(도구가 등록된 뒤 설정만 바뀐 드문 경우 — 보통은 도구 자체가 없다) |
| `report_absent` · `report_version_moved` | 종합 보고서 판이 없다 · 준 `version` 이 지금 판이 아니다 |
| `ra_report_withheld` | 비공개 과제 — RA 에 올리지 않는다(지금 관례) |
| `project_purged` · `ra_report_empty` | 폐기된 과제 · 쪽이 비워진 판 |
| `ra_report_in_progress` | 그 판을 지금 보내는 중이다(`detail.by`) |
| `ra_report_other_author` | 다른 사람이 만들다 멈춘 초안이다 — 그 사람만 잇는다(`detail.by`) |
| `ra_report_not_claimed` · `ra_report_id_conflict` · `E100` | (적기) 재료를 받아 간 사람이 아니다 · 적힌 번호와 다르다 · 값이 틀렸다 |

## 3. 누가 부르나 — 포털, 그 사람 신원으로

포털 창구 `POST /agent/risk-report/ra-draft {target_key, version?}`(포털 `backend/app/agent/risk_report.py`)가 사람이 누른 호출에서 부른다(세션 +
CSRF — PAT 로는 못 부른다 · `plat:risk` + `plat:reportarchive`).

1. 그 사람의 RA 연결(포털 위임 또는 「외부 연결」 에 등록한 RA 토큰)을 먼저 본다. 없으면 까닭을 주고 끝이다 — 이 앱을 부르지 않는다. **서비스
   계정 · 박스 토큰으로 내려가는 길은 없다.**
2. `risk_report_ra_material` 을 게이트웨이를 거쳐 그 사람의 PAT 로 부른다 — 게이트웨이의 사람별 위임이 이 앱에 그 사람 신원을 싣는다.
3. RA 에 쓴다 — 1쪽을 `dry_run` 으로 물어 경고가 있으면 만들지 않는다(RA 는 형식이 맞지 않는 블록을 경고만 내고 조용히 버린다) → 초안을 만든다
   (`POST /api/reports/ai-draft`) → **번호를 먼저 적는다**(`risk_report_ra_record`) → 2쪽부터 차례로 붙인다(`PATCH /api/reports/{id}/ai-draft` 의
   `page` — 쪽마다 진행을 적는다) → 다 실렸다고 적는다.
4. 멈추면 사실을 적는다(4절).

RA 에 싣는 것은 재료의 제목 · 태그 · 템플릿 · 쪽뿐이다. 게시(`publish_report`) · 게시판(`boards`) · 객체(`entity_ids`) · 태그 달기 도구는 부르지도
싣지도 않는다 — RA 에서 사람이 한다.

**왜 REST 가 아니라 게이트웨이 MCP 인가.** 이 앱의 신원 길은 `X-Heax-Sso-Assertion`(게이트웨이 위임 — `X-Hwax-Delegate-Email` 로 발급된 단언)과
허브 `/api/v1/auth/me` 재질의 둘이다. 포털이 허브 Caddy 를 거쳐 짧은 포털 PAT 로 REST 를 부르는 길(발표자료 WDA 의 길)은 이 앱에서 사람으로 풀리지
않는다 — 허브 `/auth/me` 가 포털 PAT 를 받지 않고, 이 앱은 Caddy 가 실은 `X-Heax-User-Email` 을 믿지 않는다. 편집자 판정이 서는 기존 길은 게이트웨이
위임이다(포털의 과제 인사이트가 `risk_find_projects_by_subject` 를 부르는 길과 같다). 새 신뢰 길을 만들지 않았다.

## 4. 원장과 끊김

원장은 `rr_reports.ra_*`(스키마 v9) 아홉 칸이다 — `ra_state` · `ra_report_id` · `ra_url` · `ra_pages_sent` · `ra_pages_total` · `ra_template` ·
`ra_by` · `ra_at` · `ra_error`. 이 박스의 RA · 보낸 사람의 개인 공간의 번호라 반출 · 들여오기에 싣지 않는다(들여오기 답 `ra_drafts_dropped`).
문이 켜진 박스에서는 보고서 읽기(`GET /api/targets/{key}/report` · `risk_get_report`)의 머리에 같은 꼴의 `ra` 칸이 선다(보낸 적 없으면 null).

| `ra_state` | 뜻 | 재료를 다시 청하면 |
|---|---|---|
| null | 보낸 적 없다(직전 시도가 확실히 거절됐으면 `ra_error` 에 까닭) | 내주고 잡는다 |
| `sending` | 보내는 중 — 또는 초안을 만드는 호출의 결과를 모른다 | `ra_report_in_progress`. 15분(`CLAIM_STALE_S`)이 지나면 다시 잡는다 — 번호가 없으면 `orphan_possible` |
| `partial` | 초안은 섰고 쪽이 남았다(멈춘 까닭이 `ra_error`) | 만든 사람이면 내주고 잡는다(다음 쪽부터). 다른 사람은 `ra_report_other_author` |
| `sent` | 다 실었다 | `already: true` |

적기가 정하는 상태.

| 적힌 사실 | 상태 |
|---|---|
| 까닭 없음 · 초안 번호 있음 · `pages_sent == pages_total` | `sent` |
| 까닭 없음 · 그 밖 | `sending` 그대로(`ra_at` 을 새로 찍는다 — 도는 보내기가 낡았다고 읽히지 않는다) |
| 까닭 있음 · 초안 번호 있음 | `partial` |
| 까닭 있음 · 초안 번호 없음 · `outcome_unknown` 아님 | null — 곧바로 다시 받을 수 있다 |
| 까닭 있음 · 초안 번호 없음 · `outcome_unknown` | `sending` 그대로 — 곧바로 다시 만들면 초안이 둘이 된다 |

- 초안을 만드는 호출이 불통 · 시간 초과 · 5xx 로 끝나거나 답에서 번호를 읽지 못하면 **초안이 생겼는지 알 수 없다.** 15분 뒤 다시 잡을 때
  `orphan_possible` 로 알린다(그 사람의 RA 내 공간에 같은 제목의 초안이 둘이면 하나를 지운다). 설계서도 이 틈은 메우지 못한다고 적었다.
- 쪽을 붙이는 호출은 다시 보내도 같은 결과다(RA 는 있는 쪽이면 준 블록만 덮는다).
- 초안을 만들었는데 번호를 적지 못하면(게이트웨이 불통) 포털은 더 붙이지 않고 번호를 화면에 돌려준다 — 원장은 「보내는 중」 으로 남고 15분 뒤
  다시 잡힌다(`orphan_possible`).
- RA 에서 초안을 지우면 그 판은 이어 보내지 못한다(포털 `ra_draft_gone`) — 새 판을 만들면 새 초안으로 간다. **판마다 새 초안이다**(설계서 3.8.5 6).
- 재료만 받고 적지 않으면 그 판이 15분 동안 「보내는 중」 으로 잡힌다 — `error_reason` 을 적으면 곧바로 풀린다.
- 감사 — RA 에 실린 쪽이 늘었을 때만 `rr_audit` 한 줄(`report.ra_draft` · 자리는 대상 · `after` 에 초안 번호 · 실린 쪽 수 · 상태). 화면 이력 탭의
  이름표는 화면 세션에 청했다.
- 과제를 폐기해도 RA 초안은 만든 사람의 개인 공간에 남는다 — 폐기 보고서의 `remaining` 에 `ra_report_drafts`(번호 · 만든 사람)를 적는다.
  과제를 비공개로 되돌려도 마찬가지다(앱은 초안을 지우지 못한다).

## 5. 무엇이 나가나

- **블록** — RA `deliberation` 템플릿의 넷(`background` · `results` · `recommendation` · `minutes`)에 글 목록. 항목은 1,900자에서 나눈다
  (RA 는 항목 하나가 2,000자를 넘으면 보고서 전체를 거절한다 — 줄 경계를 먼저 지키고 한 줄이 넘으면 그 줄만 자른다). 블록 하나에 한 쪽
  180개까지 — 넘치면 다음 쪽으로 넘긴다. 빈 블록과 빈 글은 싣지 않는다. 버리는 글은 없다.
- **제목** — `심의 — [리스크심사 <과제코드> <target_key>] 종합 보고서 v<n> [<완결 표기>]`. 앞의 두 머리는 6절(D-18) 때문이다. 포털은 그대로 쓴다.
- **태그** — `리스크심사` · `종합보고서` · `hwax:target:<target_key>`(자유 태그). 판정은 태그로 싣지 않는다.
- **게이트웨이의 가림** — 재료가 게이트웨이를 지나며 메일 · 사내 계정 꼴 · 사설 IP 가 가려진다(`[가림:메일]` …). RA 초안에도 그 글로 실린다(그
  사람이 MCP 로 같은 보고서를 읽을 때와 같은 글). 가리지 않으려면 게이트웨이 가림 면제(`_PII_MASK_EXEMPT`)에 두 도구를 넣는다 — 게이트웨이 세션 ·
  사용자 결정이다.

## 6. D-18 — 리스크 심사 좌석에게 닿지 않게

종합 보고서는 같은 과제의 판정을 통째로 싣는다. RA 초안이 되면 그것을 만든 사람의 자격으로 도는 리스크 심사 좌석이 RA 보고서 검색으로
읽을 수 있다. 엔진(`HWAXAgentServer deliberation._risk_hide_prior_panels`)은 좌석의 `search_reports` 결과를 **제목으로** 거른다 — 질문에서
과제 코드를 읽었으면 제목에 `[리스크심사 <과제코드> ` 가 있는 것, 읽지 못했으면 제목이 `심의 — ` 로 시작하는 것을 뺀다. 그래서 초안 제목이
두 머리를 다 싣는다(`report_ra.ra_title`). `tests/test_parity.py` 가 엔진 소스의 실제 상수 · 정규식으로 본다.

- 두 도구의 이름은 `risk_` 로 시작한다 — 엔진은 리스크 앱 도구를 변경 · 스냅샷 둘만 열고 나머지를 이름으로 닫는다(`_risk_designated_refusal`).
  게이트웨이의 응답 캐시(이름 접두 `report_` · `get_` … 300초)에도 걸리지 않는다 — 재료가 캐시에 담기면 다시 누른 호출이 옛 원장을 받아 초안을 또
  만든다(포털 `tests/test_risk_report.py` 의 계약 시험이 게이트웨이의 접두 목록과 견준다). **이름을 바꿀 때 둘을 본다.**
- 객체(`entity_ids`)를 달지 않는다 — 객체 프로필의 보고서 목록으로 새 길이 생기지 않게.
- **엔진 쪽에서 확인할 것(이 리포에서 고치지 않았다)** — 좌석의 RA 온톨로지 읽기(`get_object` · `get_subgraph` · `search_objects`)는 리스크
  판정 객체(`risk_finding`)만 거른다. RA 는 저장할 때 본문에 정식 이름이 그대로 있는 객체를 저절로 태깅하고, `get_object` 는 그 객체를 근거로
  하는 보고서 목록(`reports`)과 `type='report'` 프로필을 준다. 제목 · 관계까지이고 본문은 아니라고 RA 소스에서 읽었지만 실호출로는 확인하지
  못했다. 엔진이 패널마다 남기는 심의 초안도 같은 처지다(새로 생긴 길이 아니다).

## 7. 알고 둘 것

- 두 창구가 MCP 도구라 **켠 박스에서는 개인 Claude · 웹 챗의 도구 목록에도 뜬다**(쓰기 도구 — 설명에 「포털의 창구 · 손으로 부르지 않는다」 를
  적었다). 그 사람이 재료를 받아 자기 RA 도구로 초안을 만들고 적는 것 자체는 막지 않는다(같은 사람 · 같은 RA 연결이다). 포털 화면으로만 열려면
  게이트웨이에서 이 두 도구를 개인 토큰의 시야에서 숨기는 일이 더 든다 — 게이트웨이 세션 몫이다.
- 초안은 **만든 사람의 RA 개인 공간**에 있다 — 다른 편집자는 `ra.by` 를 보고 그 사람에게 청한다(원장의 번호로는 열리지 않을 수 있다).

## 8. cae00 에서 켜기(사람 몫)

받는 차례는 이 앱(SIF) 먼저 · 포털 다음이다.

1. RA 템플릿 — 쓸 템플릿 id · 판이 그 박스 RA 에 있고 보내는 사람 계정에 보이는지 본다(`deliberation` 1 이 RA DB 에 있는지는 확인하지
   못했다 — 포털 받은 편지함의 물음). 박스가 `infra/ra-formats.local.json` 으로 심의 형식을 바꿨으면 같은 값을 아래 3 에 적는다.
2. 게이트웨이가 이 앱에 사람별 위임으로 붙어 있는지 본다(`heax_registry.per_user_sso.hwax_risk` — 포털 `docs/risk-credentials`). 아니면 두 창구가
   `delegation_required` 로 답한다.
3. `$DATA_DIR/knobs.env` 에 `HWAXRISK_RA_REPORT_DRAFT=1`(+ 템플릿 둘)을 적고 앱을 다시 띄운다. `GET /api/meta/runtime` 으로 확인한다.
4. 게이트웨이 `tools/list` 에 `risk_report_ra_material` · `risk_report_ra_record` 가 뜨는지 본다(소스가 아니라 목록으로 — 낡은 목록이면 포털이
   「꺼져 있다」 고 답한다).
5. 조직 공개 과제의 대상 하나에서 누른다(화면이 서기 전에는 포털에 로그인한 브라우저에서 `POST /agent/risk-report/ra-draft` 를 CSRF 머리와 함께).
   RA 의 내 공간에 초안이 섰는지, 쪽 수 · 블록이 온전한지, 제목이 `심의 — [리스크심사 …` 로 시작하는지 본다. 다시 눌러 `already: true` 와 같은
   번호가 오는지 본다.
6. HE팀 리스크 운영자 정의의 `confirm` · `writes` 에 두 도구를 넣을지는 포털 세션 몫이다(쓰기 도구다 — 읽기 목록에 넣지 않는다).
