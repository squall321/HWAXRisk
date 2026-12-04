// 패널 품질 표지 칸 — 외부 사례 DB 표지를 이름마다 '○○ 미연결' · '○○ 한도 초과' 와 할 일 풍선 글로 푸는지(포털 docs/siren-delib RK-12)
const test = require("node:test");
const assert = require("node:assert/strict");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const load = require("./load.cjs");

const { PanelFlags } = load("components/PanelFlags.js");
const h = React.createElement;

test("외부 사례 표지는 이름마다 미연결 · 한도 초과 와 풍선 글로", () => {
  const html = renderToStaticMarkup(h(PanelFlags, { quality: {
    flags: ["low_tool_use", "conn_unregistered", "conn_rate_limited"],
    conn_unregistered: ["SIREN", "FMEA"], conn_rate_limited: ["SIREN"],
  } }));
  assert.match(html, /low_tool_use/);
  assert.match(html, /SIREN 미연결/);
  assert.match(html, /FMEA 미연결/);
  assert.match(html, /SIREN 한도 초과/);
  assert.match(html, /외부 연결 에서 등록하면 다음 패널부터 실린다/);
  assert.match(html, /토큰 문제가 아니다/);
  assert.doesNotMatch(html, />conn_unregistered</, "이름이 있으면 날 낱말을 보이지 않는다");
});

test("이름 목록이 없는 옛 답 · 빈 품질은 종전대로", () => {
  assert.match(renderToStaticMarkup(h(PanelFlags, { quality: { flags: ["conn_unregistered"] } })), />conn_unregistered</);
  assert.equal(renderToStaticMarkup(h(PanelFlags, { quality: {} })), '<span class="inline-flex flex-wrap items-center gap-1"></span>');
});
