import os
import json
import re
import time
import requests
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# ---------------------------
# Config (Render env vars)
# ---------------------------
MODEL = os.getenv("XAI_MODEL", "grok-4-fast-reasoning-latest")
XAI_URL = os.getenv("XAI_CHAT_URL", "https://api.x.ai/v1/chat/completions")

MAX_WORDS = int(os.getenv("MAX_WORDS", "500"))
SUPPORTED_LANGUAGES = os.getenv("SUPPORTED_LANGUAGES", "").strip()  # e.g. "en,ar,ru,fr" (optional)

# Decoding knobs (critical for "no hallucinations")
XAI_TEMPERATURE = float(os.getenv("XAI_TEMPERATURE", "0"))
XAI_TOP_P = float(os.getenv("XAI_TOP_P", "1"))
XAI_TIMEOUT_SEC = int(os.getenv("XAI_TIMEOUT_SEC", "120"))

# Verify translations for non-English input (2-pass). Default ON to stop "random unrelated text".
VERIFY_NON_EN = os.getenv("VERIFY_NON_EN", "1").strip().lower() not in ("0", "false", "no", "off")

# UI languages (legacy /translate endpoint)
LANGUAGES = [
    ("Английский", "английский"), ("Испанский", "испанский"), ("Французский", "французский"),
    ("Итальянский", "итальянский"), ("Латышский", "латышский"), ("Эстонский", "эстонский"),
    ("Грузинский", "грузинский"), ("Немецкий", "немецкий"), ("Русский", "русский"),
    ("Арабский", "арабский")
]


# ---------------------------
# Helpers: env getters
# ---------------------------
def _get_api_key() -> str | None:
    # Support both names to avoid configuration confusion
    key = (os.getenv("API_KEY") or os.getenv("XAI_API_KEY") or "").strip()
    return key or None


def _get_api_token() -> str | None:
    tok = (os.getenv("API_TOKEN") or "").strip()
    return tok or None


def _supported_targets_list() -> list[str]:
    raw = (os.getenv("SUPPORTED_LANGUAGES") or "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _detect_source_lang(text: str) -> str:
    """
    Very cheap heuristic hint:
      - Cyrillic -> ru
      - Latin -> en
      - otherwise -> auto
    """
    if re.search(r"[\u0400-\u04FF]", text or ""):
        return "ru"
    if re.search(r"[A-Za-z]", text or ""):
        return "en"
    return "auto"


# ---------------------------
# Auth for IT4 endpoints
# ---------------------------
def _require_api_token():
    expected = _get_api_token()
    if not expected:
        return jsonify({"error": "server_misconfigured", "details": "API_TOKEN is not set"}), 500

    got = (request.headers.get("X-API-Token") or "").strip()
    if not got or got != expected:
        return jsonify({"error": "unauthorized"}), 401

    return None


# ---------------------------
# xAI call + JSON extraction
# ---------------------------
def _call_xai_chat(messages: list[dict], max_output_tokens: int = 4096, timeout_sec: int | None = None) -> str:
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError("API_KEY is not set")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": MODEL,
        "messages": messages,
        # keep your existing param name to not break deployments
        "max_output_tokens": max_output_tokens,
        # determinism to kill hallucinations
        "temperature": XAI_TEMPERATURE,
        "top_p": XAI_TOP_P,
    }

    r = requests.post(
        XAI_URL,
        headers=headers,
        json=payload,
        timeout=timeout_sec or XAI_TIMEOUT_SEC,
    )
    r.raise_for_status()

    if not (r.headers.get("Content-Type", "").startswith("application/json")):
        raise RuntimeError(f"Unexpected content-type: {r.headers.get('Content-Type')}. Body: {r.text[:200]}")

    data = r.json()
    return data["choices"][0]["message"]["content"]


def _extract_json_object(text: str) -> dict:
    """Best-effort JSON object extraction from model output."""
    t = (text or "").strip()

    # Direct parse
    try:
        obj = json.loads(t)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Extract first {...} block
    m = re.search(r"\{.*\}", t, re.DOTALL)
    if m:
        candidate = m.group(0)
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            return obj

    raise ValueError("Model output is not a valid JSON object")


def _build_translate_prompts(source_text: str, targets: list[str], source_lang: str) -> tuple[str, str]:
    """
    Strong prompt to prevent substitution of the input.
    Use English instructions for maximum compliance across languages.
    """
    targets_str = ", ".join(targets)

    system = (
        "You are a professional translator.\n"
        "You MUST translate the provided source_text into each language in targets.\n"
        "CRITICAL RULES:\n"
        "1) Translate STRICTLY the provided source_text. Do NOT replace it with different content.\n"
        "2) Preserve meaning. Preserve numbers, dates, times, units, and punctuation.\n"
        "3) Return ONLY one valid JSON object.
