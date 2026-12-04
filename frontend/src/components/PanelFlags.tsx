// 패널 품질 표지 칸 — quality.flags 를 표지로 보이고, 외부 사례 DB 표지(conn_unregistered · conn_rate_limited)는 이름마다 '○○ 미연결' · '○○ 한도 초과' 로 푼다(포털 docs/siren-delib RK-12 화면 요청서)
import type { PanelQuality } from "../types";
import { Badge } from "./Badge";

/** 날 낱말(conn_unregistered)만으로는 잡 주인이 할 일을 모른다 — 이름과 할 일을 풍선 글로. 이름 목록이 없는 옛 답은 종전대로 낱말을 보인다. */
const NAMED: Record<string, { field: "conn_unregistered" | "conn_rate_limited"; label: string; title: string }> = {
  conn_unregistered: {
    field: "conn_unregistered",
    label: "미연결",
    title: "잡 주인이 포털 개인 토큰 › 외부 연결 에서 등록하면 다음 패널부터 실린다",
  },
  conn_rate_limited: {
    field: "conn_rate_limited",
    label: "한도 초과",
    title: "토큰 문제가 아니다 — 그 패널에서는 더 부르지 않았다",
  },
};

export function PanelFlags({ quality }: { quality: PanelQuality }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {(quality.flags ?? []).flatMap((f) => {
        const n = NAMED[f];
        const names = n ? (quality[n.field] ?? []) : [];
        if (n && names.length > 0)
          return names.map((name) => (
            <Badge key={`${f}:${name}`} tone="warn" title={n.title}>
              {`${name} ${n.label}`}
            </Badge>
          ));
        return [
          <Badge key={f} tone="warn">
            {f}
          </Badge>,
        ];
      })}
    </span>
  );
}
