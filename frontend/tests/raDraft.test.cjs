// 종합 보고서 「RA 초안으로 보내기」 시험 — 꺼진 박스 · 편집자 아님이면 단추 없음 · 도는 동안 두 번 안 감 · 401 갱신 한 번 · 오류 낱말별 글 · 이어 보내기 · 끝나면 다시 읽기 · orphan 한 번 · 이력 이름표 · 폐기 보고서 줄(docs/ra-report-draft-frontend-request.md)
const test = require("node:test");
const assert = require("node:assert/strict");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { MemoryRouter } = require("react-router-dom");
const load = require("./load.cjs");

const raDraft = load("api/raDraft.js");
const { RaDraftView } = load("components/RaDraftCard.js");
const { SynthReport } = load("components/SynthReport.js");
const { ACTION_LABEL, auditChange } = load("components/ProjectAuditCard.js");
const { remainingDrafts } = load("components/ProjectMembersCard.js");

const h = React.createElement;
const noop = () => {};
const NOW = 1_800_000_000;
const ME = "me@example.test";
const text = (html) => html.replace(/<!-- -->/g, "").replace(/&#x27;/g, "'");
const ra = (over = {}) => ({
  state: null, report_id: null, url: null, pages_sent: null, pages_total: null, template: "deliberation@1", by: ME, at: NOW - 10, error: null, ...over,
});
const view = (props = {}) =>
  text(renderToStaticMarkup(h(RaDraftView, { ra: null, phase: { k: "idle" }, canEdit: true, me: ME, nowSec: NOW, onSend: noop, onReset: noop, ...props })));
const SENT = {
  ok: true, state: "sent", already: false, created: true, report_id: 812, url: "/w/personal-3/reports/812",
  pages_sent: 19, pages_total: 19, warnings: [], orphan_possible: false,
};
const count = (hay, needle) => hay.split(needle).length - 1;

/** 포털을 흉내 내는 fetch — 경로별 답을 정하고 부른 차례를 적는다(raPost 시험과 같은 꼴). */
function withPortal(routes) {
  const calls = [];
  globalThis.document = { cookie: "other=1; hwax_csrf=csrf-test" };
  globalThis.fetch = async (input, init = {}) => {
    const call = { url: String(input), method: (init.method || "GET").toUpperCase(), headers: init.headers || {}, credentials: init.credentials, body: init.body };
    calls.push(call);
    const out = routes(call, calls) ?? { status: 404, body: { detail: "없음" } };
    if (out.throws) throw out.throws;
    const raw = typeof out.body === "string" ? out.body : JSON.stringify(out.body);
    return new Response(raw, { status: out.status, headers: { "Content-Type": "application/json" } });
  };
  return calls;
}

// ── 보일지 말지 ─────────────────────────────────────────────────────────────

test("문은 판 답의 ra 칸이 있는지로 가른다 — 칸 없음(꺼진 박스) · 아직 못 받음 · 다른 대상은 없다, null 이어도 칸이 있으면 켜진 박스", () => {
  assert.equal(raDraft.draftDoor(null, "t"), null);
  assert.equal(raDraft.draftDoor({ targetKey: "t", version: 3, ra: undefined }, "t"), null);
  assert.deepEqual(raDraft.draftDoor({ targetKey: "t", version: 3, ra: null }, "t"), { version: 3, ra: null });
  assert.deepEqual(raDraft.draftDoor({ targetKey: "t", version: 3, ra: ra({ state: "sent" }) }, "t").version, 3);
  assert.equal(raDraft.draftDoor({ targetKey: "t", version: 3, ra: null }, "other"), null);
});

test("종합 보고서 화면은 판을 받기 전에는 초안 카드를 그리지 않고 포털 · /me 에 묻지 않는다", () => {
  const calls = withPortal(() => ({ status: 200, body: {} }));
  const html = renderToStaticMarkup(h(MemoryRouter, null, h(SynthReport, { targetKey: "t", stage: null, onChanged: noop, role: "owner" })));
  assert.doesNotMatch(html, /RA 초안으로 보내기|Report Archive 초안/);
  assert.equal(calls.length, 0);
});

test("편집자 이상이 아니면 단추가 없다 — 보낸 기록도 없으면 카드 자체가 없고, 기록이 있으면 상태 줄만", () => {
  assert.equal(raDraft.draftAction(null, { canEdit: false, me: ME, nowSec: NOW }), null);
  assert.equal(view({ canEdit: false }), "");
  const viewer = view({ canEdit: false, ra: ra({ state: "partial", report_id: 812, pages_sent: 7, pages_total: 19 }) });
  assert.match(viewer, /7\/19쪽까지 실림/);
  assert.doesNotMatch(viewer, /<button/);
  const editor = view();
  assert.match(editor, />RA 초안으로 보내기<\/button>/);
  assert.match(editor, /Report Archive 초안/);
});

test("단추는 원장 상태를 따른다 — 보낸 적 없음 · 거절 뒤는 보내기, 다 실림은 없음, 덜 실림은 만든 사람만 이어 보내기, 보내는 중은 15분 동안 잠금", () => {
  const act = (r, me = ME, nowSec = NOW) => raDraft.draftAction(r, { canEdit: true, me, nowSec });
  assert.deepEqual(act(null), { label: "RA 초안으로 보내기", enabled: true, reason: null });
  assert.equal(act(ra({ error: "rejected: HTTP 422" })).label, "RA 초안으로 보내기");
  assert.equal(act(ra({ state: "sent", report_id: 812 })), null);
  const partial = ra({ state: "partial", report_id: 812, pages_sent: 7, pages_total: 19, by: "Me@Example.test" });
  assert.equal(act(partial).label, "이어 보내기"); // 메일은 큰 글자 · 작은 글자를 가리지 않는다
  assert.equal(act(partial, "other@example.test"), null); // 초안이 다른 사람의 RA 개인 공간에 있다
  assert.equal(act(partial, null).label, "이어 보내기"); // 보는 사람을 모르면 서버가 가른다
  const fresh = act(ra({ state: "sending", at: NOW - 60 }));
  assert.equal(fresh.enabled, false);
  assert.match(fresh.reason, /지금 보내는 중/);
  assert.equal(act(ra({ state: "sending", at: NOW - raDraft.CLAIM_STALE_S })).label, "다시 보내기"); // 결과를 모르는 시도 — 15분 뒤 풀린다
  assert.equal(act(ra({ state: "sending", at: null })).label, "다시 보내기");
  assert.equal(act(ra({ state: "sending", at: NOW - 1000, report_id: 812 })).label, "이어 보내기");
  assert.equal(act(ra({ state: "sending", at: NOW - 1000, report_id: 812 }), "other@example.test"), null);
});

// ── 상태 줄 ────────────────────────────────────────────────────────────────

test("상태 줄 — sent 는 번호 · 만든 사람 · 쪽과 RA 링크, 보는 사람이 만든 사람이 아니면 열리지 않을 수 있다고 곁에 적는다", () => {
  const sent = ra({ state: "sent", report_id: 812, url: "/w/personal-3/reports/812", pages_sent: 19, pages_total: 19 });
  assert.deepEqual(raDraft.draftStatus(sent, ME), { text: `RA 초안 #812 · ${ME} 가 만듦 · 19쪽`, href: "/report-archive/w/personal-3/reports/812", note: null });
  assert.equal(raDraft.draftStatus(sent, "other@example.test").note, `${ME} 의 RA 개인 공간에 있어 열리지 않을 수 있습니다.`);
  assert.equal(raDraft.draftStatus(sent, null).note, null); // 보는 사람을 모르면 단정하지 않는다
  assert.equal(raDraft.draftStatus({ ...sent, url: "/w/personal-3/reports/999" }, ME).href, null); // 번호가 다른 주소는 링크로 내지 않는다
  const html = view({ ra: sent, me: "other@example.test" });
  assert.match(html, /href="\/report-archive\/w\/personal-3\/reports\/812"/);
  assert.match(html, /rel="noopener noreferrer"/);
  assert.doesNotMatch(html, /<button/); // 다 실린 판에는 단추가 없다
});

test("상태 줄 — partial 은 실린 데까지 · 이을 사람과 까닭, sending 은 진행(결과 모름이면 15분 뒤), 거절된 직전 시도는 그 까닭", () => {
  const partial = raDraft.draftStatus(ra({ state: "partial", report_id: 812, pages_sent: 7, pages_total: 19, error: "transient: HTTP 502" }), ME);
  assert.equal(partial.text, `RA 초안 #812 — 7/19쪽까지 실림 · ${ME} 가 이어 보내야 합니다`);
  assert.equal(partial.note, "transient: HTTP 502");
  assert.equal(raDraft.draftStatus(ra({ state: "sending", pages_sent: 7, pages_total: 19 }), ME).text, `보내는 중 7/19쪽 · ${ME}`);
  assert.equal(raDraft.draftStatus(ra({ state: "sending", pages_total: 19, error: "transient: ConnectTimeout" }), ME).note,
    "transient: ConnectTimeout — 15분 뒤 다시 보낼 수 있습니다.");
  assert.deepEqual(raDraft.draftStatus(ra({ error: "rejected: HTTP 422" }), ME), { text: "직전 시도가 거절됐습니다", href: null, note: "rejected: HTTP 422" });
  assert.equal(raDraft.draftStatus(null, ME), null);
});

test("RA 주소 → 포털의 RA 경로 — 꼴 · 번호가 맞을 때만", () => {
  assert.equal(raDraft.raReportHref("/w/sys-hwax/reports/7", 7), "/report-archive/w/sys-hwax/reports/7");
  assert.equal(raDraft.raReportHref("/w/sys-hwax/reports/7", 8), null);
  assert.equal(raDraft.raReportHref("/w/../reports/7", 7), null);
  assert.equal(raDraft.raReportHref("https://evil.example/w/a/reports/7", 7), null);
  assert.equal(raDraft.raReportHref(null, 7), null);
  assert.equal(raDraft.raReportHref("/w/a/reports/7", null), null);
});

// ── 포털 창구 ──────────────────────────────────────────────────────────────

test("포털 창구 — POST /agent/risk-report/ra-draft 에 {target_key, version} · 쿠키 · CSRF, 이 앱의 REST 는 부르지 않는다", async () => {
  const calls = withPortal((c) => (c.url === raDraft.DRAFT_PATH && c.method === "POST" ? { status: 200, body: SENT } : undefined));
  const out = await raDraft.sendDraft("snap:p1:t", 3);
  assert.deepEqual(out, { ok: true, res: SENT });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/agent/risk-report/ra-draft");
  assert.equal(calls[0].credentials, "include");
  assert.equal(calls[0].headers["X-CSRF-Token"], "csrf-test");
  assert.equal(calls[0].headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(calls[0].body), { target_key: "snap:p1:t", version: 3 });
});

test("포털 세션이 만료(401)면 /auth/refresh 를 한 번 부르고 다시 보낸다 — 그래도 401 이면 포털에 다시 로그인", async () => {
  let fresh = false;
  const ok = withPortal((c) => {
    if (c.url === "/auth/refresh") {
      fresh = true;
      return { status: 200, body: {} };
    }
    return fresh ? { status: 200, body: SENT } : { status: 401, body: { detail: "expired" } };
  });
  assert.equal((await raDraft.sendDraft("t", 3)).ok, true);
  assert.deepEqual(ok.map((c) => `${c.method} ${c.url}`), ["POST /agent/risk-report/ra-draft", "POST /auth/refresh", "POST /agent/risk-report/ra-draft"]);
  assert.equal(ok[1].headers["X-CSRF-Token"], "csrf-test");
  assert.deepEqual(JSON.parse(ok[2].body), { target_key: "t", version: 3 }); // 다시 보낸 것도 같은 본문

  const dead = withPortal((c) => (c.url === "/auth/refresh" ? { status: 401, body: {} } : { status: 401, body: { detail: "expired" } }));
  const out = await raDraft.sendDraft("t", 3);
  assert.equal(out.fail.error, "session_expired");
  assert.equal(out.fail.detail, raDraft.SESSION_EXPIRED);
  assert.equal(dead.length, 2); // 갱신은 한 번만

  const stuck = withPortal((c, calls) =>
    calls.length > 6 ? { throws: new Error("loop") } : c.url === "/auth/refresh" ? { status: 200, body: {} } : { status: 401, body: {} });
  assert.equal((await raDraft.sendDraft("t", 3)).fail.error, "session_expired");
  assert.equal(stuck.length, 3); // 다시 보낸 것이 401 이어도 다시 갱신하지 않는다
});

test("실패 답 — 포털 거절 {ok:false, error, detail, …} 은 낱말 · 글 · 함께 온 칸, 공통 거절 {detail} · {detail:{code, message}} · 읽지 못한 몸 · 끊김", async () => {
  withPortal(() => ({
    status: 409,
    body: { ok: false, error: "ra_template_mismatch", detail: "템플릿(deliberation@1)이 …", template: "deliberation@1", warnings: ["1쪽: unknown block x", 3] },
  }));
  const tpl = (await raDraft.sendDraft("t", 3)).fail;
  assert.equal(tpl.status, 409);
  assert.equal(tpl.error, "ra_template_mismatch");
  assert.equal(tpl.template, "deliberation@1");
  assert.deepEqual(tpl.warnings, ["1쪽: unknown block x"]);

  withPortal(() => ({ status: 403, body: { detail: "권한이 없습니다(plat:risk, plat:reportarchive) — 내 권한 페이지에서 요청할 수 있습니다" } }));
  const perm = (await raDraft.sendDraft("t", 3)).fail;
  assert.equal(perm.error, null);
  assert.match(perm.detail, /^권한이 없습니다\(plat:risk/);

  assert.deepEqual([raDraft.failureOf(403, { detail: { code: "x_code", message: "글" } }).error, raDraft.failureOf(403, { detail: { code: "x_code", message: "글" } }).detail], ["x_code", "글"]);
  assert.equal(raDraft.failureOf(422, { detail: [{ loc: ["body", "version"] }] }).detail, "RA 초안으로 보내지 못했습니다 (HTTP 422)");

  withPortal(() => ({ status: 504, body: "<html>gateway timeout</html>" }));
  assert.equal((await raDraft.sendDraft("t", 3)).fail.detail, "RA 초안으로 보내지 못했습니다 (HTTP 504)");

  withPortal(() => ({ throws: new TypeError("Failed to fetch") }));
  const lost = (await raDraft.sendDraft("t", 3)).fail;
  assert.equal(lost.error, "portal_unreachable");
  assert.equal(lost.detail, raDraft.PORTAL_UNREACHABLE);
});

test("오류 낱말별 화면 — RA 연결 없음은 외부 연결 링크, 템플릿은 경고 · 템플릿, 붙이다 멈춤은 실린 데까지 · 이어 보내기, 원장에 못 적음은 번호, 새 판은 다시 읽음", () => {
  const fail = (body, status = 409) => raDraft.failureOf(status, { ok: false, ...body });
  const noConn = raDraft.failureView(fail({ error: "no_ra_connection", detail: "RA 연결이 없습니다" }, 400));
  assert.equal(noConn.text, "RA 연결이 없습니다");
  assert.deepEqual(noConn.link, { href: "/tokens?tab=connect", label: "포털 › 개인 토큰 › 외부 연결에서 RA 토큰 등록" });

  const tpl = raDraft.failureView(fail({ error: "ra_template_not_found", detail: "템플릿이 없습니다", template: "sys.hwax.deliberation@2" }));
  assert.equal(tpl.template, "sys.hwax.deliberation@2");
  assert.equal(raDraft.failureView(fail({ error: "ra_report_withheld", detail: "비공개", template: "x@1", warnings: ["w"] })).template, null);

  const stuck = raDraft.failureView(fail({ error: "ra_error", detail: "RA 오류로 멈췄습니다", report_id: 812, url: "/w/p/reports/812", pages_sent: 7, pages_total: 19 }, 502));
  assert.equal(stuck.partial, "#812 에 7/19쪽까지 실림 — 다시 누르면 이어 보냅니다");
  assert.equal(stuck.draftHref, "/report-archive/w/p/reports/812");

  const ledger = raDraft.failureView(fail({ error: "ledger_unrecorded", detail: "초안(#812)은 만들었는데 …", report_id: 812, pages_sent: 1, pages_total: 19 }, 502));
  assert.equal(ledger.partial, "#812 에 1/19쪽까지 실림"); // 15분 뒤에 맞춘다 — 곧바로 이어 보낸다고 말하지 않는다

  assert.equal(raDraft.failureView(fail({ error: "report_version_moved", detail: "새 판" })).reread, true);
  for (const error of ["not_editor", "target_not_found", "risk_forbidden", "ra_report_in_progress", "ra_report_other_author", "ra_outcome_unknown",
    "ra_unreachable", "report_locked", "ra_draft_gone", "ra_rejected", "ra_forbidden", "ra_token_rejected", "gateway_unreachable", "risk_not_delegated",
    "risk_refused", "risk_bad_material", "no_person_token", "report_absent", "project_purged", "ra_report_empty"]) {
    const v = raDraft.failureView(fail({ error, detail: `글 ${error}` }));
    assert.deepEqual([v.text, v.link, v.partial, v.reread], [`글 ${error}`, null, null, false], error); // 글 그대로
  }

  const html = view({ phase: { k: "failed", fail: fail({ error: "no_ra_connection", detail: "RA 연결이 없습니다" }, 400) } });
  assert.match(html, /RA 연결이 없습니다/);
  assert.match(html, /href="\/tokens\?tab=connect"/);
  assert.match(html, />RA 초안으로 보내기<\/button>/); // 실패 뒤에도 다시 누를 수 있다
  const tplHtml = view({ phase: { k: "failed", fail: fail({ error: "ra_template_mismatch", detail: "맞지 않습니다", template: "deliberation@1", warnings: ["1쪽: x 건너뜀"] }) } });
  assert.match(tplHtml, /템플릿 <code[^>]*>deliberation@1<\/code>/);
  assert.match(tplHtml, /<li>1쪽: x 건너뜀<\/li>/);
});

// ── 흐름 ───────────────────────────────────────────────────────────────────

test("도는 동안에는 다시 보내지 않는다 — 두 번 눌러도 포털에 한 번, 끝나면 보고서를 한 번 다시 읽는다", async () => {
  const seen = [];
  const hooks = { reread: 0, moved: [] };
  let release;
  const hold = new Promise((resolve) => (release = resolve));
  let sends = 0;
  const flow = raDraft.draftFlow("t", (p) => seen.push(p.k), { reread: () => (hooks.reread += 1), moved: (d) => hooks.moved.push(d) }, {
    send: async (key, version) => {
      sends += 1;
      assert.deepEqual([key, version], ["t", 3]);
      await hold;
      return { ok: true, res: SENT };
    },
  });
  const first = flow.send(3);
  const second = flow.send(3);
  release();
  await Promise.all([first, second]);
  assert.equal(sends, 1);
  assert.deepEqual(seen, ["sending", "done"]);
  assert.equal(hooks.reread, 1); // 다 실린 원장을 다시 읽으면 「시스템 공간에 올리기」 카드가 저절로 선다

  const busy = view({ phase: { k: "sending" }, ra: ra({ state: "sending", pages_sent: 7, pages_total: 19 }) });
  assert.match(busy, /<button[^>]*disabled=""[^>]*>보내는 중…<\/button>/);
  assert.match(busy, /RA 에 싣는 중 7\/19쪽/);
  assert.doesNotMatch(busy, /보내는 중 7\/19쪽 ·/); // 내가 보내는 동안에는 같은 원장을 상태 줄로 두 번 말하지 않는다
});

test("끝난 뒤 — 이미 보냄 · 실패도 다시 읽고, 새 판이면 보고서를 새 판으로, 꺼진 박스면 단추를 숨긴다", async () => {
  const run = async (outcome) => {
    const got = { reread: 0, moved: [], last: null };
    const flow = raDraft.draftFlow("t", (p) => (got.last = p), { reread: () => (got.reread += 1), moved: (d) => got.moved.push(d) }, { send: async () => outcome });
    await flow.send(3);
    return { got, flow };
  };
  const already = await run({ ok: true, res: { ...SENT, already: true, created: false } });
  assert.deepEqual([already.got.last.k, already.got.reread], ["done", 1]);
  const failed = await run({ ok: false, fail: raDraft.failureOf(409, { ok: false, error: "ra_report_in_progress", detail: "보내는 중" }) });
  assert.deepEqual([failed.got.last.k, failed.got.reread], ["failed", 1]); // 상태 줄을 고친다
  failed.flow.reset();
  assert.equal(failed.got.last.k, "idle");
  const moved = await run({ ok: false, fail: raDraft.failureOf(409, { ok: false, error: "report_version_moved", detail: "새 판이 섰습니다" }) });
  assert.deepEqual([moved.got.moved, moved.got.reread], [["새 판이 섰습니다"], 0]);
  const off = await run({ ok: false, fail: raDraft.failureOf(409, { ok: false, error: "risk_ra_draft_off", detail: "꺼져 있습니다" }) });
  assert.deepEqual([off.got.last, off.got.reread, off.got.moved], [{ k: "off", detail: "꺼져 있습니다" }, 0, []]);
  let again = 0;
  const offOutcome = { ok: false, fail: raDraft.failureOf(409, { ok: false, error: "risk_ra_draft_off", detail: "x" }) };
  const offFlow = raDraft.draftFlow("t", noop, { reread: noop, moved: noop }, {
    send: async () => {
      again += 1;
      return offOutcome;
    },
  });
  await offFlow.send(3);
  await offFlow.send(3);
  assert.equal(again, 1); // 꺼진 박스면 다시 보내지 않는다
  const offHtml = view({ phase: { k: "off", detail: "꺼져 있습니다" } });
  assert.match(offHtml, /꺼져 있습니다/);
  assert.doesNotMatch(offHtml, /<button/);
});

test("끝 자리 — 만듦 · 이어 실음 · 이미 보냄, RA 경고, orphan_possible 이면 알림 한 번(아니면 없음)", () => {
  const ORPHAN = "앞 시도가 RA 에 초안을 남겼을 수 있습니다 — RA 의 내 공간에 같은 제목의 초안이 둘이면 하나를 지우세요.";
  const done = (res, raNow = null) => view({ phase: { k: "done", res: { ...SENT, ...res } }, ra: raNow });
  const made = done({ orphan_possible: true, warnings: ["3쪽: 빈 블록 건너뜀"] });
  assert.match(made, /RA 초안 #812 을 만들었습니다 — 19쪽/);
  assert.match(made, /<li>3쪽: 빈 블록 건너뜀<\/li>/);
  assert.equal(count(made, ORPHAN), 1);
  assert.equal(count(done({}), ORPHAN), 0);
  assert.doesNotMatch(made, /<button/); // 다 실렸다 — 다시 보낼 단추가 없다
  assert.match(made, /href="\/report-archive\/w\/personal-3\/reports\/812"/);
  // 다시 읽은 상태 줄이 링크를 보이면 끝 자리는 링크를 다시 싣지 않는다
  const reread = done({}, ra({ state: "sent", report_id: 812, url: SENT.url, pages_sent: 19, pages_total: 19 }));
  assert.equal(count(reread, 'href="/report-archive/w/personal-3/reports/812"'), 1);
  assert.match(done({ created: false }), /RA 초안 #812 에 이어 실었습니다 — 19쪽/);
  assert.match(done({ already: true, created: false }), /이미 보낸 판입니다 — RA 초안 #812\(19\/19쪽\)/);
  assert.doesNotMatch(done({ url: null }), /href=/); // 주소가 없으면 번호만
});

// ── 이력 탭 · 폐기 보고서 ───────────────────────────────────────────────────

test("이력 탭 — report.ra_draft 의 이름표와 뒤(판 · 초안 번호 · 실린 쪽 · 상태)", () => {
  assert.equal(ACTION_LABEL["report.ra_draft"], "종합 보고서를 RA 초안으로");
  const after = { report_uid: "rp-1", version: 3, ra_report_id: 812, state: "sending", pages_sent: 7, pages_total: 19, template: "deliberation@1" };
  assert.equal(auditChange({ action: "report.ra_draft", before: null, after }), "v3 · RA 초안 #812 · 7/19쪽 · sending");
  assert.equal(auditChange({ action: "report.ra_draft", before: null, after: { ...after, state: "sent", pages_sent: 19 } }), "v3 · RA 초안 #812 · 19/19쪽 · sent");
  assert.equal(auditChange({ action: "report.ra_draft", before: null, after: { odd: 1 } }), '- → {"odd":1}'); // 꼴이 다르면 JSON 그대로
});

test("폐기 보고서 — ra_report_drafts 줄의 초안 번호 · 만든 사람, 다른 줄은 없음", () => {
  assert.equal(remainingDrafts({ layer: "ra_report_drafts", reason: "personal_space", detail: "…", drafts: [{ report_id: 812, by: ME }, { report_id: 813, by: null }] }),
    `RA 초안 #812 · ${ME}, RA 초안 #813 · (모름)`);
  assert.equal(remainingDrafts({ layer: "adh", reason: "delete_api_absent", detail: "…" }), null);
  assert.equal(remainingDrafts({ layer: "ra_report_drafts", reason: "personal_space", detail: "…", drafts: [] }), null);
});
