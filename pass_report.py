"""Sum up reviews/_passes/passes.jsonl (pass_log.py) into the numbers a change to the
review is judged by. Read-only.

    python3 pass_report.py                          # everything recorded
    python3 pass_report.py --since 2027-01-01       # one period
    python3 pass_report.py --by prompts             # before / after a prompt change
    python3 pass_report.py --drops                  # each finding taken out, and why
    python3 pass_report.py --json
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PASSES = ROOT / "reviews" / "_passes" / "passes.jsonl"
DB = ROOT / "sentinel.db"
KINDS = ("lite", "deep", "appeal_confirm", "appeal", "guard", "old_injection")


def load(path: Path = PASSES, since: str | None = None, until: str | None = None
         ) -> tuple[list[dict], int]:
    """(events whose local date is in [since, until), unreadable line count)."""
    events, broken = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
            day = datetime.fromisoformat(event["at"]).astimezone().date().isoformat()
        except (ValueError, KeyError, TypeError):
            broken += 1
            continue
        if (since is None or day >= since) and (until is None or day < until):
            events.append(event)
    return events, broken


def confirmations(passes: list[dict]) -> list[dict]:
    """Deep passes that re-read an MR whose lite pass had just come back clean: the
    deep one directly after a finished lite one on the same head."""
    last: dict = {}
    found = []
    for p in passes:
        key = (p["mr_id"], p.get("head_sha"))
        before = last.get(key)
        if p["kind"] == "deep" and before and before["kind"] == "lite" and before["rc"] == 0:
            found.append(p)
        if p["kind"] in ("lite", "deep"):
            last[key] = p
    return found


def summarize(events: list[dict]) -> dict:
    passes = [e for e in events if e["event"] == "pass"]
    rounds = [e for e in events if e["event"] == "round"]
    kinds = {}
    for kind in KINDS:
        of = [p for p in passes if p["kind"] == kind]
        if not of:
            continue
        costs = [p["usage"]["cost_usd"] for p in of
                 if (p.get("usage") or {}).get("cost_usd") is not None]
        kinds[kind] = {
            "passes": len(of), "failed": sum(p["rc"] != 0 for p in of),
            "with_findings": sum(bool(p.get("findings")) for p in of),
            "findings": sum(len(p.get("findings") or []) for p in of),
            "avg_seconds": round(sum(p["seconds"] for p in of) / len(of), 1),
            "avg_cost_usd": round(sum(costs) / len(costs), 3) if costs else None,
            "cost_known": len(costs)}

    confirm = [p for p in confirmations(passes) if p["rc"] == 0]
    vetted = [p["vetting"] for p in passes if p.get("vetting")]
    verdicts = Counter(v.get("verdict") for x in vetted for v in x.get("verdicts") or [])
    dropped = Counter()
    for r in rounds:
        for why, items in (r.get("dropped") or {}).items():
            dropped[why] += len(items)
    return {"passes": kinds,
            "confirmation": {"passes": len(confirm),
                             "found_something": sum(bool(p.get("findings")) for p in confirm),
                             "findings": sum(len(p.get("findings") or []) for p in confirm)},
            "vetting": {"passes": len(vetted),
                        "status": dict(Counter(x["status"] for x in vetted)),
                        "keep": verdicts["keep"], "drop": verdicts["drop"]},
            "rounds": {"count": len(rounds),
                       "unfinished": sum(r["mode"] == "unfinished" for r in rounds),
                       "clean": sum(r["mode"] != "unfinished" and not r["findings"]
                                    for r in rounds),
                       "findings": sum(len(r["findings"]) for r in rounds),
                       "not_posted": sum(len(r["findings"]) - r["posted"] for r in rounds)},
            "dropped_by_script": dict(dropped)}


def outcomes(events: list[dict], db_path: Path = DB) -> dict | None:
    """How the comments these rounds posted ended, from the review history: "gate" and
    "review" -> {fixed, accept, ..., open, unknown}. None without a history db."""
    if not db_path.exists():
        return None
    result = {"review": Counter(), "gate": Counter()}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        seen = set()
        for r in events:
            if r["event"] != "round":
                continue
            for f in r["findings"]:
                key = (r["mr_id"], f.get("title"), f.get("file"))
                if key in seen:
                    continue
                seen.add(key)
                row = conn.execute(
                    "SELECT status, appeal_verdict FROM findings WHERE mr_id = ? "
                    "AND instr(body, ?) > 0 ORDER BY note_id DESC LIMIT 1",
                    (int(r["mr_id"]), f.get("title") or "")).fetchone()
                state = ("unknown" if row is None else
                         row[1] or ("closed" if row[0] == "closed" else "open"))
                result["gate" if f.get("gate") else "review"][state] += 1
    finally:
        conn.close()
    return {k: dict(v) for k, v in result.items()}


def drops(events: list[dict]) -> list[dict]:
    """Every finding taken out, by the skeptic or by a script."""
    rows = []
    for e in events:
        local = datetime.fromisoformat(e["at"]).astimezone().isoformat(timespec="seconds")
        where = {"at": local, "mr": f"{e.get('project')}!{e.get('iid')}"}
        for v in (e.get("vetting") or {}).get("verdicts") or []:
            if v.get("verdict") == "drop":
                rows.append({**where, "by": "skeptic", "severity": v.get("severity"),
                             "what": v.get("reason"), "log": e.get("log")})
        for why, items in (e.get("dropped") or {}).items():
            rows += [{**where, "by": why, "severity": f.get("severity"),
                      "what": f"{f.get('file')}:{f.get('line')} {f.get('title')}"} for f in items]
    return rows


def _percent(part: int, whole: int) -> str:
    return f"{part / whole:.0%}" if whole else "—"


def render(summary: dict, ended: dict | None) -> str:
    out = ["掃描(次數 / 失敗 / 有發現 / 發現數 / 平均秒數 / 平均花費)"]
    for kind, k in summary["passes"].items():
        cost = "未知" if k["avg_cost_usd"] is None else f"${k['avg_cost_usd']}"
        if k["avg_cost_usd"] is not None and k["cost_known"] < k["passes"]:
            cost += f"({k['passes'] - k['cost_known']} 次未知)"
        out.append(f"  {kind:<15}{k['passes']} / {k['failed']} / {k['with_findings']} / "
                   f"{k['findings']} / {k['avg_seconds']} / {cost}")
    c, v, r = summary["confirmation"], summary["vetting"], summary["rounds"]
    ruled = v["keep"] + v["drop"]
    out += [f"第二次掃描:{c['passes']} 次,{c['found_something']} 次多抓到"
            f"({_percent(c['found_something'], c['passes'])}),共 {c['findings']} 則",
            f"複查:派出 {v['passes'] - v['status'].get('none', 0)} / {v['passes']} 次,"
            f"刪 {v['drop']} / {ruled} 則({_percent(v['drop'], ruled)})"
            + (f";{v['status']['unreadable']} 次裁決讀不到,未計入"
               if v["status"].get("unreadable") else ""),
            f"review:{r['count']} 輪,乾淨 {r['clean']},沒跑完 {r['unfinished']},"
            f"留言 {r['findings']} 則,發送失敗 {r['not_posted']} 則",
            "程式刪掉的:" + ("、".join(f"{k} {n}" for k, n in summary["dropped_by_script"].items())
                        or "0 則")]
    if ended is None:
        out.append("留言結果:沒有 sentinel.db,無法統計")
    else:
        for who, states in ended.items():
            out.append(f"留言結果({who}):" + ("、".join(f"{k} {n}" for k, n in sorted(states.items()))
                                             or "0 則"))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", help="YYYY-MM-DD, inclusive")
    ap.add_argument("--until", help="YYYY-MM-DD, exclusive")
    ap.add_argument("--by", choices=("prompts", "commit"), help="one block per version")
    ap.add_argument("--drops", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for day in filter(None, (args.since, args.until)):
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            ap.error(f"not a date: {day}")

    try:
        events, broken = load(PASSES, args.since, args.until)
    except FileNotFoundError:
        print("還沒有任何掃描紀錄(下一次 review 開始才會產生)", file=sys.stderr)
        return 1
    if broken:
        print(f"注意:{broken} 行紀錄壞掉,沒有計入", file=sys.stderr)
    if args.drops:
        for row in drops(events):
            print(json.dumps(row, ensure_ascii=False) if args.json else
                  f"{row['at'][:16]} {row['mr']} [{row['by']}] {row['severity']} {row['what']}")
        return 0

    versions = list(dict.fromkeys(e[args.by] for e in events)) if args.by else [None]
    for version in versions:
        chosen = [e for e in events if version is None or e[args.by] == version]
        summary, ended = summarize(chosen), outcomes(chosen, DB)
        if args.json:
            print(json.dumps({"version": version, **summary, "outcomes": ended},
                             ensure_ascii=False))
        else:
            if version is not None:
                print(f"== {args.by} {version}(從 {chosen[0]['at'][:10]} 起)")
            print(render(summary, ended))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
