import assert from "node:assert/strict";
import worker from "../src/worker.js";

const baseEnv = {
  API_KEY: "test-xai-key",
  API_TOKEN: "test-service-token",
  XAI_MODEL: "grok-4.3",
  XAI_CHAT_URL: "https://api.x.ai/v1/chat/completions",
  MAX_WORDS: "500",
};

async function readJson(response) {
  return response.json();
}

async function request(path, options = {}, env = baseEnv) {
  return worker.fetch(new Request(`https://translator.example${path}`, options), env);
}

async function testHealth() {
  const response = await request("/v1/health");
  assert.equal(response.status, 200);
  assert.deepEqual(await readJson(response), { status: "ok" });
}

async function testUnauthorizedTranslate() {
  const response = await request("/v1/translate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text: "Hello world", targets: ["pl"] }),
  });

  assert.equal(response.status, 401);
  assert.deepEqual(await readJson(response), { error: "unauthorized" });
}

async function testInvalidOutput() {
  const response = await request("/v1/translate", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-API-Token": baseEnv.API_TOKEN,
    },
    body: JSON.stringify({ text: "Hello world", targets: ["pl"], output: "xml" }),
  });

  assert.equal(response.status, 400);
  assert.equal((await readJson(response)).error, "invalid_request");
}

async function testListOutput() {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (_url, init) => {
    const payload = JSON.parse(init.body);
    assert.equal(payload.model, "grok-4.3");
    assert.equal(payload.messages.length, 2);
    assert.equal(payload.max_tokens, 4096);
    assert.deepEqual(payload.response_format, { type: "json_object" });

    return new Response(
      JSON.stringify({
        choices: [{ message: { content: JSON.stringify({ pl: "Czesc swiecie", ru: "Privet mir" }) } }],
      }),
      { headers: { "Content-Type": "application/json" } },
    );
  };

  try {
    const response = await request("/v1/translate", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-API-Token": baseEnv.API_TOKEN,
      },
      body: JSON.stringify({ text: "Hello world", targets: ["pl", "ru"], output: "list" }),
    });

    assert.equal(response.status, 200);
    const body = await readJson(response);
    assert.deepEqual(body.translations, [
      { lang: "pl", translation: "Czesc swiecie" },
      { lang: "ru", translation: "Privet mir" },
    ]);
    assert.equal(typeof body.time_sec, "number");
  } finally {
    globalThis.fetch = originalFetch;
  }
}

async function testDefaultMapOutput() {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () =>
    new Response(
      JSON.stringify({
        choices: [{ message: { content: '{"pl":"Czesc swiecie","ru":"Privet mir"}' } }],
      }),
      { headers: { "Content-Type": "application/json" } },
    );

  try {
    const response = await request("/v1/translate", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-API-Token": baseEnv.API_TOKEN,
      },
      body: JSON.stringify({ text: "Hello world", targets: ["pl", "ru"] }),
    });

    assert.equal(response.status, 200);
    assert.deepEqual((await readJson(response)).translations, {
      pl: "Czesc swiecie",
      ru: "Privet mir",
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
}

await testHealth();
await testUnauthorizedTranslate();
await testInvalidOutput();
await testListOutput();
await testDefaultMapOutput();

console.log("worker tests passed");
