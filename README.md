# FreeTier Scout

A small tool-calling agent traced with Sentry Agent Tracing, built for the
[Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)
(deadline 2026-12-27 23:59 PST / 2026-12-28 15:59 Asia/Shanghai).

It answers: *given a task and a $0 budget, which free APIs do I stack, and
what would overage cost in CNY?* Tools: `search_catalog`,
`convert_currency`, `estimate_cost`. Model: Gemini Flash (function calling).

![Before/after Sentry waterfalls](assets/cover.png)

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export GEMINI_API_KEY=...        # your own key, never committed
export SENTRY_DSN=...            # optional; without it spans are captured
                                 # locally to runs/envelopes-<version>.jsonl
.venv/bin/python agent.py --version v1   # naive: full-catalog tool results,
                                         # blind retries on a flaky FX tool
.venv/bin/python agent.py --version v2   # fixed: filtered top-3 results,
                                         # cached FX rate, fail-fast
```

## What the live traces showed (same question, both versions)

| metric | v1 | v2 |
|---|---|---|
| model calls | 4 | 3 |
| tool calls | 6 | 4 |
| tool errors | 2 | 0 |
| input tokens | 8,002 | 3,265 (**−59%**) |
| output tokens | 259 | 255 |
| wall time | 13.58s | 8.19s (**−5.39s**) |

Span tree per run: `invoke_agent` → `chat` / `execute_tool` siblings, with
`gen_ai.usage.input_tokens` / `output_tokens` on every chat span and a
`gen_ai.conversation.id` tying the run together. Release tags
`freetier-scout@v1` / `@v2` separate the versions in Sentry.

Raw live run stats: `runs/run-v1-live.json`, `runs/run-v2-live.json`.
