const DEFAULT_XAI_CHAT_URL = "https://api.x.ai/v1/chat/completions";
const DEFAULT_MODEL = "grok-4.3";
const DEFAULT_MAX_WORDS = 500;

function jsonResponse(body, status = 200, env = {}) {
  return new Response(JSON.stringify(body, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...corsHeaders(env),
    },
  });
}

function corsHeaders(env = {}) {
  const origin = (env.CORS_ORIGIN || "").trim();
  if (!origin) {
    return {};
  }

  return {
    "Access-Control-Allow-Origin": origin,
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type,X-API-Token",
  };
}

function optionsResponse(env = {}) {
  return new Response(null, {
    status: 204,
    headers: corsHeaders(env),
  });
}

function supportedTargets(env = {}) {
  const raw = (env.SUPPORTED_LANGUAGES || "").trim();
  if (!raw) {
    return [];
  }

  return raw
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function maxWords(env = {}) {
  const parsed = Number.parseInt(env.MAX_WORDS || "", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_MAX_WORDS;
}

function wordCount(text) {
  return text.trim().split(/\s+/).filter(Boolean).length;
}

function requireApiToken(request, env = {}) {
  const expected = env.API_TOKEN;
  if (!expected) {
    return jsonResponse(
      { error: "server_misconfigured", details: "API_TOKEN is not set" },
      500,
      env,
    );
  }

  const got = request.headers.get("X-API-Token");
  if (!got || got !== expected) {
    return jsonResponse({ error: "unauthorized" }, 401, env);
  }

  return null;
}

async function parseJsonBody(request) {
  try {
    return await request.json();
  } catch {
    return {};
  }
}

function extractJsonObject(text) {
  const trimmed = String(text || "").trim();

  try {
    const direct = JSON.parse(trimmed);
    if (direct && typeof direct === "object" && !Array.isArray(direct)) {
      return direct;
    }
  } catch {
    // Fall through to best-effort extraction.
  }

  const match = trimmed.match(/\{[\s\S]*\}/);
  if (!match) {
    throw new Error("Model output is not a valid JSON object");
  }

  const extracted = JSON.parse(match[0]);
  if (!extracted || typeof extracted !== "object" || Array.isArray(extracted)) {
    throw new Error("Model output is not a valid JSON object");
  }

  return extracted;
}

async function callXaiChat(env, messages, maxOutputTokens = 4096) {
  if (!env.API_KEY) {
    throw new ServiceError(500, "server_misconfigured", "API_KEY is not set");
  }

  const response = await fetch(env.XAI_CHAT_URL || DEFAULT_XAI_CHAT_URL, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: env.XAI_MODEL || DEFAULT_MODEL,
      messages,
      max_output_tokens: maxOutputTokens,
    }),
  });

  const contentType = response.headers.get("Content-Type") || "";
  const bodyText = await response.text();

  if (!response.ok) {
    throw new ServiceError(
      502,
      "upstream_http_error",
      bodyText.slice(0, 2000) || `xAI request failed with status ${response.status}`,
    );
  }

  if (!contentType.toLowerCase().startsWith("application/json")) {
    throw new ServiceError(
      502,
      "upstream_http_error",
      `Unexpected content-type: ${contentType}. Body: ${bodyText.slice(0, 200)}`,
    );
  }

  const data = JSON.parse(bodyText);
  const content = data?.choices?.[0]?.message?.content;
  if (typeof content !== "string") {
    throw new ServiceError(502, "upstream_http_error", "xAI response has no message content");
  }

  return content;
}

async function translateHandler(request, env) {
  const authError = requireApiToken(request, env);
  if (authError) {
    return authError;
  }

  const data = await parseJsonBody(request);
  const text = String(data.text || "").trim();
  const rawTargets = data.targets || data.target_languages || data.languages || [];
  const output = String(data.output || "map").trim().toLowerCase();

  if (output !== "map" && output !== "list") {
    return jsonResponse(
      { error: "invalid_request", details: "Field 'output' must be 'map' or 'list'" },
      400,
      env,
    );
  }

  if (!Array.isArray(rawTargets)) {
    return jsonResponse(
      { error: "invalid_request", details: "Field 'targets' must be an array" },
      400,
      env,
    );
  }

  const targets = rawTargets.map((item) => String(item).trim()).filter(Boolean);
  if (!text) {
    return jsonResponse(
      { error: "invalid_request", details: "Field 'text' is required" },
      400,
      env,
    );
  }

  const limit = maxWords(env);
  if (wordCount(text) > limit) {
    return jsonResponse(
      { error: "invalid_request", details: `Text must be <= ${limit} words` },
      400,
      env,
    );
  }

  if (!targets.length) {
    return jsonResponse(
      { error: "invalid_request", details: "Field 'targets' must contain at least 1 language code" },
      400,
      env,
    );
  }

  const supported = supportedTargets(env);
  if (supported.length) {
    const unsupported = targets.filter((target) => !supported.includes(target));
    if (unsupported.length) {
      return jsonResponse(
        {
          error: "unsupported_language",
          details: `Unsupported targets: ${unsupported.join(", ")}`,
          supported,
        },
        400,
        env,
      );
    }
  }

  const start = Date.now();
  const targetsText = targets.join(", ");
  const system = [
    "You are a professional translation service.",
    "Return only a valid JSON object with no Markdown and no explanations.",
    'Use this exact format: {"<target>":"<translation>",...}.',
    "Each key must match one target language code from the request.",
    "Do not add extra keys.",
  ].join("\n");
  const user = [
    `targets: ${targetsText}`,
    "",
    "source_text:",
    text,
    "",
    "Return JSON exactly as described above.",
  ].join("\n");

  try {
    const raw = await callXaiChat(env, [
      { role: "system", content: system },
      { role: "user", content: user },
    ]);
    const parsed = extractJsonObject(raw);
    const translations = Object.fromEntries(
      targets.map((target) => [target, String(parsed[target] || "").trim()]),
    );
    const translationsOut =
      output === "list"
        ? targets.map((target) => ({ lang: target, translation: translations[target] || "" }))
        : translations;

    return jsonResponse(
      {
        time_sec: Number(((Date.now() - start) / 1000).toFixed(2)),
        translations: translationsOut,
      },
      200,
      env,
    );
  } catch (error) {
    if (error instanceof SyntaxError) {
      return jsonResponse(
        { error: "invalid_model_output", details: "Model output is not a valid JSON object" },
        502,
        env,
      );
    }

    if (error instanceof ServiceError) {
      return jsonResponse({ error: error.code, details: error.details }, error.status, env);
    }

    return jsonResponse({ error: "server_error", details: String(error.message || error) }, 500, env);
  }
}

function languagesHandler(request, env) {
  const authError = requireApiToken(request, env);
  if (authError) {
    return authError;
  }

  const languages = supportedTargets(env);
  return jsonResponse({ languages, validation: languages.length > 0 }, 200, env);
}

function notFound(env) {
  return jsonResponse({ error: "not_found" }, 404, env);
}

class ServiceError extends Error {
  constructor(status, code, details) {
    super(details);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export default {
  async fetch(request, env = {}) {
    if (request.method === "OPTIONS") {
      return optionsResponse(env);
    }

    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (path === "/" && request.method === "GET") {
      return jsonResponse(
        {
          service: "Factory1 Translator API",
          status: "ok",
          endpoints: ["/v1/health", "/v1/translate", "/v1/translate/languages"],
        },
        200,
        env,
      );
    }

    if (path === "/v1/health" && request.method === "GET") {
      return jsonResponse({ status: "ok" }, 200, env);
    }

    if (path === "/v1/translate/languages" && request.method === "GET") {
      return languagesHandler(request, env);
    }

    if (path === "/v1/translate" && request.method === "POST") {
      return translateHandler(request, env);
    }

    return notFound(env);
  },
};
