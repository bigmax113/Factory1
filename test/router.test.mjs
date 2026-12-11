import test from "node:test";
import assert from "node:assert/strict";
import { createModelRouter, parseTranslationJson } from "../src/model-router.js";
import worker from "../src/worker.js";

const messages = [{ role: "system", content: "Translate accurately. Return JSON." }, { role: "user", content: "Keep the device away from water." }];
const env = { API_KEY: "xai-test-secret", OPENAI_API_KEY: "openai-test-secret", ANTHROPIC_API_KEY: "anthropic-test-secret", API_TOKEN: "unchanged-client-token", ROUTER_API_TOKEN: "private-server-token" };
const translated = { pl: "Trzymaj z dala od wody.", ru: "Держите подальше от воды." };
const json = value => new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } });
const xai = (value = translated, finish = "stop") => json({ choices: [{ finish_reason: finish, message: { content: typeof value === "string" ? value : JSON.stringify(value) } }] });
const openai = (value = translated, status = "completed") => json({ status, output: [{ type: "message", content: [{ type: "output_text", text: JSON.stringify(value) }] }] });
const anthropic = () => json({ stop_reason: "end_turn", content: [{ type: "text", text: JSON.stringify(translated) }] });
const route = fetchImpl => createModelRouter({ fetchImpl, log: () => {} });

test("Default route uses GPT-6 Luna with high reasoning and accepts it without fallback", async () => {
  const calls = [];
  const result = await route(async (url, init) => {
    calls.push(url);
    assert.equal(url, "https://api.openai.com/v1/responses");
    const body = JSON.parse(init.body);
    assert.equal(body.model, "gpt-6-luna");
    assert.deepEqual(body.reasoning, { effort: "high" });
    assert.deepEqual(body.input, messages);
    return openai();
  }).complete(env, messages, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "openai");
  assert.deepEqual(result.attempts, []);
  assert.equal(calls.length, 1);
});

test("Default route tries Grok second if Luna is unavailable", async () => {
  const calls = [];
  const result = await route(async url => {
    calls.push(url);
    return url.includes("api.openai.com") ? new Response("", { status: 503 }) : xai();
  }).complete(env, messages, { targets: ["pl", "ru"] });
  assert.deepEqual(calls, ["https://api.openai.com/v1/responses", "https://api.x.ai/v1/chat/completions"]);
  assert.equal(result.provider, "xai");
  assert.deepEqual(JSON.parse(result.text), translated);
});

const grokFirst = { ...env, MODEL_ORDER: "xai,openai,anthropic" };

for (const code of [401, 402, 403, 429, 500, 503]) {
  test(`Grok HTTP ${code} falls back to OpenAI with the same context`, async () => {
    const calls = [];
    const router = route(async (url, init) => {
      const body = JSON.parse(init.body); calls.push(url);
      if (calls.length === 1) {
        assert.deepEqual(body.messages, messages);
        return new Response("provider raw body and secret must never escape", { status: code });
      }
      assert.equal(url, "https://api.openai.com/v1/responses");
      assert.equal(init.headers.Authorization, `Bearer ${env.OPENAI_API_KEY}`);
      assert.equal(body.model, "gpt-6-luna");
      assert.deepEqual(body.input, messages);
      assert.equal(body.store, false);
      return openai();
    });
    const result = await router.complete(grokFirst, messages, { targets: ["pl", "ru"] });
    assert.equal(result.provider, "openai");
    assert.equal(result.attempts[0].status, code);
    assert.deepEqual(JSON.parse(result.text), translated);
    assert.equal(calls.length, 2);
  });
}

test("Two unavailable providers reach Claude; system and prior turns are preserved", async () => {
  const context = [...messages, { role: "assistant", content: "Previous approved wording." }, { role: "user", content: "Next paragraph." }];
  let calls = 0;
  const result = await route(async (url, init) => {
    calls++;
    if (calls < 3) return new Response("unavailable", { status: 503 });
    const body = JSON.parse(init.body);
    assert.equal(url, "https://api.anthropic.com/v1/messages");
    assert.equal(init.headers["x-api-key"], env.ANTHROPIC_API_KEY);
    assert.equal(body.system, context[0].content);
    assert.deepEqual(body.messages, context.slice(1));
    assert.equal(body.model, "claude-haiku-5-5");
    return anthropic();
  }).complete(env, context, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "anthropic");
  assert.equal(calls, 3);
});

for (const bad of [() => xai("not JSON"), () => xai({ pl: "only one target" }), () => xai({ pl: "", ru: "translated" }), () => xai(translated, "length")]) {
  test("Malformed, missing or truncated translations fall back instead of exporting blanks", async () => {
    let count = 0;
    const result = await route(async () => ++count === 1 ? bad() : openai()).complete(grokFirst, messages, { targets: ["pl", "ru"] });
    assert.equal(result.provider, "openai");
    assert.deepEqual(JSON.parse(result.text), translated);
  });
}

test("OpenAI incomplete output falls through to Claude", async () => {
  let count = 0;
  const result = await route(async () => ++count === 1 ? openai(translated, "incomplete") : anthropic())
    .complete({ ...env, MODEL_ORDER: "openai,anthropic" }, messages, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "anthropic");
});

test("Unchanged technical terms are valid translations", async () => {
  const result = await route(async () => xai({ uk: "USB C" })).complete(grokFirst, messages, { targets: ["uk"] });
  assert.equal(result.provider, "xai");
  assert.equal(JSON.parse(result.text).uk, "USB C");
});

test("Timeout is bounded and moves to the next provider", async () => {
  let count = 0;
  const result = await route(async (_url, init) => {
    if (++count === 1) return new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }));
    return openai();
  }).complete({ ...grokFirst, PROVIDER_TIMEOUT_MS: "100" }, messages, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "openai");
  assert.equal(result.attempts[0].result, "timeout");
});

test("Rejected keys enter cooldown; rotating a key restores immediate eligibility", async () => {
  const calls = [];
  const router = route(async (url, init) => {
    calls.push([url, init.headers.Authorization]);
    if (url.includes("x.ai") && init.headers.Authorization.includes("xai-test-secret")) return new Response("bad key", { status: 401 });
    return url.includes("x.ai") ? xai() : openai();
  });
  await router.complete(grokFirst, messages);
  const second = await router.complete(grokFirst, messages);
  assert.equal(second.attempts[0].result, "cooldown");
  const third = await router.complete({ ...grokFirst, API_KEY: "rotated-xai-secret" }, messages);
  assert.equal(third.provider, "xai");
  assert.equal(calls.length, 4);
});

test("Exhausted routes disclose no provider response bodies or credentials", async () => {
  await assert.rejects(route(async () => new Response("sensitive body " + env.API_KEY, { status: 401 })).complete(env, messages), error => {
    assert.equal(error.code, "all_providers_failed");
    const safe = JSON.stringify(error);
    assert.ok(!safe.includes(env.API_KEY));
    assert.ok(!safe.includes("sensitive body"));
    assert.equal(error.attempts.length, 3);
    return true;
  });
});

test("Request cancellation does not continue to another billable provider", async () => {
  const controller = new AbortController(); let calls = 0;
  const router = route(async () => { calls++; controller.abort(); throw new Error("cancelled"); });
  await assert.rejects(router.complete(env, messages, { signal: controller.signal }), e => e.status === 499);
  assert.equal(calls, 1);
});

test("Configurable route order and disabled providers are enforced", async () => {
  let calls = 0;
  const result = await route(async url => { calls++; assert.ok(url.includes("anthropic.com")); return anthropic(); })
    .complete({ ...env, MODEL_ORDER: "anthropic,xai" }, messages);
  assert.equal(result.provider, "anthropic"); assert.equal(calls, 1);
  await assert.rejects(route(async () => assert.fail()).complete({ ...env, MODEL_ORDER: "typo" }, messages), e => e.status === 503);
});

test("Internal router rejects public client tokens and missing interservice credentials", async () => {
  for (const token of ["", env.API_TOKEN]) {
    const response = await worker.fetch(new Request("https://router.example/internal/chat", { method: "POST", headers: { Authorization: `Bearer ${token}` }, body: JSON.stringify({ messages }) }), env);
    assert.equal(response.status, 401);
  }
  const response = await worker.fetch(new Request("https://router.example/internal/router/status", { headers: { Authorization: `Bearer ${env.ROUTER_API_TOKEN}` } }), env);
  assert.equal(response.status, 200);
  const body = await response.text();
  assert.ok(body.includes("gpt-6-luna"));
  assert.ok(!body.includes(env.API_KEY));
});

test("Malformed internal requests fail before spending tokens", async () => {
  const response = await worker.fetch(new Request("https://router.example/internal/chat", { method: "POST", headers: { Authorization: `Bearer ${env.ROUTER_API_TOKEN}` }, body: JSON.stringify({ messages, max_output_tokens: 100000 }) }), env);
  assert.equal(response.status, 400);
});

test("Translation object requires own string fields for every target", () => {
  assert.throws(() => parseTranslationJson('{"pl":123}', ["pl"]));
  assert.throws(() => parseTranslationJson('{}', ["toString"]));
});

test("JSON null is rejected as a bad request, without calling a model", async () => {
  const response = await worker.fetch(new Request("https://router.example/internal/chat", { method: "POST", headers: { Authorization: `Bearer ${env.ROUTER_API_TOKEN}` }, body: "null" }), env);
  assert.equal(response.status, 400);
});

test("Redirects never forward a provider credential to another host", async () => {
  let calls = 0;
  const result = await route(async (url, init) => {
    assert.equal(init.redirect, "manual");
    assert.ok(!url.includes("untrusted.example"));
    if (++calls === 1) return new Response("", { status: 302, headers: { Location: "https://untrusted.example/" } });
    return openai();
  }).complete(grokFirst, messages, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "openai");
  assert.equal(result.attempts[0].status, 302);
});

test("Pathological response chunk counts are bounded before fallback", async () => {
  let calls = 0;
  const result = await route(async () => {
    if (++calls > 1) return openai();
    let sent = 0;
    return new Response(new ReadableStream({ pull(controller) { if (sent++ < 4100) controller.enqueue(new Uint8Array([32])); else controller.close(); } }), { headers: { "Content-Type": "application/json" } });
  }).complete(grokFirst, messages, { targets: ["pl", "ru"] });
  assert.equal(result.provider, "openai");
  assert.equal(result.attempts[0].result, "response_too_large");
});
