// 종합 보고서 RA 초안의 「시스템 공간에 올리기」 시험 — 게시판 없으면 단추 없음 · 확인 전 POST 없음 · 이미 게시 · 못 올림 · 오류 detail 그대로 · 게시판은 한 번만 묻는다(포털 docs/ra-delib-standard RS-3)
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { MemoryRouter } = require("react-router-dom");
const load = require("./load.cjs");

const raPost = load("api/raPost.js");
const { RaPostView } = load("components/RaPostCard.js");
const { SynthReport } = load("components/SynthReport.js");

const h = React.createElement;
const noop = () => {};
const BOARD = "sys-hwax";
const TARGET = { slug: BOARD, name: "HWAX 심의", audience: 120, already_mounted: false, blocked: null };
const preview = (t = {}, extra = {}) => ({ board: BOARD, targets: [{ ...TARGET, ...t }], ok: true, ...extra });
const view = (phase, board = BOARD) =>
  renderToStaticMarkup(h(RaPostView, { board, reportId: 7, phase, onAsk: noop, onConfirm: noop, onReset: noop }));
// 정적 그림은 이웃한 글 조각 사이에 <!-- --> 를 끼운다 — 글을 견줄 때는 걷는다.
const text = (html) => html.replace(/<!-- -->/g, "");

/** 포털을 흉내 내는 fetch — 경로별 답을 정하고 부른 차례를 적는다(autoPortalPat 시험과 같은 꼴). */
function fakeFetch(routes) {
  const calls = [];
  const fetch = async (input, init = {}) => {
    const call = { url: String(input), method: (init.method || "GET").toUpperCase(), headers: init.headers || {}, credentials: init.credentials, body: init.body };
    calls.push(call);
    const out = routes(call, calls) ?? { status: 404, body: { detail: "없음", code: "not_found" } };
    if (out.throws) throw out.throws;
    return new Response(JSON.stringify(out.body), { status: out.status, headers: { "Content-Type": "application/json" } });
  };
  return { fetch, calls };
}
function withPortal(routes) {
  const fake = fakeFetch(routes);
  globalThis.document = { cookie: "other=1; hwax_csrf=csrf-test" };
  globalThis.fetch = fake.fetch;
  return fake;
}

// ── 단추를 그릴지 ────────────────────────────────────────────────────────────

test("게시판이 null 이면 단추를 그리지 않는다 — 어느 자리에서도(운영 박스가 게시판을 정하지 않았다)", () => {
  for (const phase of [{ k: "idle" }, { k: "confirm", t: TARGET }, { k: "error", msg: "x" }]) {
    assert.equal(view(phase, null), "", phase.k);
  }
  const idle = text(view({ k: "idle" }));
  assert.match(idle, />시스템 공간에 올리기<\/button>/);
  assert.match(idle, /RA 초안 <code[^>]*>#7<\/code>/);
  assert.match(idle, /올리기 전에 어느 게시판에 몇 명이 보는지 먼저 보여 줍니다\./);
  assert.doesNotMatch(idle, />게시<\/button>/); // 확인 전에는 [게시] 가 없다
});

test("post-target 답의 게시판 — 글자이고 비지 않을 때만", () => {
  assert.equal(raPost.boardOf({ board: BOARD }), BOARD);
  assert.equal(raPost.boardOf({ board: null }), null);
  assert.equal(raPost.boardOf({ board: "" }), null);
  assert.equal(raPost.boardOf({ board: 3 }), null);
  assert.equal(raPost.boardOf({}), null);
  assert.equal(raPost.boardOf(null), null);
});

test("올릴 수 있는 초안은 지금 대상의 다 실린(sent) 것만 — 문이 꺼진 박스(칸 없음) · 보낸 적 없음 · 보내는 중 · 덜 실림 · 다른 대상은 없다", () => {
  const ra = (state, report_id = 7) => ({ state, report_id, url: null, pages_sent: 3, pages_total: 3, template: "deliberation@1", by: "a@example.test", at: 1, error: null });
  const held = (r) => ({ targetKey: "t", ra: r });
  assert.equal(raPost.postableDraft(null, "t"), null); // 아직 판을 받지 않았다
  assert.equal(raPost.postableDraft(held(undefined), "t"), null);
  assert.equal(raPost.postableDraft(held(null), "t"), null);
  assert.equal(raPost.postableDraft(held(ra(null, null)), "t"), null);
  assert.equal(raPost.postableDraft(held(ra("sending")), "t"), null);
  assert.equal(raPost.postableDraft(held(ra("partial")), "t"), null);
  assert.equal(raPost.postableDraft(held(ra("sent", null)), "t"), null);
  assert.equal(raPost.postableDraft(held(ra("sent")), "t"), 7);
  assert.equal(raPost.postableDraft(held(ra("sent")), "other"), null); // 다른 대상으로 옮겼다
});

test("종합 보고서 화면은 그리면서 포털에 묻지 않는다 — 판을 받기 전에는 카드가 없다", () => {
  const fake = withPortal(() => ({ status: 200, body: { board: BOARD } }));
  const html = renderToStaticMarkup(h(MemoryRouter, null, h(SynthReport, { targetKey: "t", stage: null, onChanged: noop, role: "owner" })));
  assert.doesNotMatch(html, /시스템 공간에 올리기/);
  assert.equal(fake.calls.length, 0);
});

// ── 미리보기 → 확인 → 게시 ─────────────────────────────────────────────────

test("미리보기의 판정 — 이미 게시 · 못 올림(blocked · ok 거짓) · 게시판 없음 · 그 밖은 확인", () => {
  assert.deepEqual(raPost.previewPhase(preview({ already_mounted: true })), { k: "done", name: "HWAX 심의", already: true });
  assert.deepEqual(raPost.previewPhase(preview({ blocked: "게시 권한이 없는 부서입니다" })),
    { k: "error", msg: "이 게시판에는 올릴 수 없습니다 — 게시 권한이 없는 부서입니다" });
  assert.deepEqual(raPost.previewPhase(preview({}, { ok: false })), { k: "error", msg: "이 게시판에는 올릴 수 없습니다 — 권한을 확인하세요" });
  assert.deepEqual(raPost.previewPhase({ board: BOARD, targets: [{ ...TARGET, slug: "other" }], ok: true }),
    { k: "error", msg: "게시판을 찾지 못했습니다 — 운영 담당에게 알려 주세요." });
  assert.deepEqual(raPost.previewPhase(preview()), { k: "confirm", t: TARGET });
});

test("확인 전에는 POST 가 없다 — 미리보기는 처음 자리에서만, 게시는 확인 자리에서만 · 두 번 눌러도 한 번", async () => {
  const seen = [];
  const calls = { preview: 0, post: 0 };
  let hold = null; // 게시가 끝나지 않은 동안을 흉내 낸다(두 번 누름)
  const api = {
    preview: async (id) => {
      calls.preview += 1;
      assert.equal(id, 7);
      return preview();
    },
    post: async (id) => {
      calls.post += 1;
      assert.equal(id, 7);
      if (hold) await hold;
      return { board: BOARD, name: "HWAX 심의", mounted: true, already: false };
    },
  };
  const flow = raPost.postFlow(7, (p) => seen.push(p.k), api);
  await flow.confirm(); // 미리보기 전 — 아무것도 부르지 않는다
  assert.deepEqual(calls, { preview: 0, post: 0 });
  await flow.ask();
  assert.deepEqual(calls, { preview: 1, post: 0 });
  assert.deepEqual(seen, ["busy", "confirm"]);
  await flow.ask(); // 확인 자리에서 다시 묻지 않는다
  assert.equal(calls.preview, 1);
  flow.reset(); // [취소]
  assert.equal(seen.at(-1), "idle");
  await flow.confirm(); // 취소한 뒤 — 게시하지 않는다
  assert.equal(calls.post, 0);
  await flow.ask();
  let release;
  hold = new Promise((resolve) => (release = resolve));
  const first = flow.confirm();
  const second = flow.confirm(); // 기다리는 동안 다시 눌러도
  release();
  await Promise.all([first, second]);
  assert.deepEqual(calls, { preview: 2, post: 1 });
  assert.deepEqual(seen.slice(-2), ["busy", "done"]);
});

test("이미 게시됐거나 못 올리는 곳이면 게시 자리가 오지 않는다 — POST 0", async () => {
  for (const [t, extra, want] of [[{ already_mounted: true }, {}, "done"], [{ blocked: "열람만" }, {}, "error"], [{}, { ok: false }, "error"]]) {
    let posts = 0;
    let last = null;
    const flow = raPost.postFlow(7, (p) => (last = p), { preview: async () => preview(t, extra), post: async () => (posts += 1) });
    await flow.ask();
    await flow.confirm();
    assert.equal(last.k, want);
    assert.equal(posts, 0);
  }
});

test("확인 자리 · 끝 · 실패의 그림 — 포털 카드와 같은 글", () => {
  const confirm = text(view({ k: "confirm", t: TARGET }));
  assert.match(confirm, /「HWAX 심의」 게시판 — 120명이 보게 됩니다/);
  assert.match(confirm, /게시한 뒤에는 작성자가 직접 내릴 수 없고 게시판 매니저의 승인이 필요합니다\./);
  assert.match(confirm, />게시<\/button>/);
  assert.match(confirm, />취소<\/button>/);
  assert.doesNotMatch(text(view({ k: "confirm", t: { ...TARGET, audience: null } })), /명이 보게/);
  assert.match(text(view({ k: "done", name: "HWAX 심의", already: true })), /「HWAX 심의」 에 이미 게시돼 있습니다/);
  assert.match(text(view({ k: "done", name: "HWAX 심의", already: false })), /「HWAX 심의」 에 게시했습니다/);
  const err = text(view({ k: "error", msg: "Report Archive 가 게시를 허락하지 않았습니다(HTTP 403 x)" }));
  assert.match(err, /Report Archive 가 게시를 허락하지 않았습니다\(HTTP 403 x\)/);
  assert.match(err, />다시<\/button>/);
  assert.match(text(view({ k: "busy", what: "게시하는 중…" })), /게시하는 중…/);
});

// ── 포털 창구 ──────────────────────────────────────────────────────────────

test("미리보기는 GET(쿠키 · CSRF 없음), 게시는 POST(쿠키 · CSRF) — 게시판을 싣지 않는다", async () => {
  const fake = withPortal((c) => {
    if (c.url === "/agent/ra/reports/7/post-preview" && c.method === "GET") return { status: 200, body: preview() };
    if (c.url === "/agent/ra/reports/7/post" && c.method === "POST") return { status: 200, body: { board: BOARD, name: "HWAX 심의", mounted: true, already: false } };
  });
  assert.deepEqual(await raPost.previewPost(7), preview());
  assert.deepEqual(await raPost.postReport(7), { board: BOARD, name: "HWAX 심의", mounted: true, already: false });
  const [get, post] = fake.calls;
  assert.equal(get.credentials, "include");
  assert.equal(get.headers["X-CSRF-Token"], undefined);
  assert.equal(post.credentials, "include");
  assert.equal(post.headers["X-CSRF-Token"], "csrf-test");
  assert.equal(post.body, undefined); // 게시판은 포털이 박스 파일에서 정한다
  assert.equal(fake.calls.length, 2);
});

test("오류 답 {detail, code} 의 detail 을 그대로 보인다 — detail 이 없으면 무엇이 안 됐는지와 HTTP 상태", async () => {
  const detail = "Report Archive 가 게시를 허락하지 않았습니다(HTTP 403 not author) — 보고서 작성자이고 그 게시판에 올릴 수 있는 부서여야 합니다.";
  withPortal((c) => (c.method === "GET" ? { status: 403, body: { detail, code: "forbidden_by_ra" } } : { status: 502, body: {} }));
  await assert.rejects(raPost.previewPost(7), (err) => err.message === detail);
  await assert.rejects(raPost.postReport(7), (err) => err.message === "게시하지 못했습니다 (HTTP 502)");
  let last = null;
  const flow = raPost.postFlow(7, (p) => (last = p));
  await flow.ask();
  assert.deepEqual(last, { k: "error", msg: detail });
  withPortal(() => ({ throws: new TypeError("Failed to fetch") }));
  await assert.rejects(raPost.previewPost(7), (err) => err.message === "게시 미리보기를 받지 못했습니다 — 포털에 닿지 못했습니다. 잠시 뒤 다시 누르세요.");
});

test("포털 세션이 만료(401)면 /auth/refresh 를 한 번 부르고 다시 보낸다 — 갱신도 안 되면 다시 로그인을 말한다", async () => {
  let fresh = false;
  const ok = withPortal((c) => {
    if (c.url === "/auth/refresh") {
      fresh = true;
      return { status: 200, body: {} };
    }
    return fresh ? { status: 200, body: { board: BOARD, name: "HWAX 심의", mounted: true, already: false } } : { status: 401, body: { detail: "expired" } };
  });
  assert.equal((await raPost.postReport(7)).mounted, true);
  assert.deepEqual(ok.calls.map((c) => `${c.method} ${c.url}`), ["POST /agent/ra/reports/7/post", "POST /auth/refresh", "POST /agent/ra/reports/7/post"]);
  assert.equal(ok.calls[1].headers["X-CSRF-Token"], "csrf-test");

  const dead = withPortal((c) => (c.url === "/auth/refresh" ? { status: 401, body: {} } : { status: 401, body: { detail: "expired" } }));
  await assert.rejects(raPost.previewPost(7), (err) => err.message === "포털 로그인이 만료됐습니다 — 포털에서 다시 로그인한 뒤 다시 누르세요.");
  assert.equal(dead.calls.length, 2); // 갱신은 한 번만

  // 갱신은 됐는데 다시 보낸 것도 401 — 다시 갱신하지 않는다(되풀이 막기)
  const stuck = withPortal((c, calls) =>
    calls.length > 6 ? { throws: new Error("loop") } : c.url === "/auth/refresh" ? { status: 200, body: {} } : { status: 401, body: { detail: "expired" } });
  await assert.rejects(raPost.previewPost(7), (err) => err.message === "포털 로그인이 만료됐습니다 — 포털에서 다시 로그인한 뒤 다시 누르세요.");
  assert.equal(stuck.calls.length, 3);
});

test("게시판은 한 탭에 한 번만 묻는다 — 권한이 없거나(403) 닿지 못하면 null", async () => {
  const fake = withPortal((c) => (c.url === "/agent/ra/post-target" ? { status: 200, body: { board: BOARD } } : undefined));
  assert.equal(await raPost.knownPostBoard(), BOARD);
  assert.equal(await raPost.knownPostBoard(), BOARD);
  assert.equal(await raPost.knownPostBoard(), BOARD);
  assert.deepEqual(fake.calls.map((c) => `${c.method} ${c.url}`), ["GET /agent/ra/post-target"]);

  // 새 탭(모듈을 새로 읽는다)마다 — 403 · 끊김 · board null 은 null
  const file = path.join(__dirname, "..", "node_modules", ".cache", "hwax-risk-tests", "api", "raPost.js");
  for (const out of [{ status: 403, body: { detail: "권한 없음" } }, { throws: new TypeError("Failed to fetch") }, { status: 200, body: { board: null } }]) {
    delete require.cache[require.resolve(file)];
    const tab = require(file);
    withPortal(() => out);
    assert.equal(await tab.knownPostBoard(), null);
  }
});
