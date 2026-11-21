<!-- 종합 보고서 → RA 초안 화면 요청서 — 백엔드가 낸 경로 · 응답 칸과 화면이 보일 것(화면 세션 몫, 백엔드는 짓지 않았다) -->
# 화면 요청 — 종합 보고서를 Report Archive 초안으로

백엔드 가지 `wt1121/risk` 가 낸 것이다. 화면은 짓지 않았다(CLAUDE.md — `frontend/` 는 화면 세션 몫). 설계 · 계약은
[ra-report-draft.md](ra-report-draft.md). **이 문은 박스에서 기본 꺼짐이다** — 꺼진 박스에서는 아래 어느 것도 보이지 않아야 한다.

## 청할 것

1. **보일지 말지** — 종합 보고서 화면이 `GET /api/targets/{key}/report` 답에 `ra` 칸이 **있는지**로 정한다(값이 null 이어도 칸이 있으면 문이
   켜진 박스다. 꺼진 박스의 답에는 칸 자체가 없다). `GET /api/meta/runtime` 은 관리자만 읽으므로 그것으로 가르지 않는다.
2. **단추 「RA 초안으로 보내기」** — 편집자 이상에게만. 누르면 `POST /api/targets/{key}/report/ra-draft` 본문 `{version}`(화면이 보고 있는 판의
   `version`). 쪽이 많으면 수십 초가 걸린다 — 도는 동안 단추를 잠그고 진행 표시를 둔다(두 번 누르면 둘째는 409 `ra_report_in_progress`).
3. **상태 줄** — `ra` 가 있으면 보인다.
   - `state: sent` — 「RA 초안 #<report_id> · <by> 가 만듦 · <pages_sent>쪽」 과 RA 로 가는 링크(`url` 은 RA 가 준 경로다 — RA 오리진을
     붙인다). **초안은 `by` 의 RA 개인 공간에 있다** — 보는 사람이 `by` 가 아니면 「<by> 의 개인 공간에 있어 열리지 않을 수 있다」 를 곁에 적는다.
   - `state: partial` — 「<pages_sent>/<pages_total>쪽까지 실림 — <by> 가 이어 보내야 한다」 와 `error`. 보는 사람이 `by` 면 단추가 「이어 보내기」.
   - `state: sending` — 「보내는 중」(또는 결과를 모르는 시도 — `error` 가 있으면 그 글과 「15분 뒤 다시 보낼 수 있다」).
   - `state: null` 인데 `error` 가 있으면 직전 시도가 거절된 까닭이다.
4. **거절 글** — 답의 `error.code` 로 가른다. `ra_pat_absent` 는 설정 화면(포털 PAT 등록)으로 보내는 링크, `ra_pat_read_only` 는 「등록된 포털
   PAT 가 읽기 전용이라 보낼 수 없다」(박스 설정의 일이라 사람이 화면에서 고칠 수 없다 — 글만), `ra_report_withheld` 는 「비공개 과제는 RA 에
   올리지 않는다 — 조직 공개로 바꾼 뒤」, `ra_template_mismatch` 는 `warnings` 목록, `ra_send_failed` 는 `error.message` 와 `ra`(실린 쪽 수),
   `report_version_moved` 는 보고서를 다시 읽는다.
5. **`orphan_possible`** — 답에 이 칸이 참이면 「앞 시도가 RA 에 초안을 남겼을 수 있다 — RA 의 내 공간에 같은 제목의 초안이 둘이면 하나를
   지운다」 를 한 번 보인다.
6. **이력 탭 이름표** — 감사 행위 `report.ra_draft` → 「종합 보고서를 RA 초안으로」(`after` 의 `ra_report_id` · `pages_sent`/`pages_total` ·
   `state`). 이름표가 서면 `backend/tests/test_audit_action_labels.py` 의 `LABEL_PENDING` 에서 그 줄을 뺀다.
7. **폐기 보고서** — `remaining` 에 `layer: ra_report_drafts` 줄이 오면(초안 번호 · 만든 사람) 다른 줄과 같이 보인다.

## 화면이 하지 않는 것

- 게시 · 태그 달기 단추를 두지 않는다 — RA 에서 사람이 한다.
- 자격을 화면이 대신 넘기지 않는다 — 지금 계약에는 호출에 토큰을 싣는 칸이 없다([ra-report-draft.md](ra-report-draft.md) 6절의 길은 사용자 결정 전이다).
