# Contributing to ProxyHealth AI

Thanks for helping. This page has the repo rules, the tools you need, and the commands that check your work. The full specification is in [`docs/`](docs/); start with `docs/DECISIONS.md`, then `docs/API_CONTRACT.md` and `docs/ARCHITECTURE.md`. When the code and the docs disagree, fix one of them and say which in your pull request.

## Layout

Two apps share one API contract:

- `apps/mobile/` is the Expo SDK 57 app (React Native 0.86, React 19, TypeScript 6, Expo Router in `src/app/`). One codebase covers iOS, Android and the web. Expo APIs change with every SDK, so check https://docs.expo.dev/versions/v57.0.0/ instead of relying on memory.
- `apps/api/` is the Python 3.13 FastAPI server (Pydantic v2, google-genai).
- `docs/` is the specification set (PRODUCT_SPEC, ARCHITECTURE, API_CONTRACT, AI_PROMPTS, RESOURCE_DB, DOCUMENT_TAXONOMY, COMPLIANCE_PRIVACY, BUILD_PLAN, DECISIONS) plus the operating guides (DEPLOYMENT, RUNBOOK, LOCAL_AI, DEMO_SCRIPT, STORE_LISTING).

## Set up

```bash
python3.13 -m venv apps/api/.venv
apps/api/.venv/bin/pip install -r apps/api/requirements.txt
(cd apps/mobile && npm ci --legacy-peer-deps)
make dev
```

`make dev` starts the API on :8000 and Expo web on :8081. With no `apps/api/.env` (or one copied from `apps/api/.env.example`) it runs in sample mode (`AI_PROVIDER=mock`) and needs no API keys. `npm ci` needs `--legacy-peer-deps` because openapi-typescript pins TypeScript 5. You need Node 24 LTS and Python 3.13.

## Repo rules

1. **Don't install or upgrade packages as a side effect of other work**, and never while someone else is installing in the same checkout. Everything the app needs is pinned in `apps/api/requirements.txt` and `apps/mobile/package-lock.json`. Add or upgrade a dependency only in its own change, with the reason.
2. **Respect file ownership.** `docs/BUILD_PLAN.md` (Appendix A) says which part of the project owns each file. Shared files (the API contract models in `apps/api/proxyhealth_api/contracts/`, the generated types in `apps/mobile/src/api/schema.d.ts`, the design tokens in `apps/mobile/src/design/tokens.ts`, the English base language pack `apps/api/data/langpacks/en.json`) are used by both apps, so change them in their own pull request. A contract change also updates `docs/API_CONTRACT.md`. Never edit `openapi.json` or `schema.d.ts` by hand; regenerate them with `make types`.
3. **Never create or edit `apps/mobile/ios/` or `apps/mobile/android/`.** Native configuration goes in `app.json` or a config plugin.
4. **Never keep users' papers.** The server must not save user documents or images, must not log document content, and the model must never make up phone numbers or web addresses. Help resources come only from the vetted YAML files in `apps/api/data/resources/`.
5. **Secrets only in `.env` files**, which git ignores. Commit `.env.example` instead.
6. **The whole app must run with zero API keys** (`AI_PROVIDER=mock`). Every feature needs a mock-provider path.
7. **Never install Ollama, LM Studio or an AI model as a side effect.** `make local-ai-setup` and `scripts/setup-local-ai.sh` download several gigabytes, so run them only on purpose. In tests, use a fake OpenAI-compatible server (`httpx.MockTransport` or a tiny ASGI app), never a real model or endpoint.

## Repo commands

| What | Command (from the repo root) |
|---|---|
| Everything | `make test` (API tests, ruff, strict mypy, `tsc`, jest, expo lint) |
| Full CI | `scripts/ci.sh` (15 steps; `CI_FROM=<step>` resumes, `CI_ONLY=<step>` runs one) |
| API tests | `apps/api/.venv/bin/pytest apps/api` |
| Python lint and types | `apps/api/.venv/bin/ruff check apps/api` and `apps/api/.venv/bin/mypy --config-file apps/api/pyproject.toml apps/api/proxyhealth_api apps/api/scripts apps/api/tests` (mypy reads its config only from the current folder, so the flag is required from the repo root) |
| Mobile | `cd apps/mobile && npx tsc --noEmit && npx jest && npx expo lint` |
| Every endpoint | `make smoke` (boots the mock API on a free port and calls each endpoint) |
| Web build | `make export-web` (always `--clear`, so a previous API URL is not cached) |
| Copies and types | `make sync-check` and `make types-check` |

On a fresh clone, run `make dev` once (or `cd apps/mobile && npx expo customize tsconfig.json`) before `make test`: it creates the git-ignored `apps/mobile/expo-env.d.ts` that the type-check needs. `scripts/ci.sh` does this for you.

Run everything through the virtualenv (`apps/api/.venv/bin/python`, `.../pytest`, `.../uvicorn`). `make help` lists all the commands.

## AI providers

Every setting is listed in `docs/ARCHITECTURE.md` §6.1 (the `.env.example` file); the reasons are decision D-32 in `docs/DECISIONS.md`.

- `AI_PROVIDER=mock` is the default. It needs no keys and serves the synthetic sample papers.
- `gemini` uses `GEMINI_KEYS` with `MODEL_PRO` and `MODEL_FAST`. Real papers go only to keys on the paid tier, never the Gemini free tier.
- `openai_compat` talks to any OpenAI-compatible `/chat/completions` endpoint, for example Ollama on `127.0.0.1:11434`. It is for test builds only, and `ENV=production` refuses it. The preset for a local model is `apps/api/.env.local-ai.example`; see `docs/LOCAL_AI.md`.

No provider may log prompts, images, model output or upstream error bodies.

## Mobile notes

- TypeScript 6 does not include `@types/*` automatically. `tsconfig.json` lists `"types": ["jest"]`; add to that list.
- `@testing-library/react-native` v14: `render()` is async (`const { getByText } = await render(<X/>)`), and the `screen` helper is not available.
- `expo-file-system` is the class-based API (`import { File, Directory, Paths } from 'expo-file-system'`) and has no web version. Every device feature (storage, camera, speech, notifications, secure store) needs a `Platform.OS === 'web'` path.
- An iOS simulator build needs Xcode. Without it, test with `npx expo start --web`, or on a phone: Expo Go for smoke checks only (`npx expo start --go`, with the API bound to your LAN; see the README's "Phone" note), or an Android development build for real device tests (`docs/RUNBOOK.md` §7.1). Store builds go through EAS.

## Pull requests

Keep each pull request to one change, say what you tested, and keep `make test` passing. Don't include real personal documents, ID numbers or photos of papers in issues, tests or fixtures; use the synthetic samples.
