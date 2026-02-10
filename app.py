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
        "3) Return ONLY one valid JSON object. No markdown, no commentary.\n"
        "4) JSON keys MUST exactly match the targets list. Do not add extra keys.\n"
        "5) If you cannot translate reliably, return an empty string for that target.\n"
    )

    user = (
        f"SOURCE_LANG: {source_lang}\n"
        f"TARGETS: {targets_str}\n"
        "NOTE: sr-lat means Serbian (Latin script).\n\n"
        "SOURCE_TEXT:\n"
        f"{source_text}\n"
    )

    return system, user


def _build_qa_prompts(source_text: str, targets: list[str], candidate_translations: dict, source_lang: str) -> tuple[str, str]:
    targets_str = ", ".join(targets)
    cand_json = json.dumps(candidate_translations, ensure_ascii=False)

    system = (
        "You are a strict translation QA checker.\n"
        "You will receive source_text and candidate translations.\n"
        "For each target, ensure the translation is a faithful translation of source_text.\n"
        "If a candidate is unrelated, hallucinated, or changes meaning — FIX it.\n"
        "Return ONLY one valid JSON object with exactly the same keys as targets.\n"
        "No extra keys, no commentary.\n"
    )

    user = (
        f"SOURCE_LANG: {source_lang}\n"
        f"TARGETS: {targets_str}\n\n"
        "SOURCE_TEXT:\n"
        f"{source_text}\n\n"
        "CANDIDATE_TRANSLATIONS_JSON:\n"
        f"{cand_json}\n"
    )

    return system, user


# ---------------------------
# Routes
# ---------------------------
@app.route("/")
def index():
    return render_template("index.html", languages=LANGUAGES)


@app.route("/v1/health", methods=["GET"])
def v1_health():
    return jsonify({"status": "ok"}), 200


@app.route("/v1/translate/languages", methods=["GET"])
def v1_languages():
    auth_err = _require_api_token()
    if auth_err:
        return auth_err

    langs = _supported_targets_list()
    return jsonify({
        "languages": langs,
        "validation": bool(langs),
    }), 200


@app.route("/v1/translate", methods=["POST"])
def v1_translate():
    auth_err = _require_api_token()
    if auth_err:
        return auth_err

    data = request.get_json(silent=True) or {}

    text = (data.get("text") or "").strip()
    targets = data.get("targets") or data.get("target_languages") or data.get("languages") or []

    # Optional hint from client
    source_lang = (data.get("source_lang") or data.get("source") or data.get("source_language") or "").strip().lower()
    if not source_lang:
        source_lang = _detect_source_lang(text)

    if not isinstance(targets, list):
        return jsonify({"error": "invalid_request", "details": "Field 'targets' must be an array"}), 400

    targets = [str(x).strip() for x in targets if str(x).strip()]

    if not text:
        return jsonify({"error": "invalid_request", "details": "Field 'text' is required"}), 400
    if len(text.split()) > MAX_WORDS:
        return jsonify({"error": "invalid_request", "details": f"Text must be <= {MAX_WORDS} words"}), 400
    if not targets:
        return jsonify({"error": "invalid_request", "details": "Field 'targets' must contain at least 1 language code"}), 400

    supported = _supported_targets_list()
    if supported:
        bad = [t for t in targets if t not in supported]
        if bad:
            return jsonify({
                "error": "unsupported_language",
                "details": f"Unsupported targets: {', '.join(bad)}",
                "supported": supported
            }), 400

    if not _get_api_key():
        return jsonify({"error": "server_misconfigured", "details": "API_KEY is not set"}), 500

    start = time.time()

    try:
        # 1st pass translation
        sys1, usr1 = _build_translate_prompts(text, targets, source_lang)
        raw1 = _call_xai_chat(
            messages=[
                {"role": "system", "content": sys1},
                {"role": "user", "content": usr1},
            ],
            max_output_tokens=4096,
        )
        obj1 = _extract_json_object(raw1)
        translations = {t: str(obj1.get(t, "")).strip() for t in targets}

        # 2nd pass QA for non-English inputs (default ON)
        if VERIFY_NON_EN and source_lang not in ("en", "eng", "english"):
            sys2, usr2 = _build_qa_prompts(text, targets, translations, source_lang)
            raw2 = _call_xai_chat(
                messages=[
                    {"role": "system", "content": sys2},
                    {"role": "user", "content": usr2},
                ],
                max_output_tokens=4096,
            )
            obj2 = _extract_json_object(raw2)
            translations = {t: str(obj2.get(t, "")).strip() for t in targets}

        elapsed = round(time.time() - start, 2)
        return jsonify({"translations": translations, "time_sec": elapsed}), 200

    except ValueError as e:
        return jsonify({"error": "invalid_model_output", "details": str(e)}), 502
    except requests.exceptions.HTTPError as e:
        err_text = e.response.text if e.response is not None else str(e)
        return jsonify({"error": "upstream_http_error", "details": err_text[:2000]}), 502
    except Exception as e:
        return jsonify({"error": "server_error", "details": str(e)}), 500


# ---------------------------
# Legacy UI endpoint (kept)
# ---------------------------
@app.route("/translate", methods=["POST"])
def translate_legacy():
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    selected = data.get("languages", [])

    if not text:
        return jsonify({"error": "Введите текст"}), 400
    if len(text.split()) > MAX_WORDS:
        return jsonify({"error": f"Текст не должен превышать {MAX_WORDS} слов"}), 400
    if not selected:
        return jsonify({"error": "Выберите хотя бы один язык"}), 400
    if not _get_api_key():
        return jsonify({"error": "API-ключ не найден в окружении Render"}), 500

    prompt = f"Переведи этот текст на {', '.join(selected)}: {text}"

    start = time.time()
    try:
        content = _call_xai_chat(
            messages=[
                {"role": "system", "content": "Ты профессиональный переводчик. Отвечай кратко и точно."},
                {"role": "user", "content": prompt},
            ],
            max_output_tokens=4096,
        )
        elapsed = round(time.time() - start, 2)
        return jsonify({"translation": content, "time": elapsed})
    except requests.exceptions.HTTPError as e:
        err_text = e.response.text if e.response is not None else str(e)
        return jsonify({"error": f"HTTP ошибка: {err_text}"}), 500
    except Exception as e:
        return jsonify({"error": f"Ошибка: {e}"}), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
