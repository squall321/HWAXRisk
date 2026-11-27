// 종합 보고서의 RA 초안을 Report Archive 시스템 공간에 올리기 — 포털 창구 셋(게시판 · 미리보기 · 게시)을 같은 오리진 세션 + CSRF 로 부른다(포털 docs/ra-delib-standard RS-3)
//
// 앱 SPA 는 포털과 같은 오리진(`/apps/hwax_risk/`)이라 포털 세션 쿠키가 함께 간다 — portalPat.ts 의 `/auth/pat` 과 같은 길이다. 포털 창구는
// 절대 경로다(앱 API 는 상대 경로 `api/`). 게시판은 포털이 박스 파일에서만 정한다 — 화면은 고르지도 보내지도 않는다. 게시(POST)는 사람이
// 미리보기를 보고 [게시] 를 누른 뒤에만 부른다(postFlow — 사용자 결정 11-26 · 11-21 게시 관문).
import { csrfToken } from "./portalPat";
import type { SynthReportRa } from "../types";

/** 미리보기의 대상 줄(포털 ra_post._targets). */
export type PostTarget = { slug: string; name: string; audience: number | null; already_mounted: boolean; blocked: string | null };
/** `GET /agent/ra/reports/{id}/post-preview` — ok 가 거짓이면 올릴 수 없는 곳이다(RA 가 확인 토큰을 주지 않았다). */
export type PostPreview = { board: string; targets: PostTarget[]; ok: boolean };
/** `POST /agent/ra/reports/{id}/post`. */
export type PostResult = { board: string; name: string; mounted: boolean; already: boolean };

/**
 * 포털 창구를 부른다 — 쿠키를 싣고 POST 에는 CSRF 머리를 싣는다. 401 이면 포털 `/auth/refresh` 를 한 번 부르고 다시 보낸다(포털 화면 apiFetch 와
 * 같은 규칙 — 포털 세션은 15분이라 앱에 오래 머문 사람은 만료된 세션 쿠키를 들고 있다). body 를 주면 JSON 으로 싣는다(RA 초안 보내기 — raDraft.ts 가
 * 같이 쓴다).
 */
export async function portalFetch(path: string, method: "GET" | "POST", body?: unknown, retry = true): Promise<Response> {
  const csrf = csrfToken();
  const headers: Record<string, string> = method === "POST" && csrf ? { "X-CSRF-Token": csrf } : {};
  const init: RequestInit = { method, credentials: "include", headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  if (res.status === 401 && retry) {
    const again = csrfToken();
    const refreshed = await fetch("/auth/refresh", {
      method: "POST",
      credentials: "include",
      headers: again ? { "X-CSRF-Token": again } : {},
    }).then(
      (r) => r.ok,
      () => false,
    );
    if (refreshed) return portalFetch(path, method, body, false);
  }
  return res;
}

/** post-target 답의 게시판 — 글자가 아니거나 비면 null(단추를 그리지 않는다 — 운영 박스가 게시판을 정하지 않았다). */
export function boardOf(body: unknown): string | null {
  const board = body && typeof body === "object" ? (body as { board?: unknown }).board : null;
  return typeof board === "string" && board ? board : null;
}

let boardOnce: Promise<string | null> | null = null;

/** 이 박스의 심의 게시판 — 한 탭에 한 번만 묻는다(박스 파일이 정하는 값이다). RA 권한이 없거나(403) · 정하지 않았거나 · 닿지 못하면 null. */
export function knownPostBoard(): Promise<string | null> {
  boardOnce ??= portalFetch("/agent/ra/post-target", "GET")
    .then((r) => (r.ok ? r.json() : null))
    .then(boardOf, () => null);
  return boardOnce;
}

/**
 * 받은 판 머리의 RA 초안 기록과 그것이 어느 대상 · 어느 판의 것인지(종합 보고서 화면이 쪽 밖에 쥔다). ra 가 undefined 면 답에 칸이 없었다 — 문이
 * 꺼진 박스다. version 은 「RA 초안으로 보내기」 가 싣는 판이다(화면이 보고 있는 판).
 */
export type HeldRa = { targetKey: string; version: number; ra: SynthReportRa | null | undefined };

/**
 * 시스템 공간에 올릴 수 있는 RA 초안 번호 — 지금 대상의 기록이고 다 실린(sent) 초안만. 문이 꺼진 박스(칸 없음) · 보낸 적 없음 · 덜 실림 ·
 * 다른 대상의 기록(옮긴 뒤 그 대상의 판을 아직 못 받았다)이면 null.
 */
export function postableDraft(held: HeldRa | null, targetKey: string): number | null {
  const ra = held !== null && held.targetKey === targetKey ? held.ra : null;
  return ra && ra.state === "sent" && typeof ra.report_id === "number" && ra.report_id > 0 ? ra.report_id : null;
}

/** 실패 답 → 사람에게 보일 한 줄. 포털 답 `{detail, code}` 의 detail 을 그대로 쓴다. */
async function failureText(res: Response, fallback: string): Promise<string> {
  if (res.status === 401) return "포털 로그인이 만료됐습니다 — 포털에서 다시 로그인한 뒤 다시 누르세요.";
  const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = body?.detail;
  return typeof detail === "string" && detail.trim() ? detail : `${fallback} (HTTP ${res.status})`;
}

async function call<T>(path: string, method: "GET" | "POST", fallback: string): Promise<T> {
  let res: Response;
  try {
    res = await portalFetch(path, method);
  } catch {
    throw new Error(`${fallback} — 포털에 닿지 못했습니다. 잠시 뒤 다시 누르세요.`);
  }
  if (!res.ok) throw new Error(await failureText(res, fallback));
  return (await res.json()) as T;
}

/** 올리면 어디에 몇 명에게 보이는지 — 실제로 게시하지 않는다. */
export function previewPost(reportId: number): Promise<PostPreview> {
  return call(`/agent/ra/reports/${reportId}/post-preview`, "GET", "게시 미리보기를 받지 못했습니다");
}

/** 사람이 미리보기를 보고 확인한 뒤 — 이 박스의 시스템 공간에 게시한다(게시판은 포털이 정한다 — 본문을 싣지 않는다). */
export function postReport(reportId: number): Promise<PostResult> {
  return call(`/agent/ra/reports/${reportId}/post`, "POST", "게시하지 못했습니다");
}

/** 카드의 자리 — 처음 · 기다림 · 확인(게시판 · 볼 사람 수) · 끝(게시함 · 이미 게시됨) · 실패. */
export type PostPhase =
  | { k: "idle" }
  | { k: "busy"; what: string }
  | { k: "confirm"; t: PostTarget }
  | { k: "done"; name: string; already: boolean }
  | { k: "error"; msg: string };

/** 미리보기 답 → 다음 자리(포털 심의 결과 카드 RaPostCard 와 같은 판정 · 같은 글). */
export function previewPhase(p: PostPreview): PostPhase {
  const t = p.targets.find((x) => x.slug === p.board);
  if (!t) return { k: "error", msg: "게시판을 찾지 못했습니다 — 운영 담당에게 알려 주세요." };
  if (t.already_mounted) return { k: "done", name: t.name, already: true };
  if (t.blocked || !p.ok) return { k: "error", msg: `이 게시판에는 올릴 수 없습니다 — ${t.blocked ?? "권한을 확인하세요"}` };
  return { k: "confirm", t };
}

export type PostApi = { preview: (reportId: number) => Promise<PostPreview>; post: (reportId: number) => Promise<PostResult> };

/**
 * 카드의 흐름 — 미리보기는 처음 자리에서만, 게시는 확인 자리에서만 부른다(확인 없이 POST 하지 않는다). 자리가 바뀔 때마다 `set` 으로 알린다.
 * 기다리는 동안에는 어느 것도 다시 부르지 않는다(두 번 누름).
 */
export function postFlow(reportId: number, set: (p: PostPhase) => void, api: PostApi = { preview: previewPost, post: postReport }) {
  let phase: PostPhase = { k: "idle" };
  const go = (next: PostPhase) => {
    phase = next;
    set(next);
  };
  const failed = (err: unknown, fallback: string): PostPhase => ({ k: "error", msg: err instanceof Error && err.message ? err.message : fallback });
  return {
    async ask(): Promise<void> {
      if (phase.k !== "idle") return;
      go({ k: "busy", what: "어디에 올라가는지 확인하는 중…" });
      try {
        go(previewPhase(await api.preview(reportId)));
      } catch (err) {
        go(failed(err, "미리보기를 받지 못했습니다"));
      }
    },
    async confirm(): Promise<void> {
      if (phase.k !== "confirm") return;
      go({ k: "busy", what: "게시하는 중…" });
      try {
        const r = await api.post(reportId);
        go({ k: "done", name: r.name, already: r.already });
      } catch (err) {
        go(failed(err, "게시하지 못했습니다"));
      }
    },
    /** [취소] · [다시] — 확인 · 실패 자리에서 처음으로. */
    reset(): void {
      if (phase.k === "confirm" || phase.k === "error") go({ k: "idle" });
    },
  };
}
