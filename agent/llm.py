"""Gemini client with two levels of reliability.

Level 1 (inside the SDK): each single request is retried on 429/500/503 with backoff.
Level 2 (here): if the main model still fails after those retries, switch ONCE to the
fallback model from .env. Connection problems become a friendly LLMError, never a crash.

Model names come from .env (GEMINI_MODEL, GEMINI_FALLBACK_MODEL); none are hard-coded.
"""
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

RETRYABLE = [429, 500, 503, 504]   # rate limit, server error, overloaded, gateway timeout
COOLDOWN_S = 60   # after the main model fails, skip it for this long (circuit breaker)


class LLMError(Exception):
    """Something went wrong with the AI service. The message is safe to show a user."""


class MainModelUnavailable(LLMError):
    """The main model is not healthy right now, so a request that insists on it was not sent."""


class QuotaExhausted(LLMError):
    """The DAILY free-tier quota is used up. Retrying today is pointless: stop and resume later."""


def _is_daily_quota(e) -> bool:
    return e.code == 429 and "perday" in str(e).lower().replace(" ", "").replace("_", "")


@dataclass
class LLMResult:
    text: str
    parsed: Any            # a Pydantic object when a schema was given, else None
    model: str             # which model actually answered (main or fallback)
    duration_s: float


_client: Optional[genai.Client] = None
_main_down_until = 0.0   # time.time() until which we go straight to the fallback
_client_lock = threading.Lock()   # several reader threads may ask for the client at once


def set_client(client) -> None:
    """Swap the client (used by tests to simulate failures) and reset the breaker."""
    global _client, _main_down_until
    _client, _main_down_until = client, 0.0


def get_client() -> genai.Client:
    """Build the client ONCE. Without the lock, parallel threads each built their own and
    a client could be closed by garbage collection while another thread still used it."""
    global _client
    with _client_lock:
        if _client is None:
            _client = _build_client()
    return _client


def _build_client() -> genai.Client:
    key = os.getenv("GEMINI_API_KEY")
    if not key or key == "paste-your-key-here":
        raise LLMError("GEMINI_API_KEY is missing. Copy .env.example to .env and add your key.")
    return genai.Client(
        api_key=key,
        http_options=types.HttpOptions(
            timeout=90_000,   # milliseconds per request
            retry_options=types.HttpRetryOptions(
                attempts=4,          # 1 try + 3 retries, for each single request
                initial_delay=1.0,   # seconds; doubles each retry, with jitter
                max_delay=8.0,
                http_status_codes=RETRYABLE,
            ),
        ),
    )


def model_names() -> tuple:
    main = os.getenv("GEMINI_MODEL")
    if not main:
        raise LLMError("GEMINI_MODEL is missing in .env (see .env.example).")
    return main, os.getenv("GEMINI_FALLBACK_MODEL", "")


def _call(model: str, contents, schema, system, temperature) -> LLMResult:
    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
        response_mime_type="application/json" if schema else None,
        response_schema=schema,
    )
    start = time.time()
    resp = get_client().models.generate_content(model=model, contents=contents, config=config)
    return LLMResult(resp.text or "", getattr(resp, "parsed", None), model, time.time() - start)


def generate(contents, schema=None, system: Optional[str] = None, temperature: float = 0.0,
             main_only: bool = False) -> LLMResult:
    """Ask the model. Pass a Pydantic class as `schema` to get validated JSON back.
    main_only=True is for a 'second opinion': use the MAIN model or nothing. If the main model
    is in its failure cooldown, or fails now, raise MainModelUnavailable instead of falling back."""
    global _main_down_until
    main, fallback = model_names()
    try:
        if main_only:
            if time.time() < _main_down_until:
                raise MainModelUnavailable("The main model is not healthy right now.")
            try:
                return _call(main, contents, schema, system, temperature)
            except errors.APIError as e:
                if e.code in RETRYABLE:           # any overload-type failure counts as 'not healthy'
                    _main_down_until = time.time() + COOLDOWN_S
                    raise MainModelUnavailable("The main model is not healthy right now.")
                raise
        # Circuit breaker: if the main model failed a moment ago, don't spend ~7 s of
        # retries on it for every bill; go straight to the fallback until the cooldown ends.
        if fallback and time.time() < _main_down_until:
            return _call(fallback, contents, schema, system, temperature)
        try:
            return _call(main, contents, schema, system, temperature)
        except errors.APIError as e:
            # Only overload-type failures switch models; a bad request would fail again anyway.
            if e.code not in RETRYABLE or not fallback:
                raise
            _main_down_until = time.time() + COOLDOWN_S
            return _call(fallback, contents, schema, system, temperature)
    except (httpx.TransportError, ConnectionError, TimeoutError):
        raise LLMError("Can't reach the AI service. Check the internet connection and try again.")
    except errors.APIError as e:
        if _is_daily_quota(e):
            raise QuotaExhausted("The daily AI quota is used up. Results so far are saved; run again later to resume.")
        if e.code in RETRYABLE:
            raise LLMError("The AI service is busy right now. Please try again in a minute.")
        if e.code in (401, 403):
            raise LLMError("The AI service rejected the API key. Check GEMINI_API_KEY in .env.")
        raise LLMError(f"The AI service returned an error ({e.code}).")
