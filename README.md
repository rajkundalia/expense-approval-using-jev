# Employee expense reimbursement with JEV

A completed local educational application for submitting expense claims, correcting
evidence, answering clarification questions and inspecting reimbursement decisions.
JEV assesses item categories and claimed purposes; Python enforces the financial
and lifecycle rules. The employee UI, FastAPI API and SQLite database run locally;
JEV inference uses a remote provider with your own API key.

**V1 is functionally complete; milestones 1–24 are formally closed.**
`PROCESSABLE` means eligible for processing, **not paid or actual payment approval**.
Policies are fictional, and manually entered invoice details remain unverified.

## Run locally

Use Astral `uv` and Python **3.12.14** (the project supports Python 3.12).
From the repository root in PowerShell:

```powershell
uv python install 3.12.14  # if this interpreter is unavailable
uv sync --locked
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Edit your local `.env` and replace the placeholder `OPENROUTER_API_KEY` with your
own OpenRouter key before requesting remote evaluation. Keep credentials out of
claim evidence, browser controls and version control. Alternatively, supply the
supported settings directly through the launching process environment.

```powershell
$env:JEV_ENV_FILE = ".env"
uv run --python 3.12.14 --locked --offline uvicorn expense_approval.api:create_app --factory --host 127.0.0.1 --port 8000
```

Open the [employee UI](http://127.0.0.1:8000/), [interactive API documentation](http://127.0.0.1:8000/docs)
or [OpenAPI schema](http://127.0.0.1:8000/openapi.json). No frontend build, Node,
separate web server or Docker is required. `--offline` prevents dependency fetching;
it does not disable remote inference. Initial dependency installation needs access
to the locked packages unless already cached.

Startup automatically initializes schema v2 in a new/empty SQLite database and
validates an existing database. No manual SQL bootstrap is needed. Its parent
directory must exist and be writable. Existing schema v1, unknown versions and
incompatible schemas are rejected by HTTP startup; there is no automatic migration
or destructive rebuilding.

### Configuration

See [.env.example](.env.example), [dependency declarations](pyproject.toml) and
[the lockfile](uv.lock).

| Variable | Default / meaning |
|---|---|
| `OPENROUTER_API_KEY` | Your credential for remote evaluation; no usable default |
| `JEV_MIN_CONFIDENCE` | `0.70`; finite value in `[0, 1]` |
| `JEV_MIN_PROBABILITY_MARGIN` | `0.30`; finite value in `[0, 1]` |
| `JEV_DATABASE_PATH` | `expense-approval.sqlite3`, relative to the launch directory or absolute |
| `JEV_ENV_FILE` | Unset; explicitly selects a dotenv file, such as `.env` |

Process variables override the selected dotenv file. There is no implicit dotenv
search, interpolation or process-environment mutation. Missing thresholds use
defaults; blank or invalid thresholds fail validation. Both confidence and the
highest-versus-second-highest probability margin are checked; the defaults are
experimental, not calibrated accuracy guarantees.

The integration pins `typesafe-sdk==0.7.5` and `typesafe/jev-1.14-20261014`, using
OpenRouter's `https://openrouter.ai/api` root, a 30-second provider timeout, zero
automatic retries and disabled compression. These are fixed integration choices.
Startup, reads, cancellation and component-inability reporting need no provider
key. Fresh admissions requiring inference need credentials; missing credentials
can roll back the latest admission. A nonblank rejected key follows the recorded
technical-failure path.

## Policies and a first claim

Each claim concerns **one specific invoice line/item**. Allowance periods follow
the invoice date and are scoped to employee and category.

| Category | Allowance | Qualifying scope |
|---|---|---|
| `WELLNESS` | INR 30,000 / calendar year | Employee's own fitness/wellbeing |
| `SMARTPHONE` | INR 100,000 / calendar year | Smartphone handset for employee's own use |
| `BROADBAND` | INR 3,000 / calendar month | Fixed home broadband/fiber |
| `MOBILE_BILL` | INR 750 / calendar month | Cellular voice/data; separately charged entertainment excluded |
| `BUSINESS_HOTEL` | No fixed cap | Qualifying work-related overnight stays |
| `BUSINESS_TRANSPORT` | No fixed cap | Qualifying work travel; ordinary daily commuting excluded |

The [full policy definitions](JEV_EXPENSE_AUDIT_WORKING_SPEC.md#3-fictional-reimbursement-policies--prior-agreed-rules-fully-expanded)
govern scope and exclusions. Uncapped policies still require validation and semantic
eligibility; no invoice component or price split is invented.

1. Open the UI and enter the claim's Employee ID explicitly. **Load employee**
   filters the claim list; it does not populate the form's employee field.
2. For example, use employee `demo-employee`, merchant `Example Sports Shop`, a
   unique invoice number, actual line `1`, today's India business date, item
   `Running shoes`, item amount `2500.00`, category `WELLNESS`, requested amount
   `2500.00`, and justification `For my daily running`.
3. Submit and inspect the command receipt and refreshed current claim. Matching
   semantic results plus successful final deterministic checks can produce
   `PROCESSABLE`; another response may require correction, clarification or review.
4. Inspect the invoice-period allowance, **History** and expandable **Developer
   Decision Details** for the saved evidence, distributions and diagnostics.

Use positive INR decimal text, exactly representable in paise; the request cannot
exceed item cost and is never silently reduced. Dates use `YYYY-MM-DD`. Initial
invoices must fall within three calendar months before the original submission
business date, inclusive, and cannot be future-dated. Revisions use that original
submission date for date validation. The business clock uses `Asia/Kolkata`.

### Scenarios to explore

Use unique invoice/line identities. Semantic outcomes are conditional on model
responses; these examples are not promised labels or accuracy claims.

| Scenario | What to inspect |
|---|---|
| Running shoes for daily running | Matching Wellness purpose, then final financial checks |
| Gift for another person or movie/entertainment purpose | Excluded purpose; diagnostics cannot override restriction |
| Garmin selected as Smartphone | Explicit category correction rather than silent recategorization |
| iPad selected as a covered category | Uncovered-item outcome when classified accordingly |
| Vague business journey versus exceptional client meeting | Broad clarification versus an adequately stated qualifying purpose |
| Complimentary streaming versus separately charged streaming | Eligible cellular component and actual cost; no invented allocation |
| Partially answered clarification | Explicit counted response, saved J4 rubric and independent J2 outcome |
| Too-old invoice | Validation rejection without creating a new claim |
| Request exceeding remaining allowance | Persisted restriction with recorded amount explanation |
| Repeated active or processable invoice line | Duplicate conflict |

## Employee workflows and saved results

Browse employee-filtered claims with pagination, select current evidence and
inspect status, reason, counters and available actions. Load selected evidence for
revision, confirm replacement of unsaved edits and explicitly choose an ordinary
correction or the applicable counted response. A changed current anchor blocks a
stale draft until you review/reload it; edits are not silently rebased.

Report an unidentifiable component, unidentifiable amount or inseparable bundle;
assert resolution through an available revision action. Cancel only where the
lifecycle permits, or retry the exact named current J1/J2 critical failure.
`PROCESSABLE` claims cannot be edited, cancelled or reversed. Benefits Team guidance
is a referral, without a case-processing portal.

Allowance reads use a separately selected invoice date. History includes accepted
and failed revisions, operations and evaluations. Decision Details distinguish
current authority, historical findings and J3/J4 diagnostics, including saved
probabilities, confidence, thresholds and evidence versions.

### Precise allowance restrictions

For supported initial, attempted-revision, pre-execution and final restrictions,
the UI/API explain the requested amount, **recorded remaining allowance**, category
and calendar period from the restriction's saved financial assessment. For example:

> Requested INR 35000.010, exceeding the recorded remaining allowance of INR 30000 for WELLNESS (ANNUAL 2026).

Exact decimal text, including redundant zeros or negative remaining amounts, is
preserved without rounding or clamping. A failed revision identifies the attempted
request and states that the last valid accepted evidence is preserved. Historical
explanations never substitute today's balance. If supported provenance cannot be
established, an explicit unavailable-explanation message is shown; malformed or
contradictory required history remains an error rather than invented amounts.

## Architecture and decision boundaries

The plain HTML/CSS/JavaScript UI and ten API endpoints share one FastAPI process.
Python services own validation, orchestration and guarded SQLite writes; remote
JEV calls occur outside database write transactions.

| Assessment | Responsibility |
|---|---|
| J1 — Choice | Classify the invoice item/service against fixed categories |
| J2 — Choice | Assess the employee's stated purpose against applicable policy |
| J3 — Noul | Advisory semantic-support probability after qualifying outcomes; not decision correctness |
| J4 — Score | Informational completeness of an accepted semantic clarification response; fractional 0–2 score, rubric probabilities and separate confidence |

J3/J4 cannot change eligibility, lifecycle, counters or allowance consumption.
A fully answered clarification can reveal an excluded purpose. J4 is displayed with:

> This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.

Deterministic Python owns exact amounts, dates, normalized employee/merchant/invoice/
line duplicate protection and current-state/evidence guards. Four independent
response limits apply: one uncertain-item correction, one shared reliable
insufficient/mixed-item correction, two category corrections and two semantic
responses. Validation-failed responses do not consume an opportunity; exact replay
and technical retry do not count again.

Only `PROCESSABLE` consumes allowance. Other states reserve nothing. Final processing
serializes a fresh duplicate/allowance recheck and records consumption atomically;
repeating the same completed processing does not consume twice. Active and
processable claims block a new claim on the same normalized line; restriction or
cancellation releases it, subject to fresh-submission validation.

### Persistence, replay and incomplete work

SQLite preserves versioned evidence, failed attempts, operation receipts, critical
evaluations and independent diagnostics. Historical results retain their saved
thresholds and provenance instead of being reassessed with current settings.

The browser retains one unresolved command in tab-scoped `sessionStorage`, freezing
its IDs, endpoint and payload before sending. After an ambiguous response or reload,
**Resubmit exact command** repeats the original command explicitly; reload never
autosends. Initial storage failure prevents dispatch; later storage failure retains
in-memory tracking and blocks replacement. Keep that tab open and follow its
message. **Forget unresolved command** removes local tracking only and cannot undo
persisted work; it warns of conflict/duplication risk. Browser-closure recovery is
not guaranteed. POST receipts remain separate from current read projections.

Replay returns saved results; an admission-only replay does not resume execution
or invent finalization. Some admitted claims, unapplied captures or unfinished
handoffs can remain incomplete, block invoice identity and offer no edit/cancel/
retry action. **No completed decision recorded** promises no background completion.
There is no automatic retry, resumption, reconciliation, diagnostic catch-up or
general cross-command exactly-once guarantee. Named retry requires the current
critical J1/J2 failure witness; missing credentials or J3/J4 failure do not supply one.

## Verification and limitations

Accepted M18 verification established successful scoped **live provider execution**.
It did not establish live end-to-end UI behavior. Subsequent integration and browser
acceptance used isolated fixtures and controlled/forbidden providers. Browser
acceptance covered employee actions, populated history/details, mobile/laptop
layouts, focus and controlled response-loss/reload replay. M24 added focused Python
API, JavaScript and controlled-provider HTTP checks for recorded explanations,
plus lint/format and whitespace checks; no new live-provider or browser run was
part of M24. See the [preserved verification records and completion addenda](docs/IMPLEMENTATION_HISTORY.md).

Manual identifiers do not prove uniqueness; omitted line numbers default to `1`
and can collide. Mixed-item detection is best-effort. Thresholds are provisional,
and experimental observations are not general accuracy guarantees. Browser testing
was not an exhaustive device or screen-reader audit; storage-denial and race faults
also have deterministic test coverage. These accepted limits remain part of V1.

This demo provides no authentication, hosting, OCR/PDF ingestion, invoice
verification, fraud determination, payment execution or Benefits Team integration.
JEV judgments assess semantics, not honesty or verified invoice authenticity.

## Further reading

- [Authoritative specification](JEV_EXPENSE_AUDIT_WORKING_SPEC.md) — current sections 1–11 and historical supersession record.
- [Implementation history](docs/IMPLEMENTATION_HISTORY.md) — preserved incremental records and completion addenda.
- Flowcharts: [main evaluation source](flowchart/Flowchart_1.txt) / [PNG](flowchart/Flowchart_1.png), [revision source](flowchart/Flowchart_2.txt) / [PNG](flowchart/Flowchart_2.png), [financial integrity source](flowchart/Flowchart_3.txt) / [PNG](flowchart/Flowchart_3.png). Mermaid sources define the current editable diagrams; PNGs are retained supporting images.
- [Experiments index](experiments/README.md) — category validation, purpose alignment and evidence quality, with reports and saved observations.
- [Policy-conditions and revisions experiment](experiments/policy_conditions_and_revisions/README.md) — fourth experiment area and [findings](experiments/policy_conditions_and_revisions/JEV_POLICY_CONDITIONS_AND_REVISIONS_RESULTS.md).
- [Archive manifest](experiments/ARCHIVE_MANIFEST.json) — locations and provenance of the 19 protected artifacts.

Historical experiments and their routing recommendations remain evidence;
the authoritative specification and explicit approved later decisions govern V1.
