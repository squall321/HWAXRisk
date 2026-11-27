// 종합 보고서 — part 탭(본문 · 영역 · 메커니즘 · 부록) · 쪽 넘김 · 판 대조, 머리(제목 · 계기 · 시각 · 서술 정도), '다시 내기'(코드 조립 판) · '요약부터 다시'(종합 잡) · RA 초안(포털 m3-frontend-request 5절 · docs/ra-report-draft-frontend-request.md)
import { useCallback, useState } from "react";
import { Link } from "react-router-dom";
import { riskApi } from "../api/risk.api";
import { KeyValueTable } from "./DataTable";
import { ReportPager, isAbsent } from "./ReportPager";
import { ReviewErrorBanner } from "./ReviewErrorBanner";
import { SectionCard } from "./SectionCard";
import { EmptyBlock } from "./StateBlocks";
import { LockNote } from "./LockNote";
import { RaPostCard } from "./RaPostCard";
import { RaDraftCard } from "./RaDraftCard";
import { Banner, Button, Mono } from "../ui/primitives";
import { LIVE_STATES } from "../lib/reviewView";
import { narrativeNote, triggerLabel } from "../lib/reportView";
import { fmtEpoch } from "../format";
import { writeAccess } from "../lib/access";
import { useAsync } from "../hooks/useAsync";
import { postableDraft, type HeldRa } from "../api/raPost";
import { draftDoor } from "../api/raDraft";
import type { ChainStage, ProjectRole, ReportAssembled, SynthJobCreated, SynthPart } from "../types";

const PARTS: ReadonlyArray<{ part: SynthPart; label: string }> = [
  { part: "summary", label: "본문" },
  { part: "domains", label: "영역" },
  { part: "mechanisms", label: "메커니즘" },
  { part: "appendix", label: "부록" },
];

/**
 * 앱 사본이 정본이다(RA 투영은 M4). 표 · 수는 코드이고 서술만 LLM 이다. 판은 지금 판만 읽히고(version 은 대조 칸), 확인 · 쟁점 ·
 * 종합이 새 판을 세우면 다음 쪽부터 409 가 나 1쪽부터 다시 받는다.
 */
export function SynthReport({
  targetKey,
  stage,
  onChanged,
  role = null,
}: {
  targetKey: string;
  /** 진행판의 사슬 단계 — 살아 있는 종합 잡이 있으면 '요약부터 다시' 를 끈다(서버는 막지 않고 새 잡을 세운다). */
  stage: ChainStage | null;
  onChanged: () => void;
  /** 대상 과제의 내 역할(진행판 my_role) — 다시 내기 · 요약부터 다시는 편집자 이상이다(OI-2, 모르면 잠그지 않는다). */
  role?: ProjectRole | null;
}) {
  const access = writeAccess(role);
  const [nonce, setNonce] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [assembled, setAssembled] = useState<ReportAssembled | null>(null);
  const [synth, setSynth] = useState<SynthJobCreated | null>(null);
  // 받은 쪽의 머리에 실린 RA 초안 기록(문이 켜진 박스만) — 쪽을 넘겨도 「시스템 공간에 올리기」 카드가 그 자리에 남게 쪽 밖에 둔다. 어느 대상의
  // 기록인지 함께 쥔다 — 다른 대상으로 옮긴 뒤 그 대상의 판을 못 받았을 때 앞 대상의 초안을 올리지 않게.
  const [ra, setRa] = useState<HeldRa | null>(null);
  const draftId = postableDraft(ra, targetKey);
  // RA 초안의 문 — 판 답에 `ra` 칸이 있으면(null 이어도) 켜진 박스다. 꺼진 박스에서는 아무것도 그리지 않고 `/me` 도 묻지 않는다.
  const door = draftDoor(ra, targetKey);
  const me = useAsync((signal) => riskApi.getMe({ signal }), [], door !== null);
  // 초안 보내기가 「새 판이 섰다」 로 멈춰 보고서를 새 판으로 다시 읽었다 — 판마다 카드를 새로 세우므로 그 까닭은 카드 밖에 둔다(어느 대상의
  // 것인지 함께 쥐고, 다시 누르면 지운다).
  const [moved, setMoved] = useState<{ targetKey: string; text: string } | null>(null);
  const movedNote = moved !== null && moved.targetKey === targetKey ? moved.text : null;
  /** 그 판의 1쪽을 다시 읽어 `ra` 만 고친다 — 보내는 동안의 진행 · 끝난 뒤의 상태 줄. 판이 바뀌었으면(409) · 끊기면 앞 값을 둔다. */
  const rereadRa = useCallback(
    (version: number) => {
      riskApi.getReport(targetKey, { part: "summary", page: 1, version }).then(
        (data) => setRa({ targetKey, version: data.version, ra: data.ra }),
        () => undefined,
      );
    },
    [targetKey],
  );
  const synthLive = stage !== null && stage.mode === "synth" && LIVE_STATES.has(stage.state);

  async function assemble() {
    setBusy(true);
    setError(null);
    setSynth(null);
    try {
      const out = await riskApi.assembleReport(targetKey);
      setAssembled(out);
      setNonce((n) => n + 1);
      onChanged();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  async function refresh() {
    setBusy(true);
    setError(null);
    setAssembled(null);
    try {
      setSynth(await riskApi.createSynthJob(targetKey));
      onChanged();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <SectionCard
      title="종합 보고서"
      subtitle="사슬의 단계마다 앱이 판을 세웁니다(앱 사본이 정본). 표 · 수는 코드이고 서술만 LLM 입니다."
      actions={
        <>
          <Button type="button" variant="outline" size="sm" onClick={assemble} disabled={busy || !access.allowed}
                  title={access.reason ?? undefined}>
            다시 내기
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={refresh}
            disabled={busy || synthLive || !access.allowed}
            title={synthLive ? "살아 있는 종합 잡이 있습니다 — 그 잡이 끝난 뒤 다시 냅니다." : access.reason ?? undefined}
          >
            요약부터 다시
          </Button>
        </>
      }
    >
      <LockNote access={access} />
      <ReviewErrorBanner error={error} />
      {synthLive ? (
        <p className="m-0 mb-2 text-sm text-muted-foreground">
          종합 잡 <Mono>{stage?.job_id}</Mono> 이 살아 있어 '요약부터 다시' 를 껐습니다.
        </p>
      ) : null}
      {assembled ? (
        <Banner
          tone="info"
          live="status"
          title={
            assembled.created
              ? `코드 조립 판 v${assembled.version_no} 를 세웠습니다(${assembled.pages_n}쪽).`
              : `직전 판과 내용이 같아 새 판을 만들지 않았습니다 — v${assembled.version_no}.`
          }
          detail={assembled.level_label}
        />
      ) : null}
      {synth ? (
        <Banner
          tone={synth.error ? "warn" : "info"}
          live="status"
          title={synth.created ? `종합 잡 ${synth.job_id} 을 세웠습니다 — 영역 요약 → 과제 종합 → 판.` : `대기 중인 종합 잡 ${synth.job_id} 이 이어 받습니다.`}
          detail={synth.error ?? undefined}
        >
          {synth.error?.startsWith("pat_unavailable") ? (
            <Link to="/settings" className="text-sm underline underline-offset-4">
              설정에서 PAT 등록
            </Link>
          ) : null}
        </Banner>
      ) : null}
      {movedNote ? (
        <Banner tone="warn" live="status" title={movedNote} detail="보고서를 새 판으로 다시 읽었습니다 — 새 판을 본 뒤 다시 보내세요." />
      ) : null}
      {door !== null ? (
        <RaDraftCard
          key={`${targetKey}#v${door.version}`}
          targetKey={targetKey}
          version={door.version}
          ra={door.ra}
          canEdit={access.allowed}
          me={me.data?.email ?? null}
          reread={() => rereadRa(door.version)}
          onSend={() => setMoved(null)}
          moved={(detail) => {
            setMoved({ targetKey, text: detail });
            setNonce((n) => n + 1);
          }}
        />
      ) : null}
      {draftId !== null ? <RaPostCard key={draftId} reportId={draftId} /> : null}
      <ReportPager
        key={`${targetKey}#${nonce}`}
        idPrefix="synth-report"
        loadKey={`${targetKey}#${nonce}`}
        parts={PARTS}
        load={(query, signal) =>
          // 실패(끊김 · 쪽 넘김 중 끊은 요청)에는 앞 값을 둔다 — 지우면 카드가 내려갔다 다시 서며 확인 · 게시 결과를 잃는다. 새 판(409 · 다시 내기)은
          // 1쪽을 다시 받아 그 판의 값으로 덮는다.
          riskApi.getReport(targetKey, query, { signal }).then((data) => {
            setRa({ targetKey, version: data.version, ra: data.ra });
            return data;
          })
        }
        absent={(err) =>
          isAbsent(err, "report_absent") ? (
            <EmptyBlock
              title="이 대상에는 종합 보고서 판이 아직 없습니다."
              hint="사슬이 단계마다 판을 세웁니다. 지금 원장으로 바로 만들려면 '다시 내기'(코드 조립 판)를 누릅니다."
            />
          ) : null
        }
        header={(data) => (
          <div className="flex flex-col gap-2">
            <p className="m-0 text-sm font-semibold">{data.title}</p>
            <KeyValueTable
              rows={[
                { label: "완결 표기", hint: "level_label", value: data.level_label },
                { label: "계기", hint: "trigger", value: `${triggerLabel(data.trigger)} (${data.trigger})` },
                { label: "만든 시각", hint: "created_at", value: fmtEpoch(data.created_at) },
                { label: "판", hint: "version · report_uid", value: <span>v{data.version} · <Mono>{data.report_uid}</Mono></span> },
              ]}
            />
            {narrativeNote(data.narrative_state) ? (
              <Banner tone="warn" live="none" title={narrativeNote(data.narrative_state) as string} />
            ) : null}
          </div>
        )}
      />
    </SectionCard>
  );
}
