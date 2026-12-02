import os
import json
import re
import time
import requests
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

# Legacy direct mode remains available until ROUTER_API_TOKEN is configured.
# Once configured, every model request uses the central Cloudflare router.
API_KEY = os.getenv("API_KEY")
MODEL = os.getenv("XAI_MODEL", "grok-4.3")
XAI_URL = os.getenv("XAI_CHAT_URL", "https://api.x.ai/v1/chat/completions")

# IT4 integration auth (Render env var)
API_TOKEN = os.getenv("API_TOKEN")  # required for /v1/* endpoints
ROUTER_API_TOKEN = os.getenv("ROUTER_API_TOKEN")
AI_ROUTER_URL = os.getenv("AI_ROUTER_URL", "https://factory1-translator.bigmax113.workers.dev/internal/chat")


# Optional: server-side whitelist for targets. If empty => pass-through (no validation).
SUPPORTED_LANGUAGES = os.getenv("SUPPORTED_LANGUAGES", "").strip()  # e.g. "en,ar,ru,fr"
MAX_WORDS = int(os.getenv("MAX_WORDS", "500"))

# UI languages (legacy endpoint /translate used by the Tkinter/web UI)
LANGUAGES = [
    ("Английский", "английский"), ("Испанский", "испанский"), ("Французский", "французский"),
    ("Итальянский", "итальянский"), ("Латышский", "латышский"), ("Эстонский", "эстонский"),
    ("Грузинский", "грузинский"), ("Немецкий", "немецкий"), ("Русский", "русский"),
    ("Арабский", "арабский")
]


def _supported_targets_list() -> list[str]:
    if not SUPPORTED_LANGUAGES:
        return []
    return [x.strip() for x in SUPPORTED_LANGUAGES.split(",") if x.strip()]


def _require_api_token():
    """Auth for IT4 integration endpoints."""
    expected = API_TOKEN
    if not expected:
        # Misconfiguration: do not silently allow access.
        return jsonify({"error": "server_misconfigured", "details": "API_TOKEN is not set"}), 500

    got = request.headers.get("X-API-Token")
    if not got or got != expected:
        return jsonify({"error": "unauthorized"}), 401
    return None


def _call_model(messages: list[dict], max_output_tokens: int = 4096, timeout_sec: int = 120, targets=None) -> str:
    if ROUTER_API_TOKEN:
        if AI_ROUTER_URL != "https://factory1-translator.bigmax113.workers.dev/internal/chat":
            raise RuntimeError("AI_ROUTER_URL must use the approved Cloudflare router endpoint")
        payload = {"messages": messages, "max_output_tokens": max_output_tokens}
        if targets:
            payload["targets"] = targets
        response = requests.post(AI_ROUTER_URL,
            headers={"Authorization": f"Bearer {ROUTER_API_TOKEN}", "Content-Type": "application/json", "User-Agent": "Factory1-Render/1.0"},
            json=payload, timeout=timeout_sec, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Model router unavailable (HTTP {response.status_code})")
        result = response.json()
        content = result.get("text")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Model router returned no text")
        return content
    return _call_xai_chat_direct(messages, max_output_tokens, timeout_sec)


def _call_xai_chat_direct(messages: list[dict], max_output_tokens: int = 4096, timeout_sec: int = 120) -> str:
    if not API_KEY:
        raise RuntimeError("API_KEY not found in environment")
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": MODEL,
        "messages": messages,
        # Keep the same param name you already use to avoid breaking existing deployments.
        "max_output_tokens": max_output_tokens,
    }
    r = requests.post(XAI_URL, headers=headers, json=payload, timeout=timeout_sec)
    r.raise_for_status()

    # Ensure JSON response
    if not r.headers.get("Content-Type", "").startswith("application/json"):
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

    # Try to extract first {...} block
    m = re.search(r"\{.*\}", t, re.DOTALL)
    if m:
        candidate = m.group(0)
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            return obj

    raise ValueError("Model output is not a valid JSON object")


@app.route("/")
def index():
    return render_template("index.html", languages=LANGUAGES)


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
    if not (ROUTER_API_TOKEN or API_KEY):
        return jsonify({"error": "API-ключ не найден в окружении Render"}), 500

    prompt = f"Переведи этот текст на {', '.join(selected)}: {text}"

    start = time.time()
    try:
        content = _call_model(
            messages=[
                {"role": "system", "content": "Ты профессиональный переводчик. Отвечай кратко и точно. Сербский перевод всегда латиницей. Сохраняй коды языков, числа, единицы и плейсхолдеры."},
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


# ---------------------------
# IT4 integration endpoints
# ---------------------------
@app.route("/v1/translate/languages", methods=["GET"])
def v1_languages():
    auth_err = _require_api_token()
    if auth_err:
        return auth_err

    langs = _supported_targets_list()
    return jsonify({
        "languages": langs,
        "validation": bool(langs),  # true => targets are validated against the list
    })


@app.route("/v1/translate", methods=["POST"])
def v1_translate():
    auth_err = _require_api_token()
    if auth_err:
        return auth_err

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    targets = data.get("targets") or data.get("target_languages") or data.get("languages") or []

    output = (data.get("output") or "map").strip().lower()
    if output not in ("map", "list"):
        return jsonify({"error": "invalid_request", "details": "Field 'output' must be 'map' or 'list'"}), 400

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

    if not (ROUTER_API_TOKEN or API_KEY):
        return jsonify({"error": "server_misconfigured", "details": "API_KEY is not set"}), 500

    # Ask the model to return STRICT JSON. Keys must match targets.
    targets_str = ", ".join(targets)
    system = (
        "Ты профессиональный переводчик.\n"
        "Верни ТОЛЬКО валидный JSON-объект без markdown и без пояснений.\n"
        "Формат: {\"<target>\": \"<translation>\", ...}\n"
        "Где <target> — это код языка из списка targets (например: en, ar, de).\n"
        "Не добавляй никаких дополнительных ключей. "
        "Сербский перевод всегда латиницей. Сохраняй коды языков, числа, единицы, разметку и плейсхолдеры."
    )
    user = (
        f"targets: {targets_str}\n\n"
        f"source_text:\n{text}\n\n"
        "Верни JSON как описано выше."
    )

    start = time.time()
    try:
        raw = _call_model(
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_output_tokens=4096,
            targets=targets,
        )
        obj = _extract_json_object(raw)        # Ensure it is exactly translations keyed by targets (best-effort)
        translations = {t: str(obj.get(t, "")).strip() for t in targets}

        if output == "list":
            translations_out = [{"lang": t, "translation": translations.get(t, "")} for t in targets]
        else:
            translations_out = translations

        elapsed = round(time.time() - start, 2)
        return jsonify({
            "translations": translations_out,
            "time_sec": elapsed,
        }), 200
    except ValueError as e:
        # Model returned non-JSON; surface as error (contract requires JSON translations)
        return jsonify({
            "error": "invalid_model_output",
            "details": str(e),
        }), 502
    except requests.exceptions.HTTPError as e:
        err_text = e.response.text if e.response is not None else str(e)
        return jsonify({"error": "upstream_http_error", "details": err_text[:2000]}), 502
    except Exception as e:
        return jsonify({"error": "server_error", "details": str(e)}), 500


@app.route("/v1/health", methods=["GET"])
def v1_health():
    # health without auth (обычно так удобнее для мониторинга),
    # если хотите — легко включить токен по аналогии с /v1/translate.
    response = jsonify({"status": "ok"})
    response.headers["X-AI-Routing"] = "central" if ROUTER_API_TOKEN else "direct"
    return response, 200


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
