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
# NOTE: We intentionally read API_KEY / API_TOKEN at request-time (not module import-time)
# to avoid 'stale env' confusion after redeploys/restarts.

MODEL = os.getenv("XAI_MODEL", "grok-4-fast-non-reasoning")  # better default for translation
XAI_URL = os.getenv("XAI_CHAT_URL", "https://api.x.ai/v1/chat/completions")

MAX_WORDS = int(os.getenv("MAX_WORDS", "500"))
SUPPORTED_LANGUAGES = (os.getenv("SUPPORTED_LANGUAGES") or "").strip()  # optional: 'en,ru,ar,fr'

# Sampling knobs (critical for stability)
XAI_TEMPERATURE = float(os.getenv("XAI_TEMPERATURE", "0"))
XAI_TOP_P = float(os.getenv("XAI_TOP_P", "1"))
XAI_TIMEOUT_SEC = int(os.getenv("XAI_TIMEOUT_SEC", "120"))

# 2-pass QA for non-English input (default ON)
VERIFY_NON_EN = (os.getenv("VERIFY_NON_EN", "1").strip().lower() not in ("0", "false", "no", "off"))

# UI languages (legacy endpoint /translate used by the Tkinter/web UI)
LANGUAGES = [
    ("Английский", "английский"), ("Испанский", "испанский"), ("Французский", "французский"),
    ("Итальянский", "итальянский"), ("Латышский", "латышский"), ("Эстонский", "эстонский"),
    ("Грузинский", "грузинский"), ("Немецкий", "немецкий"), ("Русский", "русский"),
    ("Арабский", "арабский")
]


# ---------------------------
# Env getters (strip() is important)
# ---------------------------
def _get_api_key():
    # Support both names to prevent misconfiguration
    k = (os.getenv("API_KEY") or os.getenv("XAI_API_KEY") or "").strip()
    return k or None


def _get_api_token():
    t = (os.getenv("API_TOKEN") or "").strip()
    return t or None


def _supported_targets_list():
    if not SUPPORTED_LANGUAGES:
        return []
    return [x.strip() for x in SUPPORTED_LANGUAGES.split(",") if x.strip()]


def _detect_source_lang(text: str) -> str:
    """Cheap hints. Client may still pass source_lang explicitly."""
    if re.search(r"[\u0400-\u04FF]", text or ""):
        return "ru"
    if re.search(r"[\u0370-\u03FF\u1F00-\u1FFF]", text or ""):  # Greek ranges
        return "el"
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
def _call_xai_chat(messages, max_output_tokens: int = 4096, timeout_sec: int | None = None) -> str:
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError("API_KEY is not set")

    headers = {
        "Authorization": f"Bearer {api_key}",
        # IMPORTANT:
        # requests.post(..., json=payload) uses ensure_ascii=True by default (escapes non-ASCII as \uXXXX).
        # Some gateways/providers occasionally mishandle escaped unicode.
        # We send UTF-8 JSON bytes with ensure_ascii=False to preserve original characters.
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }

    payload = {
        "model": MODEL,
        "messages": messages,
        "max_output_tokens": max_output_tokens,
        "temperature": XAI_TEMPERATURE,
        "top_p": XAI_TOP_P,
    }

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    r = requests.post(
        XAI_URL,
        headers=headers,
        data=body,
        timeout=timeout_sec or XAI_TIMEOUT_SEC,
    )
    r.raise_for_status()

    if not r.headers.get("Content-Type", "").startswith("application/json"):
        raise RuntimeError(f"Unexpected content-type: {r.headers.get('Content-Type')}. Body: {r.text[:200]}")

    data = r.json()
    return data["choices"][0]["message"]["content"]


def _extract_json_object(text: str) -> dict:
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


def _build_translate_prompts(source_text: str, targets: list[str], source_lang: str):
    targets_str = ", ".join(targets)

    system = (
        "You are a professional translator.\n"
        "Return ONLY one valid JSON object (no markdown, no commentary).\n"
        "JSON keys MUST exactly match the targets list.\n"
        "Translate STRICTLY the provided source_text. Do NOT replace it with different content.\n"
        "Preserve meaning, numbers, dates/times, units, punctuation and proper names.\n"
        "Do NOT introduce profanity unless it exists in the source_text.\n"
        "If translation is not possible, return an empty string for that target.\n"
    )

    user = (
        f"SOURCE_LANG: {source_lang}\n"
        f"TARGETS: {targets_str}\n"
        "NOTE: sr-lat means Serbian (Latin script).\n\n"
        "SOURCE_TEXT:\n"
        f"{source_text}\n"
    )
    return system, user


def _build_qa_prompts(source_text: str, targets: list[str], candidate: dict, source_lang: str):
    targets_str = ", ".join(targets)
    cand_json = json.dumps(candidate, ensure_ascii=False)

    system = (
        "You are a strict translation QA checker.\n"
        "Fix any translation that is unrelated/hallucinated or changes meaning.\n"
        "Return ONLY one valid JSON object with exactly the same keys as targets.\n"
        "Do NOT introduce profanity unless it exists in the source_text.\n"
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
    return jsonify({"languages": langs, "validation": bool(langs)}), 200


@app.route("/v1/translate", methods=["POST"])
def v1_translate():
    auth_err = _require_api_token()
    if auth_err:
        return auth_err

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    targets = data.get("targets") or data.get("target_languages") or data.get("languages") or []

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
            return jsonify({"error": "unsupported_language", "details": f"Unsupported targets: {', '.join(bad)}", "supported": supported}), 400

    if not _get_api_key():
        return jsonify({"error": "server_misconfigured", "details": "API_KEY is not set"}), 500

    start = time.time()

    try:
        sys1, usr1 = _build_translate_prompts(text, targets, source_lang)
        raw1 = _call_xai_chat(
            messages=[{"role": "system", "content": sys1}, {"role": "user", "content": usr1}],
            max_output_tokens=4096,
        )
        obj1 = _extract_json_object(raw1)
        translations = {t: str(obj1.get(t, "")).strip() for t in targets}

        # Second pass QA for non-English input (default ON)
        if VERIFY_NON_EN and source_lang not in ("en", "eng", "english"):
            sys2, usr2 = _build_qa_prompts(text, targets, translations, source_lang)
            raw2 = _call_xai_chat(
                messages=[{"role": "system", "content": sys2}, {"role": "user", "content": usr2}],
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
