// Provider credentials live only in the Cloudflare router's secret bindings.
const PROVIDERS = {
  xai: { key: "API_KEY", modelVar: "XAI_MODEL", model: "grok-4.3", url: "https://api.x.ai/v1/chat/completions" },
  openai: { key: "OPENAI_API_KEY", modelVar: "OPENAI_MODEL", model: "gpt-6-luna", url: "https://api.openai.com/v1/responses" },
  anthropic: { key: "ANTHROPIC_API_KEY", modelVar: "ANTHROPIC_MODEL", model: "claude-haiku-5-5", url: "https://api.anthropic.com/v1/messages" },
};

export class RouterError extends Error {
  constructor(status, code, details, attempts = []) {
    super(details);
    Object.assign(this, { status, code, details, attempts });
  }
}

class ProviderFailure extends Error {
  constructor(category, status = 0, retryAfter = 0) {
    super(category);
    Object.assign(this, { category, status, retryAfter });
  }
}

export function parseTranslationJson(text, targets) {
  const trimmed = String(text || "").trim();
  let parsed;
  try { parsed = JSON.parse(trimmed); }
  catch {
    const fenced = trimmed.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i);
    if (!fenced) throw new ProviderFailure("invalid_json");
    try { parsed = JSON.parse(fenced[1]); } catch { throw new ProviderFailure("invalid_json"); }
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new ProviderFailure("invalid_json");
  for (const target of targets) {
    if (!Object.hasOwn(parsed, target) || typeof parsed[target] !== "string" || !parsed[target].trim()) {
      throw new ProviderFailure("missing_translation");
    }
  }
  return Object.fromEntries(targets.map(target => [target, parsed[target].trim()]));
}

function routes(env) {
  const order = (env.MODEL_ORDER || "openai,xai,anthropic").split(",").map(s => s.trim()).filter(Boolean);
  if (!order.length || order.length > 3 || new Set(order).size !== order.length || order.some(p => !Object.hasOwn(PROVIDERS, p))) {
    throw new RouterError(503, "server_misconfigured", "MODEL_ORDER must contain unique supported providers");
  }
  return order.map(provider => ({ provider, ...PROVIDERS[provider], model: env[PROVIDERS[provider].modelVar] || PROVIDERS[provider].model }));
}

function providerRequest(route, key, messages, maxTokens, jsonMode) {
  const headers = { "Content-Type": "application/json", Accept: "application/json", "User-Agent": "Factory1-AI-Router/1.0" };
  let body;
  if (route.provider === "anthropic") {
    headers["x-api-key"] = key;
    headers["anthropic-version"] = "2023-06-01";
    body = { model: route.model, max_tokens: maxTokens,
      system: messages.filter(m => m.role === "system").map(m => m.content).join("\n\n"),
      messages: messages.filter(m => m.role !== "system") };
  } else {
    headers.Authorization = `Bearer ${key}`;
    if (route.provider === "openai") {
      body = { model: route.model, input: messages, max_output_tokens: maxTokens, store: false,
        reasoning: { effort: "high" }, ...(jsonMode ? { text: { format: { type: "json_object" } } } : {}) };
    } else {
      body = { model: route.model, messages, max_tokens: maxTokens,
        ...(jsonMode ? { response_format: { type: "json_object" } } : {}) };
    }
  }
  // Manual redirects plus the non-2xx check below fail closed on older workerd runtimes.
  return { method: "POST", redirect: "manual", headers, body: JSON.stringify(body) };
}

async function readProviderJson(response) {
  if (!(response.headers.get("Content-Type") || "").toLowerCase().startsWith("application/json")) {
    await response.body?.cancel();
    throw new ProviderFailure("invalid_response");
  }
  const reader = response.body?.getReader();
  if (!reader) throw new ProviderFailure("invalid_response");
  const chunks = []; let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 1024 * 1024) { await reader.cancel(); throw new ProviderFailure("response_too_large"); }
      if (chunks.length >= 4096) { await reader.cancel(); throw new ProviderFailure("response_too_large"); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try { return JSON.parse(new TextDecoder().decode(bytes)); }
  catch { throw new ProviderFailure("invalid_response"); }
}

function responseText(provider, data) {
  if (data.error) throw new ProviderFailure("provider_error");
  let text;
  if (provider === "xai") {
    const choice = data.choices?.[0];
    if (choice?.finish_reason && choice.finish_reason !== "stop") throw new ProviderFailure("incomplete_response");
    text = choice?.message?.content;
  } else if (provider === "openai") {
    if (data.status !== "completed") throw new ProviderFailure("incomplete_response");
    text = (data.output || []).filter(o => o.type === "message").flatMap(o => o.content || [])
      .filter(c => c.type === "output_text").map(c => c.text).join("");
  } else {
    if (!["end_turn", "stop_sequence"].includes(data.stop_reason)) throw new ProviderFailure("incomplete_response");
    text = (data.content || []).filter(c => c.type === "text").map(c => c.text).join("");
  }
  if (typeof text !== "string" || !text.trim()) throw new ProviderFailure("empty_response");
  return text;
}

export function createModelRouter({ fetchImpl = (...args) => globalThis.fetch(...args), now = Date.now, log = event => console.log(JSON.stringify(event)) } = {}) {
  // Isolate-local cooldowns suppress repeated calls to a rejected key. A secret
  // rotation resets eligibility immediately because the key is compared as well.
  const cooldowns = new Map();
  function status(env) {
    return routes(env).map(route => {
      const key = env[route.key]; const entry = cooldowns.get(route.provider);
      return { provider: route.provider, model: route.model, configured: Boolean(key),
        cooldownUntil: entry?.key === key && entry.until > now() ? new Date(entry.until).toISOString() : null };
    });
  }
  async function complete(env, messages, { maxOutputTokens = 4096, targets = [], signal: callerSignal } = {}) {
    const attempts = [];
    const timeoutMs = Math.min(60000, Math.max(100, Number(env.PROVIDER_TIMEOUT_MS) || 30000));
    const overall = AbortSignal.timeout(110000);
    for (const route of routes(env)) {
      if (callerSignal?.aborted || overall.aborted) throw new RouterError(504, "upstream_timeout", "Translation deadline exceeded", attempts);
      const key = env[route.key];
      if (!key) { attempts.push({ provider: route.provider, model: route.model, result: "not_configured" }); continue; }
      const cooldown = cooldowns.get(route.provider);
      if (cooldown?.key === key && cooldown.until > now()) {
        attempts.push({ provider: route.provider, model: route.model, result: "cooldown" }); continue;
      }
      const timeout = new AbortController();
      const timer = setTimeout(() => timeout.abort(), timeoutMs);
      const signal = AbortSignal.any([timeout.signal, overall, ...(callerSignal ? [callerSignal] : [])]);
      try {
        const response = await fetchImpl(route.url, { ...providerRequest(route, key, messages, maxOutputTokens, targets.length > 0), signal });
        if (!response.ok) {
          const retryAfter = Number(response.headers.get("Retry-After")) || 0;
          await response.body?.cancel();
          throw new ProviderFailure("http_error", response.status, retryAfter);
        }
        const text = responseText(route.provider, await readProviderJson(response));
        // Validate completeness before accepting this provider; never return blank targets.
        const normalized = targets.length ? JSON.stringify(parseTranslationJson(text, targets)) : text;
        cooldowns.delete(route.provider);
        log({ event: "ai_route", provider: route.provider, model: route.model, fallbacks: attempts, success: true });
        return { text: normalized, provider: route.provider, model: route.model, attempts };
      } catch (error) {
        if (callerSignal?.aborted) throw new RouterError(499, "request_cancelled", "Request cancelled", attempts);
        const failure = error instanceof ProviderFailure ? error : new ProviderFailure(signal.aborted ? "timeout" : "network_error");
        attempts.push({ provider: route.provider, model: route.model, result: failure.category, ...(failure.status ? { status: failure.status } : {}) });
        const seconds = [401, 403].includes(failure.status) ? 300 : failure.status === 429 ? Math.min(300, Math.max(10, failure.retryAfter || 30))
          : failure.status >= 500 || ["timeout", "network_error"].includes(failure.category) ? 15 : 0;
        if (seconds) cooldowns.set(route.provider, { key, until: now() + seconds * 1000 });
      } finally { clearTimeout(timer); }
    }
    log({ event: "ai_route", success: false, attempts });
    throw new RouterError(502, "all_providers_failed", "All AI providers are unavailable or returned incomplete translations", attempts);
  }
  return { complete, status };
}
