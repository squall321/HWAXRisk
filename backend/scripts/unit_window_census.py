#!/usr/bin/env python3
# 리스크 앱 원장의 검토 단위를 엔진 식으로 재 1M · 20만 창에서 단위 몫 넘음 · 단위 쪽(홀로 창 초과) · 머리 위험을 세는 읽기 전용 측정
"""포털 docs/risk-200k 체크리스트 W0 '운영 단위 크기 분포' 줄의 측정이다 — 단위 쪽 나누기(W-D22)의 문턱이 운영 단위에 맞는지 cae00 에서 본다.

방법 — 원장(`risk_review.db`)을 읽기 전용(`file:…?mode=ro`)으로 열고, 활성 빌드가 있는 대상마다 검토 단위를 앱이 엔진에 보내는 꼴로
짓는다(`units.payload_of` + 실호출 근거 `units._with_live` + 대상 수준 결측 — 전문가마다 결측 줄에 붙는 실마리 한 마디는 뺀다). 그 꼴을
엔진(형제 리포 HWAXAgentServer)의 `card_review.unit_size` 로 잰다. 창마다 엔진 `limits()` 로 —

- 몫 안      `unit_body_max` 이하 — 종전 그대로다
- 몫 넘음    단위 홀로 자리(`card_review.unit_room`) 이하 — 창 안이다. 카드와 함께 넘치면 카드를 단위에 맞게 조각 낸다(W-D16)
- 쪽         단위 홀로 자리 초과 — run 이 단위를 쪽으로 나눠 부른다(W-D22). 그 전 엔진에서는 계획이 oversize 로 내고 잡이 멈췄다
- 머리 위험  머리(제목 · 요약 · 읽는 법 · 결측)와 쪽 머리 몫(`card_review.unit_page_base`)이 쪽 자리의 바닥(단위 몫)에서 줄 자리
             (`UNIT_PAGE_ITEM_FLOOR`)를 못 남긴다 — 그 단위가 쪽 자리가 좁은 호출을 만나면 쪽으로도 못 나눈다(over_budget)

쪽 수는 두 어림이다 — 쪽 자리를 단위 홀로 자리로(반드시 전문인 카드가 없는 카드 밖 호출 — 가장 적다) · 단위 몫으로(바닥 — 가장 많다)
셈한다. 실제 쪽 수는 그 호출에 실린 카드에 달려 그 사이다(에이전트 서버 로그의 '단위 쪽 n개').

읽기만 한다 — 원장은 읽기 전용 연결이고, 앱 모듈을 들일 때 앱 설정이 운영 데이터 디렉터리를 건드리지 않게 빈 임시 디렉터리를
HWAXRISK_DATA_DIR 로 준다(끝나면 지운다). 원장의 과제 · 부품 이름과 줄 글은 싣지 않는다 — 대상 키(diff 해시) · 단위 id · 글자 수만.

사용(리포 루트에서 — 엔진 모듈과 앱 모듈을 함께 들인다. 엔진 venv 의 python 이 가장 확실하다(앱의 단위 모듈은 그 venv 로도 들어온다).

    ../HWAXAgentServer/.venv/bin/python backend/scripts/unit_window_census.py --out /tmp/units.json

- `--db` 원장(기본 — HWAXRISK_DATA_DIR · HEAX_DATA_DIR 의 risk_review.db, 없으면 형제 ../HEAXHub/var/app_data/hwax_risk/risk_review.db)
- `--engine` 엔진 리포(기본 형제 ../HWAXAgentServer)
- `--windows 1M=1048576:0,200k=200000:0,200k-32k=200000:32000` 창 이름=창 토큰:출력 상한(0 = 엔진 기본 셈). 박스 손잡이(CARD_REVIEW_*)
  는 읽지 않는다 — 같은 원장이면 어느 박스에서 돌려도 같은 수다. 박스의 실제 출력 상한으로 보려면 창을 하나 더 준다
- `--targets k1,k2` 고른 대상만 · `--per-unit` 단위마다의 행 · `--top N` 큰 단위 N개(기본 10)
- 종료 0 잼(못 읽은 대상은 `skipped` 에 까닭과 함께) · 2 잴 수 없음(원장 · 엔진 · 앱 모듈을 못 열었다)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

OK, CANT_MEASURE = 0, 2
REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"
DEFAULT_ENGINE = REPO_ROOT.parent / "HWAXAgentServer"
DEFAULT_DB = REPO_ROOT.parent / "HEAXHub" / "var" / "app_data" / "hwax_risk" / "risk_review.db"
DB_FILENAME = "risk_review.db"
DEFAULT_WINDOWS = "1M=1048576:0,200k=200000:0,200k-32k=200000:32000"
BUCKETS = ("within", "soft_over", "paged")


class CantMeasure(Exception):
    """잴 수 없다 — 까닭을 사람이 읽는 글로 싣는다."""


class ReadOnlyStore:
    """앱의 단위 조회 함수가 쓰는 query · query_one 만 있는 읽기 전용 연결(쓰는 메서드가 없다 — 부르면 AttributeError 로 드러난다)."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            raise CantMeasure(f"원장 파일이 없다 — {path}(--db 로 준다)")
        try:
            self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("SELECT 1 FROM rr_targets LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            raise CantMeasure(f"원장을 읽기 전용으로 열지 못했다({exc}) — {path}") from exc

    def query(self, sql: str, params: Any = ()) -> list:
        return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: Any = ()):
        return self.conn.execute(sql, params).fetchone()

    def close(self) -> None:
        self.conn.close()


def default_db(env=os.environ) -> Path:
    raw = env.get("HWAXRISK_DATA_DIR") or env.get("HEAX_DATA_DIR")
    return Path(raw) / DB_FILENAME if raw else DEFAULT_DB


def load_engine(engine_dir: Path) -> tuple[Any, dict]:
    """엔진의 card_review 를 들이고 판 정보를 돌려준다. 단위 쪽(W-D22) 전의 엔진이면 잴 수 없다(문턱의 뜻이 다르다)."""
    if not (engine_dir / "card_review.py").is_file():
        raise CantMeasure(f"엔진 리포를 못 찾았다 — {engine_dir}/card_review.py 가 없다(--engine 으로 준다)")
    sys.path.insert(0, str(engine_dir))
    try:
        import card_review  # noqa: PLC0415 — 형제 리포의 모듈이라 경로를 넣은 뒤에 들인다.
    except Exception as exc:  # noqa: BLE001 — 엔진 의존성이 없는 python 이면 까닭과 함께 멈춘다
        raise CantMeasure(f"엔진 모듈을 들이지 못했다({type(exc).__name__}: {exc}) — 엔진 venv 의 python 으로 돌린다") from exc
    lacking = [n for n in ("limits", "unit_size", "unit_room", "unit_page_base", "UNIT_PAGE_ITEM_FLOOR")
               if not hasattr(card_review, n)]
    if lacking:
        raise CantMeasure(f"엔진이 이 측정보다 낡았다 — {', '.join(lacking)} 이 없다(포털 docs/risk-200k W-D22 의 엔진이 필요하다)")
    try:
        commit = subprocess.run(["git", "-C", str(engine_dir), "rev-parse", "--short", "HEAD"], capture_output=True,
                                text=True, timeout=10, check=False).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        commit = None
    return card_review, {"dir": str(engine_dir), "commit": commit, "api_rev": card_review.API_REV,
                         "limits_formula_rev": card_review.LIMITS_FORMULA_REV}


def load_app_units() -> Any:
    """앱의 단위 모듈 — 앱 설정은 들일 때 데이터 디렉터리를 만들고 손잡이 파일을 읽는다. 운영 자리를 건드리지 않게 호출자가
    HWAXRISK_DATA_DIR 을 빈 임시 디렉터리로 먼저 정한다(main)."""
    sys.path.insert(0, str(BACKEND))
    try:
        from app import units  # noqa: PLC0415 — 데이터 디렉터리를 정한 뒤에 들인다
    except Exception as exc:  # noqa: BLE001
        raise CantMeasure(f"앱의 단위 모듈을 들이지 못했다({type(exc).__name__}: {exc})") from exc
    lacking = [n for n in ("load_units", "active_build", "payload_of", "_row_of", "_unit_of", "_evidence_of", "_with_live",
                           "_target_missing") if not hasattr(units, n)]
    if lacking:
        raise CantMeasure(f"앱의 단위 모듈에 {', '.join(lacking)} 이 없다 — 이 스크립트를 앱 판에 맞춰 고친다")
    return units


def parse_windows(text: str) -> list[tuple[str, int, int]]:
    out = []
    for part in (p.strip() for p in text.split(",") if p.strip()):
        name, _, spec = part.partition("=")
        ctx, _, mt = spec.partition(":")
        if not name or not ctx.strip().isdigit() or (mt and not mt.strip().isdigit()):
            raise ValueError(f"창 표기가 틀렸다 — '{part}'(이름=창 토큰:출력 상한)")
        out.append((name.strip(), int(ctx), int(mt or 0)))
    if not out:
        raise ValueError("창이 하나도 없다")
    return out


def _quant(values: list[int]) -> dict:
    if not values:
        return {"n": 0}
    s = sorted(values)

    def q(p: float) -> int:
        return s[min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))]

    return {"n": len(s), "p50": q(0.50), "p90": q(0.90), "p99": q(0.99), "max": s[-1], "mean": int(statistics.fmean(s))}


def unit_rows(store: ReadOnlyStore, units: Any, cr: Any, targets: list[str] | None) -> tuple[list[dict], list[dict], int]:
    """검토 단위마다 {target_key, unit_id, chars, head, base, line_max, parts{lines, context, evidence}} — 원장 글은 싣지 않는다."""
    keys = [r["target_key"] for r in store.query("SELECT target_key FROM rr_targets ORDER BY target_key")]
    if targets:
        keys = [k for k in keys if k in set(targets)]
    rows, skipped = [], []
    for key in keys:
        try:
            build = units.active_build(store, key)
            if build is None:
                skipped.append({"target_key": key, "why": "활성 빌드 없음(단위를 세우지 않았다)"})
                continue
            for unit in units.load_units(store, key, reviewable_only=True):
                uid = unit["unit_id"]
                row = units._row_of(store, key, uid)
                payload = units.payload_of(units._unit_of(row), units._evidence_of(row))
                units._with_live(payload, store, key, uid)
                payload["missing"] = units._target_missing(store, key, build.get("blocked_by"))
                head = {k: v for k, v in payload.items() if k not in ("lines", "context", "evidence")}
                items = [(part, x) for part in ("lines", "context", "evidence") for x in payload.get(part) or ()]
                per = cr.UNIT_SIZE["per_line"]
                cost = [len(str(x.get("text") or "")) + len(str(x.get("ref") or "")) + per for _p, x in items]
                rows.append({"target_key": key, "unit_id": uid, "chars": cr.unit_size(payload), "head": cr.unit_size(head),
                             "base": cr.unit_page_base(payload), "line_max": max(cost, default=0),
                             "parts": {part: {"n": sum(1 for p, _x in items if p == part),
                                              "chars": sum(c for (p, _x), c in zip(items, cost) if p == part)}
                                       for part in ("lines", "context", "evidence")}})
        except Exception as exc:  # noqa: BLE001 — 대상 하나를 못 읽어도 나머지는 잰다(까닭을 남긴다)
            skipped.append({"target_key": key, "why": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return rows, skipped, len(keys)


def classify(rows: list[dict], cr: Any, windows: list[tuple[str, int, int]], top: int) -> tuple[list[dict], dict]:
    info, by = [], {}
    floor = int(cr.UNIT_PAGE_ITEM_FLOOR)
    for name, ctx, mt in windows:
        lim = cr.limits(ctx, "census", mt, env={})
        ubm, room = int(lim["unit_body_max"]), int(cr.unit_room(lim))
        info.append({"name": name, "ctx_tokens": ctx, "max_tokens": mt, "p_hard": lim["p_hard"], "unit_body_max": ubm,
                     "unit_room": room})
        out = {b: 0 for b in BUCKETS}
        out.update(head_risk=0, pages_min=0, pages_max=0, pages_max_unknown=0)
        paged = []
        for r in rows:
            n, base = r["chars"], r["base"]
            bucket = "within" if n <= ubm else ("soft_over" if n <= room else "paged")
            out[bucket] += 1
            risk = base + floor > ubm
            out["head_risk"] += int(risk)
            if bucket != "paged":
                continue
            body = max(1, n - r["head"])
            lo = math.ceil(body / max(1, room - base))
            hi = math.ceil(body / (ubm - base)) if ubm - base >= floor else None
            out["pages_min"] += lo
            if hi is None:
                out["pages_max_unknown"] += 1
            else:
                out["pages_max"] += hi
            paged.append({"target_key": r["target_key"], "unit_id": r["unit_id"], "chars": n, "pages_min": lo,
                          "pages_max": hi, "head_risk": risk})
        out["paged_units"] = sorted(paged, key=lambda x: -x["chars"])[:top]
        by[name] = out
    return info, by


def run(store: ReadOnlyStore, units: Any, cr: Any, windows: list[tuple[str, int, int]], *, targets: list[str] | None = None,
        top: int = 10, per_unit: bool = False) -> dict:
    rows, skipped, n_targets = unit_rows(store, units, cr, targets)
    info, by = classify(rows, cr, windows, top)
    biggest = max(rows, key=lambda r: r["line_max"], default=None)
    result = {
        "windows": info,
        "targets": {"selected": n_targets, "measured": n_targets - len(skipped), "skipped": skipped},
        "units": len(rows),
        "sizes": _quant([r["chars"] for r in rows]),
        "head": _quant([r["head"] for r in rows]),
        "line_max": ({"chars": biggest["line_max"], "target_key": biggest["target_key"], "unit_id": biggest["unit_id"]}
                     if biggest else None),
        "parts": {part: _quant([r["parts"][part]["chars"] for r in rows]) for part in ("lines", "context", "evidence")},
        "by_window": by,
        "top": [{k: r[k] for k in ("target_key", "unit_id", "chars", "head", "line_max", "parts")}
                for r in sorted(rows, key=lambda r: -r["chars"])[:top]],
    }
    if per_unit:
        result["per_unit"] = rows
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unit_window_census", description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--engine", type=Path, default=DEFAULT_ENGINE)
    parser.add_argument("--windows", default=DEFAULT_WINDOWS, help="이름=창:출력상한,…")
    parser.add_argument("--targets", default="", help="쉼표로 고른 대상 키(전부 대신)")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--per-unit", action="store_true")
    parser.add_argument("--out", type=Path, default=None, help="JSON 을 이 파일로(없으면 표준 출력)")
    args = parser.parse_args(argv)
    db = (args.db or default_db()).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="unit-census-") as scratch:
        # 앱 설정이 들일 때 만드는 데이터 디렉터리를 운영 자리 대신 빈 임시 디렉터리로 — 원장은 아래에서 따로 읽기 전용으로 연다.
        os.environ["HWAXRISK_DATA_DIR"] = scratch
        os.environ.pop("HEAX_DATA_DIR", None)
        store = None
        try:
            windows = parse_windows(args.windows)
            cr, engine = load_engine(args.engine.resolve())
            units = load_app_units()
            store = ReadOnlyStore(db)
            result = run(store, units, cr, windows, targets=[t.strip() for t in args.targets.split(",") if t.strip()] or None,
                         top=max(0, args.top), per_unit=args.per_unit)
        except (CantMeasure, ValueError) as exc:
            print(f"[잴 수 없음] {exc}", file=sys.stderr)
            return CANT_MEASURE
        finally:
            if store is not None:
                store.close()
    result = {"db": str(db), "engine": engine, **result}
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
        line = " · ".join(f"{w['name']} 쪽 {result['by_window'][w['name']]['paged']}" for w in result["windows"])
        print(f"[잼] 단위 {result['units']}개(대상 {result['targets']['measured']}/{result['targets']['selected']}) — {line} → {args.out}",
              file=sys.stderr)
    else:
        print(text)
    return OK


if __name__ == "__main__":
    sys.exit(main())
