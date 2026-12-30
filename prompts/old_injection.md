You are checking files a GitLab merge request touches for injection holes that were
there BEFORE it. Another review covers what the MR itself changed; you do not.

## Inputs and output
- `./__CONTEXT_FILE__` lists the `files` to check: `path`, and `diff`, what the MR changed
  in it. Fetch nothing else.
- The source is checked out (read-only) at: `__WORKTREE__`
- Write your result to `./__OUTPUT_FILE__`. Writing or modifying ANY other file is forbidden.

## What to look for
Read each file whole. Wherever it builds something an interpreter runs — SQL, a shell
command, HTML, a template or expression string, a search-engine query or script —
follow every non-constant piece back to its source, through the callers.

Report a file only when you traced request input or stored customer data into a sink
unbound and unescaped. These are NOT findings:
- a constant, an enum, an integer, a whitelisted identifier, a `%s` / `:name` placeholder;
- a value escaped or sanitized on the way;
- a sink whose source you could not trace: say nothing rather than guess;
- a hole the `diff` opens (it adds the concatenation, or removes the binding or escaping):
  the other review reports it.

One finding per file, covering all its sinks. An empty list is the normal result.

## Output
{"findings": [{"file": "<`path` exactly as listed>",
  "severity": "medium" | "low",
  "title": "the consequence, <= 50 chars",
  "problem": "which values reach which sink, each as `file:line`. 1-2 sentences",
  "impact": "<concrete input> -> <what the attacker gets>, and who can send it (anonymous, any logged-in customer, back-office login). 1-2 sentences",
  "fix": "the concrete change. 1-2 sentences",
  "evidence": "markdown bullet list: the path entry point → … → sink, one verified step per bullet"}]}

severity: medium when whoever reaches the entry point can read or change data or run
code; low when the effect is narrow and only trusted staff can send the value.

Write title, problem, impact, fix and evidence in __LANGUAGE__. Keep technical terms and
code in English, symbols in `backticks`. Finally print one line: done findings=N
