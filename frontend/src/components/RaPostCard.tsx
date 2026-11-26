// 종합 보고서 RA 초안의 「시스템 공간에 올리기」 — 미리보기(게시판 · 볼 사람 수)를 보여 주고 사람이 확인한 뒤에만 게시한다(포털 docs/ra-delib-standard RS-3)
import { useEffect, useMemo, useState } from "react";
import { knownPostBoard, postFlow, type PostPhase } from "../api/raPost";
import { Button, Mono, SubPanel } from "../ui/primitives";

/**
 * 이 박스가 심의 게시판을 정했을 때만 그린다. 게시판은 포털(박스 파일)이 정한다 — 화면은 고르지 않는다. 게시판은 처음 그릴 때 한 번 묻고(탭에
 * 한 번 — knownPostBoard), 미리보기 · 게시는 누를 때만 부른다.
 */
export function RaPostCard({ reportId }: { reportId: number }) {
  const [board, setBoard] = useState<string | null>(null);
  const [phase, setPhase] = useState<PostPhase>({ k: "idle" });
  const flow = useMemo(() => postFlow(reportId, setPhase), [reportId]);
  useEffect(() => {
    let live = true;
    void knownPostBoard().then((b) => live && setBoard(b));
    return () => {
      live = false;
    };
  }, []);
  return (
    <RaPostView
      board={board}
      reportId={reportId}
      phase={phase}
      onAsk={() => void flow.ask()}
      onConfirm={() => void flow.confirm()}
      onReset={flow.reset}
    />
  );
}

/** 카드의 그림 — 글은 포털 심의 결과 카드와 같다. board 가 null 이면 아무것도 그리지 않는다. */
export function RaPostView({
  board,
  reportId,
  phase,
  onAsk,
  onConfirm,
  onReset,
}: {
  board: string | null;
  reportId: number;
  phase: PostPhase;
  onAsk: () => void;
  onConfirm: () => void;
  onReset: () => void;
}) {
  if (!board) return null;
  return (
    <SubPanel
      className="mb-3"
      title={
        <>
          Report Archive 시스템 공간 · RA 초안 <Mono>#{reportId}</Mono>
        </>
      }
    >
      <div className="flex flex-col items-start gap-1 text-sm" aria-live="polite">
        {phase.k === "idle" ? (
          <>
            <span className="font-medium">심의 보고서 올리기</span>
            <span className="text-muted-foreground">올리기 전에 어느 게시판에 몇 명이 보는지 먼저 보여 줍니다.</span>
            <Button type="button" variant="outline" size="sm" onClick={onAsk}>
              시스템 공간에 올리기
            </Button>
          </>
        ) : null}
        {phase.k === "busy" ? <span className="text-muted-foreground">{phase.what}</span> : null}
        {phase.k === "confirm" ? (
          <>
            <span className="font-medium">
              「{phase.t.name}」 게시판{phase.t.audience != null ? ` — ${phase.t.audience}명이 보게 됩니다` : ""}
            </span>
            <span className="text-muted-foreground">게시한 뒤에는 작성자가 직접 내릴 수 없고 게시판 매니저의 승인이 필요합니다.</span>
            <span className="flex gap-2">
              <Button type="button" size="sm" onClick={onConfirm}>
                게시
              </Button>
              <Button type="button" variant="outline" size="sm" onClick={onReset}>
                취소
              </Button>
            </span>
          </>
        ) : null}
        {phase.k === "done" ? (
          <span className="font-medium">
            {phase.already ? `「${phase.name}」 에 이미 게시돼 있습니다` : `「${phase.name}」 에 게시했습니다`}
          </span>
        ) : null}
        {phase.k === "error" ? (
          <>
            <span className="text-destructive">{phase.msg}</span>
            <Button type="button" variant="outline" size="sm" onClick={onReset}>
              다시
            </Button>
          </>
        ) : null}
      </div>
    </SubPanel>
  );
}
