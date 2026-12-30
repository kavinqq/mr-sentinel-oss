"""Injection that was already in a file the MR changes.

The general review reports only what the MR did, so a hole that was already there
can survive any number of reviews.

A pass of its own, not a rule in prompts/review.md: there it crowded out ordinary
findings (2026-12-29 replay: a defect the review raised in 4 of 4 runs came up in
2 of 11).
"""
import json
import logging
import re
from pathlib import Path

import artifact_gate
import review_common

log = logging.getLogger("mr_sentinel.old_injection")

CONTEXT_NAME = "old_injection_context.json"
OUTPUT_NAME = "old_injection_findings.json"

TITLE_PREFIX = {"zh-TW": "既有問題：", "en": "Pre-existing: "}
ORIGIN_NOTE = {
    "zh-TW": "這是檔案裡原本就有的問題，不是這個 MR 造成的。可以在這裡一起修，或回覆追蹤的卡號。",
    "en": "This was in the file before this MR. Fix it here, or reply with the ticket that tracks it.",
}

_SOURCE_SUFFIXES = {".py", ".java", ".kt", ".js", ".jsx", ".ts", ".tsx", ".vue", ".html",
                    ".jsp", ".php", ".xml"}

# Decides only whether a file is worth a model pass, so it errs on the wide side.
_MAY_BUILD_CODE = re.compile(r"""(?ix)
    \b(select|insert\s+into|update|delete\s+from)\b[^\n]{0,200}\b(from|set|values|where|into)\b
    | \bwhere\b[^\n]{0,80}(=|like|in\b) | ["']\s*(select|order\s+by|and|or)\s
    | \.(raw|extra)\( | RawSQL
    | innerHTML | v-html | bypassSecurityTrust | mark_safe | \|\s*safe\b | \.html\(
    | os\.system | shell\s*=\s*True | Runtime\.getRuntime | ProcessBuilder | child_process
    | \beval\( | \bexec\( | ScriptEngine | parseExpression
    | buildConstraintViolationWithTemplate | render_template_string | from_string\(
    | query_string | painless
""")


def files_to_check(changes: list[dict], worktree: Path, settled: list[dict],
                   language: str) -> list[dict]:
    """[{path, diff}] of the changed source files that may build SQL, HTML, a command or
    an expression. Files the MR creates hold nothing old, and a finding someone already
    answered on this MR is not raised again."""
    answered = [r["finding"] for r in settled
                if _prefix(language) in r["finding"]
                and r.get("settled_as") not in ("fixed", "unknown")]
    out = []
    for change in changes:
        path, diff = change.get("new_path") or "", change.get("diff") or ""
        source = worktree / path
        if (Path(path).suffix not in _SOURCE_SUFFIXES or artifact_gate.is_test_path(path)
                or review_common.is_noise_path(path) or diff.startswith("@@ -0,0 ")
                or not source.is_file()
                or any(f"`{path}`" in body for body in answered)):
            continue
        if _MAY_BUILD_CODE.search(source.read_text(encoding="utf-8", errors="replace")):
            out.append({"path": path, "diff": diff})
    return out


def check(engine, work: Path, ctx: dict, worktree: Path, settled: list[dict],
          review_cfg: dict) -> list[dict] | None:
    """Findings ready to post, [] when there is nothing to report, None when the pass
    did not finish — never [], which would read as "checked and clean"."""
    language = review_cfg.get("language", "en")
    try:
        files = files_to_check(ctx.get("changes") or [], Path(worktree), settled, language)
        if not files:
            return []
        context, output = work / CONTEXT_NAME, work / OUTPUT_NAME
        output.unlink(missing_ok=True)
        context.write_text(json.dumps({"files": files}, ensure_ascii=False, indent=1))
        if engine.run_old_injection(work, context, output, worktree, review_cfg) != 0:
            log.error("old-injection pass failed (%d files)", len(files))
            return None
        found = json.loads(output.read_text())["findings"]
        asked = {f["path"] for f in files}
        return [_as_comment(f, language) for f in found if f["file"] in asked]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.exception("old-injection pass left no usable result")
        return None


def _as_comment(finding: dict, language: str) -> dict:
    # no line: GitLab only accepts one inside the diff, and this code is outside it
    note = ORIGIN_NOTE.get(language, ORIGIN_NOTE["en"])
    return {**finding, "category": "security", "line": None, "pre_existing": True,
            "severity": "low" if finding.get("severity") == "low" else "medium",
            "title": _prefix(language) + str(finding["title"]).strip(),
            "fix": f"{str(finding.get('fix') or '').strip()} {note}".strip()}


def _prefix(language: str) -> str:
    return TITLE_PREFIX.get(language, TITLE_PREFIX["en"])
