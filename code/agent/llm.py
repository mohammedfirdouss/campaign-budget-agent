"""Thin Claude client: structured JSON calls with a content-addressed disk cache
and per-call token accounting.

- Credentials: ANTHROPIC_API_KEY from the environment or a `.env` at the repo
  root (never logged). `ant auth login` profiles also work.
- Every call is cached under code/cache/llm/<sha256>.json keyed by the full
  request (model, system, content, schema, effort). Re-running the pipeline
  replays cached answers, so output.csv is reproducible without new spend.
- Usage for every call (fresh or replayed) is appended to the run's usage log;
  evaluation/usage_report.md is generated from it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from pathlib import Path

from . import paths
CACHE_DIR = paths.CODE / "cache" / "llm"
MODEL = os.environ.get("AGENT_MODEL", "claude-opus-5-5")
# USD per million tokens (Claude API list price for claude-opus-5-5; cache reads $0.20).
PRICES = {"claude-opus-5-5": {"in": 4.0, "out": 20.0, "cache_read": 0.20, "cache_write": 5.0}}


def _load_dotenv():
    env = paths.env_file()
    if env is not None:
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class LLMError(RuntimeError):
    pass


class Usage:
    def __init__(self):
        self.lock = threading.Lock()
        self.records: list[dict] = []

    def add(self, rec: dict):
        with self.lock:
            self.records.append(rec)

    def summary(self) -> dict:
        out = {}
        for r in self.records:
            m = out.setdefault(r["model"], {"calls": 0, "fresh_calls": 0, "cached_calls": 0, "input_tokens": 0,
                                            "output_tokens": 0, "cache_read_input_tokens": 0,
                                            "cache_creation_input_tokens": 0, "cost_usd": 0.0})
            m["calls"] += 1
            m["fresh_calls" if not r["cache_hit"] else "cached_calls"] += 1
            for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                m[k] += r["usage"].get(k, 0) or 0
            m["cost_usd"] += cost(r["model"], r["usage"])
        return out


USAGE = Usage()


def cost(model: str, u: dict) -> float:
    p = PRICES.get(model, PRICES["claude-opus-5-5"])
    return ((u.get("input_tokens", 0) or 0) * p["in"] + (u.get("output_tokens", 0) or 0) * p["out"]
            + (u.get("cache_read_input_tokens", 0) or 0) * p["cache_read"]
            + (u.get("cache_creation_input_tokens", 0) or 0) * p["cache_write"]) / 1e6


_client = None
_client_lock = threading.Lock()


def client():
    global _client
    with _client_lock:
        if _client is None:
            _load_dotenv()
            import anthropic
            _client = anthropic.Anthropic(max_retries=4, timeout=600)
        return _client


def image_block(path: Path, media_type: str | None = None) -> dict:
    mt = media_type or {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}[path.suffix.lower()]
    return {"type": "image", "source": {"type": "base64", "media_type": mt,
                                        "data": base64.standard_b64encode(path.read_bytes()).decode()}}


def _key(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def call_json(purpose: str, system: str, content: list[dict], schema: dict, *, effort: str = "medium",
              max_tokens: int = 16000, case_id: str | None = None, offline: bool = False) -> dict:
    """One structured call. Returns the parsed JSON object."""
    payload = {"model": MODEL, "system": system, "content": content, "schema": schema, "effort": effort,
               "max_tokens": max_tokens}
    key = _key(payload)
    path = CACHE_DIR / f"{key}.json"
    if path.exists():
        rec = json.loads(path.read_text(encoding="utf-8"))
        USAGE.add({"purpose": purpose, "case_id": case_id, "model": rec["model"], "usage": rec["usage"],
                   "cache_hit": True, "key": key})
        return rec["output"]
    if offline:
        raise LLMError(f"offline and no cached answer for {purpose} {case_id}")

    t0 = time.time()
    resp = client().beta.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": content}],
    )
    if resp.stop_reason == "refusal":
        raise LLMError(f"refusal for {purpose} {case_id}: {getattr(resp, 'stop_details', None)}")
    if resp.stop_reason == "max_tokens":
        raise LLMError(f"max_tokens hit for {purpose} {case_id}")
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if text is None:
        raise LLMError(f"no text block for {purpose} {case_id}")
    out = json.loads(text)
    u = resp.usage
    usage = {k: getattr(u, k, 0) or 0 for k in
             ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    rec = {"purpose": purpose, "case_id": case_id, "model": resp.model, "usage": usage, "output": out,
           "seconds": round(time.time() - t0, 2), "request_id": getattr(resp, "_request_id", None)}
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    USAGE.add({"purpose": purpose, "case_id": case_id, "model": resp.model, "usage": usage,
               "cache_hit": False, "key": key})
    return out


#  tiny schema helpers (structured outputs need additionalProperties: false) 
def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props),
            "additionalProperties": False}


def arr(items: dict) -> dict:
    return {"type": "array", "items": items}


S = {"type": "string"}
B = {"type": "boolean"}
N = {"type": "number"}
I = {"type": "integer"}


def nullable(t: dict) -> dict:
    return {"anyOf": [t, {"type": "null"}]}
