import { createModelRouter, RouterError as ServiceError, parseTranslationJson } from "./model-router.js";
const modelRouter = createModelRouter();
const DEFAULT_MAX_WORDS = 500;

function jsonResponse(body, status = 200, env = {}, extraHeaders = {}) {
  return new Response(JSON.stringify(body, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...corsHeaders(env),
      ...extraHeaders,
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
    "Access-Control-Expose-Headers": "X-AI-Provider,X-AI-Model,X-AI-Fallbacks",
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
    const data = await request.json();
    return data && typeof data === "object" && !Array.isArray(data) ? data : {};
  } catch {
    return {};
  }
}

function routingHeaders(result) {
  return { "X-AI-Provider": result.provider, "X-AI-Model": result.model, "X-AI-Fallbacks": String(result.attempts.length) };
}

async function internalRouterHandler(request, env, statusOnly = false) {
  if (!env.ROUTER_API_TOKEN) return jsonResponse({ error: "router_not_configured" }, 503);
  if (request.headers.get("Authorization") !== `Bearer ${env.ROUTER_API_TOKEN}`) return jsonResponse({ error: "unauthorized" }, 401);
  try {
    if (statusOnly) return jsonResponse({ providers: modelRouter.status(env) });
    const raw = await request.text();
    if (raw.length > 130000) return jsonResponse({ error: "invalid_request", details: "Router input is too large" }, 413);
    let data;
    try { data = JSON.parse(raw); } catch { return jsonResponse({ error: "invalid_request" }, 400); }
    if (!data || typeof data !== "object" || Array.isArray(data)) return jsonResponse({ error: "invalid_request" }, 400);
    const messages = data.messages;
    const targets = data.targets ?? [];
    const limit = data.max_output_tokens ?? 4096;
    if (!Array.isArray(messages) || !messages.length || messages.length > 16
      || messages.some(m => !m || !["system", "user", "assistant"].includes(m.role) || typeof m.content !== "string")
      || !messages.some(m => m.role === "user") || !Number.isInteger(limit) || limit < 128 || limit > 16384
      || !Array.isArray(targets) || targets.length > 64 || targets.some(t => typeof t !== "string" || !t || t.length > 128)) {
      return jsonResponse({ error: "invalid_request", details: "Invalid router messages, targets or token limit" }, 400);
    }
    const result = await modelRouter.complete(env, messages, { targets, maxOutputTokens: limit, signal: request.signal });
    return jsonResponse(result, 200, {}, routingHeaders(result));
  } catch (error) {
    if (error instanceof ServiceError) return jsonResponse({ error: error.code, details: error.details, attempts: error.attempts }, error.status);
    return jsonResponse({ error: "router_error", details: "Router could not complete the request" }, 502);
  }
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
    "Translate Serbian into Latin script. Preserve requested language codes, numbers, units, markup and placeholders.",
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
    const result = await modelRouter.complete(env, [
      { role: "system", content: system },
      { role: "user", content: user },
    ], { targets, signal: request.signal });
    const parsed = parseTranslationJson(result.text, targets);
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
      routingHeaders(result),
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
      return jsonResponse({ error: error.code, details: error.details, attempts: error.attempts }, error.status, env);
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

    if (path === "/internal/chat" && request.method === "POST") return internalRouterHandler(request, env);
    if (path === "/internal/router/status" && request.method === "GET") return internalRouterHandler(request, env, true);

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
