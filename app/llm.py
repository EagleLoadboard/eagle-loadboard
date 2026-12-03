"""Optional LLM explanation of a dispatch recommendation.

Used ONLY if an LLM key exists in the environment (EAGLE_LLM_API_KEY, XAI_API_KEY or OPENAI_API_KEY).
The LLM only phrases an explanation of numbers the deterministic scorer already produced; it never
decides anything. Any failure falls back to the rule-based text. Only load number, city names and
scores are sent (no shipper names or prices).
"""
import json
import os
import urllib.request

PROVIDERS = [
    ("EAGLE_LLM_API_KEY", os.environ.get("EAGLE_LLM_BASE_URL", "https://api.openai.com/v1"), "gpt-4o-mini"),
    ("XAI_API_KEY", "https://api.x.ai/v1", "grok-3-mini"),
    ("OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-4o-mini"),
]
PROMPT_VERSION = "dispatch-explain-v1"


def llm_config():
    if os.environ.get("EAGLE_LLM_DISABLE") == "1":
        return None
    for env, base, model in PROVIDERS:
        key = os.environ.get(env)
        if key:
            return {"key": key, "base": os.environ.get("EAGLE_LLM_BASE_URL", base).rstrip("/"),
                    "model": os.environ.get("EAGLE_LLM_MODEL", model), "env": env}
    return None


def available() -> bool:
    return llm_config() is not None


def explain(load: dict, cand: dict, fallback: str, timeout=8):
    """Returns (text, source) where source is 'llm:<model>' or 'rules'."""
    cfg = llm_config()
    if not cfg:
        return fallback, "rules"
    facts = {"load": load.get("load_number"), "origin": load.get("origin_city"), "dest": load.get("dest_city"),
             "truck": cand["unit_no"], "feasible": cand["feasible"], "score": cand["score"],
             "components": cand["components"], "deadhead_miles": cand["deadhead_miles"],
             "loaded_miles": cand["loaded_miles"], "mandatory_rests": cand["mandatory_rests"],
             "fail_reasons": cand["fail_reasons"], "notes": cand["notes"]}
    body = {"model": cfg["model"], "temperature": 0.2, "max_tokens": 220, "messages": [
        {"role": "system", "content": "You explain a trucking dispatch recommendation to the owner in 3 short "
                                      "sentences. Use only the facts given. Never invent numbers. HOS limits are hard rules."},
        {"role": "user", "content": json.dumps(facts)}]}
    req = urllib.request.Request(cfg["base"] + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + cfg["key"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = json.load(r)["choices"][0]["message"]["content"].strip()
        return (txt or fallback), (f"llm:{cfg['model']}" if txt else "rules")
    except Exception:
        return fallback, "rules"
