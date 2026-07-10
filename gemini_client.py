"""Thin synchronous Gemini text-generation client for the Step 2 AI tiebreak.
Only one function is needed. Supports comma-separated GEMINI_API_KEY rotation."""

import time

import config
from google import genai
from google.genai import types as gtypes

_keys = [k.strip() for k in (config.GEMINI_API_KEY or "").split(",") if k.strip()]
_clients = [genai.Client(api_key=k) for k in _keys]
_idx = 0  # round-robin pointer


def available() -> bool:
    return len(_clients) > 0


def generate(
    prompt: str,
    system: str | None = None,
    max_tokens: int = 256,
    thinking: bool = True,
    response_schema: dict | None = None,
    usage: dict | None = None,
) -> str:
    """Single-turn generation. Rotates keys on 429/503/quota. Returns text.
    Raises RuntimeError if no keys configured (caller must check available() first).

    `thinking=False` disables the model's internal reasoning tokens. Gemini 2.5
    models think by default and can spend the entire `max_tokens` budget on
    hidden reasoning, truncating the visible answer (finish_reason=MAX_TOKENS
    with an empty/partial reply). Set thinking=False for structured/JSON
    extraction where the output must complete within budget.

    `response_schema`: pass a JSON schema dict to force Gemini's native JSON
    mode (response_mime_type=application/json validated against the schema).
    Returns the raw JSON text; caller is responsible for json.loads().

    `usage`: optional mutable dict to accumulate token usage into (in place),
    keyed "gemini_tokens" (total_token_count summed across calls). Pass the
    same dict across multiple generate() calls to accumulate a running total
    for one request. No-op if the SDK response has no usage_metadata."""
    global _idx

    if not _clients:
        raise RuntimeError(
            "No Gemini API keys configured. Set GEMINI_API_KEY in partfinder/.env"
        )

    max_attempts = len(_clients) + 2
    last_exc = None

    gen_config_kwargs = dict(
        temperature=0.0,
        max_output_tokens=max_tokens,
        system_instruction=system,
    )
    if not thinking:
        gen_config_kwargs["thinking_config"] = gtypes.ThinkingConfig(thinking_budget=0)
    if response_schema is not None:
        gen_config_kwargs["response_mime_type"] = "application/json"
        gen_config_kwargs["response_schema"] = response_schema

    for attempt in range(max_attempts):
        client = _clients[_idx % len(_clients)]
        try:
            resp = client.models.generate_content(
                model=config.GEMINI_CHAT_MODEL,
                contents=prompt,
                config=gtypes.GenerateContentConfig(**gen_config_kwargs),
            )
            if usage is not None and resp.usage_metadata is not None:
                tokens = resp.usage_metadata.total_token_count or 0
                usage["gemini_tokens"] = usage.get("gemini_tokens", 0) + tokens
            return resp.text.strip()
        except Exception as e:
            last_exc = e
            msg = str(e)
            if any(code in msg for code in ("429", "503", "quota")):
                wait = 2 ** min(attempt, 4)
                print(
                    f"[gemini] Key {_idx % len(_clients)} rate limited. "
                    f"Retry {attempt + 1}/{max_attempts} in {wait}s"
                )
                time.sleep(wait)
                _idx += 1
                continue
            raise

    raise RuntimeError(f"Gemini failed after {max_attempts} attempts: {last_exc}")
