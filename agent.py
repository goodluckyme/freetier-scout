#!/usr/bin/env python3
"""FreeTier Scout: a small tool-calling agent, traced with Sentry Agent Tracing.

Answers: "given a task and a $0 budget, which free APIs do I stack, and what
would the same usage cost in CNY if I outgrow the free tiers?"

Tools: search_catalog / convert_currency / estimate_cost.
Model: Gemini Flash via REST function calling. The API key never lives in
this repo: set GEMINI_API_KEY in the environment.

Sentry: set SENTRY_DSN to send traces to Sentry. Without it, envelopes are
captured to runs/envelopes-<version>.jsonl so the span tree can be inspected
offline (same payload the SDK would ship).
"""
import argparse, json, os, sys, time, urllib.request, urllib.error, uuid

import sentry_sdk
from sentry_sdk.transport import Transport

MODEL = os.environ.get("AGENT_MODEL", "gemini-3-flash-preview")
CATALOG = json.load(open(os.path.join(os.path.dirname(__file__), "data", "catalog.json")))
RATES = {"USD_CNY": 7.18, "EUR_CNY": 7.85}  # fallback table, refreshed by tool in v1
_rate_cache = {}


class CaptureTransport(Transport):
    """Offline transport: records envelopes instead of sending them."""
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.count = 0
    def capture_envelope(self, envelope):
        items = []
        for item in envelope.items:
            try:
                items.append({"type": item.type, "payload": item.payload.json})
            except Exception:
                items.append({"type": item.type, "payload": None})
        with open(self.path, "a") as f:
            f.write(json.dumps({"items": items}) + "\n")
        self.count += 1


def init_sentry(version):
    dsn = os.environ.get("SENTRY_DSN")
    kwargs = dict(traces_sample_rate=1.0, release=f"freetier-scout@{version}",
                  environment="challenge")
    if dsn:
        sentry_sdk.init(dsn=dsn, **kwargs)
        return "sentry.io"
    path = os.path.join(os.path.dirname(__file__), "runs", f"envelopes-{version}.jsonl")
    if os.path.exists(path):
        os.remove(path)
    sentry_sdk.init(dsn="https://public@example.invalid/1",
                    transport=CaptureTransport(path), **kwargs)
    return path


# ---------------------------------------------------------------- tools
def search_catalog(args, version):
    """v1 bug: ignores the filter and returns the WHOLE catalog every call,
    so every later model call re-reads ~20 entries it does not need."""
    if version == "v1":
        return {"results": CATALOG}
    q = (args.get("category") or "").lower()
    hits = [c for c in CATALOG if q in c["category"] or q in c["name"].lower()]
    return {"results": hits[:3]}


def convert_currency(args, version):
    """v1 bug: simulates a flaky FX endpoint: slow (2s) and fails twice
    before succeeding; the harness retries blindly. v2: cache + fallback."""
    pair = f"{args['from']}_{args['to']}"
    if version == "v2" and pair in _rate_cache:
        rate = _rate_cache[pair]
        return {"amount": round(args["amount"] * rate, 2), "rate": rate, "source": "cache"}
    if version == "v1":
        time.sleep(2.0)
        convert_currency.calls = getattr(convert_currency, "calls", 0) + 1
        if convert_currency.calls <= 2:
            raise RuntimeError("FX endpoint timeout (simulated flaky upstream)")
    rate = RATES[pair]
    _rate_cache[pair] = rate
    return {"amount": round(args["amount"] * rate, 2), "rate": rate, "source": "fallback-table"}


def estimate_cost(args, version):
    monthly = args["requests_per_day"] * 30
    over = max(0, monthly - args["free_quota_per_month"])
    return {"monthly_requests": monthly, "over_free_quota": over,
            "est_cost_usd": round(over / 1000 * args["price_per_1k_usd"], 2)}


TOOLS = {"search_catalog": search_catalog, "convert_currency": convert_currency,
         "estimate_cost": estimate_cost}
TOOL_DECLS = [{
    "name": "search_catalog",
    "description": "Search the free-tier API catalog by category (search, llm, browser, scraping, speech, hosting, observability, network).",
    "parameters": {"type": "object", "properties": {"category": {"type": "string"}}, "required": ["category"]},
}, {
    "name": "convert_currency",
    "description": "Convert an amount between USD/EUR and CNY.",
    "parameters": {"type": "object", "properties": {
        "amount": {"type": "number"}, "from": {"type": "string"}, "to": {"type": "string"}},
        "required": ["amount", "from", "to"]},
}, {
    "name": "estimate_cost",
    "description": "Estimate monthly cost once usage exceeds a free quota.",
    "parameters": {"type": "object", "properties": {
        "requests_per_day": {"type": "number"}, "free_quota_per_month": {"type": "number"},
        "price_per_1k_usd": {"type": "number"}},
        "required": ["requests_per_day", "free_quota_per_month", "price_per_1k_usd"]},
}]

SYSTEM = ("You are FreeTier Scout. Use the tools to answer. Pick a $0 stack from the "
          "catalog, estimate overage cost, convert it to CNY. Be concise, cite the "
          "free quota of each pick. Never invent a service that is not in the catalog.")


def call_model(contents):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": contents,
        "tools": [{"functionDeclarations": TOOL_DECLS}],
        "generationConfig": {"temperature": 0.2},
    }).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    key = os.environ.get("GEMINI_API_KEY")
    if key:
        req.add_header("x-goog-api-key", key)
    else:
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.gemini",
                                 allowed_hosts=["generativelanguage.googleapis.com"])
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def run(question, version):
    conv_id = f"{version}-{uuid.uuid4().hex[:8]}"
    contents = [{"role": "user", "parts": [{"text": question}]}]
    stats = {"version": version, "conversation_id": conv_id, "model_calls": 0,
             "tool_calls": 0, "tool_errors": 0, "input_tokens": 0, "output_tokens": 0}
    t0 = time.time()
    with sentry_sdk.start_span(name="invoke_agent FreeTier Scout", attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "FreeTier Scout",
            "gen_ai.provider.name": "google",
            "gen_ai.request.model": MODEL,
            "gen_ai.conversation.id": conv_id}) as agent_span:
        for step in range(8):
            with sentry_sdk.start_span(name=f"chat {MODEL}", attributes={
                    "sentry.op": "gen_ai.chat",
                    "gen_ai.operation.name": "chat",
                    "gen_ai.provider.name": "google",
                    "gen_ai.request.model": MODEL,
                    "gen_ai.conversation.id": conv_id,
                    "gen_ai.input.messages": json.dumps(contents)[:8000]}) as span:
                resp = call_model(contents)
                usage = resp.get("usageMetadata", {})
                stats["model_calls"] += 1
                stats["input_tokens"] += usage.get("promptTokenCount", 0)
                stats["output_tokens"] += usage.get("candidatesTokenCount", 0)
                span.set_attribute("gen_ai.usage.input_tokens", usage.get("promptTokenCount", 0))
                span.set_attribute("gen_ai.usage.output_tokens", usage.get("candidatesTokenCount", 0))
                span.set_attribute("gen_ai.response.model", resp.get("modelVersion", MODEL))
            parts = resp["candidates"][0]["content"]["parts"]
            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            contents.append({"role": "model", "parts": parts})
            if not calls:
                answer = "".join(p.get("text", "") for p in parts)
                break
            tool_parts = []
            for call in calls:
                name, args = call["name"], call.get("args", {})
                attempts = 3 if version == "v1" else 1  # v1 blind retry, v2 fail-fast+cache
                result, error = None, None
                for attempt in range(attempts):
                    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes={
                            "sentry.op": "gen_ai.execute_tool",
                            "gen_ai.operation.name": "execute_tool",
                            "gen_ai.tool.name": name,
                            "gen_ai.conversation.id": conv_id,
                            "gen_ai.tool.call.arguments": json.dumps(args)}) as tspan:
                        stats["tool_calls"] += 1
                        try:
                            result = TOOLS[name](args, version)
                            error = None
                            tspan.set_attribute("gen_ai.tool.call.result",
                                                json.dumps(result)[:8000])
                            break
                        except Exception as e:
                            error = str(e)
                            stats["tool_errors"] += 1
                            tspan.status = "internal_error"
                            tspan.set_attribute("error.type", type(e).__name__)
                            tspan.set_attribute("sentry.status.message", error)
                tool_parts.append({"functionResponse": {
                    "name": name,
                    "response": result if error is None else {"error": error}}})
            contents.append({"role": "user", "parts": tool_parts})
        else:
            answer = "(step limit reached)"
        agent_span.set_attribute("gen_ai.usage.input_tokens", stats["input_tokens"])
        agent_span.set_attribute("gen_ai.usage.output_tokens", stats["output_tokens"])
    stats["wall_seconds"] = round(time.time() - t0, 2)
    stats["answer"] = answer
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", choices=["v1", "v2"], default="v2")
    ap.add_argument("--question", default=(
        "I need web search plus an LLM for a side project, $0 budget, no credit card. "
        "Pick a stack. If I make 200 search requests a day and the free quota is "
        "1000/month with overage at $0.80 per 1k, what is the monthly overage in CNY?"))
    a = ap.parse_args()
    where = init_sentry(a.version)
    stats = run(a.question, a.version)
    sentry_sdk.flush(timeout=10)
    out = os.path.join(os.path.dirname(__file__), "runs", f"run-{a.version}.json")
    json.dump(stats, open(out, "w"), indent=2, ensure_ascii=False)
    print(json.dumps({k: v for k, v in stats.items() if k != "answer"}, indent=2))
    print("\n--- answer ---\n", stats["answer"][:1500])
    print("\ntraces ->", where, "| run stats ->", out)
