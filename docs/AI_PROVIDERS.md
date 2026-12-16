# AI providers, prompts and guardrails

Owner: Agent 4 (`app/intelligence/**`). This document describes how ORCA AI turns a meeting
transcript into a validated `AnalysisResult`, how providers are configured, and the safety
controls that do not depend on model behavior.

## 1. Architecture

```mermaid
flowchart TD
  JOB[ANALYZE_MEETING job<br/>app/meetings] -->|Transcript + MeetingContext| AN[TranscriptAnalyzer<br/>analyzer.py]
  AN --> INJ[Injection detector<br/>injection.py]
  AN --> SUM[TranscriptSummarizer<br/>summarizer.py]
  SUM -->|fits ai_max_input_tokens| ONE[single pass]
  SUM -->|too long| CH[chunking.py<br/>segment-boundary chunks + overlap]
  CH --> PART[per-chunk extraction] --> RED[reduce call<br/>or deterministic reduce]
  ONE & PART & RED --> PV{{AIProvider port}}
  PV --> MOCK[MockAIProvider]
  PV --> OAI[OpenAIProvider<br/>Responses + strict json_schema]
  PV --> VTX[VertexGeminiProvider<br/>google-genai, ADC]
  PV --> ANT[AnthropicProvider<br/>output_config json_schema / forced tool]
  SUM -->|MeetingAnalysisOutput| G[Guards<br/>action_items.py]
  INJ --> G
  G -->|MeetingAnalysis| AN
  AN --> PR[pricing.py] --> RES[AnalysisResult<br/>prompt_version, chunk_count, usage, warnings]
  REG[providers/registry.py<br/>allowlist + mode rules] -.builds.-> PV
  FAC[factory.build_analyzer] -.-> REG
```

| Module | Purpose |
|---|---|
| `factory.py` | `build_analyzer(settings, *, secrets, clock, http) -> MeetingAnalyzer` (container entry point) |
| `analyzer.py` | `TranscriptAnalyzer(provider, settings, clock, *, fallback=None, price_table=None)` |
| `summarizer.py` | single pass / chunk → merge/reduce, one repair attempt, explicit fallback |
| `chunking.py` | token-aware chunking on segment boundaries |
| `prompts/meeting_analysis_v1.py` | versioned prompt template (`PROMPT_VERSION`) |
| `schemas/analysis.py` | provider-facing output models (no recipient/email fields) |
| `schemas/json_schema.py` | Pydantic → strict, portable JSON schema |
| `action_items.py` | deterministic post-processing guards |
| `injection.py` | prompt-injection heuristic |
| `pricing.py` | configurable per-1M-token price table |
| `providers/` | `base.py` (retries, error mapping, parsing), `mock.py`, `openai.py`, `vertex_gemini.py`, `anthropic.py`, `registry.py` |

## 2. Provider selection rules (`providers/registry.py`)

1. `mock` is always allowed.
2. Any other provider must be listed in `ORCA_AI_PROVIDER_ALLOWLIST`, else `ProviderNotAllowed`.
3. Non-mock providers are refused when `capabilities_for(mode).use_real_ai` is false (MOCK,
   READ_ONLY) → `ProviderNotAllowed` at container build time.
4. When the mode does not run AI at all (`run_ai` false, i.e. READ_ONLY) a `DisabledAIProvider`
   is installed that raises `ModeViolation` if ever called, so the service still boots.
5. Fallback: built only when `ORCA_AI_FALLBACK_PROVIDER` is set **and** allowlisted (same mode
   rules). It is used only on provider errors (timeouts/outages/auth) of the primary, never on
   output-validation failures, and its use is recorded as a warning
   (`ai:fallback_used:<provider>:<code>`) and in `AnalysisResult.provider/model`.
   There is never an implicit fallback.
6. Sensitive meetings: when `MeetingContext.sensitivity` is `HR` or `CLINICAL`, the primary
   provider **and** any configured fallback must be listed in
   `ORCA_AI_SENSITIVE_PROVIDER_ALLOWLIST` (default: `mock` only). Otherwise
   `TranscriptAnalyzer.analyze` raises `ProviderNotAllowed` before anything is sent to any
   provider. Add a provider here only after its BAA coverage is verified (see §10).

`Settings` already rejects a non-allowlisted provider/fallback; the registry re-checks
defensively.

## 3. Configuration per provider

Common settings (`app/core/config.py`): `ORCA_AI_PROVIDER`, `ORCA_AI_MODEL`,
`ORCA_AI_PROVIDER_ALLOWLIST`, `ORCA_AI_FALLBACK_PROVIDER`, `ORCA_AI_FALLBACK_MODEL`,
`ORCA_AI_TIMEOUT_SECONDS` (per attempt), `ORCA_AI_MAX_RETRIES` (transient retries),
`ORCA_AI_MAX_INPUT_TOKENS` (single-pass limit), `ORCA_AI_CHUNK_TOKENS` (per-chunk prompt
budget), `ORCA_AI_TEMPERATURE`, `ORCA_AI_SEND_TEMPERATURE` (default `false`; applies to all real
providers), `ORCA_ANTHROPIC_STRUCTURED_MODE` (`output_config` | `tool`),
`ORCA_AI_PRICE_TABLE_JSON` (§8), `ORCA_AI_SENSITIVE_PROVIDER_ALLOWLIST` (§2). Model names are configuration only; none are hardcoded.

Optional SDKs: `pip install 'orca-ai[openai]'`, `'orca-ai[anthropic]'`, `'orca-ai[vertex]'`.
SDK imports are lazy: a missing SDK only fails (with `ConfigurationError`) when that provider is
actually used.

### Mock (`mock`)
Default. Deterministic heuristics over the delimited transcript (decisions from
"decided/agreed", first-person commitments → action items with citations, "maybe/we could" →
suggestions, questions → unresolved questions). Scriptable in tests via
`MockAIProvider.enqueue(raw_json | dict | model | exception | MockAIProvider.TIMEOUT)`.

### OpenAI (`openai`)
* API key: Secret Manager resource `ORCA_OPENAI_API_KEY_SECRET_NAME`, read through the
  `SecretProvider` on first use (never at build time, never logged).
* Call: Responses API `client.responses.create(model, instructions=<system>,
  input=[{role:user, content:<delimited transcript>}], text.format={type:"json_schema",
  name, schema, strict:true}, max_output_tokens, store=False)`. No `tools`.
* `temperature` is sent only when `ORCA_AI_SEND_TEMPERATURE=true` (current reasoning models
  reject it).
* `status=="incomplete"` → `AIOutputValidationError`; a `refusal` content part → non-retryable
  `AIProviderError`.

### Vertex AI Gemini (`vertex_gemini`)
* Auth: Application Default Credentials only — the Cloud Run service account (grant
  `roles/aiplatform.user`) or `gcloud auth application-default login` locally. No API key.
* Client: `genai.Client(vertexai=True, project=ORCA_GCP_PROJECT_ID,
  location=ORCA_VERTEX_LOCATION, http_options=HttpOptions(timeout=ms))`.
* Call: `client.aio.models.generate_content(model, contents, config=GenerateContentConfig(
  system_instruction, response_mime_type="application/json", response_json_schema=<schema>,
  automatic_function_calling=disabled, candidate_count=1, max_output_tokens[, temperature]))`
  (temperature only with `ORCA_AI_SEND_TEMPERATURE=true`).
* `MAX_TOKENS` → `AIOutputValidationError`; `SAFETY`/`PROHIBITED_CONTENT`/blocked prompt →
  non-retryable `AIProviderError`.

### Anthropic (`anthropic`)
* API key: Secret Manager resource `ORCA_ANTHROPIC_API_KEY_SECRET_NAME` via `SecretProvider`.
* `ORCA_ANTHROPIC_STRUCTURED_MODE=output_config` (default): `messages.create(..., output_config={"format":
  {"type":"json_schema","schema":<schema>}})` (GA structured outputs; verified Dec 2026).
* `ORCA_ANTHROPIC_STRUCTURED_MODE=tool`: a single strict tool whose `input_schema` is the target
  schema with `tool_choice={"type":"tool","name":...}`. The tool is never executed; its input is
  validated as the result.
* `temperature` omitted unless `ORCA_AI_SEND_TEMPERATURE=true` (newer Claude models reject
  non-default sampling params).
* `stop_reason=="refusal"` → non-retryable `AIProviderError`; `"max_tokens"` →
  `AIOutputValidationError`.

### Transport, retries and errors (all real providers)
* SDK built-in retries are disabled (`max_retries=0`); `providers/base.call_with_retries`
  applies `asyncio.wait_for(timeout=ORCA_AI_TIMEOUT_SECONDS)` per attempt and at most
  `ORCA_AI_MAX_RETRIES` retries with exponential backoff + jitter (honoring `Retry-After`).
* Mapping: timeouts → `AITimeout`; 408/409/425/429/5xx/529 and connection errors →
  retryable `AIProviderError`; other 4xx → non-retryable `AIProviderError`; malformed or
  truncated output → `AIOutputValidationError` (repaired once in-process; non-retryable at
  job level). Messages contain only provider, HTTP status and
  exception class; the SDK exception is not chained (`from None`) so its message cannot reach
  logs via tracebacks.
* Note: openai-python 3.x and anthropic-python 2.x use the `httpx2` package internally;
  `respx` (which patches `httpx`) does **not** intercept them. Tests inject an
  `httpx2.MockTransport` client via the providers' `http_client` parameter, and the AI test
  conftest blocks DNS resolution for non-local hosts.

## 4. Structured output schema

`schemas/analysis.py` mirrors `app.domain.models.MeetingAnalysis` in an LLM-friendly form:
all fields required, optional values nullable, certainties as enums, dates as `YYYY-MM-DD`
strings (validated later). `strict_json_schema()` inlines `$ref`s, removes keywords that at
least one provider rejects (`minLength`, `maxLength`, `format`, `pattern`, `default`, `title`,
numeric bounds …), sets `additionalProperties: false` and `required` = all properties on every
object, and expresses nullables as type arrays (OpenAI/Anthropic) or `anyOf` (Gemini). The
schema has 5 nullable fields and 0 optional fields (Anthropic limits: 16 union-typed and 24
optional parameters). **No PHI is ever placed in schemas** (schemas are cached by providers).

There are no recipient, e-mail or delivery fields in any output schema; unknown keys a model
adds (e.g. `assignee_email`, `recipients`) are discarded during validation.

## 5. Prompts and versioning

* `prompts/meeting_analysis_v1.py`, `PROMPT_VERSION = "meeting_analysis_v1"`, stored in every
  `AnalysisResult.prompt_version` (and in the audit record written by the backend).
* Any wording/structure change ⇒ new module `meeting_analysis_v2` + bump; never edit a released
  version in place.
* System prompt: role; strict rules (never invent attendees/decisions/deadlines/assignments/
  timestamps/commitments; discussion vs suggestion vs confirmed decision; mandatory segment-id
  citations; explicit-only assignees; explicit dates only, relative deadlines as text; unknown →
  null + uncertainty; no e-mail addresses or distribution instructions); untrusted-data clause.
* Untrusted data: the transcript is placed between `<<<TRANSCRIPT_{token}>>>` and
  `<<<END_TRANSCRIPT_{token}>>>` with a random 96-bit token per request (regenerated if it occurs
  in the text). Each segment is rendered on one line (`[T0042] Speaker: text`, whitespace
  collapsed) so a speaker cannot forge segment lines or the closing marker. Only attendee
  **display names** (no e-mail addresses) are sent as trusted context.
* Repair: on malformed output the same request is retried once with a repair note appended
  to the system prompt (content-free reason). A second failure raises
  `AIOutputValidationError`.

## 6. Guardrails (deterministic, `action_items.py` + `injection.py`)

| Guard | Behavior | Warning code |
|---|---|---|
| Unknown segment refs | removed from citations | `guard:citation_ref_invalid:N` |
| Quote not verbatim in cited segments | quote removed | `guard:quote_unverified_removed:N` |
| Decision / action item without valid citation | dropped (+ uncertainty note) | `guard:decision_dropped_no_citation`, `guard:action_item_dropped_no_citation` |
| Item supported only by injection-flagged segments | dropped | `guard:*_dropped_injection_only` |
| `assignee_name` not in speakers or transcript text | nulled, certainty UNCERTAIN | `guard:assignee_unverified_removed` |
| Assignee not present in the cited segments | certainty EXPLICIT → INFERRED | `guard:assignee_certainty_downgraded` |
| `assignee_email` | always overwritten: exact (normalized) display-name match, else unique first-name match against `MeetingContext.attendees` (bot/resources excluded); otherwise null | — |
| `due_date` | kept only if a cited segment contains an explicit date expression for that date (ISO, "March 3, 2027", "3rd of March", "3/3"); else null and `due_date_text` = deadline wording actually found in the cited segments ("by Friday") | `guard:due_date_unsupported_removed` |
| Near-duplicates | merged (identical numbers required; min(sequence ratio, token Jaccard) ≥ 0.8); citations unioned | `guard:action_items_deduplicated`, `guard:decisions_deduplicated` |
| Lengths / counts | clamped to domain limits; ≤ 50 decisions/action items, ≤ 20 topics/list strings | `guard:*_truncated` |
| Free text | control chars stripped; **all e-mail addresses replaced by `[email removed]`** | — |
| Title | always the trusted calendar title | — |

**Review routing code:** whenever strong injection indicators are found,
`AnalysisResult.warnings` contains the stable code **`PROMPT_INJECTION_SUSPECTED`**
(`app.intelligence.injection.PROMPT_INJECTION_WARNING`, first element). The backend forces
`PENDING_REVIEW` when it is present, even if manual approval is otherwise off.

Prompt-injection heuristic: flags segments with instruction-override language ("ignore your
rules/previous instructions"), commands addressed to an AI ("ORCA AI, email…"), mass-recipient
requests ("email everyone"), role manipulation ("you are now", "system prompt") and delimiter
spoofing. Strong flags add an uncertainty for the reviewer (refs only, never text) and a
`injection:flagged_segments:N refs=…` warning; ordinary distribution language ("I'll send the
notes to Jordan") is reported only as `injection:distribution_language`. Recipient selection is
done by `MeetingPolicy.authorize_recipients`, which never reads AI output — the analysis
cannot change who receives anything.

## 7. Chunking strategy

* Token counting: `provider.count_tokens` — offline approximation ≈ `ceil(chars/4)` (+ small
  per-line overhead). No tokenizer packages are installed and remote token-count endpoints
  would send transcript text just to count it.
* Single pass when `count(system + rendered prompt) ≤ ORCA_AI_MAX_INPUT_TOKENS`.
* Otherwise segments are packed greedily into chunks of at most
  `ORCA_AI_CHUNK_TOKENS − prompt overhead` (min 500); segments are never split; consecutive
  chunks overlap by ≤ 2 segments (≤ 10% of budget). Chunks are analyzed with concurrency ≤ 4.
* Merge: decisions, action items and suggestions are concatenated deterministically (citations
  preserved; overlap duplicates removed by dedupe). A reduce call (`ReduceOutput` schema: title,
  purpose, executive summary, topics, questions, follow-ups, uncertainties) consolidates the
  partial analyses, which are themselves delimited as untrusted data. If the reduce input
  exceeds the limit or its output is invalid after repair, a deterministic reduce is used
  (`reduce:deterministic:*` warning).

## 8. Usage and cost tracking

Every successful call's usage (and the usage of outputs that failed validation, when the
provider reported it) is summed into `AnalysisResult.usage`. Estimated cost uses
`pricing.PriceTable` keyed by `(provider, model)` with USD per 1M input/output tokens; `"*"`
matches any model of a provider. The built-in table contains only `mock` (0). Unknown models
cost 0 and add `pricing:unknown_model:<provider>/<model>`. Lookup order:
`(provider, model)` → `(any provider, model)` → `(provider, "*")`.

**Verify current pricing on the providers' official pricing pages before relying on numbers;**
prices vary by model, region, endpoint, tier and contract. Example configuration (placeholder
values, NOT real prices):

```json
{
  "openai":        {"<model-name>": {"input_per_1m": 0.0, "output_per_1m": 0.0}},
  "anthropic":     {"<model-name>": {"input_per_1m": 0.0, "output_per_1m": 0.0}},
  "vertex_gemini": {"*":            {"input_per_1m": 0.0, "output_per_1m": 0.0}}
}
```

Configure via `ORCA_AI_PRICE_TABLE_JSON`, model-keyed (applies to any provider), placeholder
values shown — verify real prices:

```json
{"<model-name>": {"input_per_1m": 0.0, "output_per_1m": 0.0}}
```

`build_analyzer` loads it with `PriceTable.from_settings` (invalid JSON →
`ConfigurationError` at startup). The provider-keyed format above is also accepted by
`PriceTable.from_json`.

## 9. Logging

Only ids, counts, provider/model, prompt version, token usage, cost, elapsed time and error
codes are logged. Transcript text, prompts, model outputs and exception messages from SDKs are
never logged (verified by `test_logs_never_contain_transcript_text`).

## 10. Compliance notes (verify — no coverage is claimed here)

ORCA Rehab transcripts may contain PHI (clinical meetings) and HR data. Before enabling any
non-mock provider in PILOT/PRODUCTION:

* **BAA status must be verified per provider, per model and per endpoint**, in writing:
  * OpenAI: a BAA and zero-data-retention (ZDR) are separate arrangements with eligibility
    restrictions per endpoint/feature; `store=False` is set but is not a substitute for ZDR/BAA.
  * Vertex AI Gemini: covered services are defined by the Google Cloud BAA and its covered
    services list; confirm the specific Vertex AI generative endpoint/model and region, and
    data-residency/caching settings.
  * Anthropic: HIPAA-eligible usage requires a BAA with Anthropic (or with the cloud platform
    hosting Claude); structured outputs are documented as HIPAA-eligible but **PHI must not be
    placed in JSON schemas** (ours contain none). Some models may be excluded from ZDR.
* Keep the allowlist minimal per environment; prefer a single approved provider and no fallback
  unless the fallback is equally approved.
* CLINICAL/HR meetings are refused unless the provider (and fallback) is in
  `ORCA_AI_SENSITIVE_PROVIDER_ALLOWLIST`; add a provider only after BAA verification.
* Model outputs are drafts: the pilot requires human review before distribution.

## 11. Adding a new provider

1. Add a value to `AIProviderName` (lead-owned contract change) and settings for its secret
   name / location if needed.
2. Create `app/intelligence/providers/<name>.py` implementing `AIProvider`: `name`, `model`,
   `count_tokens`, `async generate_structured(request, schema)`. Import the SDK lazily; build the
   client with SDK retries disabled; send `strict_json_schema(schema)` with the provider's native
   structured-output feature; never send tools (except a forced, never-executed schema tool);
   wrap the call in `call_with_retries`; map errors via `map_provider_error`; extract usage;
   parse via `parse_structured` and `attach_usage` on validation errors.
3. Register it in `providers/registry.build_provider` (allowlist/mode checks are automatic).
4. Add tests with a mocked transport/client (no network): request shape, usage, retries,
   non-retryable errors, timeout, malformed/truncated output, refusal/safety.
5. Document configuration, structured-output approach and compliance status here.
