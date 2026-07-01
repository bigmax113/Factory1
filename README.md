# Factory1 Translator API

Cloudflare Worker version of the Factory1 translation service.

## Endpoints

- `GET /` - service metadata
- `GET /v1/health` - public health check
- `GET /v1/translate/languages` - supported language codes, requires `X-API-Token`
- `POST /v1/translate` - translate text, requires `X-API-Token`

## Request

```json
{
  "text": "Hello world",
  "targets": ["pl", "ru"],
  "output": "list"
}
```

## List response

```json
{
  "time_sec": 0.56,
  "translations": [
    { "lang": "pl", "translation": "..." },
    { "lang": "ru", "translation": "..." }
  ]
}
```

## Map response

When `output` is omitted or set to `"map"`:

```json
{
  "time_sec": 0.56,
  "translations": {
    "pl": "...",
    "ru": "..."
  }
}
```

## Cloudflare setup

Install dependencies:

```powershell
npm install
```

Login to Cloudflare:

```powershell
npx wrangler login
```

Set secrets:

```powershell
npx wrangler secret put API_KEY
npx wrangler secret put API_TOKEN
```

Optional variables are in `wrangler.toml`:

- `XAI_MODEL`
- `XAI_CHAT_URL`
- `MAX_WORDS`
- `SUPPORTED_LANGUAGES`
- `CORS_ORIGIN`

Deploy:

```powershell
npm run deploy
```

After deploy, use the `workers.dev` URL from Wrangler output as the client-facing base URL.

## GitHub Actions deploy

This repo also includes `.github/workflows/deploy-worker.yml` for deploying from GitHub's Ubuntu runners.
It avoids local platform issues with Wrangler on Windows ARM.

Add these repository secrets in GitHub:

- `CLOUDFLARE_API_TOKEN`
- `CLOUDFLARE_ACCOUNT_ID`
- `API_KEY`
- `API_TOKEN`

Then run the `Deploy Cloudflare Worker` workflow manually, or push to `main`.
The workflow uploads `API_KEY` and `API_TOKEN` through Wrangler's `--secrets-file` option during deployment.
