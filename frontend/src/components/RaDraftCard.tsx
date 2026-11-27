// 종합 보고서의 「RA 초안으로 보내기」 — 상태 줄(원장 ra) · 편집자 이상의 단추 · 보내는 동안의 진행 · 포털 답의 글(docs/ra-report-draft-frontend-request.md)
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  draftAction,
  draftFlow,
  draftStatus,
  failureView,
  raReportHref,
  type DraftPhase,
  type DraftSent,
} from "../api/raDraft";
import { POLL_MS } from "../hooks/useAsync";
import { Button, Mono, SubPanel } from "../ui/primitives";
import type { SynthReportRa } from "../types";

const ORPHAN_NOTE = "앞 시도가 RA 에 초안을 남겼을 수 있습니다 — RA 의 내 공간에 같은 제목의 초안이 둘이면 하나를 지우세요.";

/**
 * 문이 켜진 박스에서만 그린다(부르는 쪽이 판 답의 `ra` 칸으로 가른다). 대상 · 판마다 하나다(판이 바뀌면 부르는 쪽이 다시 마운트한다). 보내는 동안
 * 보고서를 몇 초마다 다시 읽어 실린 쪽 수를 보이고, 끝나면 한 번 더 읽는다 — 다 실리면 「시스템 공간에 올리기」 카드가 저절로 선다.
 */
export function RaDraftCard({
  targetKey,
  version,
  ra,
  canEdit,
  me,
  reread,
  moved,
  onSend,
}: {
  targetKey: string;
  version: number;
  ra: SynthReportRa | null;
  /** 편집자 이상(진행판 my_role — 모르면 서버가 가른다). */
  canEdit: boolean;
  /** 보는 사람의 메일(`/me`) — 모르면 null(「by 가 아니다」 를 단정하지 않는다). */
  me: string | null;
  reread: () => void;
  moved: (detail: string) => void;
  /** 단추를 눌렀다(부르는 쪽이 앞 판의 까닭 줄을 지운다). */
  onSend?: () => void;
}) {
  const [phase, setPhase] = useState<DraftPhase>({ k: "idle" });
  const hooks = useRef({ reread, moved });
  hooks.current = { reread, moved };
  const flow = useMemo(
    () => draftFlow(targetKey, setPhase, { reread: () => hooks.current.reread(), moved: (d) => hooks.current.moved(d) }),
    [targetKey],
  );
  const sending = phase.k === "sending";
  useEffect(() => {
    if (!sending) return;
    const id = setInterval(() => hooks.current.reread(), POLL_MS);
    return () => clearInterval(id);
  }, [sending]);
  return (
    <RaDraftView
      ra={ra}
      phase={phase}
      canEdit={canEdit}
      me={me}
      nowSec={Math.floor(Date.now() / 1000)}
      onSend={() => {
        onSend?.();
        void flow.send(version);
      }}
      onReset={flow.reset}
    />
  );
}

function DraftLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="underline underline-offset-4">
      {children}
    </a>
  );
}

/** 끝 자리 — link 가 거짓이면 RA 링크를 뺀다(다시 읽은 상태 줄이 이미 링크를 보인다). */
function SentLine({ res, link }: { res: DraftSent; link: boolean }) {
  const href = link ? raReportHref(res.url, res.report_id) : null;
  const head = res.already
    ? `이미 보낸 판입니다 — RA 초안 #${res.report_id}(${res.pages_sent}/${res.pages_total}쪽)`
    : res.created
      ? `RA 초안 #${res.report_id} 을 만들었습니다 — ${res.pages_total}쪽`
      : `RA 초안 #${res.report_id} 에 이어 실었습니다 — ${res.pages_total}쪽`;
  return (
    <>
      <span className="font-medium">{head}</span>
      {href ? <DraftLink href={href}>Report Archive 에서 열기</DraftLink> : null}
      {res.warnings.length ? (
        <ul className="m-0 list-disc pl-5 text-muted-foreground">
          {res.warnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      ) : null}
      {res.orphan_possible ? <span className="text-warn-foreground dark:text-warn">{ORPHAN_NOTE}</span> : null}
    </>
  );
}

/** 카드의 그림. 보일 것이 없으면(보는 사람이 편집자가 아니고 보낸 기록도 없다) 아무것도 그리지 않는다. */
export function RaDraftView({
  ra,
  phase,
  canEdit,
  me,
  nowSec,
  onSend,
  onReset,
}: {
  ra: SynthReportRa | null;
  phase: DraftPhase;
  canEdit: boolean;
  me: string | null;
  nowSec: number;
  onSend: () => void;
  onReset: () => void;
}) {
  const sending = phase.k === "sending";
  // 내가 보내는 동안에는 상태 줄 대신 진행 줄을 보인다(같은 원장을 두 번 말하지 않는다).
  const status = sending ? null : draftStatus(ra, me);
  const action = phase.k === "idle" || phase.k === "failed" || sending ? draftAction(ra, { canEdit, me, nowSec }) : null;
  const progress = sending && ra?.state === "sending" && ra.pages_total ? ` ${ra.pages_sent ?? 0}/${ra.pages_total}쪽` : "";
  if (!status && !action && phase.k === "idle") return null;
  return (
    <SubPanel className="mb-3" title="Report Archive 초안">
      <div className="flex flex-col items-start gap-1 text-sm" aria-live="polite">
        {status ? (
          <span className="flex flex-wrap items-baseline gap-x-2">
            <span>{status.text}</span>
            {status.href ? <DraftLink href={status.href}>RA 에서 열기</DraftLink> : null}
            {status.note ? <span className="text-muted-foreground">{status.note}</span> : null}
          </span>
        ) : null}
        {action || sending ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onSend}
            disabled={sending || !action?.enabled}
            title={action?.reason ?? undefined}
          >
            {sending ? "보내는 중…" : action?.label}
          </Button>
        ) : null}
        {sending ? (
          <span className="text-muted-foreground">
            RA 에 싣는 중{progress} — 쪽이 많으면 수십 초 걸립니다. 창을 닫아도 보내기는 끝까지 갑니다.
          </span>
        ) : null}
        {phase.k === "done" ? <SentLine res={phase.res} link={!status?.href} /> : null}
        {phase.k === "off" ? <span className="text-muted-foreground">{phase.detail}</span> : null}
        {phase.k === "failed" ? <FailedLines phase={phase} onReset={onReset} /> : null}
      </div>
    </SubPanel>
  );
}

function FailedLines({ phase, onReset }: { phase: Extract<DraftPhase, { k: "failed" }>; onReset: () => void }) {
  const v = failureView(phase.fail);
  return (
    <>
      <span className="text-destructive">{v.text}</span>
      {v.link ? <DraftLink href={v.link.href}>{v.link.label}</DraftLink> : null}
      {v.partial ? (
        <span>
          {v.partial}
          {v.draftHref ? (
            <>
              {" "}
              · <DraftLink href={v.draftHref}>RA 에서 열기</DraftLink>
            </>
          ) : null}
        </span>
      ) : null}
      {v.template ? (
        <span className="text-muted-foreground">
          템플릿 <Mono>{v.template}</Mono>
        </span>
      ) : null}
      {v.warnings.length ? (
        <ul className="m-0 list-disc pl-5 text-muted-foreground">
          {v.warnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      ) : null}
      {v.reread ? <span className="text-muted-foreground">보고서를 새 판으로 다시 읽었습니다 — 새 판을 본 뒤 다시 누르세요.</span> : null}
      <Button type="button" variant="ghost" size="sm" onClick={onReset}>
        닫기
      </Button>
    </>
  );
}
