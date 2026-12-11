# Central model router

## Decision

The existing Cloudflare Worker is the model router. Its public translation API calls the router in-process; Render calls the authenticated `/internal/chat` endpoint. This keeps provider credentials and model order in one deployment without an additional paid service. OpenRouter registration is not required.

```mermaid
flowchart LR
  A[Existing Cloudflare translation API] --> C[Central router in Cloudflare]
  B[Existing Render translation API] -->|Private service token| C
  C --> D[GPT-6 Luna high]
  D -->|Technical failure| E[Grok 4.3]
  E -->|Technical failure| F[Claude Haiku 5.5]
```

## Credentials and configuration

Manage provider secrets only on `factory1-translator` in Cloudflare Workers → Settings → Variables and Secrets, or with `wrangler secret put NAME`. Do not copy them into GitHub secrets or client code.

| Binding | Purpose |
| --- | --- |
| `API_KEY` | Existing xAI provider key; rotate here for both translation services |
| `OPENAI_API_KEY` | OpenAI provider key |
| `ANTHROPIC_API_KEY` | Anthropic provider key |
| `ROUTER_API_TOKEN` | Separate private Render-to-router credential; same value on Cloudflare and Render |
| `API_TOKEN` | Existing client credential of each public API; unchanged and separate from the router token |

`MODEL_ORDER=openai,xai,anthropic` sets priority. To disable a provider, remove its name from this list. `XAI_MODEL`, `OPENAI_MODEL`, and `ANTHROPIC_MODEL` select its model. OpenAI requests use high reasoning effort. `PROVIDER_TIMEOUT_MS` defaults to 30000. Non-secret values are declared in `wrangler.toml`; persist changes there when editing through the dashboard.

Render needs only `ROUTER_API_TOKEN`; its default `AI_ROUTER_URL` is `https://factory1-translator.bigmax113.workers.dev/internal/chat`. During rollout, Render preserves its old direct Grok mode until the router token is configured. Once configured, router failures never fall back to stale provider keys on Render. Its old `API_KEY` is unused in central mode and may be retired separately after verification.

## Failover behavior

All messages, prior turns, task instructions and requested target identifiers are passed to the next provider. Adapters translate only the provider wire format. HTTP errors (including rejected keys, depleted balance, rate limits and outages), network failures, timeouts, empty/truncated responses, malformed JSON and missing translations advance to the next configured provider. Identical source/target terminology is allowed. No semantic QA rejection is introduced.

Each provider gets one attempt per request. Per-isolate cooldowns temporarily skip rejected keys and overloaded providers. They are best-effort, not global persistent state; changing the credential immediately restores eligibility. The overall router deadline is 110 seconds. Cancellation stops further calls. If every provider fails, the caller receives a sanitized 502 and technical attempt metadata, without prompts, credentials or upstream error bodies.

Public request/response formats and client tokens are preserved. `X-AI-Provider`, `X-AI-Model` and `X-AI-Fallbacks` headers identify the selected provider on Cloudflare. Render `/v1/health` retains `{"status":"ok"}` and adds `X-AI-Routing: central|direct`.

The shared Cloudflare router is an infrastructure dependency for Render. Model failover handles provider failures, not a complete Cloudflare outage. Direct multi-provider access from Render would require duplicated provider credentials and a separate availability design.

## Private endpoints

Both require `Authorization: Bearer <ROUTER_API_TOKEN>`; a public `API_TOKEN` cannot access them.

- `POST /internal/chat`: `{"messages":[{"role":"user","content":"..."}],"max_output_tokens":4096,"targets":["pl"]}`. `targets` is optional for plain-text legacy UI requests. The result contains `text`, `provider`, `model`, and safe `attempts` metadata.
- `GET /internal/router/status`: configured providers and cooldowns, without credentials.

## Verification

Run `npm test` and `python -m unittest discover -s test -p test_app.py -v`. Tests cover key/auth/balance errors, provider outages, timeouts, fallback context, malformed and incomplete model output, cooldown/rotation, cancellation, secret redaction, unchanged terms, public token boundaries, existing map/list and legacy UI responses, and staged Render rollout.

Use a temporary canary Worker to exercise live provider failures; never replace a production key with a broken one for a test. Verify both original public URLs after deployment and confirm Render reports central routing.
