"""What every model pass saw, dropped and cost: the numbers a prompt, model or flow
change is judged by (pass_report.py sums them up).

One JSON line per event in reviews/_passes/passes.jsonl, plus each pass's raw CLI log.
Kept out of reviews/<mr_id>/ on purpose: that is the model's working directory, and a
confirmation pass that can read the first pass's conclusions is no longer independent.

Recording never raises: a review must not fail over its own bookkeeping. What could
not be read is recorded as such ("unreadable"), never as "nothing happened".
"""
import fcntl
import hashlib
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("mr_sentinel.pass_log")

FINDING_KEYS = ("severity", "category", "title", "file", "line", "gate", "confidence")
SKEPTIC = "skeptic"


def passes_dir(work_dir: Path) -> Path:
    return Path(work_dir).parent / "_passes"


def now() -> datetime:
    return datetime.now(timezone.utc)


def keep_raw(work_dir: Path, raw_log: Path, kind: str) -> Path | None:
    """Copy one pass's raw output to a path no later pass reuses."""
    try:
        folder = passes_dir(work_dir) / "logs" / Path(work_dir).name
        folder.mkdir(parents=True, exist_ok=True)
        return Path(shutil.copyfile(raw_log, folder / f"{now():%Y%m%dT%H%M%S_%f}-{kind}.log"))
    except OSError:
        log.exception("raw log %s not kept", raw_log)
        return None


def brief(findings) -> list[dict]:
    return [{k: f[k] for k in FINDING_KEYS if f.get(k) is not None}
            for f in findings or [] if isinstance(f, dict)]


def without(before: list, after: list) -> list:
    """Items of `before` the filter that produced `after` took out (by identity)."""
    kept = {id(f) for f in after}
    return [f for f in before if id(f) not in kept]


def code_version() -> dict:
    """`prompts` also moves on an uncommitted prompt edit, which `commit` misses."""
    digest = hashlib.sha256()
    for path in sorted((ROOT / "prompts").glob("*.md")):
        digest.update(path.name.encode() + path.read_bytes())
    return {"commit": _head_commit(ROOT), "prompts": digest.hexdigest()[:8]}


def _head_commit(root: Path) -> str:
    try:
        git = root / ".git"
        if git.is_file():                       # a linked worktree
            git = Path(git.read_text().split("gitdir:", 1)[1].strip())
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:8]
        ref = head[5:]
        common = git / "commondir"
        base = (git / common.read_text().strip()) if common.exists() else git
        if (base / ref).exists():
            return (base / ref).read_text().strip()[:8]
        for line in (base / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line[:8]
    except (OSError, IndexError):
        pass
    return "unknown"


def record(work_dir: Path, event: str, **fields) -> None:
    try:
        folder = passes_dir(work_dir)
        folder.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": now().isoformat(timespec="seconds"), "event": event,
                           "mr_id": Path(work_dir).name, **code_version(), **fields},
                          ensure_ascii=False)
        with open(folder / "passes.jsonl", "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)       # guard batches and other MRs write too
            f.write(line + "\n")
    except Exception:
        log.exception("pass record (%s) of MR id %s not written", event, Path(work_dir).name)


def record_pass(work_dir: Path, *, kind: str, engine: str, context_file: Path,
                output_file: Path, rc: int, seconds: float, models: dict,
                usage: dict | None = None, vetting: dict | None = None,
                raw_log: Path | None = None) -> None:
    """One model pass. `kind`: lite | deep | appeal_confirm | appeal | guard | old_injection."""
    try:
        context, output = _read_json(context_file), _read_json(output_file) if rc == 0 else {}
        findings, verdicts = output.get("findings"), output.get("verdicts")
        record(work_dir, "pass", kind=kind, engine=engine, rc=rc, seconds=round(seconds, 1),
               models=models, project=context.get("project") or (context.get("mr") or {}).get("project"),
               iid=context.get("iid") or (context.get("mr") or {}).get("iid"),
               head_sha=(context.get("diff_refs") or {}).get("head_sha"),
               stats=context.get("stats"),
               findings=brief(findings) if isinstance(findings, list) else None,
               verdicts=[{k: v.get(k) for k in ("id", "verdict", "fixed")} for v in verdicts
                         if isinstance(v, dict)] if isinstance(verdicts, list) else None,
               usage=usage, vetting=vetting, log=str(raw_log) if raw_log else None)
    except Exception:
        log.exception("%s pass of MR id %s not recorded", kind, Path(work_dir).name)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


CONFIRM_CONTEXT = "confirm_context.json"        # appeal.DEEP_GATE_CONTEXT


def review_kind(context_file: Path, mode: str) -> str:
    return "appeal_confirm" if Path(context_file).name == CONFIRM_CONTEXT else mode


# ---------- Claude Code ----------


def record_claude(work_dir: Path, *, kind: str, raw_log: Path, models: dict, **fields) -> None:
    try:
        result = claude_result(raw_log)
        can_vet = kind in ("deep", "appeal_confirm")
        record_pass(work_dir, kind=kind, engine="claude",
                    models={k: models.get(k) for k in ("model", "skeptic_model", "effort")},
                    usage=claude_usage(result), vetting=claude_vetting(result) if can_vet else None,
                    raw_log=keep_raw(work_dir, raw_log, kind), **fields)
    except Exception:
        log.exception("%s pass of MR id %s not recorded", kind, Path(work_dir).name)


def claude_result(raw_log: Path) -> dict | None:
    """The CLI's result object; None when the log holds none (killed, timed out)."""
    try:
        lines = raw_log.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):                # warnings may precede it
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                continue
            if isinstance(result, dict) and "session_id" in result:
                return result
    return None


def claude_usage(result: dict | None) -> dict | None:
    if result is None:
        return None
    usage = result.get("usage") or {}
    return {"cost_usd": result.get("total_cost_usd"), "turns": result.get("num_turns"),
            "output_tokens": usage.get("output_tokens"),
            "thinking_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens")}


def claude_vetting(result: dict | None) -> dict:
    """What the skeptic was sent and ruled. Claude Code writes a subagent's transcript
    beside the session's and prunes both after some weeks, so it is copied here now.

    status: "none" = never dispatched, "ok", "unreadable" = dispatched, reply not found."""
    if result is None:
        return {"status": "unreadable"}
    try:
        spawned = ((result.get("subagent_stats") or {}).get("by_type") or {}).get(SKEPTIC, 0)
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        rounds = []
        for meta in sorted(home.glob(f"projects/*/{result['session_id']}/subagents/*.meta.json")):
            if _read_json(meta).get("agentType") == SKEPTIC:
                rounds.append(_skeptic_round(meta.with_name(
                    meta.name.removesuffix(".meta.json") + ".jsonl")))
        if not spawned and not rounds:
            return {"status": "none"}
        verdicts = [v for r in rounds if r for v in r["verdicts"]]
        complete = bool(rounds) and all(rounds) and len(rounds) >= spawned
        return {"status": "ok" if complete else "unreadable", "verdicts": verdicts,
                "candidates": [r["sent"] for r in rounds if r]}
    except Exception:
        log.exception("skeptic transcript of session %s unreadable", result.get("session_id"))
        return {"status": "unreadable"}


def _skeptic_round(transcript: Path) -> dict | None:
    from engines import parse_json_reply
    sent, replies = None, []
    try:
        entries = [json.loads(line) for line in transcript.read_text().splitlines() if line]
    except (OSError, ValueError):
        return None
    for entry in entries:
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "user" and sent is None:
            sent = content if isinstance(content, str) else "".join(
                b.get("text", "") for b in content or [] if isinstance(b, dict))
        if entry.get("type") == "assistant" and isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_use" and block.get("name") == "SubagentHandback":
                    replies.append((block.get("input") or {}).get("message"))
                elif block.get("type") == "text":
                    replies.append(block.get("text"))
    for reply in reversed(replies):
        try:
            parsed = parse_json_reply(reply or "")
        except (ValueError, IndexError):
            continue
        verdicts = parsed.get("verdicts") if isinstance(parsed, dict) else parsed
        if isinstance(verdicts, list) and all(isinstance(v, dict) for v in verdicts):
            return {"sent": sent, "verdicts": verdicts}
    return None
