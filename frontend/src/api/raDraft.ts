// 종합 보고서를 Report Archive 초안으로 — 포털 창구 POST /agent/risk-report/ra-draft 를 같은 오리진 세션 + CSRF 로 부르고, 답 · 원장(ra 칸)을 화면 글로 옮긴다(docs/ra-report-draft-frontend-request.md)
//
// RA 에 쓰는 것은 포털이다(사용자 결정 2026-11-22) — 화면은 이 앱의 REST 도, 이 앱의 두 MCP 창구도 부르지 않는다. 자격을 싣지 않는다(포털이 그 사람의
// RA 연결을 스스로 쓴다). 게시 · 태그는 RA 에서 사람이 한다. 포털 호출은 raPost.ts 의 portalFetch 하나로(쿠키 · CSRF · 401 이면 갱신 한 번).
import { portalFetch, type HeldRa } from "./raPost";
import type { SynthReportRa } from "../types";

export const DRAFT_PATH = "/agent/risk-report/ra-draft";
/** 「보내는 중」 이 이만큼 낡으면 앱이 다시 잡는다(backend report_ra.CLAIM_STALE_S — 15분). 그 전에는 단추를 잠근다. */
export const CLAIM_STALE_S = 900;
/** 포털 › 개인 토큰 › 외부 연결(RA 토큰 등록) — 같은 오리진의 포털 화면. */
export const RA_CONNECT_HREF = "/tokens?tab=connect";

/** 성공(200) 답(포털 risk_report._send). */
export type DraftSent = {
  ok: true;
  state: "sent";
  already: boolean;
  created: boolean;
  report_id: number;
  url: string | null;
  pages_sent: number;
  pages_total: number;
  warnings: string[];
  orphan_possible: boolean;
};

/** 실패 — error 는 포털의 오류 낱말(포털이 정하지 않은 거절은 null — 권한 · CSRF 따위의 {detail}), detail 은 그대로 보여도 되는 글. */
export type DraftFail = {
  status: number;
  error: string | null;
  detail: string;
  report_id: number | null;
  pages_sent: number | null;
  pages_total: number | null;
  url: string | null;
  template: string | null;
  warnings: string[];
};

export type DraftOutcome = { ok: true; res: DraftSent } | { ok: false; fail: DraftFail };

export const SESSION_EXPIRED = "포털 로그인이 만료됐습니다 — 포털에 다시 로그인한 뒤 다시 누르세요.";
export const PORTAL_UNREACHABLE =
  "포털의 답을 받지 못했습니다 — 보내기가 시작됐다면 포털에서 끝까지 갑니다. 아래 상태 줄을 확인한 뒤 다시 누르세요.";

const isObj = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === "object" && !Array.isArray(v);
const count = (v: unknown, low: number): number | null =>
  typeof v === "number" && Number.isInteger(v) && v >= low ? v : null;
const words = (v: unknown): string[] => (Array.isArray(v) ? v.filter((w): w is string => typeof w === "string") : []);

/** 실패 답 → DraftFail. 포털 거절 {ok:false, error, detail, …}, 포털 공통 거절 {detail: 글 | {code, message}}, 그 밖(읽지 못한 몸)은 HTTP 상태로. */
export function failureOf(status: number, body: unknown): DraftFail {
  const b = isObj(body) ? body : {};
  const raw = b.detail;
  const said = typeof raw === "string" ? raw : isObj(raw) && typeof raw.message === "string" ? raw.message : "";
  const code = typeof b.error === "string" ? b.error : isObj(raw) && typeof raw.code === "string" ? raw.code : null;
  return {
    status,
    error: code,
    detail: said.trim() ? said : `RA 초안으로 보내지 못했습니다 (HTTP ${status})`,
    report_id: count(b.report_id, 1),
    pages_sent: count(b.pages_sent, 0),
    pages_total: count(b.pages_total, 1),
    url: typeof b.url === "string" ? b.url : null,
    template: typeof b.template === "string" && b.template ? b.template : null,
    warnings: words(b.warnings),
  };
}

/** 화면이 보고 있는 판을 그 사람의 RA 개인 공간에 초안으로 보낸다 — 답이 올 때까지 기다린다(쪽이 많으면 수십 초). */
export async function sendDraft(targetKey: string, version: number): Promise<DraftOutcome> {
  let res: Response;
  try {
    res = await portalFetch(DRAFT_PATH, "POST", { target_key: targetKey, version });
  } catch {
    return { ok: false, fail: { ...failureOf(0, null), error: "portal_unreachable", detail: PORTAL_UNREACHABLE } };
  }
  const body: unknown = await res.json().catch(() => null);
  if (res.ok && isObj(body) && body.ok === true) {
    return { ok: true, res: { ...(body as DraftSent), warnings: words(body.warnings), orphan_possible: body.orphan_possible === true } };
  }
  if (res.status === 401) return { ok: false, fail: { ...failureOf(401, null), error: "session_expired", detail: SESSION_EXPIRED } };
  return { ok: false, fail: failureOf(res.status, body) };
}

/** RA 가 준 주소(/w/<공간>/reports/<번호>) → 포털의 RA 경로(포털 화면 raLink.raReportHref 와 같은 꼴). 꼴이 틀리거나 번호가 다르면 null — 번호만 보인다. */
const RA_URL = /^\/w\/(?!\.{1,2}\/)[A-Za-z0-9._-]{1,120}\/reports\/([0-9]{1,18})$/;
export function raReportHref(url: unknown, reportId: number | null): string | null {
  if (typeof url !== "string" || reportId === null) return null;
  const m = RA_URL.exec(url);
  return m && Number(m[1]) === reportId ? `/report-archive${url}` : null;
}

/** 지금 대상의 판을 받았고 답에 `ra` 칸이 있었다(값이 null 이어도) — 문이 켜진 박스. 꺼진 박스 · 아직 못 받음 · 다른 대상의 기록이면 null. */
export function draftDoor(held: HeldRa | null, targetKey: string): { version: number; ra: SynthReportRa | null } | null {
  if (held === null || held.targetKey !== targetKey || held.ra === undefined) return null;
  return { version: held.version, ra: held.ra };
}

const sameUser = (a: string | null, b: string | null) => !!a && !!b && a.trim().toLowerCase() === b.trim().toLowerCase();
/** 보는 사람이 `by` 가 아님을 안다(둘 다 알 때만 — 모르면 단정하지 않는다). */
const otherThan = (me: string | null, by: string | null) => !!me && !!by && !sameUser(me, by);

export type DraftAction = { label: string; enabled: boolean; reason: string | null };

/**
 * 원장 상태 → 단추. 편집자 이상이 아니면 없다. 다 실린 판(sent)은 없다(한 판에 초안 하나). 덜 실린 판(partial)은 만든 사람만 「이어 보내기」 —
 * 초안이 그 사람의 RA 개인 공간에 있다. 「보내는 중」 은 15분이 지나기 전에는 잠근다(그 뒤에는 앱이 다시 잡는다 — 결과를 모르는 시도도 여기서 풀린다).
 */
export function draftAction(
  ra: SynthReportRa | null,
  { canEdit, me, nowSec }: { canEdit: boolean; me: string | null; nowSec: number },
): DraftAction | null {
  if (!canEdit) return null;
  const send: DraftAction = { label: "RA 초안으로 보내기", enabled: true, reason: null };
  const resume: DraftAction = { label: "이어 보내기", enabled: true, reason: null };
  if (ra === null || ra.state === null) return send;
  if (ra.state === "sent") return null;
  if (ra.state === "partial") return otherThan(me, ra.by) ? null : resume;
  const stale = ra.at === null || nowSec - ra.at >= CLAIM_STALE_S;
  if (!stale) {
    return { label: "RA 초안으로 보내기", enabled: false, reason: "이 판은 지금 보내는 중입니다 — 끝나면 상태가 바뀝니다." };
  }
  if (ra.report_id === null) return { ...send, label: "다시 보내기" };
  return otherThan(me, ra.by) ? null : resume;
}

/** 상태 줄 — 글 · RA 링크 · 곁의 말. 원장이 없으면(보낸 적 없고 거절 까닭도 없다) null. */
export type DraftStatus = { text: string; href: string | null; note: string | null };

export function draftStatus(ra: SynthReportRa | null, me: string | null): DraftStatus | null {
  if (ra === null) return null;
  const by = ra.by ?? "(모름)";
  const pages = (n: number | null) => (n === null ? "?" : String(n));
  if (ra.state === "sent") {
    return {
      text: `RA 초안 #${ra.report_id ?? "?"} · ${by} 가 만듦 · ${pages(ra.pages_sent)}쪽`,
      href: raReportHref(ra.url, ra.report_id),
      note: otherThan(me, ra.by) ? `${ra.by} 의 RA 개인 공간에 있어 열리지 않을 수 있습니다.` : null,
    };
  }
  if (ra.state === "partial") {
    return {
      text: `RA 초안 #${ra.report_id ?? "?"} — ${pages(ra.pages_sent)}/${pages(ra.pages_total)}쪽까지 실림 · ${by} 가 이어 보내야 합니다`,
      href: null,
      note: ra.error,
    };
  }
  if (ra.state === "sending") {
    return {
      text: `보내는 중 ${pages(ra.pages_sent ?? 0)}/${pages(ra.pages_total)}쪽 · ${by}`,
      href: null,
      note: ra.error ? `${ra.error} — 15분 뒤 다시 보낼 수 있습니다.` : null,
    };
  }
  return ra.error ? { text: "직전 시도가 거절됐습니다", href: null, note: ra.error } : null;
}

/** 실패 답 → 화면. 글은 포털의 detail 그대로 — 낱말마다 더할 것(링크 · 실린 데까지 · 경고 · 템플릿 · 다시 읽음)만 여기서 정한다. */
export type FailureView = {
  text: string;
  link: { href: string; label: string } | null;
  /** 「#<번호> 에 <n>/<m>쪽까지 실림 — …」(붙이다 멈춤 · 원장에 못 적음). */
  partial: string | null;
  draftHref: string | null;
  warnings: string[];
  template: string | null;
  /** 보고서를 새 판으로 다시 읽었다(report_version_moved). */
  reread: boolean;
};

export function failureView(fail: DraftFail): FailureView {
  const view: FailureView = { text: fail.detail, link: null, partial: null, draftHref: null, warnings: [], template: null, reread: false };
  if (fail.error === "no_ra_connection") {
    view.link = { href: RA_CONNECT_HREF, label: "포털 › 개인 토큰 › 외부 연결에서 RA 토큰 등록" };
  }
  if (fail.error === "report_version_moved") view.reread = true;
  if (fail.error === "ra_template_mismatch" || fail.error === "ra_template_not_found") {
    view.warnings = fail.warnings;
    view.template = fail.template;
  }
  if (fail.report_id !== null) {
    view.draftHref = raReportHref(fail.url, fail.report_id);
    if (fail.pages_sent !== null && fail.pages_total !== null) {
      // 원장에 못 적은 것(ledger_unrecorded)은 15분 뒤에 맞춘다 — 포털의 글이 그렇게 말한다. 그 밖은 다시 누르면 다음 쪽부터 잇는다.
      const tail = fail.error === "ledger_unrecorded" ? "" : " — 다시 누르면 이어 보냅니다";
      view.partial = `#${fail.report_id} 에 ${fail.pages_sent}/${fail.pages_total}쪽까지 실림${tail}`;
    }
  }
  return view;
}

/** 카드의 자리 — 처음 · 보내는 중 · 끝 · 실패 · 꺼진 박스(단추를 숨긴다). */
export type DraftPhase =
  | { k: "idle" }
  | { k: "sending" }
  | { k: "done"; res: DraftSent }
  | { k: "failed"; fail: DraftFail }
  | { k: "off"; detail: string };

export type DraftHooks = {
  /** 보고서(그 판)를 다시 읽어 `ra` 를 고친다 — 다 실리면 「시스템 공간에 올리기」 카드가 저절로 선다. */
  reread: () => void;
  /** 그사이 새 판이 섰다 — 보고서를 새 판으로 다시 읽는다. */
  moved: (detail: string) => void;
};

/**
 * 카드의 흐름 — 보내는 동안에는 다시 보내지 않는다(두 번 누름 · 도는 동안 잠금). 끝나면(성공 · 이미 보냄 · 실패) 보고서를 다시 읽어 상태 줄을
 * 고치고, 새 판이 섰으면 보고서를 새 판으로 다시 읽는다. 꺼진 박스(risk_ra_draft_off)면 단추를 숨긴다.
 */
export function draftFlow(
  targetKey: string,
  set: (p: DraftPhase) => void,
  hooks: DraftHooks,
  api: { send: (targetKey: string, version: number) => Promise<DraftOutcome> } = { send: sendDraft },
) {
  let phase: DraftPhase = { k: "idle" };
  const go = (next: DraftPhase) => {
    phase = next;
    set(next);
  };
  return {
    async send(version: number): Promise<void> {
      if (phase.k === "sending" || phase.k === "off") return;
      go({ k: "sending" });
      const out = await api.send(targetKey, version);
      if (out.ok) {
        go({ k: "done", res: out.res });
        hooks.reread();
        return;
      }
      if (out.fail.error === "risk_ra_draft_off") {
        go({ k: "off", detail: out.fail.detail });
        return;
      }
      go({ k: "failed", fail: out.fail });
      if (out.fail.error === "report_version_moved") hooks.moved(out.fail.detail);
      else hooks.reread();
    },
    /** [다시] — 실패 자리에서 처음으로. */
    reset(): void {
      if (phase.k === "failed") go({ k: "idle" });
    },
  };
}
