# Agent 4 — AI Intelligence & Summarization — Report

## 1. Implementation summary

Implemented `app/intelligence/` end to end, behind the `AIProvider` / `MeetingAnalyzer` ports:

* **Providers** (`providers/`): `MockAIProvider` (deterministic heuristic analysis of the
  delimited transcript + scriptable queue of raw outputs/errors/timeouts for tests),
  `OpenAIProvider` (Responses API, `text.format` json_schema `strict: true`, `store=False`),
  `VertexGeminiProvider` (google-genai `Client(vertexai=True, project, location)`, ADC,
  `response_json_schema` + `application/json`, AFC disabled), `AnthropicProvider` (Messages API,
  `output_config.format` json_schema by default, or a single forced strict tool that is never
  executed). Lazy SDK imports, API keys from `SecretProvider` on first use, SDK retries disabled,
  bounded retries with exponential backoff + jitter + `Retry-After`, per-attempt timeout,
  error mapping to `AITimeout` / `AIProviderError` (retryable flag) / `AIOutputValidationError`,
  usage extraction, refusal / truncation / safety-block handling, no tools.
* **Registry** (`providers/registry.py`): allowlist enforcement, mock always allowed, non-mock
  refused when `use_real_ai` is false, `DisabledAIProvider` when `run_ai` is false (READ_ONLY),
  fallback only when explicitly set and allowlisted.
* **Prompts**: `prompts/meeting_analysis_v1.py`, `PROMPT_VERSION="meeting_analysis_v1"`;
  strict rules + untrusted-data clause; random per-request 96-bit boundary token; segments
  flattened to one line (no forged lines/markers); only attendee display names sent.
* **Schemas**: provider-facing `MeetingAnalysisOutput` / `ReduceOutput` (no recipient/email
  fields; extra keys ignored) + `strict_json_schema()` (inlined refs, all required, nullable via
  type arrays or anyOf, unsupported keywords stripped).
* **Pipeline**: `summarizer.py` (single pass vs token-aware chunking with overlap, bounded
  concurrency, deterministic merge of decisions/action items, LLM reduce with deterministic
  fallback, one repair attempt, explicit fallback provider), `analyzer.py`
  (`TranscriptAnalyzer(provider, settings, clock, *, fallback=None, price_table=None)`),
  `pricing.py` (configurable price table; unknown model → 0 + warning), `factory.py`
  (`build_analyzer(settings, *, secrets, clock, http)`).
* **Guards** (`action_items.py`, `injection.py`): see docs/AI_PROVIDERS.md §6 — invalid refs and
  unverified quotes removed, uncited items dropped, injection-only items dropped, assignees
  verified against transcript, e-mails always resolved by the app (exact / unique name match),
  due dates kept only with explicit supporting date expression, near-duplicate merge, length
  clamps, e-mail scrubbing in free text, trusted title. Warnings are content-free.

### Lead follow-ups (implemented after CR responses)

* **CR-2 wired:** `ai_send_temperature` → all real providers; `anthropic_structured_mode`
  (`output_config` | `tool`, invalid → `ConfigurationError`) → Anthropic provider;
  `ai_price_table_json` (model-keyed JSON) → `PriceTable.from_settings` in `build_analyzer`.
* **CR-3:** `TranscriptAnalyzer.analyze` refuses HR/CLINICAL meetings with
  `ProviderNotAllowed` before any provider call unless the primary and any fallback are in
  `ai_sensitive_provider_allowlist` (default `[mock]`).
* **Injection review code:** `AnalysisResult.warnings` contains **`PROMPT_INJECTION_SUSPECTED`**
  (constant `app.intelligence.injection.PROMPT_INJECTION_WARNING`, inserted first) whenever
  strong injection indicators are detected; absent otherwise.
* CR-1 (pythonpath) and CR-4 (`AIOutputValidationError.retryable=False`) done by lead; tests
  now run with bare `.venv/bin/pytest` and assert the non-retryable behavior.

## 2. Files

Created (all within owned paths):

* `app/intelligence/{__init__,analyzer,summarizer,chunking,action_items,injection,pricing,tokens,factory}.py`
* `app/intelligence/prompts/{__init__,meeting_analysis_v1}.py`
* `app/intelligence/schemas/{__init__,analysis,json_schema}.py`
* `app/intelligence/providers/{__init__,base,mock,openai,anthropic,vertex_gemini,registry}.py`
* `tests/fixtures/transcripts/{staff_meeting_clear,ambiguous_suggestions,prompt_injection,deadlines_relative_vs_explicit}.json`, `loader.py` (fixture loader + `generate_long_meeting()`)
* `tests/unit/intelligence/{conftest,ai_test_helpers}.py` + 11 `test_ai_*.py` files
* `docs/AI_PROVIDERS.md`, this report

## 3. Tests

Command (run from repo root):

```
.venv/bin/pytest tests/unit/intelligence -q
```

Result: **109 passed, 0 failed, 0 skipped** (≈2 s). Per file: analyzer 19, injection+chunking 18,
lead_followups 12, guards 12, registry 12, openai 9, vertex 7, anthropic 6, provider_base 6,
schemas 4, mock+pricing 4.

Static checks: `.venv/bin/ruff check app/intelligence tests/unit/intelligence tests/fixtures/transcripts`
→ clean; `.venv/bin/mypy app/intelligence` (strict via pyproject) → "no issues found in 21
source files"; `mypy --strict tests/fixtures/transcripts/loader.py` → clean.

Coverage of requirements: every provider with mocked transport/client (OpenAI & Anthropic use
the **real SDKs** with an in-process `httpx2.MockTransport`; Vertex uses a fake client returning
real `google.genai.types` objects), timeouts, retries (429/5xx/529 retried, 4xx not), malformed
output + repair success/failure, refusal/truncation/safety, allowlist/fallback/mode rules,
chunking + reduce (+ deterministic reduce paths), dedupe with citation merge, hallucinated
citations/items removed, invented assignees nulled, model e-mails overwritten, relative vs
explicit deadlines, injection flagged and injection-only items dropped, usage/cost tracking
(including failed-validation usage), prompt version recorded, logs contain no transcript text,
and a test proving network is blocked without an injected transport.

Full-suite sanity run after follow-ups (`.venv/bin/pytest tests/unit tests/security`): 819
passed, 19 failed — all 19 in `tests/unit/backend/` (Agent 1; they use a fake analyzer and fail
because instances stay SCHEDULED; no AI-layer frames in the tracebacks).

## 4. Incident to report (safety)

During the first test run, the OpenAI/Anthropic SDK tests used `respx`, which **did not
intercept** the requests: openai-python 3.71 and anthropic 2.22 use the separate `httpx2`
package. About a dozen HTTPS requests reached `api.openai.com` / `api.anthropic.com`; all were
rejected with HTTP 401. They carried only the placeholder key `test-api-key-not-real`, the
literal strings "SYSTEM"/"USER DATA" and our JSON schema — no real credentials, no transcript
or personal data. Fixed immediately: providers accept an injectable `http_client`, tests use
`httpx2.MockTransport`, and `tests/unit/intelligence/conftest.py` now blocks DNS for all
non-local hosts (autouse), with a regression test. **Other agents using respx against these SDKs
would have the same problem.**

## 5. Known limitations

* Token counts are approximations (~chars/4); no local tokenizer installed. Budgets should keep
  headroom (defaults 100k single-pass / 12k chunk are conservative for current models).
* Injection detection is heuristic (English, regex). It is defense in depth; the real controls
  are no tools, no recipient fields, app-side recipient authorization and human review.
* Assignee verification is name-based; two attendees sharing a full name yield no e-mail.
* Date support: ISO, "Month D[, YYYY]", "D[th] [of] Month [YYYY]", US "M/D[/YY]". Day-first
  numeric dates are not recognized (conservative: due date dropped, wording kept).
* Real-provider behavior verified only against SDK request/response shapes and current docs,
  not live endpoints (no keys by design). First live PREVIEW run should confirm structured
  output acceptance for the chosen model.
* The reduce stage summarizes model-derived partials; free-text fields may still paraphrase
  injected content (flagged via uncertainty + warning; e-mail addresses removed).

## 6. Outstanding dependencies

* None blocking. No new packages required (uses installed openai, anthropic, google-genai, httpx2
  transitively). Real use needs Secret Manager secrets for OpenAI/Anthropic keys and
  `roles/aiplatform.user` for the Cloud Run SA (Vertex) — Agent 7 / ops.

## 7. Contract change requests (lead) — status: CR-1..4 accepted and implemented

* **CR-A4-1 (pytest path)**: bare `.venv/bin/pytest` cannot import `app` (no `pythonpath`);
  add `pythonpath = ["."]` to `[tool.pytest.ini_options]` (CLAUDE.md/Makefile use bare pytest).
  (Done by lead.) Note my tests rely on the default `prepend`
  import mode (`from ai_test_helpers import …`).
* **CR-A4-2 (settings)**: add `ai_send_temperature: bool | None` (None = provider default),
  `ai_anthropic_structured_mode: "json_schema"|"tool"`, and `ai_price_table_json: str | None`
  (fed to `PriceTable.from_json`) so these are configurable without code.
* **CR-A4-3 (sensitivity gating)**: add e.g. `ai_allowed_sensitivities` or a per-provider
  "BAA verified" flag so CLINICAL/HR meetings are not sent to a provider without a verified BAA.
  The analyzer receives `context.sensitivity` and could enforce it.
* **CR-A4-4 (retry semantics)**: consider making `AIOutputValidationError.retryable = False`
  (or limiting retries for it) to avoid repeated paid calls on persistently invalid output.

## 8. Review of Agent 6 AI-security controls (read-only)

Reviewed `app/security/redaction.py`, `app/security/config_guard.py`,
`app/permissions/policy.py`, `app/audit/service.py` and the call site
`app/meetings/transcript_handlers.py`.

Good:
* `authorize_recipients` never consumes AI output, fails closed, rejects externals/bot/inactive,
  organizer-only by default, CLINICAL/HR organizer-only, pilot allowlist enforced; `is_internal`
  is an exact domain match (subdomain/lookalike safe).
* Audit details drop content keys (`decisions`, `action_items`, `summary`, `prompt`, …) before
  redaction; the backend audits only provider/model/prompt_version/token counts.
* Redaction filter covers provider API key formats (`sk-…`, `AIza…`) and content-bearing keys.

Findings / recommendations:
1. **Auto-distribution of injection-flagged summaries** (A1/A6): addressed — A1 forces
   PENDING_REVIEW when `PROMPT_INJECTION_SUSPECTED` is in `AnalysisResult.warnings`.
2. **Fallback not covered by config_guard** (A6): `config_guard` checks MOCK/READ_ONLY only for the
   primary provider; a real `ai_fallback_provider` in MOCK mode is not flagged there (the AI
   registry does refuse it at build time — defense in depth exists, but the guard should match).
3. **Sensitivity-aware AI gating**: addressed by CR-3 (`ai_sensitive_provider_allowlist`).
4. **Exception chains in logs** (A1/A6): `RedactingFilter` scrubs messages/extras but not
   `exc_info` tracebacks. AI errors are now raised `from None` and carry content-free messages,
   but other adapters' chained SDK exceptions could surface response bodies via tracebacks;
   consider formatting `exc_info` through `scrub_text` too.
5. Redaction `_SENSITIVE_EXACT_KEYS` does not include `decisions`/`action_items` (audit does);
   AI logs use `decision_count`/`action_item_count` anyway, so no exposure from this layer.

## 9. Integration instructions

* Container (already wired by A1): `from app.intelligence.factory import build_analyzer`;
  `build_analyzer(settings, secrets=..., clock=..., http=...)`. Raises `ProviderNotAllowed` on a
  disallowed configuration (fail at startup).
* Tests needing a controllable analyzer: `TranscriptAnalyzer(MockAIProvider(), settings, clock)`;
  script outputs with `MockAIProvider.enqueue(...)`; `MockAIProvider.TIMEOUT` simulates timeouts.
* Pass a `MeetingContext` with calendar attendees (display names + e-mails) — required for
  assignee e-mail resolution; the bot (`is_self` or `settings.bot_email`) and resources are
  ignored.
* Use `AnalysisResult.warnings` codes (`injection:*`, `guard:*`, `ai:fallback_used:*`,
  `pricing:unknown_model:*`, `reduce:deterministic:*`) for reviewer UI / review routing.
* Synthetic fixtures for other agents (A8): load `tests/fixtures/transcripts/loader.py` by path
  (`importlib`), `load_fixture(name)` → `(Transcript, MeetingContext)`,
  `generate_long_meeting(n)` for chunking scenarios.
* Testing real SDKs: inject `http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fn))`;
  `respx` does not intercept openai/anthropic SDK traffic.
