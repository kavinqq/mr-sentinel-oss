"""Claude Code engine: one headless session runs the whole scan → vet → finalize flow.

The adversarial pass rides on `claude --agents`: the skeptic persona is injected
inline as a custom subagent with its own (cheaper) model, so nothing has to be
installed under ~/.claude — the repo is self-contained.

Verified on 2026-07-04 (spike): `--agents '{"skeptic": {..., "model": "sonnet"}}'`
dispatches for real in -p mode (modelUsage shows both models).

Do NOT add `--bare`: it restricts auth to ANTHROPIC_API_KEY and would silently
switch a subscription user onto metered API billing.
"""
import json
import subprocess
import time
from pathlib import Path

import pass_log

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Read-only tools + Task (skeptic dispatch) + Write (the findings file only,
# enforced by the prompt; blast radius is the disposable worktree).
ALLOWED_TOOLS = "Read,Grep,Glob,Task,Write"
# Lite mode has no skeptic subagent to dispatch, so Task is dropped.
LITE_ALLOWED_TOOLS = "Read,Grep,Glob,Write"

# Steps 4-5 of prompts/review.md, injected via the __VETTING__ token.
#
# DEEP (large MRs) = 3 gates: gate 1 is the scan (step 3), gate 2 dispatches the
# Sonnet skeptic subagent, gate 3 is this Opus session's own final adjudication.
# LITE (small MRs) = 1 gate: the scan only, with a strict self-review. Either way
# the "when in doubt, DROP" bar is identical.
DEEP_VETTING = """4. ADVERSARIAL VETTING (gate 2): use the Task tool to dispatch the "skeptic"
   agent EXACTLY ONCE, passing ALL candidate findings together with only their
   relevant diff hunks. It returns keep/drop verdicts with reasons.
5. FINAL ADJUDICATION (gate 3 — you decide): this is a large, high-risk MR, so
   make the final call yourself. Start from the skeptic's verdicts, but RESCUE
   any dropped finding you are confident is a real defect, discard the rest, and
   finalize each severity and category (the skeptic re-judges both). These comments post publicly and automatically:
   when still in doubt, DROP — a false positive costs more than a miss."""

LITE_VETTING = """4. SELF-REVIEW (mandatory): this is a small MR reviewed in a SINGLE pass —
   there is NO second reviewer. Be your own skeptic: re-read every candidate
   against the checkout at __WORKTREE__ and drop anything you are not highly
   confident is a real, actionable defect.
5. WHEN IN DOUBT, DROP — these comments are posted publicly and automatically;
   a false positive costs more than a miss. Prefer few, high-signal findings."""

LANGUAGE_NAMES = {
    "en": "English",
    "zh-TW": "Traditional Chinese (繁體中文)",
    "zh-CN": "Simplified Chinese (简体中文)",
    "ja": "Japanese (日本語)",
    "ko": "Korean (한국어)",
}


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


# a long list of review rules backfires; a new lesson
# replaces or merges into an item instead of growing the list
MAX_FOCUS_ITEMS = 6


def focus() -> str:
    """prompts/focus.md: the known blind spots, distilled from bugs earlier reviews missed."""
    return (PROMPTS_DIR / "focus.md").read_text().strip()


def taxonomy() -> str:
    """prompts/taxonomy.md: the one definition of the 8 categories + severity bar."""
    return (Path(__file__).resolve().parent.parent / "prompts" / "taxonomy.md").read_text().strip()


def render_prompt(template: str, language: str, worktree: str,
                  context_file: str, output_file: str, vetting: str = "") -> str:
    """Token replacement, not str.format(): the templates are full of JSON braces.

    __VETTING__ is expanded first because the injected block itself may contain
    other tokens (e.g. __WORKTREE__) that must still be resolved.
    """
    return (template
            .replace("__VETTING__", vetting)
            .replace("__TAXONOMY__", taxonomy())
            .replace("__FOCUS__", focus())
            .replace("__LANGUAGE__", language_name(language))
            .replace("__WORKTREE__", worktree)
            .replace("__CONTEXT_FILE__", context_file)
            .replace("__OUTPUT_FILE__", output_file))


def build_agents_json(skeptic_prompt: str, review_cfg: dict) -> str:
    return json.dumps({
        "skeptic": {
            "description": ("Adversarial reviewer that vets candidate code-review "
                            "findings and refutes false positives. Returns keep/drop "
                            "verdicts as JSON."),
            "prompt": skeptic_prompt,
            "model": review_cfg["claude"]["skeptic_model"],
        }
    }, ensure_ascii=False)


def build_cmd(prompt: str, agents_json, worktree: str, review_cfg: dict) -> list[str]:
    """agents_json falsy -> lite mode: no skeptic subagent, no Task tool."""
    claude_cfg = review_cfg["claude"]
    cmd = [
        "claude", "-p", prompt,
        "--model", claude_cfg["model"],
        "--effort", claude_cfg["effort"],
    ]
    if agents_json:
        cmd += ["--agents", agents_json, "--allowedTools", ALLOWED_TOOLS]
    else:
        cmd += ["--allowedTools", LITE_ALLOWED_TOOLS]
    cmd += ["--add-dir", worktree, "--output-format", "json"]
    return cmd


def label(review_cfg: dict, mode: str = "deep") -> str:
    c = review_cfg["claude"]
    if mode == "lite":
        return f"scanned by {c['model']} · single-pass"
    return (f"scanned by {c['model']}, vetted by {c['skeptic_model']}, "
            f"adjudicated by {c['model']}")


def run_review(work_dir: Path, context_file: Path, output_file: Path,
               repo_dir, review_cfg: dict, mode: str = "deep") -> int:
    """Engine contract: read context_file, write findings to output_file, return rc.

    mode="lite" runs a single scan pass (small MRs, no skeptic subagent);
    mode="deep" runs scan -> Sonnet skeptic -> Opus adjudication (large MRs).
    """
    review_tpl = (PROMPTS_DIR / "review.md").read_text()
    language = review_cfg.get("language", "en")
    lite = mode == "lite"

    prompt = render_prompt(review_tpl, language, str(repo_dir),
                           context_file.name, output_file.name,
                           vetting=LITE_VETTING if lite else DEEP_VETTING)
    if lite:
        cmd = build_cmd(prompt, None, str(repo_dir), review_cfg)
    else:
        skeptic_tpl = (PROMPTS_DIR / "skeptic.md").read_text()
        skeptic = render_prompt(skeptic_tpl, language, str(repo_dir),
                                context_file.name, output_file.name)
        cmd = build_cmd(prompt, build_agents_json(skeptic, review_cfg),
                        str(repo_dir), review_cfg)

    return _run_pass(cmd, "claude.log", pass_log.review_kind(context_file, mode), work_dir,
                     context_file, output_file, review_cfg)


def _run_pass(cmd: list[str], log_name: str, kind: str, work_dir: Path, context_file: Path,
              output_file: Path, review_cfg: dict) -> int:
    started = time.monotonic()
    raw_log = work_dir / log_name
    try:
        from engines import resolve_cli
        cmd[0] = resolve_cli(cmd[0])  # schedulers run with a minimal PATH
        with open(raw_log, "w") as logf:
            proc = subprocess.run(cmd, cwd=str(work_dir), stdout=logf, stderr=subprocess.STDOUT,
                                  timeout=review_cfg["review_timeout_seconds"])
        rc = 0 if proc.returncode == 0 and output_file.exists() else 1
    except (subprocess.TimeoutExpired, OSError) as exc:
        # must not raise past the engine contract, or the reviewer's
        # "review did not finish" warning path never fires
        raw_log.write_text(f"engine error: {exc}\n")
        rc = 1
    pass_log.record_claude(work_dir, kind=kind, context_file=context_file,
                           output_file=output_file, rc=rc,
                           seconds=time.monotonic() - started, raw_log=raw_log,
                           models=review_cfg["claude"])
    return rc


def _single_pass(template: str, log_name: str, kind: str, work_dir: Path, context_file: Path,
                 output_file: Path, repo_dir, review_cfg: dict) -> int:
    """One read-only session, no skeptic: same file contract as run_review."""
    prompt = render_prompt((PROMPTS_DIR / template).read_text(),
                           review_cfg.get("language", "en"), str(repo_dir),
                           context_file.name, output_file.name)
    cmd = build_cmd(prompt, None, str(repo_dir), review_cfg)
    return _run_pass(cmd, log_name, kind, work_dir, context_file, output_file, review_cfg)


def run_appeal(work_dir: Path, context_file: Path, output_file: Path,
               repo_dir, review_cfg: dict) -> int:
    """Re-judge findings the developer disputed (prompts/appeal.md).

    One pass, no skeptic — the findings were vetted already; this only weighs
    the developer's reply against the code."""
    return _single_pass("appeal.md", "claude-appeal.log", "appeal", work_dir, context_file,
                        output_file, repo_dir, review_cfg)


def run_guard(work_dir: Path, context_file: Path, output_file: Path,
              repo_dir, review_cfg: dict) -> int:
    """The production-branch extra review (prompts/release_guard.md). No skeptic: a
    pass built to drop doubtful findings is exactly what let test leaks through."""
    return _single_pass("release_guard.md", f"claude-{output_file.stem}.log", "guard",
                        work_dir, context_file, output_file, repo_dir, review_cfg)


def run_old_injection(work_dir: Path, context_file: Path, output_file: Path,
                      repo_dir, review_cfg: dict) -> int:
    """Injection already in the files an MR changes (old_injection.py)."""
    return _single_pass("old_injection.md", f"claude-{output_file.stem}.log", "old_injection",
                        work_dir, context_file, output_file, repo_dir, review_cfg)


def run_json(prompt: str, work_dir: Path, review_cfg: dict) -> dict:
    """One tool-less call on the cheaper skeptic model; the reply must be JSON."""
    from engines import parse_json_reply, resolve_cli
    claude_cfg = review_cfg["claude"]
    cmd = [resolve_cli("claude"), "-p", prompt,
           "--model", claude_cfg.get("skeptic_model") or claude_cfg["model"],
           "--output-format", "json"]   # no --allowedTools: nothing to read, scratch cwd
    proc = subprocess.run(cmd, cwd=str(work_dir), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=review_cfg["review_timeout_seconds"])
    if proc.returncode != 0:
        raise RuntimeError(f"claude failed (rc={proc.returncode}): {proc.stderr[-300:]}")
    outer = json.loads(proc.stdout)
    if outer.get("is_error"):
        raise RuntimeError(f"claude error: {str(outer.get('result'))[:300]}")
    return parse_json_reply(outer.get("result") or "")
