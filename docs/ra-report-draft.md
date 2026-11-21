<!-- 종합 보고서를 Report Archive 초안으로 보내는 문 — 스위치 · 계약 · 원장 · 자격 · 박스에서 켜는 법(사용자 결정 2026-11-21, 기본 꺼짐) -->
# 종합 보고서 → Report Archive 초안

카드 대조 대상(flow `cells`)의 종합 보고서 판(`rr_reports` — 앱 사본이 정본)을 부른 사람 이름의 RA 초안으로 보낸다. 사용자 결정
2026-11-21 은 「문만 짓고 기본은 끈다」 다(포털 `docs/leftovers-1121/context-notes.md` L21-5 ③ — 10-31 A7 「M3 실주행 뒤」 를 다시 열었다).
꼴은 재설계 설계서(포털 `docs/risk-review-redesign/reference/spec-wp4-issues-synthesis.md` 3.8.4 · 3.8.5)를 따른다.

## 1. 스위치

| 손잡이 | 기본 | 뜻 |
|---|---|---|
| `HWAXRISK_RA_REPORT_DRAFT` | 끔 | 문을 연다 |
| `HWAXRISK_RA_REPORT_TEMPLATE` | `deliberation` | RA 템플릿 id(박스가 RA 에 스스로 등록한 형식이면 `sys.<system>.<kind>`) |
| `HWAXRISK_RA_REPORT_TEMPLATE_VERSION` | `1` | 그 템플릿의 판 |

`$DATA_DIR/knobs.env` 에 적고 앱을 다시 띄운다(환경변수가 그보다 먼저다). `GET /api/meta/runtime` 의 `knobs` 에 값과 출처가 보인다.

- **꺼져 있으면** 종전과 같다 — `POST /api/targets/{key}/report/ra-draft` 는 409 `ra_report_off` 이고 게이트웨이에 아무것도 나가지 않는다
  (쓰기 문이 스위치보다 먼저다 — 남은 없는 대상과 같은 404, 보기는 403 이다).
  MCP 도구 `risk_report_to_ra` 는 목록에 없다. 보고서 읽기 답에 `ra` 칸이 없다. (`/api/meta/runtime` 의 `knobs` 에 위 세 줄이 더해지는
  것만 다르다.)
- **켜도 저절로 보내지 않는다.** 동기 틱 · 종합 잡 · 판 조립 어디서도 부르지 않는다. 사람이 이 호출을 했을 때만 보낸다.
- 템플릿 id · 판은 포털 · 게이트웨이 · 에이전트 서버가 박스 파일(`HWAXPortal/infra/ra-formats.local.json` — 없으면 `deliberation` 1)에서
  고른다. 리스크 앱은 SIF 안에서 돌아 그 파일을 읽지 못한다 — 박스에서 두 곳을 같은 값으로 둔다.

## 2. 호출

| 길 | 무엇 | 문 |
|---|---|---|
| REST | `POST /api/targets/{key}/report/ra-draft` 본문 `{version?}` | 그 과제의 편집자 이상 |
| MCP | `risk_report_to_ra(target_key, version?)` — 켠 박스에서만 등록 | 편집자 이상 · 게이트웨이 위임으로 확인된 사람 |

`version` 을 주면 지금 판과 같을 때만 보낸다(다르면 409 `report_version_moved` — 본 것과 다른 판을 보내지 않는다). 지금 판만 보낸다.

답.

```json
{"target_key": "snap:…", "report_uid": "rp-…", "version": 3, "created": true, "warnings": [],
 "ra": {"state": "sent", "report_id": 58, "url": "/w/personal-7/reports/58", "pages_sent": 19, "pages_total": 19,
        "template": "deliberation@1", "by": "someone@example.com", "at": 1795300000, "error": null}}
```

- `created` — 이 호출이 초안을 만들었나. 이미 보낸 판이면 아무것도 부르지 않고 원장을 돌려준다(`created: false`).
- `ra.url` 은 RA 가 준 경로다(RA 의 오리진을 앞에 붙여 연다). `ra.by` 는 초안을 만든 사람이다 — **초안은 그 사람의 RA 개인 공간에 있다.**
- `warnings` — RA 가 버렸다고 알린 것(보통 비어 있다).
- `orphan_possible: true` — 앞 시도가 답을 잃어 RA 에 초안을 남겼을 수 있다(4절). 있을 때만 싣는다.
- 문이 켜진 박스에서는 보고서 읽기(`GET /api/targets/{key}/report` · `risk_get_report`)의 머리에 같은 `ra` 칸이 선다(보낸 적 없으면 null).

거절.

| code | HTTP | 뜻 |
|---|---|---|
| `ra_report_off` | 409 | 문이 꺼져 있다 |
| `report_absent` | 404 | 그 대상에 종합 보고서 판이 없다 |
| `report_version_moved` | 409 | 준 `version` 이 지금 판이 아니다 |
| `ra_report_withheld` | 409 | 비공개 과제 — RA 에 올리지 않는다(지금 관례) |
| `project_purged` · `ra_report_empty` | 409 | 폐기된 과제 · 쪽이 비워진 판 |
| `ra_pat_absent` | 409 | 부른 사람의 등록된 포털 PAT 가 없다(폐기 · 곧 만료 포함) |
| `ra_pat_read_only` | 409 | 그 PAT 가 읽기 전용이다(등록 때의 scopes 로 미리 가르거나, 게이트웨이의 거절로) |
| `ra_template_mismatch` | 409 | 미리보기에서 RA 가 블록을 버린다고 경고했다 — 만들지 않았다(`warnings`) |
| `ra_report_in_progress` | 409 | 그 판을 지금 보내는 중이다(`by`) |
| `ra_report_other_author` | 409 | 다른 사람이 만들다 멈춘 초안이다 — 그 사람만 잇는다(`by`) |
| `ra_send_failed` | 502 | 게이트웨이 · RA 가 받지 않았다 — `reason`(unauthorized · forbidden · tool_missing · rejected · not_found · transient · no_report_id)과 `ra`(원장) |

## 3. 무엇이 나가나

- **자격** — 부른 사람의 등록된 포털 PAT 하나(`routes._person_pat` — ECAD 보드 · SP 과제 풀이와 같은 자격)로 게이트웨이의 호출 별칭
  `reportarchive_create_report_draft` · `reportarchive_update_report_draft` 를 부른다. 박스 쓰기 PAT(`HWAXRISK_PORTAL_PAT_RW`) · 읽기 PAT 는
  잡지 않는다(리스크 앱 사람 자격 U-3 — 서비스 계정으로 내려가지 않는다). 자격이 없으면 까닭을 말하고 만들지 않는다.
- **초안까지만** — 게시(`publish_report` · `create_report_from_format`) · 태그 달기(`add_report_tags`)는 사람 확인이 필요한 부류라 부르지
  않는다. 게시판(`boards`) · 객체(`entity_ids`)도 싣지 않는다. RA 에서 사람이 한다.
- **블록** — RA `deliberation` 템플릿의 넷(`background` · `results` · `recommendation` · `minutes`)에 글 목록. 항목은 1,900자에서 나눈다
  (RA 는 항목 하나가 2,000자를 넘으면 보고서 전체를 거절한다 — 줄 경계를 먼저 지키고 한 줄이 넘으면 그 줄만 자른다). 블록 하나에 한 쪽
  180개까지 — 넘치면 다음 쪽으로 넘긴다. 빈 블록과 빈 글은 싣지 않는다. 버리는 글은 없다.
- **차례** — 1쪽을 `dry_run` 으로 먼저 보내 경고를 본다(RA 는 형식이 맞지 않는 블록을 경고만 내고 조용히 버린다 — 경고가 있으면 만들지
  않는다). 1쪽으로 초안을 만들고(`create_report_draft`) 2쪽부터 `update_report_draft(page=k)` 로 붙인다.
- **제목** — `심의 — [리스크심사 <과제코드> <target_key>] 종합 보고서 v<n> [<완결 표기>]`. 앞의 두 머리는 5절(D-18) 때문이다.
- **태그** — `리스크심사` · `종합보고서` · `hwax:target:<target_key>`. 판정은 태그로 싣지 않는다.
- **판마다 새 초안** — 뒤 판은 앞 판의 초안에 붙지 않는다(설계서 3.8.5 6).

## 4. 원장과 끊김

원장은 `rr_reports.ra_*`(스키마 v9) 아홉 칸이다 — `ra_state` · `ra_report_id` · `ra_url` · `ra_pages_sent` · `ra_pages_total` · `ra_template` ·
`ra_by` · `ra_at` · `ra_error`. 이 박스의 RA · 보낸 사람의 개인 공간의 번호라 반출 · 들여오기에 싣지 않는다(들여오기 답 `ra_drafts_dropped`).

| `ra_state` | 뜻 | 다시 부르면 |
|---|---|---|
| null | 보낸 적 없다(직전 시도가 확실히 거절됐으면 `ra_error` 에 까닭) | 처음부터 |
| `sending` | 보내는 중 — 또는 초안을 만드는 호출의 결과를 모른다 | 409 `ra_report_in_progress`. 15분(`CLAIM_STALE_S`)이 지나면 다시 잡는다 — 답에 `orphan_possible` |
| `partial` | 초안은 섰고 쪽이 남았다 | 만든 사람이면 그 다음 쪽부터 잇는다. 다른 사람은 409 |
| `sent` | 다 실었다 | 아무것도 부르지 않고 원장을 돌려준다 |

- 확실한 거절(권한 · 템플릿 · 형식)은 null 로 돌린다 — 곧바로 다시 부를 수 있다.
- 초안을 만드는 호출이 불통 · 시간 초과로 끝나거나 답에서 번호를 읽지 못하면 **초안이 생겼는지 알 수 없다.** `sending` 으로 남긴다 —
  곧바로 다시 만들면 초안이 둘이 될 수 있다. 15분 뒤 다시 잡을 때 `orphan_possible` 로 알린다(그 사람의 RA 내 공간에 같은 제목의 초안이
  둘이면 하나를 지운다). 설계서도 이 틈은 메우지 못한다고 적었다(1쪽 생성 직후 번호를 못 적고 죽는 경우).
- 쪽을 붙이는 호출은 다시 보내도 같은 결과다(같은 쪽을 덮는다).
- 감사 — RA 에 실린 것이 늘었을 때만 `rr_audit` 한 줄(`report.ra_draft` · 자리는 대상 · `after` 에 초안 번호 · 실린 쪽 수). 화면 이력 탭의
  이름표는 화면 세션에 청했다.
- 과제를 폐기해도 RA 초안은 만든 사람의 개인 공간에 남는다 — 폐기 보고서의 `remaining` 에 `ra_report_drafts`(번호 · 만든 사람)를 적는다.
  과제를 비공개로 되돌려도 마찬가지다(앱은 초안을 지우지 못한다).

## 5. D-18 — 리스크 심사 좌석에게 닿지 않게

종합 보고서는 같은 과제의 판정을 통째로 싣는다. RA 초안이 되면 그것을 만든 사람의 자격으로 도는 리스크 심사 좌석이 RA 보고서 검색으로
읽을 수 있다. 엔진(`HWAXAgentServer deliberation._risk_hide_prior_panels`)은 좌석의 `search_reports` 결과를 **제목으로** 거른다 — 질문에서
과제 코드를 읽었으면 제목에 `[리스크심사 <과제코드> ` 가 있는 것, 읽지 못했으면 제목이 `심의 — ` 로 시작하는 것을 뺀다. 그래서 초안 제목이
두 머리를 다 싣는다(`report_ra.ra_title`). `tests/test_parity.py` 가 엔진 소스의 실제 상수 · 정규식으로 본다.

- MCP 도구 이름은 `risk_` 로 시작한다 — 엔진은 리스크 앱 도구를 변경 · 스냅샷 둘만 열고 나머지를 이름으로 닫는다(`_risk_designated_refusal`).
- 객체(`entity_ids`)를 달지 않는다 — 객체 프로필의 보고서 목록으로 새 길이 생기지 않게.
- **엔진 쪽에서 확인할 것(이 리포에서 고치지 않았다)** — 좌석의 RA 온톨로지 읽기(`get_object` · `get_subgraph` · `search_objects`)는 리스크
  판정 객체(`risk_finding`)만 거른다. RA 는 저장할 때 본문에 정식 이름이 그대로 있는 객체를 저절로 태깅하고, `get_object` 는 그 객체를 근거로
  하는 보고서 목록(`reports`)과 `type='report'` 프로필을 준다. 제목 · 관계까지이고 본문은 아니라고 RA 소스에서 읽었지만 실호출로는 확인하지
  못했다. 엔진이 패널마다 남기는 심의 초안도 같은 처지다(새로 생긴 길이 아니다).

## 6. 자격의 한계 — 지금 기본 설정에서는 보낼 수 없다

이 앱이 받는 사람 PAT 는 기본이 읽기 전용이다(`HWAXRISK_PAT_REQUIRE_READ_ONLY` 기본 1 — 화면 자동 등록 · 게이트웨이 교환이 모두
`scopes ['read']` 를 청한다). 게이트웨이는 읽기 전용 토큰의 쓰기 도구를 거절한다. 그래서 스위치만 켜면 답은 늘 `ra_pat_read_only` 다.
보내려면 그 사람의 쓰기 범위 자격이 이 호출에 닿을 길이 있어야 한다 — 길을 고르는 것은 사용자 결정이다(이 문은 「등록된 사람 PAT」 한
길만 지었다).

| 길 | 무엇이 바뀌나 |
|---|---|
| (가) 등록 PAT 를 쓰기 범위로 | 박스에서 `HWAXRISK_PAT_REQUIRE_READ_ONLY=0` 으로 풀고 사람이 쓰기 범위 PAT 를 손으로 등록한다. 코드는 지금 그대로 돈다. 다만 자동 등록(화면 · 게이트웨이 교환)은 늘 읽기 전용 PAT 를 받아 등록된 것을 갈아 끼운다(만료가 가까우면 · 청중이 모자라면) — 그 사람의 자동 등록을 끄거나 자동 등록이 바라는 scopes 를 바꿔야 유지된다(코드로 읽었고 돌려 보지는 않았다). 대신 앱이 보관하는 사람 PAT 가 쓰기 범위가 되고 그 PAT 가 러너 · 캡처 · 좌석 조회에도 쓰인다(읽기 전용 PAT 만 받는 지금 원칙 — plan §8.2.7 · 포털 `docs/followups-1017` 결정 5 — 이 그 박스에서 풀린다) |
| (나) 이 호출에만 쓰는 쓰기 PAT | 화면이 포털에서 짧은 쓰기 PAT 를 받아 이 호출에 실어 보내고 앱은 저장하지 않는다. MCP 길은 게이트웨이가 이 호출에만 쓰기 범위로 교환해 실어 주어야 한다. 화면 · 게이트웨이 · 이 앱(받는 칸)을 더 짓는다 |
| (다) 포털이 쓴다 | 포털이 그 사람 명의로 RA 에 쓰고(챗 `/보고서` 와 같은 길) 이 앱은 쪽 · 제목을 내주고 원장만 적는다. 포털에 문 하나를 더 짓는다 |

## 7. cae00 에서 켜기(사람 몫)

1. RA 템플릿 — 쓸 템플릿 id · 판이 그 박스 RA 에 있고 보내는 사람 계정에 보이는지 본다(`deliberation` 1 이 RA DB 에 있는지는 확인하지
   못했다 — 포털 받은 편지함의 물음). 박스가 형식을 스스로 등록했으면 `infra/ra-formats.local.json` 과 같은 값을 아래에 적는다.
2. 6절의 길을 사용자가 정한다. (가)면 `knobs.env` 가 아니라 매니페스트 쪽 손잡이다 — `HWAXRISK_PAT_REQUIRE_READ_ONLY` 는 박스 손잡이
   파일이 읽는 목록에 없다(환경변수로만 읽는다).
3. `$DATA_DIR/knobs.env` 에 `HWAXRISK_RA_REPORT_DRAFT=1`(+ 템플릿 둘)을 적고 앱을 다시 띄운다. `GET /api/meta/runtime` 으로 확인한다.
4. 조직 공개 과제의 대상 하나에서 보낸다. RA 의 내 공간에 초안이 섰는지, 쪽 수 · 블록이 온전한지, 제목이 `심의 — [리스크심사 …` 로
   시작하는지 본다. 다시 불러 `created: false` 와 같은 번호가 오는지 본다.
5. 게이트웨이 — `risk_report_to_ra` 가 쓰기로 갈리는지(읽기 목록에 없다) · HE팀 리스크 운영자 정의의 `confirm` 에 넣을지는 포털 세션 몫이다.
