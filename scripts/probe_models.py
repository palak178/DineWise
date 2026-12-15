"""Probe which configured models actually exist and actually do structured output.

`config/models.yaml` says guessing a model id is dishonest, and this script is why that
stance is affordable: it asks each provider what it serves and then makes one real
structured-output call per candidate. The answer goes into the config as a measured fact.

This already earned its keep. The Gemini 2.5 family returns "no longer available to new
users", which no amount of recalling model names would have surfaced, and several newer
models accept the request but never return a body inside a minute - a failure mode that
matters more for a step with a 20-second timeout than a 404 does.

Writes a report to stdout. Never prints a key. Run:

    set -a; . ./.env; set +a
    .venv/bin/python -I scripts/probe_models.py
"""

from __future__ import annotations

import json
import os
import sys
import time

import httpx

TIMEOUT_S = 150

SCHEMA_GEMINI = {
    "type": "OBJECT",
    "properties": {
        "neighborhoods": {"type": "ARRAY", "items": {"type": "STRING"}},
        "party_size": {"type": "INTEGER"},
    },
    "required": ["neighborhoods", "party_size"],
}

PROMPT = "Mission district, party of 8. Return the retrieval plan as JSON."

GEMINI_CANDIDATES = [
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-flash-latest",
    "gemini-pro-latest",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-4-carbon",
]

GROQ_CANDIDATES = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "allam-2-7b",
]


def _post(url: str, payload: dict[str, object], headers: dict[str, str]) -> tuple[int, bytes]:
    """POST via httpx, deliberately - the same client LiteLLM uses.

    The first version used urllib and every Groq model came back as `error code: 1010`,
    which is a Cloudflare block on the client, not an API error. Probing with a different
    HTTP client than the application uses produces results about the probe rather than about
    the provider, so the probe now uses the application's client.
    """
    try:
        resp = httpx.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json", **headers},
            timeout=TIMEOUT_S,
        )
    except Exception as exc:
        return 0, str(exc).encode()
    return resp.status_code, resp.content


def probe_gemini(model: str, key: str) -> str:
    started = time.monotonic()
    status, body = _post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {
            "contents": [{"parts": [{"text": PROMPT}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA_GEMINI,
            },
        },
        {"x-goog-api-key": key},
    )
    return _summarise(status, body, time.monotonic() - started, gemini=True)


def probe_groq(model: str, key: str) -> str:
    started = time.monotonic()
    status, body = _post(
        "https://api.groq.com/openai/v1/chat/completions",
        {
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": PROMPT
                    + ' Use exactly these keys: {"neighborhoods": [...], "party_size": int}.',
                }
            ],
        },
        {"Authorization": f"Bearer {key}"},
    )
    return _summarise(status, body, time.monotonic() - started, gemini=False)


def _summarise(status: int, body: bytes, elapsed: float, *, gemini: bool) -> str:
    took = f"{elapsed:5.1f}s"
    if not body:
        return f"NO BODY        {took}  (accepted the request, returned nothing)"
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return f"NON-JSON       {took}  {body[:80]!r}"

    if isinstance(data, dict) and "error" in data:
        err = data["error"]
        msg = err.get("message", "") if isinstance(err, dict) else str(err)
        code = err.get("code", status) if isinstance(err, dict) else status
        return f"ERROR {code!s:<10} {took}  {str(msg)[:90]}"

    try:
        text = (
            data["candidates"][0]["content"]["parts"][0]["text"]
            if gemini
            else data["choices"][0]["message"]["content"]
        )
        parsed = json.loads(text)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        return f"ODD SHAPE      {took}  {str(data)[:90]}"

    keys = sorted(parsed) if isinstance(parsed, dict) else type(parsed).__name__
    return f"OK             {took}  keys={keys}"


def main() -> int:
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    groq_key = os.environ.get("GROQ_API_KEY", "")

    print("=" * 78)
    print("GEMINI" if gemini_key else "GEMINI - no GEMINI_API_KEY in environment, skipped")
    print("=" * 78)
    for model in GEMINI_CANDIDATES if gemini_key else []:
        print(f"  {model:<26} {probe_gemini(model, gemini_key)}", flush=True)

    print()
    print("=" * 78)
    print("GROQ" if groq_key else "GROQ - no GROQ_API_KEY in environment, skipped")
    print("=" * 78)
    for model in GROQ_CANDIDATES if groq_key else []:
        print(f"  {model:<26} {probe_groq(model, groq_key)}", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
