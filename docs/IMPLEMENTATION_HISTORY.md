> **Preserved implementation history**
>
> This document preserves the complete incremental implementation history from the
> former root README. Earlier statements, limitations and deferrals describe their
> respective checkpoints, rather than the completed application's current status.
> Commands that use repository-relative paths assume execution from the repository
> root, including commands shown below this notice. The [main README](../README.md)
> describes the completed V1 application. Only three relative documentation links
> have been rebased within the original body; completion addenda follow it.

<!-- BEGIN PRESERVED README BODY -->
# Employee expense reimbursement with Jev

Experiments exploring Jev for employee reimbursement auditing:

- **J1:** Category validation with Noul-first and Choice-first approaches.
- **J2:** Purpose alignment using Choice.
- **J3/J4:** Additional purpose-evidence and explanation-sufficiency checks using Noul and Score.

Code, datasets, saved results, setup instructions and findings are documented in
[experiments/README.md](../experiments/README.md).

The end-to-end reimbursement application is not implemented yet.

## Milestone 1: reproducible Python setup

Milestone 1 established project scaffolding. Milestone 3 now includes typed
configuration, structural claim/money validation, and contextual invoice-date
eligibility (see below). Milestone 4 adds the SQLite connection/schema foundation,
identity normalization, raw evidence capture, initial storage/history reads, and
guarded ordinary-correction/cancellation persistence. These are internal persistence
capabilities; complete admission, financial-policy enforcement, Jev evaluation and
decision orchestration, endpoints and UI remain deferred.

Use `uv` from the repository root (verified with uv 0.10.9):

```powershell
uv sync --locked
uv run python --version
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
uv run python -m unittest discover -s experiments -t . -v
```

`.python-version` selects Python 3.12.14, matching the retained experiments.
`requires-python` limits this initial setup to Python 3.12; other minor versions
have not been verified. Install that interpreter with `uv python install 3.12.14`
if unavailable. `uv sync` creates/manages `.venv`; `--locked` prevents accidental
lockfile updates. No build backend or package installation is needed yet
(`tool.uv.package = false`). Existing experiments remain importable from the root.

### Files and dependencies

| File | Responsibility |
| --- | --- |
| `pyproject.toml` | Python target, pinned SDK, development tools, Ruff and pytest configuration |
| `uv.lock` | Resolved dependency versions and distribution hashes for repeatable syncs |
| `.python-version` | Default interpreter selection, Python 3.12.14 |
| `.env.example` | Placeholder key and supported configuration values; no automatic `.env` loading |
| `.gitignore` | Ignore local secrets, environments, SQLite files/sidecars and generated caches; allow `.env.example` |
| `README.md` | Setup instructions and this inspection/verification record |

Direct runtime dependencies are `typesafe-sdk==0.7.5`, Pydantic for typed settings,
and Windows-only `tzdata` for IANA timezone support. Both existing experiment
requirements files are unchanged and retain the SDK pin. SDK metadata declares Python
`>=3.10`; SDK construction and offline tests work on 3.12.14.

Development dependencies are pytest (`>=8,<10`, locked to 9.2.0) and Ruff
(`>=0.14,<0.15`, locked to 0.14.14). The first sync updated previously unlocked
transitive packages within the SDK's declared ranges: AnyIO 4.15.1 to 4.16.0,
Pydantic 2.14.1 to 2.14.2, and pydantic-core 2.50.1 to 2.50.2. These versions are
now locked; the SDK version and experiment dependency declarations did not change.
This reproduces the new setup, not the exact historical inference environment.

FastAPI and Uvicorn are deferred until a backend milestone. Pydantic is declared
directly and remains locked to 2.14.2; Windows timezone data is locked to 2026.6.
SQLite uses Python's built-in `sqlite3`, so no package is required.
`python-dotenv` is deferred until environment-file loading is implemented.
The eventual UI uses plain HTML/CSS/JavaScript; no Node, React or Docker is needed.

### Environment and SDK conventions

`.env.example` documents `OPENROUTER_API_KEY`, `JEV_MIN_CONFIDENCE=0.70`, and
`JEV_MIN_PROBABILITY_MARGIN=0.30`. The thresholds are implemented configuration
defaults, still provisional and not calibrated. Copying the example to `.env`
does not load it into Python. Existing experiments continue reading the process
environment; their README documents interactive key entry. Offline checks need
no API key.

Reuse model snapshot `typesafe/jev-1.14-20261014`. Historical J1 and the scoped
policy experiment use `typesafe/jev-1.14` and check the canonical snapshot;
J2/J3/J4 request the exact snapshot. The integration explicitly supplies the key,
model and OpenRouter `base_url="https://openrouter.ai/api"` to `TypeSafeClient`;
the SDK appends `/v1/systemone`. Experiments disable automatic retries. No model
upgrade or live inference was added; typed application settings are described below.

### Typed configuration (Milestone 3, Slice 2)

`expense_approval/settings.py` separates a small Pydantic `Settings` model from
explicit loading. `load_settings({})` uses defaults; supplying a mapping uses only
the three supported variables. To read process values, the caller opts in:

```python
import os

from expense_approval.settings import load_settings

settings = load_settings(os.environ)
```

Importing the module does not load application environment values or create a
settings instance. No `.env` file is read. Missing thresholds use defaults;
explicit blank, malformed, non-finite or out-of-range values raise Pydantic
validation errors. Both thresholds independently accept finite values in `[0, 1]`.
The optional API key uses `SecretStr` and is omitted from model representations;
normal serialization masks it. No credentials are checked externally. Loading
does not mutate its input or process environment. Tests use synthetic mappings
and keys, with no network or real `.env` dependency.

Slice 2 verification: locked offline Ruff lint/format checks passed; pytest
collected and passed 57 tests (31 configuration tests and 26 historical tests),
plus 7 historical subtests. No dependencies changed.

### Structural claim and money validation (Milestone 3, Slice 3)

`expense_approval/claim_input.py` provides `ClaimInput` and the six-category
`ReimbursementCategory` enum. Use `ClaimInput.model_validate(payload)` for the
employee-entered fields. Required text must be nonblank and is preserved without
trimming or case changes; unknown fields are rejected. Invoice line numbers must
be positive integers and default to `1` only when omitted. Dates accept Python
`date` values or valid `YYYY-MM-DD` text, rejecting datetimes and timestamps.

Both amount fields use the reusable `parse_money` function in
`expense_approval/validation.py` through a Pydantic before-validator. It accepts
decimal text, `Decimal` and integers, rejecting floats and booleans before
coercion. Values must be finite, positive and exactly representable in paise:
`12.340` and `12.0000` pass; `12.345` and `12.001` fail. The parser inspects
fractional digits without rounding, quantizing or depending on Decimal arithmetic
precision, and retains redundant zeros. Requested reimbursement may be below or
equal to the item amount; it is never silently adjusted.

Validation leaves the caller's payload unchanged, including after failure. The
typed model is not a raw audit snapshot; Milestone 4 persistence captures the
original employee-entered evidence separately before parsing. A valid model
establishes only structural validity: three-month eligibility, future-date
restrictions and original-submission-based correction checks use the separate
contextual date validator implemented in Slice 4. Duplicate/allowance checks and
semantic eligibility are not performed here.

Slice 3 verification: locked offline Ruff lint/format checks passed; pytest
collected and passed 176 tests (119 new structural/money cases, 31 configuration
cases and 26 historical tests), plus 7 historical subtests. No dependencies changed.

### Business clock and invoice-date eligibility (Milestone 3, Slice 4)

`expense_approval/clock.py` provides `utc_now()` as an aware production time
source and `business_date(now=utc_now)`. The latter reads its callable once,
converts the instant to `Asia/Kolkata`, and returns the date. Naive datetimes
raise `ValueError`; host timezone and environment settings are not consulted.
Injecting a fixed aware datetime source makes midnight behavior reproducible.

`validate_invoice_date(invoice_date, original_submission_date)` in `validation.py`
accepts already parsed dates and returns `None` on success. The inclusive window
starts three calendar months before the reference date, preserving the day where
possible and clamping to the target month's last day: May 31 maps to February 28
(February 29 in a leap year). This is not a 90-day calculation. `ValueError`
messages distinguish too-old invoices (including the earliest allowed date) from
invoices after the original submission date.

For an initial submission, capture `business_date()` once and pass that trusted
date explicitly. For corrections, pass the retained original submission date;
the correction's date never moves either bound. The validator reads no clock.
`ClaimInput` retains its structural-only date contract. Milestone 4 initial storage
and ordinary-correction persistence call this validator; complete admission and
revision orchestration remain deferred.

Slice 4 verification: locked offline Ruff lint/format checks passed; pytest
collected and passed 195 tests, plus 7 historical subtests. The 19 new cases cover
11 clock cases and 8 calendar-window/correction cases. All 176 prior tests pass,
all 19 archive hashes match, and `git diff HEAD --check` passes. No dependencies,
historical experiments, specification or diagrams changed.

### Milestone 3 final verification (Slice 5, 2026-11-19)

This historical record describes the scope and review status before Milestone 4.

The foundation now includes explicit typed settings, the six-category claim
contract, exact money validation, the injectable India business clock and
original-submission-based invoice eligibility. The usage notes above describe
each component; callers connect them directly without an orchestration service:

```python
from expense_approval.claim_input import ClaimInput
from expense_approval.clock import business_date
from expense_approval.validation import validate_invoice_date

# payload is the employee-entered mapping; capture the trusted date once.
original_submission_date = business_date()
claim = ClaimInput.model_validate(payload)
validate_invoice_date(claim.invoice_date, original_submission_date)
# Later corrections use the retained original_submission_date with the same validator.
```

Three integration cases now verify complete payload parsing and preservation,
explicit clock/date validation, later corrections using the original reference,
and structurally valid claims rejected as too old or after submission. Final checks:

```powershell
uv sync --locked
uv run --offline --locked python --version
uv run --offline --locked ruff check .
uv run --offline --locked ruff format --check .
uv run --offline --locked pytest --collect-only -q
uv run --offline --locked pytest -q
uv run --offline --locked python -m unittest discover -s experiments -t . -v
git diff --check
```

All commands passed: Python 3.12.14; Ruff lint/format clean; 198 pytest cases
collected and passed (172 application cases, 26 historical tests), plus 7 historical
subtests; separate unittest discovery passed all 26 experiment tests. All 19
protected archive hashes match. SDK 0.7.5, dependency declarations and lockfile are
unchanged, as are production modules, historical artifacts, specification and diagrams.

Settings thresholds remain provisional; loading remains explicit with no automatic
`.env` loading. Typed inputs do not replace raw audit evidence or verify invoices.
Endpoints/startup, persistence, duplicate handling, allowances/policy enforcement,
Jev integration, lifecycle/audit workflows, UI, authentication and deployment remain
unimplemented. Slice 5 is ready for independent review; formal milestone closure
and further implementation require approval.

### SQLite connection/schema foundation (Milestone 4, Slice 1)

`expense_approval/database.py` provides three explicit functions:
`initialize_database(path)`, `connect_database(path)` and
`write_transaction(connection)`. The connection context enables foreign keys
and always closes the connection. The transaction context uses `BEGIN IMMEDIATE`,
commits on success and rolls back on exceptions, including commit-time foreign-key
failures. It rejects nested transactions. Importing the module creates no database;
opening a connection may create an empty file, but only initialization adds tables.

`schema.sql` defines four STRICT tables: `claims` for current state/identity,
`claim_revisions` for accepted evidence and failed attempts, `evaluations` for
evidence-bound evaluation records, and `claim_events` for audit history. Deferred
foreign keys let a transaction insert the claim before its accepted revision and
require valid references at commit. Composite references prevent cross-claim links
and require event revision/evaluation IDs to match the supplied evidence version;
revision-only failed-attempt events remain supported.

The partial unique identity index includes undecided (`NULL`), `NEED_INFO`,
`HUMAN_REVIEW` and `PROCESSABLE` claims; restricted/cancelled rows release the key.
Undecided claims must have evidence version 1, zero counters, no question and no
decision reason. NULL is not a sixth employee-facing status. Revision/event history
is immutable; completed evaluations cannot be updated, deleted or replaced.
Evaluation claim/evidence associations are fixed from insertion; unfinished rows
can still receive response/error, completion-time and write-disposition updates.
Explicit replacement guards also protect history when recursive triggers are off.

Initialization uses `PRAGMA user_version = 1`. Repeated initialization leaves that
version intact; unknown versions and nonempty unversioned databases are rejected.
DDL and version assignment share one transaction; complete statements are executed
individually to avoid `executescript()` committing a pending transaction. There is
no migration or schema-repair mechanism. Money and line-number projections use text
without a signed 64-bit limit; date/money validation and encoding remain Python
responsibilities. Raw JSON storage is separate from the evidence encoder below.

Slice 1 verification: locked offline Ruff lint/format checks passed; pytest
collected and passed 298 tests, plus 7 historical subtests. The 100 new database
cases span 31 test functions, including 21 audit-reference regression cases, using
temporary files and direct SQL fixtures.
Separate unittest discovery passed all 26 historical tests; all 19 protected
archive hashes match. Two-connection tests verify writer exclusion and duplicate
identity protection. These checks do not establish complete admission, lifecycle,
retry or allowance correctness. No dependencies, prior modules/tests, historical
artifacts, specification or diagrams changed. No application database was created.

### Identity normalization and raw evidence (Milestone 4, Slice 2)

`expense_approval/identity.py` exposes `normalize_identity_text(value: str) -> str`.
Its exact operation is `" ".join(value.split()).casefold()`: collapse Unicode
whitespace, trim surrounding whitespace, and perform Unicode case folding.
Punctuation and other distinctions remain; there is no fuzzy matching or merchant
alias resolution. Non-string inputs raise `TypeError`; blank input may normalize
to `""`. Structural validation remains the caller's responsibility. Original text
is unchanged; normalization does not acquire or query duplicate ownership.

`expense_approval/evidence.py` exposes `encode_raw_evidence(value: object) -> str`.
It returns strict JSON with the envelope `{"format":"raw-evidence","version":1,
"value":...}`. Each value has an explicit type tag. Exact built-in `None`, boolean,
string, integer, float, list and dictionary values, plus exact `Decimal` and plain
`date` values, are supported. Dictionary `entries` preserve insertion order; list
`items` preserve list order. Field absence stays distinct from explicit values;
no defaults are inserted, and employee keys cannot collide with encoding metadata.

Integers use exact decimal text, including exceptionally large values, without
changing interpreter-global settings. Decimal sign, digits and exponent are
preserved, including trailing zeros, signed zero and special values. Finite floats
use exact hexadecimal text; infinities have explicit markers, and NaNs retain sign
and payload bits. Dates have a separate ISO-date tag. Capture performs no claim
validation, text normalization, rounding or quantization, and does not mutate input.

Unsupported objects/subclasses (including `datetime`), non-string dictionary keys
and cycles produce `type: "incomplete"` descriptors with a reason and Python type.
These explicitly identify incomplete capture; they do not reconstruct the omitted
object or key. Supported surrounding values remain captured. Shared noncyclic
containers are encoded each time. Arbitrary object `str()`, `repr()` and custom
serialization methods are not invoked.

Capture raw input before structural parsing applies defaults or transformations;
do not reconstruct it from `ClaimInput`. Invalid evidence can still be captured:
for example, a list supplied as an amount remains a list. Encoding does not certify
validity or accept a revision. Callers supply stable input while encoding; returned
JSON is detached from later mutations. Unexpected errors, including excessive
nesting, propagate without partial JSON. Original HTTP bytes, object identity,
arbitrary-object reconstruction and a decoder are outside this format's scope.

Slice 2 verification: locked offline Ruff lint/format checks passed; pytest
collected and passed 364 tests, plus 7 historical subtests. New coverage comprises
21 identity cases and 45 evidence cases, including one temporary SQLite round trip
using direct SQL for accepted and failed-attempt snapshots. Separate unittest
discovery passed all 26 historical tests; all 19 protected archive hashes match.
The four approved source/test files are unchanged during final documentation.
No dependencies, schema, database helpers, specification, diagrams or historical
artifacts changed. At Slice 2 completion, claim-admission, duplicate-query,
revision/lifecycle and evaluation-persistence workflows remained deferred; neither
helper writes to SQLite. Slices 3–4 below add storage and guarded claim changes.

### Internal initial storage and history reads (Milestone 4, Slice 3)

`expense_approval/claim_store.py` exposes `insert_initial_claim(connection,
raw_input=..., submitted_at=...)` as an internal persistence primitive. Supply a
connection from `connect_database()` inside a caller-owned `write_transaction()`.
The function rejects calls without an active transaction. It uses a local savepoint
to insert a claim, accepted evidence version and matching `INITIAL_CLAIM_STORED`
audit event atomically. A failed insert removes that operation's partial records
even when the caller catches the error. It never commits or rolls back the caller's
entire transaction; the returned UUID is provisional until the caller commits.

The single supplied aware submission instant provides both the UTC timestamp and
original India business date, without another clock read. Raw evidence is captured
before `ClaimInput` parsing; existing structural and invoice-date checks run before
SQL writes. Employee ID, merchant name and invoice number are normalized separately
from the original snapshot. Monetary projections retain exact Decimal text, and
line numbers use canonical positive-integer text without a signed 64-bit limit.
The claim, revision and event have separate UUID4 identifiers. Initial evidence and
state versions are 1; status/reason/question are unset and all counters remain zero.
The SQLite partial unique index enforces duplicate ownership during insertion;
there is no preliminary duplicate-query API or allowance reservation. Validation
and database errors propagate without being converted into reimbursement statuses.

`get_claim(connection, claim_id)` returns `sqlite3.Row` current state together with
`current_revision_id`, `current_raw_evidence_json`, `current_invoice_date`,
`current_reimbursement_category`, `current_invoice_item_amount` and
`current_requested_reimbursement`. It joins the accepted revision on both the same
claim ID and `claims.current_evidence_version`, rather than choosing the latest
historical row. Missing claims return `None`.

`list_claim_revisions()` returns all accepted and failed-attempt records, preserving
dispositions and ordering by `submitted_at, revision_id`. `list_claim_events()`
returns complete event history ordered by `occurred_at, event_id`. Both return
lists of `sqlite3.Row` and return `[]` for missing history. All three reads use
cursor-local row factories, preserve stored JSON as text, close their cursors and
leave connection-wide settings and caller transaction ownership unchanged. They
perform no writes or explicit transaction control. A caller needing a shared
snapshot across multiple reads must supply the transaction scope.

Slice 3 verification: locked offline Ruff lint/format checks passed; focused
claim-store tests passed all 41 cases (32 insertion and 9 read cases). Full pytest
collected and passed 405 tests, plus 7 historical subtests. Separate unittest
discovery passed all 26 historical tests; all 19 protected archive hashes match.
Both approved code/test files are unchanged during final documentation. No schema,
database helpers, dependencies, specification, diagrams or historical artifacts
changed. At Slice 3 completion, complete admission orchestration, financial-policy/
allowance checks, corrections, cancellation, evaluation persistence and lifecycle
workflows remained deferred. Slice 4 below adds ordinary-correction and cancellation
persistence. The future admission workflow must complete policy checks before
calling Jev.

### Guarded corrections and cancellation (Milestone 4, Slice 4)

`expense_approval/claim_changes.py` provides internal evidence-change and
cancellation persistence through `correct_claim()` and `cancel_claim()`. These
operations preserve history and enforce current-state and invoice-line ownership
guards; persisted evidence is not complete financial or semantic admission.

Supply a connection from `connect_database()` inside a caller-owned
`write_transaction()` (`BEGIN IMMEDIATE`). Both functions require an active
transaction and accept `claim_id`, a canonical UUID4 string `operation_id`,
`expected_status`, positive integer `expected_evidence_version` and
`expected_state_version`, and a trusted aware `occurred_at` datetime. Timestamps
are stored in UTC; booleans are not version integers. The helpers never commit or
roll back the outer transaction. Every returned outcome, including a rejection,
is provisional until the caller commits. Outer rollback removes the operation's
changes, audits and receipt.

`correct_claim()` additionally requires `action_kind="ORDINARY_CORRECTION"` and
`raw_input`, a complete replacement dictionary of employee evidence. Supply all
required `ClaimInput` fields, including unchanged fields: there is no patch or
merge. Omitting optional `invoice_line_number` applies its default `1`, rather
than retaining the previous line. Keep input stable during capture and validation.
Raw input is encoded before parsing applies defaults; structural and exact-money
checks reuse `ClaimInput`. Invoice dates are validated against the stored
`original_submission_date`, never the correction date. Accepted corrections store
an `ACCEPTED` revision and a `CLAIM_CORRECTION_ACCEPTED` event, update normalized
employee/merchant/invoice/line projections, and increment both evidence and state
versions once. An unchanged-value correction with a new operation ID also creates
the next accepted version; replay does not.

Ordinary corrections preserve the original submission timestamp/date, existing
status, reason, outstanding-question pointer and all four counters. Retained
decision/question context can concern earlier evidence: it is not a fresh decision
about the new revision, nor acceptance of an answer to that question. The accepted
event records earlier versions and retained context. Earlier evidence, question
events and evaluations retain their original associations. Subsequent decision
reevaluation and question/counter coordination remain deferred. Trusted internal
callers must identify ordinary corrections explicitly; they must not submit a
semantic response or a separately counted correction response through this API.
The helper does not infer response intent from employee text.

`cancel_claim()` permits only matching `NEED_INFO` or `HUMAN_REVIEW` claims. It
accepts optional `cancellation_reason` as plain text or `None`, sets status to
`CANCELLED` with reason `CANCELLED_BY_EMPLOYEE`, increments only state version,
and clears `outstanding_question_event_id`. It creates no revision and preserves
accepted evidence/version, identity projections, original submission context and
all counters. Its `CLAIM_CANCELLED` event references the current evidence version
and records the previous status, reason and question reference plus the optional
explanation. Clearing the current pointer never deletes historical question events.

After replay lookup, both operations compare expected status, evidence version and
state version exactly. A mismatch takes precedence over editability and correction
validation. Only `NEED_INFO` and `HUMAN_REVIEW` are editable/cancellable;
`POLICY_RESTRICTION`, `CANCELLED`, `PROCESSABLE` and undecided `NULL` are not.

| Outcome | Persistence and effect |
| --- | --- |
| `INVALID` correction | Unversioned failed revision and rejection event with structural/date errors; keep accepted evidence and claim state |
| `DUPLICATE_CONFLICT` correction | Roll back candidate revision/identity changes, then store an unversioned failed revision and rejection event identifying the other blocking claim |
| `STALE` correction | Unversioned failed revision and rejection event identifying mismatched guards; preserve current claim |
| `STALE` cancellation | Rejection event only; no revision or claim change |
| `NOT_EDITABLE` with matching guards | Rejection event only for either action; correction input remains captured in event details; no revision or claim change |

All rejection events use `CLAIM_CHANGE_REJECTED`. No rejection advances evidence
or state versions or changes counters. Failed revisions have NULL evidence versions,
and their events leave `evidence_version` NULL to keep composite foreign keys
coherent. These failures do not produce financial-policy restrictions. Missing
claims raise `LookupError`; invalid internal arguments and unexpected failures
raise errors rather than claiming a recorded business outcome.

The existing partial unique index enforces normalized invoice-line ownership on
the same guarded UPDATE. A same-claim key does not self-conflict; distinct lines
remain independent. Revision acceptance releases the old key and acquires the new
key atomically within the serialized write transaction. Only a verified identity
uniqueness failure with another blocking owner becomes `DUPLICATE_CONFLICT`;
other integrity errors propagate. Cancellation releases ownership through the
index's status predicate. Another writer cannot acquire the released key before
commit, and rollback restores the original ownership. Acquiring a key does not
reserve allowance.

Local savepoints join mutation and audit persistence. Duplicate handling rolls back
the candidate mutation before writing its failed-attempt audit. A failed revision,
claim update or event insertion leaves no partial operation, while ordinary
operation failures preserve earlier caller work. Lock contention propagates for
the caller to retry in a fresh transaction. SQLite-wide transaction aborts and
outer commit failures can roll back the whole caller transaction; original errors
are preserved rather than masked by savepoint cleanup.

Generate an operation UUID4 once per logical request and reuse it for retries. It
is used directly as the globally unique event ID. Versioned receipts in event JSON
support both accepted and rejected operations. An identical request replays its
original `ChangeResult` before current guards, with `replayed=True`, no additional
audit and no version increment, even after later claim changes. The result carries
operation/claim/event IDs, optional revision ID, outcome/reason, recorded resulting
status/versions and detached `details_json`; replay returns those original values,
not a fresh current-state snapshot.

Reusing an operation ID for another claim, action, guards, encoded correction
input or cancellation explanation raises `OperationIdConflict`; unrelated event-ID
collisions do too. Retry timestamp is excluded from equality, but must still be
aware. Correction equality is exact encoded equality, including field presence,
dictionary order and Decimal representation. Malformed or incompatible recognized
receipts raise `MalformedOperationReceipt`, never a successful replay.

When either correction capture includes incomplete descriptors, matching descriptors
cannot prove identical requests. With otherwise matching request metadata, replay
raises `UnverifiableReplayConflict` (an `OperationIdConflict`) even for the same
unsupported object. The first accepted/rejected outcome and its audit stay intact;
no duplicate record is appended. Reliable replay requires fully captured inputs;
no additional serialization framework is used.

These operations do not implement financial allowance enforcement, Jev evaluation
or orchestration, semantic clarification-response admission, correction/response
counter updates, initial evaluation recovery, final processing, endpoints or UI.
Future admission must complete applicable financial and semantic coordination
before evaluation/processing. Tests seed `PROCESSABLE` rows directly to verify
preservation of existing state and derived consumed amounts; those fixtures do not
demonstrate implemented allowance calculation or processing decisions.

Slice 4 final verification (Step 5): locked offline checks passed with Python
3.12.14 and clean Ruff lint/format checks. The focused `test_claim_changes.py`
suite passed 245 cases; full pytest passed 650 tests plus 7 historical subtests.
Separate historical unittest discovery passed all 26 tests. All 19 protected
archive SHA-256 hashes match, and staged/unstaged Git whitespace checks pass.
Foreign-key and SQLite integrity assertions pass in the persistence tests.
Coverage includes deterministic cross-connection ordering, accepted/rejected
replays, before/after-write failures, caller savepoints, outer commit failure and
transaction aborts, immutable history and nonempty evaluation associations.

Step 5 changes only this README. The independently reviewed Slice 4 source and
tests remain unchanged, as do schema, dependencies, specification, flowcharts and
historical experiments. Existing staged work remains intact. Slice 4 is ready for
independent documentation/final-verification review; no commit, push or later
slice is included.

### Milestone 4 Phase B verification and status (Slice 5)

Slice 5 Step 1 verified committed HEAD
`d493fd94e4e551f615159ae7241bd98ef559aa8e` using locked offline Python 3.12.14.
Ruff lint and format checks passed; claim-change tests passed 245 cases; database,
store, identity and evidence tests passed 207 cases. Full pytest passed 650 tests
plus 7 historical subtests, and separate historical unittest discovery passed
26 tests. All 19 protected archive hashes matched; existing SQLite foreign-key
and integrity assertions and Git whitespace checks passed. All 94 tracked files
and the Git index were unchanged, with no errors or warnings reported.

Step 1 verification has been independently reviewed and approved. Step 2 reconciles
only this README; no additional integration tests were required by the approved
Slice 5 plan. The persistence capabilities and workflow exclusions are documented
in Slices 1–4 above; evaluation schema/association protection does not implement
evaluation-persistence workflows or decision orchestration. At that review checkpoint,
Slice 5 documentation and formal Milestone 4 closure were pending independent review;
no later step was authorized. Milestone 4 was subsequently formally closed with
commit `aafc9535b58be492f81b77abaa9f84d159c7111b`.

### Fixed allowance policies and invoice periods (Milestone 5, Slice 1)

`expense_approval/allowance_policy.py` provides deterministic, side-effect-free
`get_allowance_policy(category)` and `get_allowance_period(category, invoice_date)`.
`AllowancePolicy` and `AllowancePeriod` are frozen value objects; the fixed policy
mapping is read-only. Caps are exact INR `Decimal` constants:

| Existing `ReimbursementCategory` | Cap (INR) | Calendar period |
| --- | --- | --- |
| `WELLNESS` | 30000 | Annual |
| `SMARTPHONE` | 100000 | Annual |
| `BROADBAND` | 3000 | Monthly |
| `MOBILE_BILL` | 750 | Monthly |
| `BUSINESS_HOTEL` | `None` (uncapped) | None |
| `BUSINESS_TRANSPORT` | `None` (uncapped) | None |

Annual period keys contain `kind=ANNUAL`, the invoice year and `month=None`;
monthly keys contain `kind=MONTHLY`, the invoice year and month. They represent
the whole calendar year/month, inclusive, using only the supplied invoice date.
Employee and category remain separate scopes. Uncapped policies have no cap or
period kind, and period lookup returns `None`; this does not imply reimbursement
approval. Period selection does not establish invoice-date eligibility.

Both functions require an existing `ReimbursementCategory` enum member, rejecting
plain category strings. Period lookup accepts `date` objects and their subclasses,
but rejects `datetime`, date text and other types. Unsupported types raise
`TypeError`; category validation precedes date validation, including for uncapped
categories. Lookup reads no clock and performs no database operations.

Slice 1 implementation and Step 3 integration verification have been independently
reviewed and approved. Locked offline verification passed with Python 3.12.14:
916 pytest tests plus 7 historical subtests; separate historical unittest discovery
passed 26 tests. Ruff lint/format passed, existing SQLite foreign-key/integrity
assertions passed in the persistence tests, and all 19 protected archive hashes
matched. These results verify the current implementation, not deferred workflows.

At Slice 1 completion, money conversion and financial assessment arithmetic,
remaining-allowance calculations, SQLite consumption queries, composed claim
allowance assessments, admission and final processing, financial allowance
enforcement and consumption recording, Jev orchestration, API endpoints and UI
remained deferred.

### Exact financial assessment (Milestone 5, Slice 2)

`expense_approval/allowance_policy.py` now also provides
`MoneyInput` (`str | Decimal | int`), `AllowanceOutcome`, frozen `AllowanceAssessment`
and `assess_allowance(category, invoice_date, requested, consumed)`. All four
arguments are required. Assessment reuses Slice 1's fixed policies and invoice periods and
accepts caller-supplied consumption; it performs no database operations or state
changes.

Requested amounts must be finite, positive and exactly representable in paise.
For capped policies, consumption must be explicit, finite, nonnegative and exactly
representable in paise.
Exact integer-paise arithmetic computes remaining allowance as cap minus consumption,
before the candidate request. The full request is compared with that balance:
equal or lower returns `WITHIN_ALLOWANCE`; higher returns `EXCEEDS_ALLOWANCE`.
Requests are never silently reduced, negative balances are never clamped, and no
rounding is performed. Parsed input values and Decimal representations are preserved;
derived remaining balances have exactly two decimal places, including negative
balances and canonical positive zero. Arithmetic does not depend on ambient Decimal
precision or impose a fixed-width integer limit.

Uncapped categories require `consumed=None` and return `UNCAPPED`, with cap, period,
consumed and remaining fields all `None`. The result also carries the category and
validated requested amount. A financial assessment is not reimbursement approval
or authorization to process a claim.

SQLite consumption queries and employee/category/period consumption attribution,
claim admission and lifecycle orchestration, financial allowance enforcement,
allowance reservations or consumption writes, Jev evaluations and decision routing,
final processing, API endpoints and UI remain deferred. Callers are responsible
for supplying consumption for the intended employee, category and invoice period.

Slice 2 implementation and Step 3 integration verification have been independently
reviewed and approved. Locked offline checks passed with Python 3.12.14: 439 focused
tests; 1,089 full pytest tests plus 7 historical subtests; and 26 separate historical
unittest tests. Ruff lint/format passed, existing SQLite foreign-key/integrity
assertions passed in the persistence tests, and all 19 protected archive hashes
matched. These results establish the approved Slice 2 integration baseline.

### Milestone 5 allowance integration and final verification

Slices 1-4 implement Deterministic Allowance Foundations and are committed at
`46993e220722acd893cdfa8c04a27448aa3737f6`. The fixed category caps and invoice
periods are documented in Slice 1 above; exact financial calculations and the
`WITHIN_ALLOWANCE`, `EXCEEDS_ALLOWANCE` and `UNCAPPED` outcomes are documented in
Slice 2. This Slice 5 Step 2 documentation and verification checkpoint awaits
independent review; Milestone 5 is not formally closed. The preceding Slice 2
deferral statement and the final Milestone 4 stopping-boundary paragraph record
historical checkpoints, rather than the current availability of Slices 3-4.

**SQLite consumption reader (Slice 3).**
`expense_approval/allowance_store.py` provides
`read_consumed_allowance(connection, *, employee_id, category, period) -> Decimal`
for capped categories. It normalizes employee identity and selects only
`PROCESSABLE` claims, joining accepted revisions on both claim ID and the current
evidence version. The current revision supplies category, invoice date and
requested reimbursement. Inclusive invoice-calendar year/month bounds select the
period; submission and correction timestamps do not determine consumption.
Non-current accepted history and rejected attempts do not contribute. Selected
money is validated and summed exactly as Python integer paise, returning two-place
INR or `0.00` for no matches. Malformed selected money raises `ValueError` without
a partial total. Schema-valid references, canonical ISO dates and standard text
decoding are assumed; the reader is not a database corruption scanner.

**Candidate assessment (Slice 4).**
`expense_approval/candidate_allowance.py` provides
`assess_candidate_allowance(connection, *, candidate: ClaimInput) -> AllowanceAssessment`.
Supply a normally validated `ClaimInput`; validation-bypassing construction or
updates are outside this contract. The function derives the candidate's policy
and invoice period, reads capped consumption for its employee/category/period,
and delegates to `assess_allowance`, returning the existing assessment object.
Both uncapped categories bypass SQLite and supply `consumed=None`; a correctly
typed but closed SQLite connection is therefore acceptable for those categories.
Contextual invoice-date eligibility and selection of current candidate evidence
remain caller responsibilities. There is no candidate claim ID or exclusion:
every matching `PROCESSABLE` claim contributes, even one represented by the
candidate. This function is not an idempotent processing shortcut.

**Transactions and limitations.** The reader and composition are read-only and
preserve caller ownership of the connection, transaction and savepoints. They
start no transactions or savepoints, change no connection settings, and perform
no commits or rollbacks. Capped consumption observes one SELECT snapshot or the
caller's existing transaction snapshot, including its own visible writes. A WAL
writer can commit while an established reader snapshot remains active;
rollback-journal readers can block writer commit. Consumption can become stale,
and an assessment never approves a claim, reserves allowance or authorizes
spending. Future final processing must serialize and recheck consumption and the
applicable state/evidence guards. Extreme monetary values remain resource-bound.

Financial enforcement/admission, allowance reservations or consumption writes,
claim lifecycle orchestration, Jev judgments and semantic decisions, final
processing and its idempotency workflow, API endpoints and UI remain deferred.
No schema extensions/migrations or configurable/employee-specific policies are
implemented by Milestone 5. The separate approved Milestone 5 Phase A document
was unavailable locally; it has not been reconstructed.

**Locked offline verification.** Run from the repository root using the existing
Python 3.12.14 environment. These process-local cache/temp overrides are the
established sandbox settings; `.tmp` already exists in this workspace.

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD '.uv-cache'
$env:TEMP = Join-Path $PWD '.tmp'
$env:TMP = $env:TEMP
uv run --offline --locked python --version
uv run --offline --locked ruff check .
uv run --offline --locked ruff format --check .
uv run --offline --locked pytest tests/test_allowance_policy.py tests/test_allowance_store.py tests/test_candidate_allowance.py -q
uv run --offline --locked pytest -q
uv run --offline --locked python -m unittest discover -s experiments -t . -v
```

The reader/composition tests include SQLite foreign-key and integrity assertions;
the full pytest suite also runs the historical tests and their subtests. Verify
the 19 protected archive hashes separately using the manifest procedure in
[experiments/README.md](../experiments/README.md#offline-verification). Inspect the
complete README diff, run `git diff --check` and `git diff --cached --check`, and
compare the other tracked files and Git index against the pre-edit SHA-256
baseline. Use the established per-command `safe.directory` override if needed.

Step 2 verification on 2026-11-22 passed with Python 3.12.14: Ruff lint/format;
588 focused Milestone 5 tests; 1,238 full pytest tests plus 7 historical subtests;
and 26 separate historical unittest tests. Existing SQLite foreign-key/integrity
assertions passed, and all 19 protected archive hashes matched. Git whitespace
checks passed. All 99 tracked files other than README and the Git index remained
byte-identical to the pre-edit baseline. This step adds only this README section;
no source, tests, schema, dependencies or historical artifacts changed. No staging,
commit or push occurred. Documentation review and formal milestone closure remain
pending independent approval.

### Milestone 6 — Evidence-Bound Evaluation Persistence

Slices 1–4 are implemented, independently reviewed and committed through
`dfe426112974099ccf493152bfab47e3a6df0442`. Earlier deferrals and planning/review
checkpoints remain historical records; this section describes the current
evaluation-persistence contract. This Slice 5 README update awaits independent
review and is not a committed Slice 5 or formal Milestone 6 closure.

**Interfaces and creation.** `expense_approval/evaluation_store.py` provides
`create_evaluation()`, `complete_evaluation()`, `get_evaluation()` and
`list_claim_evaluations()`. Creation binds an attempt to the claim's current
accepted evidence version, expected status (including NULL) and expected state
version. Opaque creation metadata and input JSON are preserved and immutable
through these public APIs. New rows are unfinished: `completed_at`,
`response_json`, `error_json` and `write_disposition` are all NULL. New J1/J2
attempts against `POLICY_RESTRICTION`, `CANCELLED` or `PROCESSABLE` are rejected.
J3/J4 diagnostic storage does not establish inference eligibility or prerequisites.

**Completion.** Supply exactly one result channel: a strict JSON-object response
or a supported technical-failure code. JSON validation rejects duplicate keys and
nonstandard numeric constants, requires UTF-8 encodability and SQLite
compatibility, and preserves accepted text exactly. The five failure codes are
`TIMEOUT`, `CONNECTION_ERROR`, `PROVIDER_ERROR`, `INVALID_RESPONSE` and
`REMOTE_OUTCOME_UNKNOWN`. Generated `error_json` contains only the approved code,
for example `{"code":"TIMEOUT"}`; arbitrary provider messages or exceptions are
not accepted through this channel. Aware start/completion timestamps normalize to
UTC with fixed microsecond precision. Completion cannot precede the stored start.
One atomic update completes an unfinished row; completed records cannot be
updated, deleted or replaced.

| First completion condition | Stored disposition |
| --- | --- |
| Current anchor, J1/J2 | NULL |
| Current anchor, J3/J4 | `DIAGNOSTIC` |
| Changed evidence/status/state version | `STALE` |

Staleness takes precedence over diagnostic identity, including after corrections
or cancellation; the response or sanitized failure is still retained. NULL means
this capture applied no claim outcome, not that the evaluation can never
subsequently be referenced. These APIs never assign `APPLIED`; valid historical
`APPLIED` records remain readable and replayable. Future claim application must
be separately guarded and audited without updating completed evaluation rows.

**Exact replay.** The globally unique `evaluation_id` is the persistence
idempotency key. `evaluation_run_id` is correlation metadata, not a uniqueness
key. Creation replay compares all immutable metadata, normalized start timestamp
and exact input JSON text. Completion replay compares the result channel, exact
response text or approved failure code, and normalized completion timestamp.
After argument and stored-record validation, exact replay returns the existing row
before current-state checks, even after completion or later claim changes. It
performs no write and never recomputes the stored disposition. Conflicting reuse
raises `EvaluationConflict`; stale new creation raises `EvaluationStateConflict`;
malformed existing lifecycle records raise `MalformedEvaluationRecord`. Missing
claim/evaluation write targets raise `LookupError`.

Retain the original request, IDs, metadata, JSON and timestamps for reliable
retry after lost acknowledgments. Evaluation replay includes normalized
timestamps in its identity, unlike the earlier claim-change replay contract,
which excludes its retry timestamp. Formatting changes to JSON conflict even
when the parsed values would be equivalent.

**Transactions and reads.** Supply a connection from `connect_database()` inside
caller-owned `write_transaction()` (`BEGIN IMMEDIATE`) for evaluation writes.
Active-transaction validation alone cannot prove the begin mode or foreign-key
enforcement. Local savepoints isolate ordinary failures and preserve earlier
caller work; the APIs do not begin, commit or roll back the outer transaction.
Returned writes remain provisional until outer commit. SQLite transaction aborts
and deferred commit failures can invalidate provisional writes; original failures
propagate without cleanup against a transaction SQLite has already ended.

Reads return stored historical rows without reinterpretation or repair.
`get_evaluation()` returns `sqlite3.Row` or `None`;
`list_claim_evaluations()` returns a list or `[]`, ordered by
`started_at, evaluation_id`. `unfinished_only=True` filters
`completed_at IS NULL`. Reads use cursor-local row factories, close only owned
cursors, and preserve connection settings and caller transaction ownership.

**Provenance and exclusions.** Input and response snapshots are opaque JSON.
Validation guarantees syntax and SQLite compatibility, not semantic fidelity or
correspondence to accepted evidence or actual model requests. Trusted callers
must avoid storing secrets. Database persistence idempotency is not exactly-once
remote model execution; no automatic retry/recovery workers exist.

Milestone 6 does not implement Jev SDK/model calls, semantic interpretation or
routing, financial enforcement, claim-result application, final processing, API
or UI. Evaluation operations do not change claims, revisions, events, counters,
question pointers or consumed allowance.

**Reported verification baseline.** Before this README-only step, locked offline
verification passed with Python 3.12.14: 238 evaluation-store pytest tests;
1,476 full pytest tests plus 7 historical subtests; 26 historical unittest tests;
Ruff lint/format; SQLite foreign-key/integrity assertions; and all 19 protected
archive SHA-256 hashes. For this documentation audit, use the established
process-local cache/temp settings above, run Ruff checks, substitute
`pytest tests/test_evaluation_store.py -q` for the focused allowance-suite command,
and run full pytest, historical unittest, archive and Git preservation checks.
No source, tests, schema or dependencies are changed by this README addition.

### Milestone 7 — Evidence-Bound Semantic Request Construction

Slices 1–2 are implemented, independently reviewed and committed through
`92ecdcc3cec85414e2aed4277ff0b39499545b88`. This README-only update awaits
independent review; formal Milestone 7 closure remains separately authorized.

**Interfaces and semantic inputs.** `expense_approval/semantic_requests.py` provides
`build_semantic_request(connection, *, claim_id, question_kind)`, returning a
validated `ConstructedRequest` with an `EvidenceAnchor`. J1 classifies category
identity using only `invoice_item_name` as semantic state; the selected category
remains local comparison metadata and is retained in the snapshot. J2 assesses
purpose alignment using `invoice_item_name`, `policy_category` and
`employee_justification`, in that order, from the same accepted revision.
Application-owned instructions, criteria and six category policies are fixed;
employee text remains state data and cannot replace trusted configuration.
The intended model is `typesafe/jev-1.14-20261014`; question names/revisions are
`category` / `j1-category-v1` and `purpose_alignment` / `j2-purpose-v1`.

**Evidence acquisition.** One parameterized SELECT reads the caller-visible
current accepted revision and its claim/revision/evidence/status/state anchor.
It distinguishes a missing claim from a malformed accepted-revision association.
Construction owns and closes only its read cursor, uses a cursor-local row
factory, requires standard `str` text decoding, and preserves caller connection
settings, cursors, transactions and savepoints. It performs no database writes.

Narrow extraction validates strict version-1 tagged evidence without reconstructing
arbitrary Python values. The validated accepted category projection is
authoritative; supported raw category strings must validate and agree with it.
A well-formed `incomplete` category descriptor with reason `unsupported_type`
permits using that projection. Its `python_type` is structurally validated,
never imported, reconstructed or whitelisted. Missing, malformed or contradictory
category evidence is not repaired. This exception cannot supply item or
justification text. Malformed required evidence is rejected; well-formed incomplete
required text, unsupported format versions and unpaired-surrogate required text
are unsupported. Decoded employee text retains exact Unicode code points, whitespace,
case, newlines and punctuation, without normalization or redaction.

**Immutable requests and exact snapshots.** `EvidenceAnchor` and
`ConstructedRequest` are frozen, slotted values. Builder, direct initialization
and `dataclasses.replace()` share validation of immutable content and the exact
judgment-specific definitions. `to_request_dict()` returns a fresh detached
nested dictionary; mutating it cannot change the value or cached snapshot.
`input_snapshot_json` returns the eagerly generated snapshot text. Valid
replacement regenerates that cache and leaves the original value unchanged.
Generated representations suppress field values; explicit access or caller
logging can still disclose them.

Snapshots use format `jev-evaluation-input`, version `1`, retaining the complete
semantic request, selected category, question revision and evidence/state anchor.
Serialization is exactly `json.dumps(snapshot, ensure_ascii=True, allow_nan=False,
sort_keys=False, separators=(",", ":"))`. Fixed insertion order is:

| Level | Order |
| --- | --- |
| Snapshot | `format`, `version`, `anchor`, `selected_category`, `question_kind`, `question_revision`, `request` |
| Anchor | `claim_id`, `revision_id`, `evidence_version`, `status`, `state_version` |
| Request | `model`, `state`, `questions` |
| Choice | `type`, `instructions`, `criteria` |

There is one Choice question. J1 state contains only the item name; its criteria
order is WELLNESS, SMARTPHONE, BROADBAND, MOBILE_BILL, BUSINESS_HOTEL,
BUSINESS_TRANSPORT, OTHER, INSUFFICIENT_INFORMATION, MIXED_ITEMS. J2 state order
is given above; criteria order is SUPPORTED, UNRELATED, UNCLEAR, INCONSISTENT.
The same visible anchor, required evidence and fixed definitions reproduce exact
snapshot text. JSON escaping preserves decoded text.

**Corrections and persistence.** Earlier constructed values and completed
evaluations remain unchanged after correction. Relevant semantic changes alter
request content; a provenance-only correction may preserve semantic request
equality while changing the anchor and snapshot text. Fresh current material is
compatible with existing evaluation persistence. New evaluation creation rejects
stale anchors; exact historical replay retains Milestone 6 precedence before
current-state guards. Replay requires the original metadata, normalized timestamp
and exact JSON text; equivalent JSON with different formatting can conflict.
The builder itself creates no evaluation.

**Construction is not execution authorization.** Successful construction grants
no admission, execution eligibility, reservation or processing authority. All five
statuses and undecided `None` permit offline construction; new terminal J1/J2
evaluation creation remains prohibited. J2 construction neither looks up J1
history nor establishes that a reliable matching J1 judgment exists.

Caller-visible evidence may be uncommitted or reflect an older transaction
snapshot. Construction establishes neither committed durability nor future
freshness. Projection authority assumes trusted existing persistence; incomplete
capture cannot recover the original missing representation. Direct construction
and replacement establish value validity, not database provenance. Local snapshot
reproducibility does not establish SDK/provider wire-byte equality. Structural
isolation does not establish model-level prompt-injection resistance, invoice
verification or semantic accuracy. Employee text remains unredacted.

**Deferred responsibilities.** Financial admission and allowance-enforcement
orchestration; J1 execution prerequisites and result reuse; SDK/provider invocation;
J3/J4 construction; response interpretation and confidence/margin gating;
evaluation orchestration and production evaluation writes; claim-outcome
application; retry/recovery and clarification orchestration; and FastAPI/UI
integration remain deferred. Milestone 7 introduces no schema, dependency or
configuration changes.

**Fresh verification (2026-11-28).** Locked offline checks passed with Python
3.12.14: 355 focused semantic-request pytest tests; 1,831 full pytest tests plus
7 historical subtests; 26 historical unittest tests; Ruff lint and formatting
(29 eligible files); existing SQLite foreign-key/integrity assertions in isolated
fixtures; and all 19 protected archive SHA-256 hashes. Each verification command
exited 0. No live model evaluation was performed.

### Milestone 8 — Offline J1/J2 Response Interpretation and Reliability Assessment

Slices 1–2 are implemented, independently reviewed, committed and formally closed
through `ae7fa5c15879a1a910b05b29f4bb38812c48de51`. This section documents the
accepted implementation checkpoint. Documentation review and formal Milestone 8
closure remain separately authorized.

**Scope and interfaces.** The `expense_approval.semantic_responses` module
interprets supplied J1/J2 response text offline against an existing
`ConstructedRequest`. It performs no provider call or database operation.

| Public interface | Responsibility |
| --- | --- |
| `ResponseInterpretationError(ValueError)` | Safe, allowlisted `kind` and `reason` codes for unusable supplied response material |
| `ReliabilityAssessment` | Independently validated Fraction values and derived confidence, margin and overall reliability comparisons |
| `InterpretedChoice` | Validated immutable request/response association, ordered probabilities, reliability and comparison facts |
| `interpret_semantic_response()` | Validate programmer arguments, consume the two Settings thresholds and delegate to shared interpretation construction |

The public function signature is:

```python
def interpret_semantic_response(
    *,
    request: ConstructedRequest,
    response_json: str | None,
    settings: Settings,
) -> InterpretedChoice:
    ...
```

For an existing normally initialized request and supplied response text:

```python
from expense_approval.semantic_responses import interpret_semantic_response
from expense_approval.settings import Settings

result = interpret_semantic_response(
    request=request,
    response_json=response_json,
    settings=Settings(),
)
assessment = result.reliability
```

This example loads no environment file or credentials and makes no remote request.
The request supplies the expected model, question name, criteria order, local
question revision, selected category and evidence/state anchor.

**Technical response validity.** Input is exact supplied JSON text, not a decoded
dictionary or SDK response object. `None`, empty text and text containing only
JSON whitespace produce `MISSING / MISSING_RESPONSE`. Other response argument
types, including string subclasses, raise a controlled `TypeError`.

A single strict JSON parse rejects malformed syntax, nonstandard constants and
duplicate decoded member names throughout nested objects. Source text and decoded
strings/keys must be UTF-8 encodable. The root must be an object; a non-null root
`error` is rejected.

The root `model` must exactly match the request. The `answers` object must contain
exactly the expected question, whose answer must explicitly specify
`"type": "choice"`, a recognized `choice`, numeric `confidence` and a complete
`probabilities` object containing exactly the expected labels. Selected and
probability labels are checked against the existing request criteria.

Optional metadata remains uninterpreted and is retained in the original text.
This includes root/answer `question_revision` and answer-level `model`, even when
their values look conflicting or have different JSON types. They acquire no
compatibility authority from their names. Global JSON, duplicate and encoding
checks still apply. Local question revision attribution comes from the request.

Successful validation establishes the application's decision-critical subset,
not complete provider or SDK conformance.

| Failure kind | Meaning |
| --- | --- |
| `MISSING` | No supplied response material |
| `INVALID` | Malformed or inconsistent material, including invalid numbers, incomplete distributions, invalid totals or a selected nonwinner |
| `UNSUPPORTED` | Unsupported question/model/kind/label identities or critical-number representations |

Controlled errors expose safe codes without supplied excerpts or parser-document
attributes; translated errors suppress displayed exception chaining. Programmer
misuse raises controlled `TypeError` or `ValueError`, rather than a technical
response error.

Checks follow the approved deterministic precedence. Public argument validation
checks request, Settings, confidence threshold, margin threshold and response
type in that order. Response validity precedes reliability; numeric validation
checks confidence before probabilities in request order, then total before
selected-winner consistency. Within the single JSON parse, the first exception
actually raised wins; this is not a promise to identify the lexically earliest
defect. Unexpected/resource failures propagate except for the explicitly
classified parser failures.

**Bounded exact arithmetic.** JSON numeric callbacks retain exact token text
without numeric conversion. For confidence and each expected probability,
validation requires:

| Representation property | Limit |
| --- | --- |
| Complete token length | At most 128 ASCII characters |
| Mantissa digits | At most 64, including leading/trailing zeros and excluding sign/decimal point |
| Explicit exponent | Inclusive −64 through +64; omitted exponent means zero |

Complete-token length includes signs, decimal point, exponent notation and
redundant exponent zeros. Token length, mantissa count and bounded exponent
checks precede Decimal construction. Mathematical range `[0,1]` is then checked
before exact Fraction conversion.

Representation rejection takes precedence over mathematical range rejection.
There is no zero exemption: `0e64` is supported, while `0e65` is unsupported.
No rounding, truncation or underflow is introduced.

Probability labels must be complete. Their exact total must lie within inclusive
`[0.99,1.01]`; values are never normalized. The selected label must be among the
maximum-probability labels. Ties are valid.

Irrelevant metadata numbers remain unconverted tokens without these critical-number
limits. Independently supplied Fraction values and Settings thresholds have their
own contracts. These bounds limit conversion amplification; they are not
comprehensive body-size, nesting, CPU or memory protection.

**Reliability and thresholds.** Reported confidence is independent of the winning
label's probability. Margin is the highest label probability minus the
second-highest, counting labels separately. A top tie therefore has margin zero.

Comparisons use exact Fraction arithmetic:

```text
confidence_passes = confidence >= min_confidence
margin_passes = margin >= min_probability_margin
reliable = confidence_passes and margin_passes
```

Both comparisons are inclusive. Existing Settings defaults remain `0.70` and
`0.30`; effective floats are validated and converted through `Fraction(str(value))`.
A threshold represented as `0.30000000000000004` retains that stricter exact
decimal value. No epsilon or rounding applies.

Examples below use minimum confidence `0.70`; omitted label probabilities are zero:

| Confidence | Largest probabilities | Exact margin | Minimum margin | Reliable |
| --- | --- | --- | --- | --- |
| `0.70` | `0.65`, `0.35` | `0.30` | `0.30` | Yes |
| `0.90` | `0.45`, `0.45`, `0.10` | `0` | `0.30` | No |
| `0.90` | `0.45`, `0.45`, `0.10` | `0` | `0` | Yes |

An accepted distribution such as `0.65`, `0.34` retains total `0.99` and margin
`0.31`. `probability_total` returns that exact retained total;
`winning_probability` returns the selected label's probability.

Valid but unreliable responses return normally. Technical failures never become
artificial low confidence or substituted uncertainty labels. These configurable
experimental thresholds are not calibrated guarantees of model correctness.

**Immutable values and attribution.** `ReliabilityAssessment` and
`InterpretedChoice` are frozen, slotted dataclasses with generated field
representations suppressed.

Independent assessment construction accepts only exact Fraction values in
`[0,1]`, validating confidence, margin, minimum confidence and minimum margin in
that order, type before range. It establishes those numerical invariants and
comparisons only. It does not establish a distribution, extracted margin, selected
winner, request association, loaded configuration or provenance.

`InterpretedChoice` retains the exact request and original response text, returned
model, chosen label, request-ordered immutable probability pairs, effective
Fraction thresholds, nested assessment and interpretation revision
`j1-j2-choice-v1`. The complete request retains its local question revision and
anchor.

Public function construction delegates to the same validated constructor used by
direct initialization and `dataclasses.replace()`. Direct construction requires
exact Fraction thresholds in `[0,1]`. Derived stored fields cannot be supplied by
callers. Supported replacement revalidates and recomputes derived values, leaving
the original unchanged. Normal construction establishes consistency, not
authenticity or provenance.

The function consumes only the two Settings threshold fields. It never accesses,
unwraps, represents, serializes or retains the API key, and retains no Settings
object or parsed mutable containers. No logging or serialization method is added.
Retained employee/request/response material remains unredacted; suppressed repr
does not prevent disclosure through explicit access or caller logging.

**J1 and J2 facts.** J1 `covered_category` uses the existing
`ReimbursementCategory` enum. `matches_selected_category` reports comparison with
the employee selection.

| Result | `covered_category` | `matches_selected_category` |
| --- | --- | --- |
| Covered J1 category matching selection | Existing enum value | `True` |
| Covered J1 category differing from selection | Existing enum value | `False` |
| J1 OTHER, INSUFFICIENT_INFORMATION or MIXED_ITEMS | `None` | `None` |
| Any J2 label | `None` | `None` |

J1 facts remain available even when reliability fails. They are comparison facts,
not routing decisions.

J2 preserves SUPPORTED, UNRELATED, UNCLEAR and INCONSISTENT. Reliable UNCLEAR
remains semantic uncertainty; reliable SUPPORTED does not authorize reimbursement.
Interpretation neither establishes nor enforces successful prior J1.

**Persistence and authority boundaries.** Interpretation performs no evaluation
reads/writes and assigns no evaluation disposition or claim outcome. Existing
Milestone 6 persistence retains its separate JSON-object and SQLite compatibility
validation, opaque storage and exact-text replay identity.

Malformed JSON and duplicate-member response text are rejected by the existing
Milestone 6 public completion API and cannot be stored unchanged through that
API's response channel. This is an application-validator guarantee, not a
guarantee attributed solely to schema `json_valid` or arbitrary direct SQL writes.

Persistence can accept extreme numeric tokens rejected by this interpreter, or
objects lacking Choice fields. Interpreter limits do not narrow persistence, and
interpretation success does not establish SQLite compatibility. Persistence
checks source-text encodability; the interpreter additionally checks decoded
strings. No generic escaped-Unicode equivalence is claimed.

Successful interpretation establishes neither provider provenance nor wire-byte
identity, model accuracy/calibration, prompt-injection resistance, current evidence
freshness, committed durability, remote execution eligibility, successful prior
J1, claim routing or reimbursement authorization. Offline interpretation does not
check current claim status. Known semantic limitations, including the historical
J2-30 ambiguous-business-purpose case, remain relevant despite high confidence.

**Deferred responsibilities.** Provider/client adapters and live inference;
response capture mechanisms; dispatch, retries and recovery; J1 history lookup
and reuse; J2 prerequisite enforcement; J3/J4 construction or interpretation;
production evaluation-persistence integration; claim routing and outcome
application; clarification workflows; financial enforcement; API/UI integration;
and historical threshold-reassessment policy remain deferred. No schema,
dependency, Settings, semantic-definition or threshold-default changes are
introduced.

**Accepted implementation verification checkpoint.** Slice 2 Step 3 established
Python 3.12.14 through locked offline uv execution: 277 focused response-module
pytest tests; 2,108 full pytest tests plus 7 historical subtests; 26 historical
unittest tests; repository-wide Ruff lint; formatting for 31 eligible files;
existing SQLite foreign-key/integrity assertions in isolated test databases;
19/19 protected archive hashes; and staged/unstaged Git whitespace checks.
All verification commands exited 0. These are accepted implementation results,
not newly executed checks for this README proposal. No live inference was
performed. Formal Milestone 8 closure remains a separate review gate.

### Milestone 9 — Offline J1/J2 Decision Policy

Slices 1–2 are independently reviewed, committed and formally closed through
`f7f6767e0fd2426999274679efe6cd14d945c16f`. This section documents their accepted
implementation. Documentation and formal Milestone 9 closure remain separate gates.

**Scope and interfaces.** `expense_approval.decision_policy` translates existing
validated J1/J2 interpretations and explicitly supplied correction context into
deterministic, side-effect-free recommendations. Specification §§4–8 govern
applicability, separate correction limits and routing.

Earlier milestone deferral statements describe their historical checkpoints.
Milestone 9 now supplies offline policy recommendations and local consistency
checks for a supplied J1 prerequisite. It does not enforce prerequisites before
remote dispatch or select historical results.

| Public interface | Responsibility |
| --- | --- |
| `PolicyAction` | Recommended next action, distinct from persisted claim status |
| `PolicyReason` | Controlled explanation for the recommendation |
| `DecisionContext` | Supplied evidence/state anchor and four bounded recorded counters |
| `PolicyRecommendation` | Validated action/reason pair |
| `recommend_j1()` | Reliability-first category policy and applicable J1 correction limit |
| `recommend_j2()` | Supplied J1 prerequisite checks, purpose policy and semantic-response limit |

```python
def recommend_j1(
    *, result: InterpretedChoice, context: DecisionContext
) -> PolicyRecommendation:
    ...

def recommend_j2(
    *,
    result: InterpretedChoice,
    prerequisite_j1: InterpretedChoice,
    context: DecisionContext,
) -> PolicyRecommendation:
    ...
```

`InterpretedChoice` and `EvidenceAnchor` are the existing approved types.
The policy consumes retained reliability; it does not parse responses, recompute
thresholds or substitute winning-label probability for confidence.

**Context and value contracts.** `DecisionContext` and `PolicyRecommendation`
are frozen/slotted dataclasses with generated field representations suppressed.
Direct construction and `dataclasses.replace()` validate the same contracts;
replacement leaves the original unchanged. Construction establishes consistency,
not provenance.

All context fields are required. Validate the exact normally initialized
`EvidenceAnchor` first, then each counter's exact built-in integer type and range
in the following order:

| Field | Recorded domain | Applies to |
| --- | --- | --- |
| `uncertain_item_corrections` | `0..1` | Unreliable J1 classification |
| `reliable_item_corrections` | `0..1` | Reliable insufficient/mixed-item correction, shared across both labels |
| `category_corrections` | `0..2` | Reliable covered-category mismatch |
| `semantic_responses` | `0..2` | Unresolved J2 purpose assessment |

These domains match the existing SQLite counter constraints as well as the
specification's separate opportunity limits. They represent recorded counter
fields after any applicable admission, not total submissions, rejected attempts
or retries. Booleans, integer subclasses, negative counts and above-maximum
counts are rejected; no clamping, resetting or recovery is performed.

The policy neither accepts responses nor increments counters. The caller must
supply correct recorded history. Under specification §§5–7, failed deterministic
validation consumes no accepted reliable-item or semantic-response opportunity;
technical retries and duplicate submissions do not recount an accepted response.
An accepted semantic response remains accepted if subsequent Jev evaluation fails.
Ordinary corrections do not consume semantic responses. Unrelated nonzero
counters are valid history and do not affect another branch.

`PolicyRecommendation` contains only exact `PolicyAction` and `PolicyReason`
members. Validate action type, reason type, then the approved pairing. It retains
no supplied evidence, response text, counters, claim status or evaluation disposition.

**J1 recommendations.** Reliability means both existing confidence and margin
checks pass. Apply reliability before trusting any category or label.

| Condition | Action | Reason |
| --- | --- | --- |
| Unreliable; uncertain-item count `0` | `REQUEST_ITEM_NAME_CORRECTION` | `J1_UNRELIABLE` |
| Unreliable; uncertain-item count `1` | `REFER_TO_BENEFITS` | `J1_UNCERTAIN_LIMIT_REACHED` |
| Reliable covered label matches selection | `CONTINUE_TO_J2` | `J1_MATCHING_COVERED_CATEGORY` |
| Reliable covered mismatch; category count `<2` | `REQUEST_CATEGORY_CORRECTION` | `J1_CATEGORY_MISMATCH` |
| Reliable covered mismatch; category count `2` | `REFER_TO_BENEFITS` | `J1_CATEGORY_LIMIT_REACHED` |
| Reliable `OTHER` | `RECOMMEND_POLICY_RESTRICTION` | `J1_OTHER` |
| Reliable `INSUFFICIENT_INFORMATION`; reliable-item count `0` | `REQUEST_ITEM_NAME_CORRECTION` | `J1_INSUFFICIENT_INFORMATION` |
| Reliable `MIXED_ITEMS`; reliable-item count `0` | `REQUEST_SINGLE_ITEM_CORRECTION` | `J1_MIXED_ITEMS` |
| Either reliable unresolved-item label; reliable-item count `1` | `REFER_TO_BENEFITS` | `J1_RELIABLE_ITEM_LIMIT_REACHED` |

A category is never silently changed. Single-item correction requires one
identifiable eligible component and its actual corresponding amount; no price
allocation is invented. Switching between reliable insufficient/mixed labels
does not renew their shared opportunity. Exhausted counters do not override a
resolved result: matching covered J1 continues, while reliable OTHER follows its
restriction recommendation.

**Mandatory inability-referral precondition.** Before using either policy,
the caller must check for an applicable explicit employee report that the eligible
component or its actual corresponding amount cannot be identified, including an
inseparable bundle. Associate that report with the claim/item being handled;
a superseded report must not override later applicable evidence.

When such a report applies, bypass this policy and preserve the mandatory Benefits
Team referral required by specification §3 and §6. Do not use a further correction
recommendation or continuation from these APIs to override that referral. It does
not depend on an unused correction opportunity or another model confirmation.
Missing data, a vague item name or MIXED_ITEMS alone does not establish inability.
The APIs receive no inability fact and cannot enforce this caller precondition;
accepting that action and executing its lifecycle transition remain outside this module.

**J2 prerequisite consistency.** Validate programmer arguments in this order:
exact normally initialized current `InterpretedChoice`, exact normally initialized
J1 prerequisite, exact normally initialized `DecisionContext`, current question
kind J2, prerequisite question kind J1, then complete context/current-result anchor
equality.

Next check, in order:

1. Same claim ID.
2. J1 evidence version does not exceed J2 evidence version.
3. J1 state version does not exceed J2 state version.
4. Same selected category.
5. Identical item-name text, without normalization.
6. J1 is reliable and its covered category matches the selection.

Compare evidence and state coordinates independently. Earlier or equal coordinates
are permitted; revision IDs are not ordered and versions need not be adjacent.
Identical anchors are not required for the prerequisite because valid J1 reuse
may cross revisions. Status differences do not themselves reject offline assessment.

Passing these checks proves structural compatibility only. The caller must
establish provenance, relevant-input continuity and continuing historical
applicability under specification §4. Matching text and non-later versions cannot
establish those facts. No threshold-equality requirement, historical lookup,
result-selection algorithm or threshold-reassessment policy is introduced.

For J1, validation order is exact current interpretation, exact context, question
kind J1, then complete context/current-result anchor equality. Both functions
compare anchors by value, including claim ID, revision ID, evidence version,
status and state version.

**J2 recommendations.** These apply only after the supplied prerequisite passes
all checks. Let `S` be the supplied semantic-response count.

| Condition | Action | Reason |
| --- | --- | --- |
| Reliable `SUPPORTED`, any valid `S` | `CONTINUE_TO_FINAL_CHECKS` | `J2_SUPPORTED` |
| Reliable `UNRELATED`, any valid `S` | `RECOMMEND_POLICY_RESTRICTION` | `J2_UNRELATED` |
| Reliable `INCONSISTENT`, any valid `S` | `REFER_TO_BENEFITS` | `J2_INCONSISTENT` |
| `UNCLEAR` at any reliability; `S<2` | `REQUEST_PURPOSE_CLARIFICATION` | `J2_UNCLEAR` |
| Any other label failing either reliability check; `S<2` | `REQUEST_PURPOSE_CLARIFICATION` | `J2_UNRELIABLE` |
| `UNCLEAR` or unreliable result; `S=2` | `REFER_TO_BENEFITS` | `J2_SEMANTIC_LIMIT_REACHED` |

A resolved second response follows its resolved outcome. UNCLEAR never continues
to final checks, regardless of confidence. A clarification recommendation does
not issue the category's predefined question or change an outstanding-question
pointer. INCONSISTENT is not proof or an accusation of dishonesty.

**Errors and authority.** Wrong types raise controlled `TypeError`; invalid
domains, action/reason pairings, question kinds and supplied relationships raise
controlled `ValueError`. Diagnostics use fixed descriptions without supplied
identifiers, item text or response excerpts. Normally initialized values are
required; hostile reflection or bypassed initialization is outside the contract.

Raw response text, `None`, interpretation failures and provider exceptions are
not policy inputs. Technical-failure translation remains in future orchestration;
it never becomes semantic uncertainty or an artificial recommendation here.
An invalid J1 prerequisite raises an argument error rather than a J2 outcome.

Recommendations do not persist outcomes, authorize execution, transition claims,
accept corrections or establish current eligibility. Terminal anchors remain
assessable offline without permitting terminal edits or evaluation. SUPPORTED
recommends continuation towards the final serialized duplicate-and-allowance
checks; it does not produce PROCESSABLE, consume allowance or authorize payment.
Future callers must perform admission and current-state/evidence guards before
applying anything; a recommendation can become stale immediately.

**Accepted verification.** The independently accepted Slice 2 checkpoint used
Python 3.12.14 and locked offline uv: 369 focused decision-policy tests, including
260 retained Slice 1 cases and 109 new cases; 2,477 full pytest tests plus
7 historical subtests; 26 historical unittest tests using
`python -m unittest discover -s experiments -t . -v`; repository-wide Ruff lint
and formatting for 33 eligible files; Git whitespace checks; and 19/19 protected
archive hashes. Approved source correspondence was preserved through staging and
commits. These are accepted historical results, not new runtime checks for this
documentation proposal. No live inference was performed.

**Deferred responsibilities.** Database integration and evaluation persistence;
admission, response acceptance and counter mutation; question issuance and
clarification lifecycle execution; historical J1 lookup/selection and threshold
reassessment; execution-prerequisite enforcement; provider adapters, response
capture, dispatch, retries and recovery; outcome application and final financial
enforcement; J3/J4; and API/UI integration remain deferred. Milestone 9 adds no
schema, dependency, Settings, semantic-definition or threshold-default changes.

### Milestone 10 — Deterministic Initial-Claim Admission

Slices 1–3 are independently reviewed, committed and formally complete through
`768367eb061dfd44df83a53199dd40a17c2d9853`. This section documents their accepted
implementation. Documentation and formal Milestone 10 closure remain separate gates.

**Scope and public interface.** `expense_approval.initial_admission` completes
deterministic admission for a new initial claim, ending before semantic evaluation.
Earlier milestone deferral statements describe their historical checkpoints;
revision and response admission remain separate responsibilities.

```python
def admit_initial_claim(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    raw_input: dict[str, object],
    submitted_at: datetime,
) -> InitialAdmissionResult:
    ...
```

Supply a connection from `connect_database()` inside a caller-owned
`write_transaction()` (`BEGIN IMMEDIATE`), with standard text decoding. An active
transaction alone does not prove the required transaction mode. Generate one
canonical UUID4 operation ID per logical submission and retain it for retries.
Supply a complete built-in input dictionary under the existing `ClaimInput`
contract and a trusted aware submission instant. Keep input stable through capture
and preparation. The instant supplies the original UTC timestamp and India business
date; invoice eligibility uses that original date.

Fresh admission captures evidence once and validates once through shared private
preparation. SQL insertion uses detached projections. The existing public
`insert_initial_claim()` remains a storage-only helper; its public contract is
preserved and it does not establish complete admission.

`AdmissionOutcome` and `AdmissionReason` are controlled enums.
`InitialAdmissionResult` and `ValidationIssue` are frozen/slotted values with
validated contracts. Structural diagnostics use fixed field locations, controlled
codes and useful messages without submitted values or unknown field names.
Invalid internal arguments and unexpected technical/dependency failures raise
errors rather than becoming reimbursement outcomes.

**Outcomes and persisted state.**

| Outcome | Persistence | Claim status | Evidence / state version |
| --- | --- | --- | --- |
| `INVALID` | No claim, revision, event or receipt | None created | Not applicable |
| `DUPLICATE_CONFLICT` | No candidate records or receipt | None created | Not applicable |
| `POLICY_RESTRICTION` | Initial accepted evidence, storage event and restriction event/receipt | `POLICY_RESTRICTION` | `1 / 2` |
| `ADMITTED` | Initial accepted evidence, storage event and admission event/receipt | SQL `NULL` | `1 / 1` |

`INVALID` covers structural, money and invoice-window rejection.
A valid, nonconflicting request exceeding remaining allowance persists
`POLICY_RESTRICTION` with reason `INITIAL_ALLOWANCE_EXCEEDED` and the financial
snapshot. `ADMITTED` is a function outcome, not a new lifecycle status.
Both persisted branches retain zero counters and no outstanding question.
Neither creates evaluations or assigns `PROCESSABLE`.

**Transactions, identity and allowance.** The caller owns commit and rollback;
returned writes are provisional until commit. A local savepoint joins initial
storage, allowance assessment, any restriction update and the decision
event/receipt. Ordinary operation failures roll back the candidate and preserve
earlier caller work. Transaction-wide aborts or commit failures can roll back the
outer transaction. Lock contention propagates; there is no automatic retry loop.

Initial insertion atomically acquires the normalized employee/merchant/invoice/line
key through the existing partial unique index. Only a claim-INSERT integrity
failure with the exact identity constraint diagnostic and a corroborating blocking
owner becomes `DUPLICATE_CONFLICT`; unrelated failures propagate. Duplicate
protection precedes allowance assessment. An admitted `NULL` claim holds identity;
an initial restriction releases it when committed.

Allowance assessment reuses the existing exact INR calculations, selected policy,
normalized employee and invoice-calendar period. Only `PROCESSABLE` claims
contribute consumption. Uncapped policies retain their existing behavior.
Admission never reduces a request, reserves allowance or consumes it. Different
lines can pass admission against the same remaining balance; final serialized
processing must recheck eligibility, duplicates and allowance.

**Durable receipts and replay.** Persisted outcomes append
`INITIAL_CLAIM_ADMITTED` or `INITIAL_CLAIM_RESTRICTED`, using the operation ID as
event ID. Their event details contain a version-1 `initial-admission-receipt`
with the exact captured request, original result, financial snapshot and immutable
initial revision/storage-event references.

Replay validates exact receipt members/types, duplicate-free JSON, embedded
evidence grammar, outcome/state relationships, immutable history and financial
snapshot consistency. It does not reconstruct historical consumption or reassess
current allowance. Classification precedes request equality:

- An unrelated event at the operation ID raises `OperationIdConflict`.
- A recognized malformed or inconsistent receipt raises `MalformedOperationReceipt`.
- Otherwise, incomplete capture on either side raises `UnverifiableReplayConflict`,
  even when encoded text differs.
- Complete unequal capture raises `OperationIdConflict`; complete equal capture
  returns the original result with only `replayed=True` changed.

Equality preserves encoded field presence, ordering and value representations.
Retry timestamps must be aware but are excluded from equality; replay returns the
original submission timestamp/date and financial snapshot. Accepted representations
can have incomplete capture, including some subclasses. Matching descriptors do
not prove input identity, and no arbitrary-object reconstruction is provided.

`INVALID` and `DUPLICATE_CONFLICT` have no durable receipts. Repeating them performs
fresh validation and can produce a different outcome after circumstances change.
They do not bind the operation ID; callers should use a new ID for changed requests.
A rolled-back operation likewise has no durable admission date or result.

**Historical admission and authority.** `INITIAL_CLAIM_STORED` alone establishes
storage, not successful admission. A committed, validated admission event/receipt
establishes historical admission for its identified initial evidence and snapshot.
Storage-only claims are not retroactively admitted.

Replay performs no writes, restores no earlier state and reacquires no identity.
It remains historical after later revisions, cancellation, terminal outcomes or
balance changes. Neither fresh admission nor replay grants current semantic
execution authority or guarantees eventual processing. Future orchestration must
establish its own current-state and execution prerequisites.

**Accepted verification.** Accepted results with Python 3.12.14 and locked offline
uv are 164 admission tests; 2,659 full pytest tests plus 7 historical subtests;
26 historical unittest tests; repository-wide Ruff lint/format checks; applicable
whitespace checks; and 19/19 protected archives. Approved content correspondence
was preserved through staging and commits. These are accepted historical results,
not runtime checks performed for this documentation proposal.

**Deferred responsibilities.** Revision/response admission; correction and
clarification counters/questions; inability-report action execution; historical
J1 selection/reuse and threshold reassessment; semantic execution prerequisites;
provider capture/dispatch/retries/recovery; evaluation orchestration; semantic
outcome application and final financial enforcement; J3/J4; and API/UI integration
remain deferred. Milestone 10 introduces no schema, dependency, configuration,
semantic-definition or threshold-default changes.

### Milestone 11 — Deterministic Existing-Claim Revision and Response Admission

Implementation Slices 1–4 are independently approved and committed through
`33da6ddcbdfff3e44470ed039e39f8ed147d5a38`. This section documents that accepted
implementation; documentation review and formal milestone closure remain separate
gates. Earlier milestone deferral statements describe their historical checkpoints.

**Public interface and caller contract.**
`expense_approval.revision_admission.admit_claim_revision()` admits a complete
replacement for an existing editable claim or replays a recorded operation. Supply
the connection, canonical UUID4 `operation_id`, `claim_id`, `RevisionAction`,
`expected_status`, positive exact-integer `expected_evidence_version` and
`expected_state_version`, caller assertion `context_event_id`, built-in dictionary
`raw_input`, and trusted aware `occurred_at`. Retain the operation ID for retries
and keep input stable through capture and preparation.

Use `connect_database()` with standard text decoding inside caller-owned
`write_transaction()` (`BEGIN IMMEDIATE`). An active transaction alone does not
prove its mode. The caller owns commit/rollback, and returned writes remain
provisional until commit. The retained original India submission date governs
invoice eligibility; a correction timestamp does not move its bounds.
`RevisionAdmissionResult` is an immutable historical value with controlled
outcome/reason, before/after state, counters, context/revision references and
applicable diagnostics/allowance snapshot. Wrong internal arguments, missing claims
and unexpected technical failures raise errors. `correct_claim()` retains its
storage-only contract and does not establish application admission.

**Authoritative context and actions.** `revision_context` validates version-1
context envelopes against accepted evidence, claim state, counters, question
pointer and complete recognized predecessor history. The caller's context ID is a
concurrency assertion, not an authority selector. Admission independently finds the
unique recognized transition ending at the current state. Missing/detached context,
a mismatching assertion or unsupported required evidence produces an audited
`ACTION_NOT_ALLOWED`; malformed or contradictory recognized context raises
`MalformedAdmissionContext`. A legacy storage correction detaches application
context until a future authorized producer explicitly establishes it again.

An open obligation records a stable identity, action family, controlled originating
reason, origin event/evidence and applicable field snapshot. Semantic obligations
also retain the exact question text/revision and corresponding earlier evidence.
Neither reason strings nor opaque evaluation records establish response authority.

| Declared action | Applicable request | Counter / maximum | Fields protected from ordinary correction while this response is outstanding or consumed |
| --- | --- | --- | --- |
| `ORDINARY_CORRECTION` | Otherwise applicable uncounted correction | None | Must respect the active or consumed action's field group |
| `UNCERTAIN_ITEM_RESPONSE` | Unreliable J1 item correction | `uncertain_item_corrections` / 1 | Item name and reimbursement category |
| `RELIABLE_ITEM_RESPONSE` | Reliable insufficient-information or mixed-item correction | Shared `reliable_item_corrections` / 1 | Item name/category; mixed-item requests also protect item amount |
| `CATEGORY_RESPONSE` | Reliable J1 category mismatch | `category_corrections` / 2 | Item name and reimbursement category |
| `SEMANTIC_RESPONSE` | Applicable outstanding purpose question | `semantic_responses` / 2 | Employee justification |

Applicability compares validated values with accepted evidence, not raw encoding
differences. A counted response may change multiple fields or explicitly leave
values unchanged; acceptance consumes only its declared, matching action. Employee
intent is a trusted-caller responsibility and is not inferred from prose. Wrong
action/context pairings and protected ordinary edits are rejected without silent
reclassification. Reliable insufficient/mixed labels share one counter; identity,
category, period and label changes never reset any counter.

All four counters use acceptance-based accounting: only evidence accepted after
all deterministic checks increments the designated counter once. Invalid,
duplicate, stale, inadmissible and allowance-failed attempts increment none.
An applicable request with no opportunity remaining returns event-only
`LIMIT_REACHED / RESPONSE_OPPORTUNITY_EXHAUSTED`, preserving the claim and context.
Exhaustion does not itself establish an unresolved semantic outcome or trigger
`HUMAN_REVIEW`. Acceptance at the limit remains accepted, even if later evaluation
fails technically; retry/replay never recounts it.

**Validation, identity and outcomes.** Basic argument checks and one raw capture
precede operation lookup; replay is resolved before fresh guards. Fresh admission
checks expected status/evidence/state, editability (`NEED_INFO` or `HUMAN_REVIEW`)
and authoritative context first. Counted action matching and opportunity checks
precede structural candidate validation, including for malformed submissions.
Ordinary corrections undergo structural validation before validated-field
applicability; applicability precedes invoice-date eligibility. Thus a protected
ordinary edit with an out-of-window date is an event-only action rejection, while
an otherwise eligible invalid date is `INVALID` with a failed revision.

Candidate duplicate protection precedes allowance assessment. Accepted identity
changes also use the guarded UPDATE and existing partial unique index. Only the
specific identity constraint failure corroborated by another blocking owner is
translated to `DUPLICATE_CONFLICT`; unrelated integrity failures propagate.
Allowance assessment uses the candidate employee, category, invoice period and
requested amount, without reservation, consumption or silent amount reduction.

| Outcome | Immutable records and current-state effect |
| --- | --- |
| `ADMITTED` | Accepted candidate revision; evidence and state each advance once; editable status retained; exact applicable counter delta and successor context |
| `POLICY_RESTRICTION` | Unversioned `ALLOWANCE_FAILURE` candidate and financial snapshot; retain last valid evidence and identity projections; advance only state, increment no counter, set `REVISION_ALLOWANCE_EXCEEDED` and explicit `TERMINAL_RESTRICTION` context |
| `INVALID`, `DUPLICATE_CONFLICT`, `STALE` | Unversioned failed revision, diagnostics and event/receipt; preserve the claim and context |
| `NOT_EDITABLE`, `ACTION_NOT_ALLOWED`, `LIMIT_REACHED` | Event/receipt only; no revision or claim/context transition |

An ordinary correction carrying an open obligation preserves its request reason,
stable provenance and applicable question pointer. An ordinary item/category edit
superseding a purpose question requires unchanged justification: it clears current
question applicability without semantic counting. Other ordinary corrections with
no open request enter or remain `AWAITING_EVALUATION` without inventing consumption.

An accepted counted response consumes the exact original obligation, enters
`AWAITING_EVALUATION`, clears the active question pointer and retains immutable
consumption provenance, including the earlier semantic question/evidence. Awaiting
states use `REVISION_ADMITTED_PENDING_EVALUATION`. With consumption, ordinary edits
must stay outside the consumed action's protected group and preserve that descriptor;
without consumption, otherwise valid ordinary edits are allowed. Neither awaiting
case offers a new response opportunity. Restriction clears active obligation,
consumption and question members while preserving predecessor history. Its terminal
status releases the old blocking key; retained identity projections are not ownership.

**Durable historical replay and integrity.** Every recorded outcome has a version-1
`revision-admission-receipt` under its operation event ID. Receipts bind the exact
request, observed before/after states, identities, original submission metadata,
contexts, diagnostics and applicable financial snapshot to immutable records.
Restriction uses a separate linked attempt event for the unversioned failed
candidate; its main transition references retained accepted evidence.

Validation checks duplicate-free JSON, exact members/types, capture grammar,
outcome-specific event/revision/context relationships, counter deltas and exact
financial arithmetic/policy-period correspondence. Duplicate-owner corroboration
rejects references contradicted by every accepted historical identity; matching or
unverifiable owner evidence does not prove contradiction. It never requires the
recorded owner still to block the key or reconstructs unsupported ownership facts.

After basic argument/capture checks, revision replay applies this precedence:

1. Unrelated operation event: `OperationIdConflict`.
2. Recognized malformed or inconsistent receipt: `MalformedOperationReceipt`.
3. Different claim, action, expected guards or context assertion: `OperationIdConflict`.
4. Otherwise incomplete capture on either side: `UnverifiableReplayConflict`.
5. Complete unequal capture: `OperationIdConflict`.
6. Complete equivalent request: original result with only `replayed=True` changed.

Capture equality preserves field presence, ordering and value representations.
The retry timestamp must be aware but is excluded from equality. Replay reads
immutable history rather than current claim state, identity ownership or allowance
consumption. Later revisions, context changes, cancellation, restriction, ownership
changes and balance changes do not replace the historical result. Replay performs
no writes, counter increments, context transitions, identity reacquisition or fresh
financial assessment, and restores no past state.

**Atomicity and boundaries.** Local savepoints join guarded mutation, evidence,
counters, context, audit and receipt. Ordinary operation failures preserve earlier
caller work; transaction-wide aborts and commit failures can roll back the outer
transaction. Original errors propagate. Separate SQLite writers serialize:
competing distinct operations on the same guarded claim observe stale guards;
equivalent same-operation requests replay committed receipts, and rollback permits
a fresh attempt. No remote
calls occur inside write transactions and no automatic retry loop is provided.

Admission and replay establish neither current semantic execution authorization
nor evaluation outcome application. They do not assign `PROCESSABLE`, reserve or
consume allowance, or replace final serialized eligibility, duplicate and allowance
enforcement. Inputs remain unverified employee statements. Deferred responsibilities
include question/context issuance; semantic outcome application; inability-report
execution; historical J1 selection/reuse and threshold reassessment; semantic
execution prerequisites; provider adapters, dispatch/recovery and orchestration;
final atomic financial consumption; J3/J4; and API/UI integration. No schema or
dependency change was introduced.

**Accepted verification.** The committed Slice 4 baseline passed 3,245 full pytest
tests plus 7 historical subtests, repository-wide Ruff lint/format checks for
44 eligible files and Git whitespace checks using locked offline uv where applicable.
These are accepted historical results, not runtime checks rerun for this README-only
step. All 19 protected archives remain unchanged.

### Milestone 12 — Evidence-Bound Historical J1 Applicability and Reuse Resolution

Implementation Slices 1–3 are independently approved and committed through
`2e2744dff6cdc5fd8585f865bea3f60551e501a4`. This section documents that accepted
implementation; documentation review and formal milestone closure remain separate
gates. Earlier milestone deferral statements retain their historical meaning.

**Public interface and snapshot contract.**
`expense_approval.historical_j1.resolve_historical_j1(connection, *, target, settings)`
returns an immutable `J1HistoryResolution` for a supplied `EvidenceAnchor` and
`Settings`. Use `connect_database()` with standard text decoding in an explicit,
caller-owned consistent transaction snapshot. A deferred read transaction is
sufficient; `BEGIN IMMEDIATE` is not required. The resolver performs no writes,
changes no connection settings and never commits or rolls back. Observations may
include pending caller work and do not prove committed durability or future
freshness. Terminal targets remain descriptively assessable.

The target must exactly match the snapshot's current claim, accepted revision,
evidence version, status and state version. A mismatch raises
`TargetAnchorConflict`; a missing claim raises `LookupError`.

**Evidence and provenance (F3).** The private reader independently corroborates
source claim/revision/evidence references and accepted disposition against
immutable `claim_revisions`, available captured item/category fields against the
request, and every required accepted version through the target. Evaluation-row
and request-snapshot agreement establishes internal consistency. Source expected
status/state remain trusted-persistence assertions with validated domains,
snapshot agreement and independently non-later coordinates; they do not prove the
claim occupied that lifecycle state when the call began. Accepted storage does
not prove application admission or authorized inference, and `APPLIED` metadata
does not prove guarded outcome application. No complete lifecycle reconstruction
or provider authentication is performed.

**Continuity, precedence and selection (F1).** Relevant inputs are exact item-name
text and selected category, without trimming or case-folding. Inspect every
accepted revision from source through target: change-away-and-back invalidates
the earlier result; unrelated changes and failed unversioned attempts do not
independently break continuity. An intervening accepted `UNCERTAIN_ITEM_RESPONSE`,
`RELIABLE_ITEM_RESPONSE` or `CATEGORY_RESPONSE` is a barrier even with unchanged
values. Exclude the source revision itself from barrier checks. `SEMANTIC_RESPONSE`
alone does not break unchanged J1 continuity.

Across each complete required interval: recognized malformed/contradictory history
raises `MalformedHistoricalJ1History`; otherwise a demonstrated change/barrier
excludes the candidate; otherwise unsupported required evidence leaves continuity
unproven; otherwise continuity is established. Unsupported evidence cannot hide a
later change, barrier or integrity failure. Contradictions anywhere in the
inspected candidate scope raise even when another attempt could succeed.

Candidates are same-claim J1 attempts whose source evidence and expected state
versions are each no later than the target. Exclude demonstrated discontinuities,
then select by descending evidence version, descending expected state version,
descending normalized start instant and ascending evaluation ID. IDs assert no
chronology; completion time does not rank attempts. Potentially applicable
unsupported attempts remain candidates. Selection precedes success/reliability
assessment, with no favorable fallback after a selected pending, failed, stale,
incompatible, unsupported or unreliable attempt. Other claims/kinds and
later-coordinate attempts remain outside scope.

**Profile, historical roles and effective reliability.** Compatibility requires the
exact fixed J1 model, question revision/name, instructions, state shape and ordered
category definitions from `semantic_requests`. A known different model/revision
is incompatible; unknown snapshot formats/versions remain unsupported. Recognized
claims to the fixed profile that contradict its definitions are malformed history.
Required snapshot, continuity and profile checks precede historical-role and
completion/response assessment. Terminal source states and J1 `DIAGNOSTIC` roles
are ineligible; `STALE` remains ineligible even after later input equality.
Eligible source roles are status `None`, `NEED_INFO` and `HUMAN_REVIEW`.

The existing response interpreter reassesses the selected supported response using
supplied effective `Settings`: confidence and top-two margin use exact `Fraction`
arithmetic and inclusive threshold comparisons. Historical thresholds were not
persisted or reconstructed; tightening/loosening current settings can change reuse
eligibility without changing stored history or defaults.

**Results and distinct findings (F2/F4).** Every result retains the target and exact
effective thresholds. Selected ID/source are present together, with the complete
examined accepted-evidence interval and original source anchor; interval presence
does not claim every captured field was supported. Only `RESOLVED` contains an
`InterpretedChoice`, retaining its original request anchor and effective thresholds.

| Outcome / reason family | Historically applicable | Reuse eligible | Satisfies J1 prerequisite for J2 |
| --- | --- | --- | --- |
| `NO_APPLICABLE_RESULT`: no candidate/continuous candidate, incompatible profile, ineligible role, stale/pending/technical failure, or F4 missing/invalid response | False | False | False |
| `UNSUPPORTED_EVIDENCE`: unsupported target/request/continuity or F4 unsupported response | False | False | False |
| `RESOLVED / UNRELIABLE` | True | False | False |
| `RESOLVED / RELIABLE_CATEGORY_MISMATCH` or `RELIABLE_NON_COVERED` | True | True | False |
| `RESOLVED / RELIABLE_CATEGORY_MATCH` | True | True | True |

No-candidate/all-excluded and unsupported-target results have no selected source
or interval. Selected unsupported/unusable attempts retain those references but
are not historically applicable semantic results. Reliable non-covered results
include `OTHER`, `INSUFFICIENT_INFORMATION` and `MIXED_ITEMS`.

F4 preserves `ResponseInterpretationError.reason` verbatim: `MISSING`/`INVALID`
map to `NO_APPLICABLE_RESULT`, while `UNSUPPORTED` maps to `UNSUPPORTED_EVIDENCE`.
For example, duplicate response members produce `DUPLICATE_KEY`, and response model
mismatch produces `MODEL_MISMATCH`. Contradictory persisted associations or
recognized malformed request snapshots raise history-integrity errors instead.
Unexpected SQLite, resource and internal failures propagate; they are not findings.

**Authority and remaining boundaries.** Historical J1 prerequisite satisfaction
for J2 establishes only reliable, continuous, compatible, matching covered J1
history. It grants no current execution authorization, provider-dispatch permission
or outcome-application authority. Admission, lifecycle/counter mutation,
question/context issuance, inability-report execution, orchestration/recovery,
final atomic financial enforcement/consumption, J3/J4 and API/UI integration remain
outside this resolver. Inputs remain unverified employee statements. No schema or
dependency changes were introduced. GitHub Actions and `.gitattributes` remain
deferred.

**Accepted verification.** Slice 3 passed 306 focused historical J1 tests,
repository-wide Ruff lint/format across 52 eligible files and Git whitespace
checks, using locked offline uv where applicable. These accepted results were not
rerun for this README-only step. No full pytest suite was rerun for Milestone 12;
the last accepted full regression remains the pre-Milestone-12 result of 3,245 tests
and 7 subtests. Protected archives were untouched; no Milestone 12 archive rehash
was performed. Documentation review and subsequent closure verification remain
separate authorization boundaries.

### Milestone 13 — Admission-Bound J1/J2 Execution Prerequisite Assessment

Implementation Slices 1–3 are independently approved and committed through
`074e0d5dde0ff765b67e2dd42e39ed56cb63eae9`. This section documents that implemented
behavior under the approved Phase A design, normative F1–F5 addendum and final
J2 mapping clarification. This README-only Slice 4 awaits independent documentation
review; formal milestone closure remains separately authorized. Earlier milestone
checkpoints and deferral statements retain their historical meaning.

**Public interface and caller snapshot.**
`expense_approval.semantic_prerequisites.assess_semantic_prerequisites` returns an
immutable `SemanticPrerequisiteAssessment`:

```python
assess_semantic_prerequisites(
    connection,
    *,
    target: EvidenceAnchor,
    question_kind: Literal["J1", "J2"],
    settings: Settings,
    retry_evaluation_id: str | None = None,
) -> SemanticPrerequisiteAssessment
```

Use a SQLite connection with standard `str` text decoding and an explicit,
caller-owned consistent transaction. A deferred read transaction suffices; the
assessor performs no writes, transaction control or connection-setting changes.
It can observe pending caller work without establishing committed durability.
The target asserts the exact current claim, accepted revision, evidence version,
status and state version. Missing claims raise `LookupError`; stale coordinates
raise `PrerequisiteAnchorConflict`. Invalid caller arguments, transaction/text
requirements or thresholds raise `TypeError`/`ValueError` as applicable.
An absent retry ID means fresh assessment; a named ID selects technical-retry
assessment, not an attempt to execute. Inputs are selectors/assertions, never
caller-supplied admission, context or eligibility facts.

**Current evidence, admission and context (F1–F3).** The reader independently
discovers the operation that accepted the current evidence through revision-ID
or same-claim evidence-version associations. Exactly one corroborated
`INITIAL_CLAIM_ADMITTED` or `CLAIM_REVISION_ADMITTED` creator is required.
Restrictions/rejections are not creators; accepted storage alone leaves
`ADMISSION_UNPROVEN`. Unknown required receipt formats remain unsupported;
multiple creators, contradictory recognized associations and missing records
required by recognized history are malformed. Admission references retain their
original after-anchor, action, event, submission metadata and counters even after
corroborated state-only transitions; they are not rebound to the current state.

Current normalized identity/line projections and accepted date/category/money
projections supply their permitted authority. Available supported captured
counterparts must agree. Exact item name and justification require supported
captured text; opaque Python objects are not reconstructed. Incomplete capture
of a projection-backed field alone does not invalidate that projection's authority.
Original submission metadata is corroborated against the retained history.

Authoritative context, predecessor, obligation and accepted-response consumption
associations are corroborated. Open employee-action obligations block both kinds;
ordinary edits do not silently satisfy them. Already accepted final permitted
responses can be evaluated with their counters at the limit, without recounting.
`AWAITING_EVALUATION` does not independently satisfy J2's J1 prerequisite or select
the next workflow call. `NO_EMPLOYEE_ACTION` blocks fresh evaluation and permits
only a corroborated technical-retry case. A corroborated initial admission before
its first context is a legitimate special case. Terminal current states/contexts
block evaluation.

**Renewed deterministic eligibility.** Fresh and technical-retry assessments both
reconstruct and validate the current candidate, including required fields, exact
positive INR amounts, request no greater than item amount and the invoice window
against the original India submission business date. Current blocking identity
ownership excludes this claim; current allowance is renewed using the selected
policy, invoice period and `PROCESSABLE` consumption. Unchanged claim coordinates
do not imply unchanged allowance. Invalid supported accepted fields or
receipt/projection contradictions are integrity failures; current identity and
allowance conflicts are controlled ineligibility. No restriction, reservation,
counter increment or financial consumption is written.

**Named technical retries (F4).** The caller-named evaluation must concern the same
claim, requested kind and current accepted evidence; its supported request must
corroborate the recorded source coordinates, current available inputs and fixed
profile. The source must be nonterminal and independently non-later, with neither
`STALE` nor `DIAGNOSTIC` disposition. Completion must establish a recorded technical
failure or a controlled error from the existing response interpreter. Valid
semantic results, including unreliable ones, and pending attempts are not technical
failures. Controlled response-content errors remain distinct from unsupported
witness request/provenance. Source-state assertions do not prove that the original
inference was authorized.

When the source differs from the current anchor, or current context is
`NO_EMPLOYEE_ACTION`, required linkage must affirmatively corroborate the
authoritative failure transition and its association to the named witness.
An evaluation ID association alone, including one on `CORRECTION_AVAILABLE`,
does not establish a technical-failure transition. Failure assertions belong to
their supported transition context; the current claim's reason does not reclassify
earlier semantic-success associations. Unsupported context cannot prove linkage,
but independently detectable association/request/completion contradictions still
raise. Missing linkage or a valid association to another failed witness leaves
`RETRY_CONTEXT_UNPROVEN`; missing/contradictory records required by recognized
linkage are malformed. A caller-named absent witness instead yields
`RETRY_WITNESS_NOT_FOUND`.

No newer-attempt scan, automatic supersession, pending-attempt suppression or retry
selection is performed. A later same-evidence success does not erase the named
failure, while a current blocking state/context still prevents eligibility.
No outcome producer or retry orchestrator is introduced.

**Current request and J2 prerequisite.** After local prerequisites pass, the existing
`build_semantic_request` constructs the current fixed J1/J2 material. For J2 only,
`resolve_historical_j1` then runs with the same connection, exact target and effective
`Settings` in the caller snapshot. Milestone 12's complete resolution is retained,
including selected source, original source anchor, accepted-evidence interval and
exact thresholds. Its selection, counted-response barrier, integrity and no-fallback
semantics are preserved without reinterpretation. J1 never invokes this resolver.

| Historical J1 outcome/finding | Public assessment mapping |
| --- | --- |
| `UNSUPPORTED_EVIDENCE` | `UNSUPPORTED_EVIDENCE / J1_PREREQUISITE_UNSUPPORTED` |
| `NO_APPLICABLE_RESULT` | `INELIGIBLE / J1_PREREQUISITE_NOT_SATISFIED` |
| `RESOLVED`, `satisfies_j2_prerequisite=False` | `INELIGIBLE / J1_PREREQUISITE_NOT_SATISFIED` |
| `RESOLVED`, `satisfies_j2_prerequisite=True` | J1 prerequisite passes |

The current request is returned if and only if the final outcome is `ELIGIBLE`;
its anchor exactly matches the target. A J2 history blocker retains the complete
resolution and allowance assessment but discards the current request constructed
before that history stage. No request is built after an earlier controlled return.

**Controlled results, precedence and retention (F5).** Outcomes are `ELIGIBLE`,
`INELIGIBLE` and `UNSUPPORTED_EVIDENCE`. Eligible reasons are
`FRESH_PREREQUISITES_MET` and `RETRY_PREREQUISITES_MET`. Every result retains the
target, kind, derived mode and exact effective confidence/margin thresholds.
The implemented order is:

1. Validate caller arguments, transaction/text requirements and thresholds.
2. Acquire the exact current target.
3. Perform mandatory integrity preflight across required evidence, admission,
   context and named-retry associations, including supported structural/date
   checks. Unsupported dependencies cannot hide independently detectable
   contradictions in this scope.
4. Apply conclusive current-state/open-obligation/no-fresh-obligation blockers,
   then conclusive supported named-retry blockers.
5. Return the first unsupported prerequisite in admission, current evidence,
   context, then retry witness/context order.
6. Renew identity ownership, then allowance eligibility.
7. Construct the current fixed request and, for J2 only, resolve historical J1.
8. Otherwise return eligible.

Later-stage material is not inspected after an earlier controlled return. A terminal
or open-action result does not assess allowance or J1 history; an allowance failure
does not assess historical J1 integrity. Reached dependency integrity rules retain
their own precedence.

Corroborated admission/context/retry references remain separate from examined
identifiers and internal row assertions. An unsupported envelope does not produce
a proven reference. Admission/context event inventories and the named retry ID
are retained independently where examined, including when their reference is absent.

| Reached result | Required and conditional retained findings |
| --- | --- |
| Eligible fresh/retry | Admission, exact allowance and current request; context where required; retry witness for retry mode; satisfying complete J1 resolution for J2 |
| Current-state, obligation or retry blocker | Supported blocker and independently corroborated preflight references; named retry ID in retry mode; no request, allowance or J1 history |
| Admission/evidence/context/retry unsupported | Examined IDs and independently corroborated preflight facts; unproven references absent; no request, allowance or J1 history |
| `IDENTITY_BLOCKED` | Admission, applicable context/retry and blocking claim ID; no request, allowance or J1 history |
| `ALLOWANCE_EXCEEDED` | Admission, applicable context/retry and exact renewed allowance; no request or J1 history |
| J2 historical-prerequisite blocker | Admission, applicable context/retry, exact allowance and complete J1 resolution; no current request |

Fresh mode has no retry reference; J1 has no historical J1 resolution. Unsupported
request envelopes retain no corroborated retry reference even when independently
established pending/stale/diagnostic blockers determine the result.

Recognized malformed/contradictory required prerequisite history raises
`MalformedSemanticPrerequisiteHistory`. Established dependency integrity exceptions,
including `MalformedHistoricalJ1History`, propagate unchanged. Unexpected SQLite,
resource, application-definition and internal failures propagate unchanged rather
than becoming eligibility findings. Fixed-definition validation and request
construction remain outside stored-history exception translation.

**Authority and deferred responsibilities.** Favorable eligibility is an observation
in the caller snapshot, not durable execution authorization. Future dispatch must
establish fresh prerequisites at its defined boundary. There is no allowance
reservation, provider-spanning transaction or atomic remote-dispatch guarantee;
final atomic financial enforcement remains separate. Employee inputs remain
unverified, and `PROCESSABLE` never means paid.

Provider calls, evaluation creation/completion, retry orchestration, lifecycle and
counter mutation, question/context issuance, outcome application, inability-report
execution, final processing/financial consumption, J3/J4 and API/UI remain deferred.
No schema, dependency or configuration change was introduced. GitHub Actions and
`.gitattributes` remain deferred.

**Accepted verification.** Using Python 3.12.14 and locked offline uv, the final
Slice 1 partial-field correction passed 418 new/directly affected tests and
repository-wide Ruff lint/format across 56 eligible files, reusing unaffected
accepted verification. The final Slice 2 correction passed 206 focused tests and
repository-wide Ruff checks across 60 files. Slice 3 passed 185 new/directly
affected tests and repository-wide Ruff checks across 61 files. Git whitespace
checks passed at each accepted implementation checkpoint. These overlapping
focused counts are not a combined full-suite total.

These accepted results were reused for this README-only step; no pytest, Ruff or
archive hashing was rerun. No full pytest suite was rerun for Milestone 13; the last
accepted full regression remains the pre-Milestone-12 result of 3,245 tests plus
7 historical subtests. This documentation step changes only README content and
runs Git whitespace checks; it does not perform formal milestone closure.

### Milestone 14 — Admission-Bound J1/J2 Execution Persistence and Provenance

Implementation Slices 1–3 are independently approved and committed through
`8fe35beba8b3a12394019c6f7fdc86e55e86c1ed`, including the Slice 3 response-numeric
validation correction. This section documents implemented behavior under the
approved Phase A design, F1–F4 normative addendum and final F1-A/F4-A clarifications.
Slice 4 documentation and integration compatibility await independent review;
formal milestone closure remains separately authorized. Earlier checkpoints retain
their historical meaning: evaluation creation/completion is now integrated only
within the execution-persistence boundary described here.

**Schema upgrade and legacy compatibility.** New empty databases initialize at
schema v2. `initialize_database(path)` validates recognized existing v1 or complete
v2 databases and leaves them intact; it does not implicitly migrate v1. Explicit
`expense_approval.database.upgrade_database(path)` requires an existing database,
owns its connection and short `BEGIN IMMEDIATE`, recognizes frozen repository v1
DDL, checks foreign keys, installs the additive v2 objects and commits atomically.
A repeated upgrade of a recognized complete v2 database is a validated no-op.
Unknown versions, unversioned/nonconforming databases and partial schemas are
rejected without rebuilding or repair. Upgrade failure rolls back the additions
and version change. Existing rows and payload text are preserved.

Schema v2 retains `evaluations` and adds immutable `STRICT` tables
`semantic_execution_admissions` and `semantic_execution_captures`, with owner,
accepted-revision and witness associations. Update, delete and replacement guards
protect provenance; admitted evaluation creation metadata is frozen even while
unfinished. Upgrade never backfills execution provenance into existing attempts.
Legacy evaluation creation/completion remains supported on recognized v1/v2;
legacy storage alone does not establish execution authority. New admission and
guarded capture require supported v2 with foreign keys enabled.

**Public interfaces.** The following functions and immutable result contracts are
in `expense_approval.semantic_execution`:

```python
admit_semantic_execution(
    connection, *, evaluation_id, evaluation_run_id, target, question_kind,
    settings, admitted_at, retry_evaluation_id=None,
) -> ExecutionAdmissionResult

capture_semantic_completion(
    connection, *, evaluation_id, claim_id, completed_at,
    response_json, failure_code,
) -> ExecutionCaptureResult

read_execution_provenance(
    connection, *, evaluation_id,
) -> ExecutionProvenanceLookup
```

Admission accepts an exact `EvidenceAnchor`, J1/J2 kind, effective `Settings`,
trusted aware timestamp and optional named retry selector. It accepts no supplied
favorable assessment, request, counters or J1 findings. Completion accepts exactly
one strict JSON-object response or approved sanitized failure code, and no
replacement settings. Provenance reading requires an explicit caller-owned
consistent transaction; a deferred read transaction suffices. All three require
standard `str` text decoding and preserve connection settings.

**Transaction ownership and provisional results.** Use `connect_database(path)`
and caller-owned `write_transaction(connection)` / `BEGIN IMMEDIATE` for each
short admission or completion transaction. The active-transaction check cannot
prove how the caller began it; the write convention remains mandatory. End the
admission transaction before any future provider work. Completion has its own
short transaction. No provider-spanning transaction or allowance reservation is
introduced. Local savepoints isolate evaluation/provenance failures and preserve
earlier caller work where SQLite permits. Outer rollback or commit failure
invalidates provisional results; original failures propagate without cleanup
against an already-aborted transaction.

**Admission, thresholds and witnesses.** Each genuinely new attempt independently
runs Milestone 13 prerequisite assessment in the same write transaction, retaining
its findings, exception precedence and provenance distinctions. It renews local
eligibility even when the anchor is unchanged. Only an eligible assessment can
reach execution admission. The exact assessed request, complete eligible findings,
deterministic projections and effective confidence/margin thresholds are bound
atomically to the evaluation and immutable admission document. Persisted thresholds
use exact rational components; money uses exact text. Credentials and the full
`Settings` object are never persisted. `admitted_at` is normalized to UTC
microseconds and maps to `evaluations.started_at`; it records admission, not remote
dispatch.

J2 additionally requires the exact Milestone 12/13 selected J1 to have supported
execution admission and successfully interpreted, non-stale guarded capture.
Legacy J1 results remain descriptively resolvable but cannot satisfy this gate.
There is no search for a more favorable result. Historical capture is corroborated
under its original revision and thresholds; Milestone 13's J1 reassessment uses
the new command's effective thresholds. Original and current thresholds need not
match, and reassessment never overwrites the historical capture.

Named retries inspect the exact supplied failed witness and renew all new-attempt
prerequisites, including required failure-transition linkage. A supported legacy
technical-failure witness may support a new retry assessment without acquiring
retrospective execution provenance. Admission cannot precede required selected-J1
or named-retry completion; equality is permitted. No retry selection, pending
attempt suppression, supersession or orchestration is added.

| Admission result | Retained meaning |
| --- | --- |
| `ADMITTED` | Immutable admission and original assessment; `replayed` identifies historical replay |
| `BLOCKED` / `PREREQUISITES_NOT_MET` | Original controlled Milestone 13 assessment; no evaluation or provenance writes |
| `BLOCKED` / `J1_EXECUTION_PROVENANCE_UNPROVEN` | Eligible Milestone 13 findings retained; selected J1 lacks required supported successful capture |
| `BLOCKED` / `J1_EXECUTION_PROVENANCE_UNSUPPORTED` | Eligible Milestone 13 findings retained; required selected-J1 provenance is unsupported |

Admission-layer blockers do not rewrite eligible Milestone 13 findings. Blocked
calls create no durable denial or reserved evaluation ID; a later call can produce
a different assessment. `evaluation_id` is the operation identity; run ID is
correlation metadata. A new ID equal to its named retry witness is invalid.

**Guarded completion and interpretation.** Completion corroborates the admission,
immutable evaluation associations and exact admitted request before writing. It
atomically completes the unfinished evaluation and inserts capture provenance in
one savepoint. `ExecutionCaptureResult` retains the original admission, immutable
capture and `replayed` marker. A capture records the current accepted anchor
observed in that completion transaction. Matching admitted coordinates produce
`NULL` disposition; changed evidence, status or state produces `STALE`. Both retain
the exact response or failure. Captures never assign `APPLIED` or `DIAGNOSTIC`.
Completion does not renew allowance/current prerequisites or reselect J1. Claim,
revision, event, context, question, counter and financial state are preserved.

Response interpretation uses the admitted request and persisted exact thresholds.
The supported revision is `j1-j2-choice-v1`. Captures record either `INTERPRETED`
with the full exact distribution, confidence, margin, thresholds and reliability
findings, including unreliable results, or `INTERPRETATION_ERROR` with the exact
controlled kind/reason. Opaque response validation preserves numeric tokens and
exact text without Python integer-conversion digit limits; oversized semantic
numbers retain the interpreter's controlled representation classification.
Typed provenance-document validation remains separate and strict. Historical
validation recomputes revision-specific findings under the original thresholds.
Unsupported response content can be a supported historical error classification;
an unknown interpretation revision is unsupported provenance.

The failure channel allows only `TIMEOUT`, `CONNECTION_ERROR`, `PROVIDER_ERROR`,
`INVALID_RESPONSE` or `REMOTE_OUTCOME_UNKNOWN`; it carries no semantic interpretation.
A future trusted adapter must sanitize invalid transport material into an approved
failure code. Invalid completion arguments produce no writes. A completion instant
earlier than admission is invalid even for stale claims; equality is allowed.
Persisted completion/witness chronology contradictions are malformed and precede
unsupported metadata. Timestamps do not prove remote chronology or compare with
today's wall clock.

**Replay, conflicts and historical reading.** Admission replay compares original
target, kind, run ID, normalized admission instant, effective thresholds and named
retry selector; credentials are excluded. Completion replay compares evaluation/
claim identity, normalized completion instant and exact response text or failure
code. Supported exact replay returns corroborated historical records before
current-state checks, without a new assessment or capture. Equivalent timezone
instants compare equal; differently formatted response text remains different.
Conflicting reuse raises `ExecutionAdmissionConflict` or `ExecutionCaptureConflict`.
Existing evaluations without admission provenance cannot be promoted, even when
unfinished or apparently identical. Missing requested evaluations raise
`LookupError`; prerequisite anchor/integrity exceptions retain their own contracts.

`read_execution_provenance()` corroborates immutable rows, versioned documents,
requests, assessments, receipts/context/consumption, witnesses and recorded capture
observations. It never reruns current eligibility or current J1 selection to
manufacture past authority. Interpretation is validated under the saved revision
and thresholds; disposition is validated against the saved observation, not the
claim's current state.

| Reader status | Meaning |
| --- | --- |
| `ABSENT` | Existing legacy evaluation without execution provenance |
| `ADMITTED_ONLY` | Supported admission and unfinished evaluation |
| `COMPLETED_UNATTESTED` | Defensive classification for completion without capture; damage, unsupported mutation or producer defect, not a supported lifecycle path |
| `CAPTURED` | Supported corroborated admission and guarded capture |
| `UNSUPPORTED` | Required format/version or interpretation revision is unsupported |

Recognized contradictions and missing required linked records raise
`MalformedExecutionProvenance` before unsupported classification where independently
detectable. Write/replay operations reject required unsupported provenance with
`UnsupportedExecutionProvenance`. Unexpected SQLite, resource, definition and
internal errors retain their identity. Provenance documents have explicit v1
allowlists, exact types and duplicate-free JSON; local value construction or
self-consistent JSON does not authenticate database origin.

Public `complete_evaluation()` raises `ExecutionCompletionRequired` for an
execution-admitted evaluation before legacy completion replay/mutation, including
with opaque admission metadata. Guarded capture shares only private persistence
logic with legacy completion; no public bypass is exposed. Neither completion API
can retrospectively certify completed-unattested history. Missing required v2
schema objects fail closed rather than implying legacy status.

**Trust boundaries and preserved deferrals.** A committed admission records a
trusted service's independent prerequisite assessment and exact request binding;
a committed capture records its guarded completion input and interpretation.
Neither proves actual dispatch, provider authenticity, exact wire bytes or
exactly-once remote execution. Replay grants no new dispatch permission. A future
trusted runtime must establish fresh dispatch prerequisites and connect observed
completion to the admitted request. Current outcome applicability and final
financial enforcement remain separate responsibilities.

Provider integration, dispatch authorization/orchestration, outcome application,
question/context issuance, retry orchestration/recovery, inability-report execution,
final processing/consumption, J3/J4 runtime integration and API/UI remain deferred.
Employee inputs are unverified;
Python retains deterministic/exact-money enforcement, and `PROCESSABLE` means
eligible for processing, never paid.

**Focused integration compatibility.** Accepted schema, provenance, admission,
capture, replay, concurrency, rollback, stale-completion and legacy-completion
coverage is reused. Slice 4 adds one concrete integration test: a pre-existing
admitted v1 claim and legacy J1 survive explicit upgrade without promotion, then
production J1/J2 admission/capture commit across reopened connections and replay
with exact selected-J1 provenance while preserving claim history. That new test
passed using Python 3.12.14 and locked offline uv. Repository-wide Ruff lint/format
and Git whitespace checks apply to the test/documentation addition. Overlapping
accepted test counts are not combined. No full pytest suite or archive hashing
is part of this slice; this is not formal milestone closure.

### Milestone 15 — Guarded J1 Outcome Application and Correction-Context Issuance

Slices 1–3 are independently approved and committed through
`4548836134242e06d91a2413206992e70d447a77`. This section documents the approved
Phase A design, six-finding addendum and final C1/C2 clarifications. Slice 4
documentation awaits independent review; formal milestone closure remains
separately authorized. Earlier milestone sections retain their checkpoint meaning.

**Application authority and interfaces.** `expense_approval.j1_application` exposes
`apply_j1_outcome(connection, *, operation_id, evaluation_id, target, settings,
occurred_at)` and `read_j1_application(connection, *, operation_id)`, with immutable
records/results and closed receipt encode/decode helpers. Application independently
corroborates supported admission/capture, source and current anchors, accepted
evidence, context, identity and authoritative counters. It uses application-specific
assessment, not renewed M13 execution eligibility, and invokes existing
`recommend_j1()` for semantic routing. Semantic effects require effective thresholds
equal to those saved at admission; supported technical referral does not.

**Candidate arbitration.** At the exact claim/revision/evidence/status/state anchor,
rank all J1 attempts by normalized `started_at` descending, then evaluation ID
ascending. Completion time does not rank attempts. Pending, failed, legacy and
unsupported attempts remain candidates: a newer unusable attempt blocks favorable
fallback. An unchanged handoff does not freeze selection against later admissions.

| Application outcome | Meaning |
| --- | --- |
| `APPLIED` | Guarded correction, referral or semantic restriction transition |
| `HANDOFF` | Recorded matching-category continuation; fresh J2 assessment/admission still required |
| `STALE` | Current anchor changed; audit only |
| `SUPERSEDED` | Another same-anchor attempt was selected; audit only |
| `BLOCKED` | Required application authority unavailable or unsatisfied; audit only |
| `ALREADY_RECORDED` | Links the unique accepted application for this evaluation; no repeated effect |

**Corrections, counters and retirement.** J1 item/category/component requests issue
authoritative `OPEN_EMPLOYEE_ACTION` contexts and specific obligations consumed by
production revision admission. Issuance creates no semantic question or J4 work.
Only deterministic acceptance of a response increments its designated counter;
invalid submissions preserve opportunities. Application preserves all four counters,
accepted revision, evidence, identity, amounts and original submission metadata.
State-changing effects advance state exactly once and preserve predecessor history.
Reliable `OTHER` records `POLICY_RESTRICTION / J1_OTHER`, clears the question pointer
and retires prior context authority through the receipt and new state version.
It emits no successor context or revision-allowance `TERMINAL_RESTRICTION`; prior
context, consumption and semantic-decision references remain historical.

**Financial observations and ordering.** `SUPPORTED` retains an exact
`WITHIN_ALLOWANCE`, `EXCEEDS_ALLOWANCE` or `UNCAPPED` assessment. Required
`UNSUPPORTED` evidence blocks; an earlier terminated stage retains `NOT_ASSESSED`.
Known malformed/contradictory facts raise the applicable integrity exception before
unsupported classification where independently detectable; unexpected failures
propagate. The narrow adapter validates potentially relevant consumption dates
before period filtering and contributing monetary projections independently;
uncapped assessment reads no consumption. A supported post-capture deficit does
not replace any of the seven approved J1 branches: uncertain-item correction,
category correction, reliable insufficient/mixed-item correction, exhausted-counter
referral, reliable `OTHER` restriction, technical referral or matching handoff.
Each consumes/reserves zero; later revision/J2 admission renews its own finances.

**Technical referral and recovery.** Supported recorded failures and controlled
interpretation errors issue `NO_EMPLOYEE_ACTION / TECHNICAL_FAILURE` contexts linked
to the exact failed evaluation, preserving the prior semantic-decision reference.
A successful matching named J1 retry can retain `HUMAN_REVIEW`, advance state once
and establish `AWAITING_EVALUATION / REVISION_ADMITTED_PENDING_EVALUATION`. Matching
handoffs from initial or already-awaiting states leave state/context unchanged.
Recovery creates no revision receipt, accepting event, response consumption,
obligation or question. The shared C2 guard requires a unique corroborated recovery receipt,
exact predecessor/context/source associations and successful named-retry provenance.
Its receipt core is nonrecursive; historical source dependencies strictly decrease
in state. Missing/unsupported origin cannot grant eligibility; known contradictory
or wrong-owner linkage raises. Direct context, M13 prerequisite and M14 provenance
readers reach this guard. Genuine revision-admitted context origins remain valid.

**Atomic persistence, history and handoffs.** Both database interfaces require
recognized schema v2, enforced foreign keys and standard text decoding. Writes
require a caller-owned short `BEGIN IMMEDIATE`; historical reading requires an
explicit consistent transaction (a deferred read transaction suffices).
A savepoint joins the guarded claim update, optional context event and immutable
`J1_OUTCOME_APPLICATION_RECORDED` receipt. Complete inventory checks enforce one
accepted application per evaluation and reject duplicate transitions; this is
serialized service enforcement, not a new SQL uniqueness constraint. Results are
provisional until outer commit; rollback/commit failure invalidates them.

Exact replay compares source, evaluation, effective thresholds and normalized aware
timestamp under the operation ID, excluding credentials, before current-state
checks. Conflicting reuse raises; reconsideration requires a new operation ID,
including for historical Slice 2 blocked receipts. Later attempts or revisions do
not rewrite committed history. `recorded_handoff_anchor` belongs only to historical
`HANDOFF` records; `next_step_anchor` appears only on a newly recorded handoff and is
absent on replay/history reads and duplicate outcomes. It asserts an anchor for
fresh J2 prerequisites, never J2 eligibility, dispatch or durable permission.

**Coverage and preserved boundaries.** Existing production coverage includes
correction issuance → revision acceptance → fresh J1, and committed/reopened
failure → referral → named retry → recovery → context/history reads → fresh M13
J2 assessment → M14 admission, with genuine revision-receipt replay. It also covers
C1/C2 negative cases, multiple recoveries, stale/competing attempts, serialization,
savepoint rollback, transaction abort and outer commit failure. The accepted Slice 3
checkpoint passed 304 focused tests and repository-wide Ruff lint/format across
82 files. Slice 4 reuses that evidence without rerunning pytest/Ruff or combining
overlapping checkpoints; no additional integration test is needed.

Trusted local persistence proves neither provider authenticity, actual dispatch,
wire bytes nor exactly-once remote execution. Employee statements remain unverified.
Provider integration, dispatch/automatic-retry orchestration, J2 outcome application,
semantic-purpose question issuance, inability-report execution, final financial
processing/consumption, J3/J4 runtime and API/UI remain deferred. `PROCESSABLE`
continues to mean eligible for processing, never paid. This slice changes only
README content and runs Git whitespace checks; archive hashing remains reserved
for separately authorized formal closure.

### Milestone 16 — Guarded J2 Outcome Application and Semantic Clarification Loop

Production Slices 1–2 are independently approved and committed through
`6a8566c975e3a3ce07012afdc56e29c4fd98a4f6`. This section documents the implemented
Phase A design, C1–C5 policies, binding clarifications and F1–F4 addendum. Slice 3
documentation awaits independent review; formal milestone closure remains separate.
Earlier milestone deferrals retain their historical checkpoint meaning; J2 outcome
application, purpose-question issuance and named J2 recovery are now implemented.

**Interfaces and application authority.** `expense_approval.j2_application` exposes
`apply_j2_outcome(connection, *, operation_id, evaluation_id, target, settings,
occurred_at)` and `read_j2_application(connection, *, operation_id)`, with immutable
commands, assessments, records/results and closed `encode_j2_application()` /
`decode_j2_application()` helpers. The receipt format is `j2-application-receipt`
v1. Constructors and strict decoding reject impossible outcome/field combinations;
decoding alone establishes no database authority. `APPLIED` and `HANDOFF` are
accepted applications. `STALE`, `SUPERSEDED`, `BLOCKED` and `ALREADY_RECORDED` are
audit-only: unchanged state/context, no new artifacts or fresh handoff information.

Application corroborates original supported J2 admission and non-stale guarded
capture, accepted evidence/admission, original-submission-based validity, current
exact anchor, identity ownership, authoritative counters and context. Ordinary
application requires initial pre-context or proven awaiting authority; an open
employee obligation blocks it. A technical-only context requires an independently
admitted named J2 retry with its exact failed witness and predecessor corroborated.
Application assessment is distinct from renewed M13 execution eligibility.

**Exact-anchor arbitration and selected J1.** Enumerate all J2 attempts at
`(claim_id, revision_id, evidence_version, expected_status, expected_state_version)`.
Rank normalized UTC `started_at` descending, then exact evaluation ID ascending.
Completion, favorability and retry ancestry give no priority. Pending, failed,
legacy, unsupported and unusable candidates remain: select first, then assess;
never fall back to a favorable older attempt. A nonselected request is `SUPERSEDED`.
A selected unusable attempt is `BLOCKED`; a changed current anchor is `STALE`.

M14 provenance must corroborate J2's originally selected J1 admission/capture and
saved applicability interval; no J1 application receipt is required. Semantic
application additionally requires effective thresholds equal to J2 admission's,
renews M12 J1 resolution under those thresholds and requires the original J1 ID
still selected and satisfying the J2 prerequisite. Never substitute a newer
favorable J1. The original J1 capture's thresholds need not equal J2's. Technical
referral requires saved J1 provenance but skips renewed current J1 eligibility and
semantic-threshold equality. Existing `recommend_j2()` supplies semantic routing
using actual counters. Unknown required provenance/interpretation revisions block;
known contradictions raise before unsupported returns where independently detectable.
Unexpected dependency failures propagate instead of becoming technical referrals.

**J2 financial observations and ordering.** Every newly accepted semantic or
technical application, including recovery, requires a supported current financial
observation. Exact `WITHIN_ALLOWANCE`, `UNCAPPED` and `EXCEEDS_ALLOWANCE` observations
retain their corresponding semantic/technical route: a supported post-capture
deficit does not replace clarification, restriction, referral or handoff. No branch
consumes or reserves allowance. Required unsupported finance blocks without
fabricated totals; malformed/contradictory evidence raises. Earlier termination
retains `NOT_ASSESSED`; uncapped application reads no consumption. Revision/retry
admission continues to renew finances independently and can block or restrict.

**Deterministic questions and response accounting.** Catalog revision
`j2-purpose-clarification-v1` selects these exact texts directly by accepted category:

| Category | Question |
| --- | --- |
| `WELLNESS` | Please explain how this purchase supports your personal fitness or wellbeing. |
| `SMARTPHONE` | Please explain who will use this smartphone handset and its intended use. |
| `BROADBAND` | Please explain what internet service this charge covers and where it is used. |
| `MOBILE_BILL` | Please explain what cellular service this charge covers and whether the claimed charge includes any separately charged extras. |
| `BUSINESS_HOTEL` | Please explain the business purpose of your overnight stay and why the stay was necessary. |
| `BUSINESS_TRANSPORT` | Please explain the business purpose of your journey and why the travel was necessary. |

Clarification atomically issues distinct question, obligation and context identities
bound to exact accepted evidence, category, item/justification snapshot, catalog
revision and text. It uses the existing `semantic-question` v1 envelope and
`SEMANTIC_RESPONSE / SEMANTIC_CLARIFICATION` obligation. Issuance counts nothing.
M11 alone accepts and counts a deterministically valid response once, consuming
that exact obligation. Invalid submissions preserve the question/opportunity;
allowance-failed revisions do not count. Ordinary corrections and technical retries
do not consume semantic responses or reset any counter. An accepted unresolved
response below the limit issues new question/obligation IDs even for identical text.
Unresolved after two accepted responses refers without a third question; a resolved
second response follows its resolved route. Earlier question/evidence revisions and
consumption remain historical, with ordinary edit/supersession protections intact.

**Lifecycle effects and named recovery.** The following routes apply after their
required authority and financial gates:

| Selected supported outcome | Claim/context effect |
| --- | --- |
| `UNCLEAR` or unreliable, responses <2 | `NEED_INFO / SEMANTIC_CLARIFICATION`; new `OPEN_EMPLOYEE_ACTION`, question and obligation |
| Unresolved, responses =2 | `HUMAN_REVIEW / J2_SEMANTIC_LIMIT_REACHED`; new `NO_EMPLOYEE_ACTION`, no question |
| Reliable `INCONSISTENT` | `HUMAN_REVIEW / J2_INCONSISTENT`; new `NO_EMPLOYEE_ACTION` |
| Reliable `UNRELATED` | `POLICY_RESTRICTION / J2_UNRELATED`; clear question, retire prior context, no successor |
| Supported technical failure | `HUMAN_REVIEW / TECHNICAL_FAILURE`; new `NO_EMPLOYEE_ACTION` linked to the exact failed J2 |
| Normal reliable `SUPPORTED` | Receipt-only `HANDOFF`; preserve exact initial/awaiting state, reason and context, including existing consumption |
| Reliable `SUPPORTED` named retry from technical context | `HANDOFF`; retain `HUMAN_REVIEW`, advance state once, establish `AWAITING_EVALUATION / REVISION_ADMITTED_PENDING_EVALUATION` with exact technical predecessor |

Other successful named retries take their corresponding semantic rows; another
supported failure produces another exact technical referral. Supported recorded
failure codes and controlled interpretation errors qualify. Every state-changing
application advances state exactly once; all preserve accepted revision, evidence,
identity, money, original submission and all four counters. SUPPORTED recovery
invents no revision acceptance, admission receipt, response consumption, obligation
or question. Semantic context issuance references its own semantic decision;
technical referral preserves the prior one. Semantic restriction uses receipt-based
retirement, never revision-allowance `TERMINAL_RESTRICTION`.

**Mandatory origin and historical dependencies.** Independent J2 evaluation links,
receipt claims to context/question/obligation identities, catalog metadata and
carried/consumed lineage require J2 origin proof. Fresh M11 semantic acceptance and
new J2 application require proven semantic lineage even if recognition metadata is
removed. Missing/unsupported required issuers cannot fall back to generic legacy
authority; known wrong-owner links, mismatched artifacts or duplicate issuers raise.
Generic legacy history remains descriptive without granting fresh M16 authority.

Origin proof corroborates the unique accepted issuer, exact emitted artifacts,
predecessor and original M14 source through nonrecursive receipt-core checks.
One task-local boundary spans J1/J2 origin adapters and nested provenance readers:
recursive context/execution dependencies must remain strictly before the emitted
state. Flat subject comparisons do not recursively validate that subject.
Same-context reentry, same-state/forward dependencies and mixed cycles fail;
frames clean up on exceptions. Existing J1 recovery remains supported. These
proofs establish historical legitimacy only, with no current candidate reselection,
current financial assessment or execution/final-processing authority.

**Persistence, uniqueness and durable replay.** Schema v2 and existing wire
envelopes remain unchanged. Interfaces require enforced foreign keys and standard
text decoding; writes use a caller-owned short `BEGIN IMMEDIATE`, reads an explicit
consistent transaction. An active-transaction check cannot prove its start mode.
A savepoint joins question insertion, guarded claim update, optional context and
immutable `J2_OUTCOME_APPLICATION_RECORDED` receipt (event ID = operation ID).
Results remain provisional until outer commit; rollback/commit failure invalidates
them. Serialized inventory checks enforce one accepted application per evaluation
across operation IDs, including state-preserving handoffs, and reject duplicate
acceptance/issuance without a new SQL uniqueness constraint.

Exact normalized operation replay corroborates history before current-state checks;
command identity includes thresholds/time and excludes credentials. Conflicting
reuse raises; a new operation for an already accepted evaluation returns
`ALREADY_RECORDED` with its exact canonical link and no repeated effects. Blocked
receipts remain blocked on replay; reconsideration needs a new operation ID.
An unchanged handoff does not close its anchor against later evaluations.
Historical readers corroborate saved candidate identities, creation facts and
already-observed completions, allowing saved pending attempts to finish later.
Inventory completeness is a serialized trusted-service observation; schema v2
does not reconstruct insertion order from supplied timestamps, UUIDs or rowids.
Later/backdated admissions neither rewrite receipts nor cause historical reselection.

**Handoff currency and preserved deferrals.** `recorded_handoff_anchor` belongs
only to `HANDOFF`; `next_step_anchor` appears only on its fresh return, never on
replay/history or duplicate outcomes. Neither establishes current currency: a later
blocking J2 at unchanged coordinates can invalidate present applicability while
the earlier receipt remains historically valid. Final processing remains deferred;
its required independent checks include current candidate authority, selected J1,
effective thresholds and finances, including any recovery bridge. Permitted edits
or cancellation change coordinates; fresh execution always requires new M13/M14
admission. M16 supplies no final assessor/executor, `PROCESSABLE`, reservation,
consumption, dispatch or renewed execution authority.

Existing production integration coverage spans clarification → M11 response
acceptance → fresh J2 → routing, second-response resolution/exhaustion, repeated
technical failures, named recovery, mixed J1/J2 ancestry and committed/reopened
history. Adversarial checks cover origin loss/collisions, dependency bounds,
uniqueness, serialization, stale selection, handoff currency and transaction failure.
Slice 3 found no concrete remaining integration gap and adds no redundant test.
Accepted Slice 1/2 pytest and Ruff checkpoints are reused without reruns or adding
overlapping totals; this README-only slice runs Git whitespace checks.

Provider integration, dispatch/automatic orchestration, automatic retry/recovery,
final financial processing/consumption, J3/J4 runtime, employee inability-report
execution, Benefits Team workflow and API/UI remain deferred. Trusted local
persistence does not prove provider authenticity, actual remote dispatch, wire
bytes or exactly-once remote execution; employee statements remain unverified.
`PROCESSABLE` still means eligible for processing, never paid.

### Milestone 17 — Guarded Final Processing and Serialized Allowance Enforcement

The local final-processing service now takes an explicitly supplied, accepted J2
`SUPPORTED` handoff through renewed authority and atomic final financial checks.
It supports normal handoffs and named-retry recovery bridges. This checkpoint
supersedes earlier deferrals of final financial processing and consumption;
provider dispatch and application orchestration remain deferred.

**Public interface.** `expense_approval.final_processing` exposes:

```python
finalize_claim(connection, *, operation_id, handoff_operation_id,
               target, settings, occurred_at)
read_final_processing(connection, *, operation_id)
encode_final_processing(record)
decode_final_processing(text)
```

Commands, records, observations and results are frozen values. Operation and
handoff operation IDs are canonical UUID4 strings; `target` is an `EvidenceAnchor`.
Command identity includes effective thresholds and UTC-normalized time, excluding
credentials. Strict decoding enforces the closed `final-processing-receipt` v1
contract; each immutable `FINAL_PROCESSING_RECORDED` event uses its operation ID.

**Current authority.** Historical handoff proof establishes original J2 admission,
guarded capture, selected-J1 provenance and source/result associations. Fresh
processing then checks current coordinates and eligible lifecycle, accepted
evidence/admission, exact context and semantic lineage, and absence of outstanding
employee action. Current J2 source arbitration follows UTC start descending, then
exact evaluation ID ascending, including pending, failed, legacy and unsupported
attempts. Selection precedes favorability; no favorable fallback is permitted.
Effective thresholds must equal the original J2 admission, and renewed J1 at the
current target must still select that exact saved J1 and satisfy its prerequisite.
No J1-application receipt gate or substitute favorable J1 is introduced.

Recovery additionally proves the exact named failed witness, technical predecessor,
state-only advancement and emitted awaiting context, preserving evidence and all
four counters. Source arbitration is renewed at the technical anchor; the resulting
anchor's population is inspected separately. Affirmative absence permits further
assessment. Any proven resulting-anchor J2 member displaces the bridge, regardless
of favorability or available ranking (`RESULT_ANCHOR_ATTEMPT_PRESENT`); unproven
absence blocks with `CANDIDATE_ARBITRATION_UNSUPPORTED`. Known contradictions take
precedence within each reached stage. No cross-anchor ranking occurs. A fresh
normal successor requires a new explicit command identifying its own handoff;
ancestral recovery proofs remain historical, without renewed ancestral selection.

**Final outcomes and lifecycle.** Duplicate rechecking precedes current allowance
assessment, using integer-paise arithmetic and invoice-date periods. Uncapped
policies do not read consumed balances.

| Outcome | Effect |
| --- | --- |
| `PROCESSABLE / FINAL_CHECKS_PASSED` | Full accepted request contributes once to derived consumption. |
| `POLICY_RESTRICTION / FINAL_ALLOWANCE_EXCEEDED` | Final deficit restriction; exact financial observation, no partial reduction or consumption. |
| `STALE`, `SUPERSEDED`, `BLOCKED` | Immutable audit only; preserve claim/context and leave unreached stages unassessed. |

The defensive `FINAL_DUPLICATE_CONFLICT` receipt contract remains, but the existing
identity index prevents coherent competing ownership at finalization. Contradictory
persisted ownership raises integrity failure; the index is not weakened. Unsupported
required authority/finances cannot authorize processing; malformed facts raise,
and unexpected dependency/database failures propagate.

Both terminal outcomes advance state once, clear the question pointer and retire
the exact prior context without a successor, question, obligation or response
consumption. Accepted evidence, identity, money, original submission and counters
are preserved. Final restriction does not use revision-specific
`TERMINAL_RESTRICTION`. Existing lifecycle/index rules retain a processable line's
exclusion, release a restricted line for a new claim, and reject terminal edits or
cancellation. `PROCESSABLE` means eligible for processing, never paid.

**Serialization and idempotency.** `finalize_claim()` owns `BEGIN IMMEDIATE` through
commit on the repository's explicit-transaction SQLite connection. It requires
schema v2, foreign keys enabled, standard `str` decoding and no active transaction
or savepoint. All authorizing reads, guarded transition, retirement representation
and receipt insertion share that transaction. No committed result escapes before
successful commit; body/commit failures roll back. Same-claim writers converge on
one canonical terminal receipt across handoffs and operation IDs; different claims
sharing allowance see committed consumption serially. Busy/lock errors propagate
without automatic retry. Consumption remains derived from `PROCESSABLE` claims;
no ledger, debit, reservation or schema migration is added.

Exact normalized replay returns `EXACT_REPLAY`; conflicting operation reuse raises
`FinalProcessingConflict`. New operations against either supported M17 terminal
outcome return `CANONICAL_RETURN` without writing or reserving the new operation ID.
Caller claim/revision identity and requested historical handoff ownership/integrity
remain mandatory; renewed eligibility is bypassed. A coherent existing
`PROCESSABLE` result lacking supported M17 provenance may return
`EXISTING_PROCESSABLE` with `UNPROVEN` or `UNSUPPORTED` provenance, no final record
or fabricated canonical ID, and no financial reassessment. Missing receipts do not
prove pre-M17 origin. Recognizable contradictions raise; insufficient minimum
proof or unsupported required replay history raises unsupported history. Legacy
processable amounts continue counting. Historical `RECOVERY_NOT_ENABLED` receipts
remain immutable and replayable; reconsideration requires a new operation ID.

**History, coverage and limits.** `read_final_processing()` requires a caller-owned
consistent snapshot. It corroborates saved facts and terminal projections without
renewing selection or recomputing historical balances. Later admissions and
completed pending attempts do not rewrite saved inventories. Completeness and
original aggregate balances remain serialized trusted-service observations;
schema v2 has no independent insertion/mutation log proving them retrospectively.
Narrow terminal-context adapters preserve earlier J1/J2/context history and the
nonrecursive, decreasing-state dependency boundary.

Existing production-path coverage spans clarification/accepted response through
finalization, named recovery, mixed J1/J2 origins, successor handoffs, commit/reopen,
replay/canonical ownership, terminal protection, allowance competition and rollback.
Slice 3's focused assessment found no consequential uncovered integration behavior;
no additional tests or implementation changes were needed. Accepted verification
is reused: 148 distinct final-processing cases, 143 shared J2 cases and unaffected
earlier regressions, plus repository-wide Ruff lint/format. Earlier overlapping
checkpoints are not additive; no full-suite claim is made. This README-only slice
runs whitespace and review-patch checks without pytest/Ruff reruns.

Provider integration/dispatch, automatic orchestration/retry/recovery, J3/J4 runtime,
employee inability reporting, Benefits Team workflow, FastAPI/UI and unrelated
infrastructure remain deferred. J3/J4 are separate diagnostic V1 obligations,
not financial finalization gates. Trusted local persistence proves neither provider
authenticity, actual remote dispatch nor exactly-once remote execution. Employee
statements remain unverified.

### Milestone 18 — Semantic provider integration and remote execution

`semantic_provider.JevProvider` uses the pinned `typesafe-sdk==0.7.5` with
`typesafe/jev-1.14-20261014` and OpenRouter's `https://openrouter.ai/api` root.
The SDK appends `/v1/systemone`. Credentials come explicitly from
`Settings.openrouter_api_key`; `load_settings(os.environ)` reads
`OPENROUTER_API_KEY`. A `.env` file is not loaded automatically. Missing or invalid
local configuration fails before execution admission. The client uses a 30-second
HTTP timeout, `RetryPolicy(max_retries=0)` and `compression=False`; there is no
model fallback. Do not print keys, raw SDK exceptions or provider error bodies.

**One explicit attempt.** `semantic_runtime.execute_semantic_attempt()` accepts
`connection`, keyword-only `evaluation_id`, `evaluation_run_id`, `target`,
`question_kind` (`J1` or `J2`), `settings`, `admitted_at`, optional
`retry_evaluation_id`, and an injectable completion `clock` (default `utc_now`).
It forwards the request produced by existing execution admission. Its frozen
`SemanticAttemptResult` contains `admission_result` and optional `capture`.
Capturing a response does not apply an outcome or finalize a claim.

Use a schema-v2 connection from `connect_database()`, with foreign keys enabled
and standard text decoding. The runtime rejects an active transaction/savepoint
or incompatible connection transaction settings without committing or rolling
back caller work. Use the connection exclusively during the call. The runtime:

1. Prepares the provider and validates local configuration.
2. Admits the attempt in a short `write_transaction()` and commits.
3. Invokes the provider once, outside every database transaction, only for a new
   admission.
4. Captures completion in a separate short transaction and commits before returning.

Current evidence or status can change while the provider runs. Existing stale
capture and outcome-application guards preserve newer state. Admission reserves
no allowance and does not establish exactly-once remote execution.

**Response boundaries and failures.** A successful SDK result exposes its original
HTTP text through `response.raw_http_response.text`. The adapter returns that text
unchanged; it does not serialize normalized SDK answers or repeat semantic checks.
Guarded capture uses the existing application interpreter with the admitted
request and thresholds. SDK acceptance is not application semantic acceptance.

| SDK failure | Captured failure code |
| --- | --- |
| `TypeSafeAPITimeoutError` | `TIMEOUT` |
| Other `TypeSafeAPIConnectionError` | `CONNECTION_ERROR` |
| `TypeSafeAPIResponseValidationError` | `INVALID_RESPONSE` |
| Other `TypeSafeAPIError` | `PROVIDER_ERROR` |

An SDK-rejected response has a failure code and no response/interpretation text.
An SDK-accepted response can instead retain its original text and an application
interpretation failure. Neither is a semantic rejection of the expense. Existing
explicit outcome application routes current critical-call failures to technical
`HUMAN_REVIEW`; capture alone leaves the claim unchanged. Authentication failures
require credential correction; rate limits and other provider failures never
trigger automatic retry. Unexpected errors and persistence failures propagate.

**Explicit application, retry and replay.** After inspecting a captured J1 attempt,
the caller may separately apply it:

```python
# attempt is the returned SemanticAttemptResult; settings are the chosen settings.
from uuid import uuid4
from expense_approval.clock import utc_now
from expense_approval.database import write_transaction
from expense_approval.j1_application import apply_j1_outcome

if attempt.capture is not None:
    with write_transaction(connection):
        applied = apply_j1_outcome(
            connection,
            operation_id=str(uuid4()),
            evaluation_id=attempt.capture.evaluation_id,
            target=attempt.admission_result.assessment.target_anchor,
            settings=settings,
            occurred_at=utc_now(),
        )
```

J2 uses the separate `apply_j2_outcome()` interface. A J1 handoff still requires
a new explicit J2 runtime call; a supported J2 handoff still requires explicit
`finalize_claim()`. None of these steps is scheduled by the runtime. Keep each
application operation ID stable if replaying that application command.

An explicit technical retry uses a new evaluation ID and the named failed
`retry_evaluation_id`, current target and fresh admission timestamp. Existing
admission renews prerequisites; retries do not recount employee responses.
Reusing the original execution command, including its stable `admitted_at`, is
historical replay: `admission_result.replayed` is true and no provider call occurs.
The existing capture is returned where available, otherwise `capture` is `None`.
Blocked admission also returns no capture and never dispatches. Even replay
requires valid local provider configuration.

**Interrupted attempts.** A process failure after admission or remote execution
but before durable capture can leave admission-only history. A timeout can mean
remote execution occurred but its response was lost. Replay never redispatches
or reconciles that history. Capture/commit failure propagates without another
remote call; it must not be reported as a controlled provider failure. Automatic
reconciliation, pending-attempt takeover and exactly-once remote guarantees are
not provided.

**Controlled verification.** One integration scenario uses the actual SDK with
controlled transport responses, then the runtime and explicit J1/J2 application,
ending at the J2 handoff. Existing provider tests distinguish SDK rejection from
SDK-accepted text; existing capture and application tests cover interpretation
failures and technical referral. These contracts are reused without new routing
or failure matrices. Offline verification makes no provider calls.

**Single live J1 smoke test — instructions only, not yet run.** This separately
authorized check requires a developer-supplied `OPENROUTER_API_KEY`. Run once in
the locked Python 3.12.14 environment against a fresh scratch database. Do not
substitute a mocked transport, query the model catalogue, retry on failure or
apply an outcome. Use these steps when the live check is requested:

1. Load `settings = load_settings(os.environ)`; stop without a call if the key is
   missing or blank. Initialize `.tmp/milestone18-live-j1.sqlite3` only if that
   path does not already exist; retain it afterwards rather than rerunning.
2. Capture `submitted_at = utc_now()`. In `write_transaction(connection)`, use
   `admit_initial_claim()` with a new UUID4 operation ID and this synthetic input:

   ```python
   {
       "employee_id": "synthetic-m18-smoke",
       "merchant_name": "Synthetic sports shop",
       "invoice_number": "synthetic-j1-001",
       "invoice_date": business_date(lambda: submitted_at).isoformat(),
       "invoice_item_name": "Running shoes",
       "invoice_item_amount": "100.00",
       "reimbursement_category": "WELLNESS",
       "requested_reimbursement": "100.00",
       "employee_justification": "For my daily running",
   }
   ```

3. After committing initial admission, obtain `target` from
   `build_semantic_request(connection, claim_id=initial.claim_id, question_kind="J1").anchor`.
   Call `execute_semantic_attempt()` once with new evaluation/run UUID4 IDs,
   `question_kind="J1"`, the loaded settings and `admitted_at=utc_now()`.
   The existing builder/adapter fixes `typesafe/jev-1.14-20261014`; use the real
   provider without transport replacement. Do not invoke J2 or apply an outcome.
4. Close and reopen the database. In a consistent transaction, call
   `read_execution_provenance()` for that evaluation ID. Require its capture to
   equal the returned capture, with original response text, no failure code and
   recorded interpretation. No particular label, confidence or routing outcome
   is required. This establishes durable response capture from the real call.
5. Record the evaluation ID, safe result and scratch database path. Missing
   credentials mean not run. A controlled failure or exception is reported as
   such, without another call; it does not satisfy the successful-response check.

Use `uv run --python 3.12.14 --locked --offline python -` from the repository root
for the eventual smoke script via standard input. `--offline` prevents dependency
fetching, not the intended inference. Never include credentials or arbitrary
provider details in the verification report.

Automatic claim progression/retry/recovery, interrupted-attempt reconciliation,
J3/J4 runtime, employee inability reporting, Benefits Team workflow, FastAPI/UI
and unrelated infrastructure remain deferred. `PROCESSABLE` still means eligible
for processing, not paid; employee evidence remains unverified.

### Repository inspection and authoritative design

The authoritative working specification is present at
[`JEV_EXPENSE_AUDIT_WORKING_SPEC.md`](../JEV_EXPENSE_AUDIT_WORKING_SPEC.md).
The diagram directory is `flowchart/` (singular): three Mermaid `.txt` sources
and corresponding PNGs. The four experiment areas retain SDK helpers, fictional
fixtures, offline tests, raw results, preregistrations and reports. The archive
manifest tracks 19 immutable artifacts. Reuse these as learning evidence; the
future application should have its own small adapter rather than import runners.

Explicit recent finalized decisions and clearly dated later amendments take
precedence over other agreed specification requirements, provisional proposals,
diagrams and historical experiments, in that order. Milestone 2 Phase B
consolidates the approved decisions into specification sections 1–11 and aligns
all Mermaid sources. The historical specification text is preserved with a
supersession map; it is not a competing implementation contract.

### Finalized decision log (2026-11-03)

These resolutions were explicitly confirmed by the user during Milestone 1.
They document future behavior only; no business logic is implemented here.

1. **J4 Score is informational only.** Its score, distribution and confidence
   may be displayed, but it does not influence claim status, approval, rejection,
   clarification or escalation. There is no J4 routing threshold. Always reassess
   revisions using relevant Python validations and J1/J2 evaluations.
2. **J2 INCONSISTENT is confidence-aware.** Apply configurable minimum confidence
   (default `0.70`) and top-two probability margin (default `0.30`). If both pass,
   route to `HUMAN_REVIEW`. Otherwise route to `NEED_INFO`, with Benefits Team
   escalation to `HUMAN_REVIEW` after two unresolved semantic clarification
   attempts.
3. **Every revision undergoes Python validation again**, including financial and
   duplicate checks. Reevaluate J1 when Invoice Item Name or Reimbursement
   Category changes. Rerun J2 when appropriate, including after justification
   revisions. J4 never replaces or gates these validations and evaluations.

### Milestone 2 Phase B: five finalized decisions (2026-11-03)

This milestone reconciles documentation only. No application logic is implemented.
The following user-approved decisions resolve the five Phase A questions:

1. **Q1 — Mixed mobile bills:** keep the existing form and use J1's existing
   `MIXED_ITEMS` result where applicable to request one eligible cellular component
   and its actual charge. No itemization fields, new classifier, inferred split or
   narrow Noul gate. Complimentary streaming is not independently disqualifying;
   inability to identify the eligible component leads to Benefits Team referral.
   Detection is best-effort from unverified employee-entered information.
2. **Q2 — Editability:** `NEED_INFO` is editable; `HUMAN_REVIEW` permits corrections
   and technical retries. Only these two states can be cancelled.
   `POLICY_RESTRICTION` and `CANCELLED` are terminal and permit new submissions only
   under the usual rules. `PROCESSABLE` cannot be edited, cancelled or reversed.
   Old claims/history remain; a new claim has its own date/duplicate checks.
3. **Q3 — Evidence versions:** evaluate the latest applicable evidence. Reuse J1
   only for unchanged relevant inputs and a valid prior result. J3 receives raw
   evaluated-revision evidence/policy, never other Jev conclusions. J4 receives the
   outstanding question, corresponding earlier evidence, and employee response.
   Preserve every earlier evidence version; "original" does not always mean first
   submission.
4. **Q4 — Validation/persistence:** invalid new fields/amounts/dates return errors
   without creating claims; blocked new duplicates return conflicts without
   creating claims. Structurally valid allowance failures and semantic exclusions
   are saved as `POLICY_RESTRICTION`. Existing editable claims retain their ID and
   last valid evidence on failed corrections; audit attempted values and failures.
   No Jev or consumption/reservation when deterministic validation fails. Corrected
   dates are checked against the original submission date.
5. **Q5 — Category corrections:** allow at most two ordinary category-correction
   attempts after reliable J1 mismatch, then refer if still mismatched. Keep this
   counter separate from the one uncertain-J1 correction opportunity and two J2
   semantic responses. Ordinary corrections and technical retries consume no J2
   semantic attempts.

### Reconciled discrepancy inventory

| Phase A issue | Phase B resolution |
| --- | --- |
| C01: J4 routing and open threshold | Informational only; no threshold; failure records a diagnostic and does not control decisions |
| C02: uncertain INCONSISTENT | Same two configurable checks as SUPPORTED/UNRELATED; full four-label J2 table in specification §6 and Flowchart 1 |
| C03/C07/C16: revision validation, J1 reuse and vague returns | Every revision/retry uses Python PRE; valid unchanged J1 reuse only; named READY and FINAL handoffs |
| C04: allowance-only final check | Serialized atomic duplicate-and-allowance recheck with same-claim idempotency |
| C05/C06: J1 validity, labels and correction loops | Response-validity check precedes reliability; separate label instructions and distinct correction limits |
| C08: terminal/editable states | Explicit Q2 lifecycle table and cancellation restrictions |
| C09/C10: evaluation failures and J3 eligibility | J1/J2 critical failure is distinct from J3 UNAVAILABLE and J4 diagnostic failure; J3 requires successful applicable J1/J2 |
| C11: ambiguous original evidence | Q3 versioned current evidence and question-associated earlier evidence |
| C12: mobile detection | Q1 uses the tested V2 MIXED_ITEMS contract; no new detection mechanism |
| C13/C15: invalid submissions and history | Q4 persistence table; no saved claim for invalid initial dates or blocked new duplicates; failed corrections audited |
| C14: archive and misleading open questions | Current sections consolidate approved amendments; historical text retained with an explicit supersession map |

The actual V2 `MOBILE_BILL` and `MIXED_ITEMS` definitions in
`experiments/category_validation/v2_plan.json` already explicitly cover separately
charged mobile service plus Netflix, complimentary Netflix, and a specifically
claimed cellular line. The older V1 helper lacks `MIXED_ITEMS`; it is historical,
not the application's category contract. No experiment was changed. Historical
experiment routing recommendations remain evidence, not current V1 rules.

The five initial decisions and four independent-review findings now have explicit
resolutions. Manual invoice identity and mixed-item detection remain limited;
model thresholds remain provisional. These limitations do not authorize new
features. Implementation choices and any newly discovered ambiguity must be
reviewed in later milestones.

### Initial Phase B verification record (2026-11-03)

Only this README, the working specification, and the three existing
`flowchart/Flowchart_1.txt`, `Flowchart_2.txt`, `Flowchart_3.txt` sources are changed.
The specification embeds matching copies of those Mermaid sources. Review covers
all J1/J2 branches, separate counters, terminal states, failed corrections,
diagnostic independence, and the sole atomic path to processing. Verification:

- All three embedded blocks exactly match their standalone sources. Node/edge
  structure checks passed (39/55, 33/32 and 29/31 nodes/edges respectively).
- Graph checks confirmed that accepted revisions cannot bypass Python validation,
  new processing cannot bypass the final transaction/rechecks, diagnostic branches
  cannot reach decision routing, and unresolved J2 outcomes cannot process.
- The historical specification body, six detailed policy rows, and Milestone 1
  setup/verification text remain unchanged. All 19 archive hashes match.
- SHA-256 comparison against the inspection baseline found only the five
  authorized files changed; the other 69 tracked files, including experiments,
  configuration, dependencies and PNGs, are unchanged.
- `git diff --check` passed. Existing Mermaid CLI tooling was not found on PATH;
  manual syntax review and structural checks were used without installing tools.
  These checks are not a full Mermaid parser or visual rendering check.

### Flowcharts

The three `flowchart/Flowchart_*.txt` files are the editable Mermaid sources;
matching `.png` files are generated images. After changing a source, render it
with a Mermaid-compatible tool, check labels and arrows for readability, and
replace the corresponding PNG using the same filename. Keep the embedded diagrams
in the working specification aligned with the sources.

### Milestone 1 verification record (2026-11-03)

- Baseline `.venv/Scripts/python.exe -m unittest discover -s experiments -t . -v`:
  25 passed, one temporary-directory permission error in the sandbox.
- `uv sync --python .venv/Scripts/python.exe`: initial sandbox DNS failure accessing
  PyPI; authorized network retry succeeded and generated `uv.lock`.
- `uv sync --locked`: passed without changes; `uv run python --version`: 3.12.14.
- `uv run ruff check .` and `uv run ruff format --check .`: exit 0. There are
  currently no eligible Python files outside experiments, so these are empty-scope
  checks, not claims that historical code conforms. `extend-exclude` preserves
  experiments and recovered source snapshots; `force-exclude` also protects
  explicitly passed paths. Future application files inherit Ruff's selected rules.
- `uv run pytest -q`: 26 passed, 7 subtests passed.
- `uv run python -m unittest discover -s experiments -t . -v`: all 26 passed.
- SHA-256 verification: all 19 manifest artifacts match; all 68 pre-existing
  experiment, flowchart and specification files match the inspection snapshot.
- Git ignore checks cover `.env`, `.env.local`, `.venv`, SQLite files/sidecars,
  bytecode and tool caches; `.env.example` remains eligible for version control.

Sandbox verification used the following process-local paths before the successful
commands above; ordinary local shells normally do not need these overrides:

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD '.uv-cache'
New-Item -ItemType Directory -Force .tmp | Out-Null
$env:TEMP = Join-Path $PWD '.tmp'
$env:TMP = $env:TEMP
```

The system `python` command pointed to an inaccessible Windows Store alias;
`uv run` uses the working interpreter. Git reported dubious repository ownership;
inspection used `git -c safe.directory=D:/ProjectsForBlogLearning/expense-approval-using-jev`
per command, without changing global Git settings. The specification and flowchart
directory were already untracked before this work. No commit or push was made.

Milestone 4 Phase B Slice 5 Step 2 is limited to README reconciliation against the
committed persistence implementation and approved Step 1 verification. Work stops
here for independent review; staging, commits, pushes and Step 3 are not authorized.
Application-wide README cleanup remains deferred until the application milestones
are complete.

### Milestone 19 — Synchronous J1/J2 claim orchestration

`expense_approval.claim_orchestration` provides bounded synchronous progression:

```python
submit_and_progress(connection, *, admission_operation_id, raw_input,
                    submitted_at, plan, settings, clock=utc_now)
progress_claim(connection, *, target, admission_operation_id, plan,
               settings, clock=utc_now, retry=None)
```

`submit_and_progress()` commits initial admission before semantic work. Rejected
admissions return their existing validation, conflict or allowance result without
dispatch. `progress_claim()` takes an exact `EvidenceAnchor` and the committed
initial/revision admission operation ID. Admission, accepted evidence and context
are corroborated before fresh progression; an outstanding employee obligation
stops execution, including when an unrelated accepted edit preserves that question.
Existing revision admission remains responsible for accepting corrections and
semantic responses and counting those responses exactly once.

**Caller-owned identifiers and results.** Frozen `StageIdentifiers` contains
`evaluation_id`, `application_operation_id` and
`allowance_restriction_operation_id`. Frozen `ExecutionPlan` contains
`evaluation_run_id`, `j1` and `j2` stage slots, and `final_operation_id`.
Operation IDs are canonical UUID4 strings; evaluation/run IDs use existing
identifier requirements. Supply distinct stage IDs and reuse the same plan when
repeating one logical request. Unused slots create no records. Timestamps are
sampled from the injectable clock when each stage is reached, rather than before
remote work. Frozen `ClaimProgressResult` reports a controlled stop and reason,
reached runtime/application results, and applicable prerequisite, history,
financial-restriction and finalization observations. None is reusable permission.

**Normal progression.** Current prerequisite assessment precedes historical J1
resolution. Valid applicable, reliable, matching covered J1 can feed independent
J2 admission without another J1 call. A required fresh J1 runs through
`execute_semantic_attempt()`, then committed `apply_j1_outcome()`. Only a new
accepted handoff permits continuation to independently admitted J2. J2 capture
is applied through `apply_j2_outcome()`; only its new supported handoff is passed
to `finalize_claim()`. Existing services retain classification/reliability rules,
correction limits, selected-J1 renewal, stale guards and serialized allowance
enforcement. No historical J2 reuse or substitution of a favorable evaluation is
introduced. `PROCESSABLE` remains eligible for processing, not paid.

**Guarded pre-execution financial restriction.**
`pre_execution_allowance.restrict_pre_execution_allowance(connection, *,
operation_id, target, question_kind, settings, occurred_at,
retry_evaluation_id=None)` owns a short serialized transaction. It persists
`POLICY_RESTRICTION / PRE_EXECUTION_ALLOWANCE_EXCEEDED` only when renewed
prerequisites reach `ALLOWANCE_EXCEEDED`. Evidence, identity, amounts and all four
counters are preserved; state advances once and any active context is retired.
`RESTRICTED`, `STALE`, `BLOCKED` and `NOT_REQUIRED` results have immutable versioned
receipts in `claim_events`; no schema migration or separate financial ledger is
needed. `read_pre_execution_restriction()` reads historical receipts in a
caller-owned snapshot. Exact replay never reassesses finances. A financial
observation does not override an existing semantic application outcome; a new
supported J2 handoff still uses final processing's separate financial boundary.

**Explicit technical retries.** Pass frozen
`RetrySelection(question_kind, failed_evaluation_id)` as `retry` to
`progress_claim()`. The selected question must be J1 or J2 and its stage needs a
new evaluation ID. Existing prerequisite services corroborate the explicitly named
failed witness, current context, evidence and renewed deterministic checks. There
is no automatic witness selection or retry. A successful J1 retry is applied,
then may continue through fresh J2 admission. A successful J2 retry is applied and
its new recovery handoff goes directly to finalization, without another J2 call.
Renewed allowance failure uses the same guarded restriction with the named witness.
Previously accepted semantic responses and other correction counters are never
counted again. Failed or blocked retries stop rather than selecting another path.

**Transactions, stops and replay limits.** Use a schema-v2 connection from
`connect_database()` exclusively during the synchronous call. Active caller
transactions/savepoints and incompatible transaction settings are rejected.
Planning/admission snapshots end before runtime. Runtime owns admission commit,
one provider invocation outside transactions and capture commit. Each application
has a separate short committed write transaction; final processing and the
financial-restriction operation own their own serialized transactions. Unexpected
failures propagate; application rollback does not erase a durable runtime capture.

Employee action, referral, restriction, captured critical technical failure,
terminal state, blocked authority, stale or superseded work stops progression.
The orchestrator never switches to a newer revision or alternative evaluation.
Every occupied plan slot is checked for command associations before returning
history, including retry selection and downstream anchors from recorded handoffs.
Historical admission ownership is corroborated without requiring its anchor to
remain current. Unoccupied slots do not establish a stored aggregate plan.

Historical execution/application replay cannot redispatch, apply an old captured
outcome or continue a historical handoff. Admission-only execution returns
`INCOMPLETE_ATTEMPT`, including a pending downstream stage after an earlier
completed stage. It never fabricates a technical failure. Initial admission replay
also stops with its historical result. Final-processing replay/canonical finality
remain delegated to the existing service. Stable identifiers protect a repeated
attempt; independently identified commands are not deduplicated. There is no
orchestration ledger, crash-resumable workflow or exactly-once remote guarantee.

Focused orchestration coverage uses existing producer fixtures and controlled
provider responses for normal progression, named recovery, immutable history,
incomplete attempts and application rollback. Existing component routing,
financial and recovery matrices are reused rather than reproduced. No live
provider calls are needed for these tests.

Automatic retries, interrupted-attempt reconciliation, historical handoff
resumption, cross-command deduplication, remaining employee workflows (including
explicit inability reporting), J3/J4 runtime, FastAPI and UI integration remain
outside this checkpoint. Benefits Team guidance is a referral; an actual Benefits
Team review portal/workflow remains excluded from V1. Documentation restructuring
remains deferred.


### Milestone 20 — Remaining employee workflows

`expense_approval.employee_actions` adds explicit component inability reporting:

```python
report_component_inability(connection, *, operation_id, target,
                           context_event_id, kind, occurred_at)
read_component_inability(connection, *, operation_id)
benefits_team_guidance(*, status, reason_code)
```

An explicit report concerns an unidentifiable eligible component, an unknown
actual component amount, or an inseparable bundle. Missing information or a model
label alone never establishes inability. Current `NEED_INFO` and `HUMAN_REVIEW`
claims require their exact evidence anchor and corroborated current context; no
matching open correction obligation is required. Unrelated obligations, awaiting
evaluation and existing referrals can receive the report. Initial undecided and
terminal claims cannot; stale/inapplicable requests are audit-only.

A successful report records `HUMAN_REVIEW / EMPLOYEE_COMPONENT_INABILITY`, advances
state once, clears the current question pointer and establishes
`NO_EMPLOYEE_ACTION` without a current obligation or response consumption. Accepted
evidence/version, identity, financial amounts, original submission and all four
counters remain unchanged. Earlier questions, contexts and accepted-response
history are retained. The action consumes/reserves no allowance and performs no
semantic execution or invented allocation.

Use caller-owned `write_transaction()` for reporting and a caller-owned snapshot
for reading. The guarded update, versioned receipt and successor context are
atomic and provisional until outer commit. Stable UUID4 operation IDs bind the
full target, context assertion and kind. Equivalent replay returns the original
historical result/time without writes or renewed authority; invocation time is
metadata, excluded from replay identity. Conflicting reuse fails.
`ALREADY_REFERRED` records an audit-only report and does not replace the active
report's kind, identity or evidence baseline.

Ordinary corrections use existing `admit_claim_revision()` validation. Compare the
latest accepted candidate against the original active report-bound evidence,
following the corroborated predecessor-context chain:

| Inability kind | Evidence changes that supersede the report |
|---|---|
| `COMPONENT_UNIDENTIFIABLE` | Item name changes |
| `COMPONENT_AMOUNT_UNIDENTIFIABLE` | Item amount changes numerically |
| `INSEPARABLE_BUNDLE` | Both item name and item amount change |

Insufficient or unrelated accepted corrections preserve the referral and
`NO_EMPLOYEE_ACTION`; successive revisions can supply the required changes.
Restoring an original value removes its contribution. Formatting-only amount
changes do not qualify, and failed corrections contribute nothing. Existing
allowance-failure restriction behavior remains unchanged.

An ordinary correction may explicitly pass
`resolves_inability_operation_id=<active report operation ID>` to confirm that its
submitted evidence resolves that exact inability, even with unchanged values.
The assertion undergoes existing deterministic validation, participates in durable
request identity/replay, and is corroborated historically. A wrong, superseded or
inapplicable report binding is rejected; omitting the assertion preserves existing
behavior. Supersession permits renewed evaluation, never semantic eligibility,
allocation verification or payment authorization, and never restores counters.

Existing cancellation remains available from the referral. For a valid
superseding correction, commit revision admission before explicitly calling
`progress_claim()` with its exact accepted anchor and admission operation ID.
Fresh progression cannot dispatch through an applicable inability referral or an
insufficient correction. Admission/history replay cannot resume execution; existing
M19 retry, execution and no-resumption boundaries remain unchanged.

The pure guidance helper returns exactly "Please get in touch with the Benefits
Team." for `HUMAN_REVIEW` with `TECHNICAL_FAILURE`,
`J1_UNCERTAIN_LIMIT_REACHED`, `J1_RELIABLE_ITEM_LIMIT_REACHED`,
`J1_CATEGORY_LIMIT_REACHED`, `J2_INCONSISTENT`, `J2_SEMANTIC_LIMIT_REACHED` or
`EMPLOYEE_COMPONENT_INABILITY`; otherwise it returns `None`. Callers supply the
relevant current or historical claim status/reason, not an orchestration stop
code. Guidance reads no database, grants no action permission and changes no
historical receipts.

FastAPI/UI exposure and J3/J4 runtime remain deferred. Automatic retries,
interrupted-attempt reconciliation, historical handoff resumption, historical J2
reuse and cross-command deduplication remain deferred. Actual Benefits Team
case processing/portal and payments remain outside V1. Application-wide README
restructuring remains deferred.

## Milestone 21 — J3/J4 diagnostic workflow integration

J3 and J4 are synchronous, independent diagnostics. They reuse the committed
request, interpretation and durable runtime contracts. `ClaimProgressResult`
exposes attempts in execution order through its `diagnostics` tuple; critical
J1/J2 stages, stop reasons and recorded decisions retain their existing meaning.

### Purposes and exact workflow triggers

- **J3 (Noul)** assesses whether the evaluated revision's raw semantic evidence
  affirmatively supports the selected policy's qualifying semantic requirements.
  It is not a probability that the final decision is correct. It receives only
  item name, policy category, employee justification and the matching policy.
- A newly committed successful direct J2 `APPLIED` outcome triggers J3 for
  `J2_UNCLEAR`, `J2_UNRELIABLE`, `J2_INCONSISTENT`,
  `J2_SEMANTIC_LIMIT_REACHED` or `J2_UNRELATED`. Valid uncertain and unfavorable
  J2 responses qualify; J3 adds no J2 reliability threshold.
- A J2 `HANDOFF` does not trigger J3. That path triggers J3 only after a newly
  `RECORDED` final `PROCESSABLE` or `POLICY_RESTRICTION` outcome, including a
  final financial restriction. Applicable historical J1 reuse and explicitly
  named J1/J2 technical recovery retain their saved successful provenance.
- J1-only outcomes, critical failures, prevalidation stops, blocked, stale or
  superseded applications, historical replay and canonical returns create no J3.
- **J4 (Score)** assesses how completely an accepted employee response answers
  its outstanding semantic clarification question: 0 unresolved, 1 partial,
  2 fully answered. Fractional scores, separate confidence and all rubric
  probabilities are retained. A high score can accompany an unfavorable J2
  decision, including an explicitly excluded purpose.
- `progress_claim` runs J4 for the exact committed `SEMANTIC_RESPONSE` /
  `ADMITTED` receipt at its accepted full anchor, before critical progression.
  Admission has already established deterministic validity; J4 adds no second
  financial or deterministic validation stage. Call progression with that
  response admission ID and accepted anchor after committing admission.
- Ordinary corrections, rejected or allowance-failed admissions, technical
  retries alone and historical replay create no J4. Carried historical response
  consumption is insufficient to establish a new response diagnostic.

Neither diagnostic changes claim decisions, lifecycle, counters, clarification
limits, escalation or financial consumption. No diagnostic routing threshold
exists. J4 failure does not prevent subsequent critical evaluation; later J1/J2
failure does not suppress the already executed response diagnostic. J3 failure
preserves the previously committed outcome and consumption. A decision does not
await advisory J3.

### Evidence, durability and historical reads

J3 binds the exact committed outcome event/result anchor to the responsible
successful J2 evaluation and its selected applicable J1. J4 binds the accepted
response admission/revision to its consumed predecessor obligation, exact
originally issued question event/revision/text and question-bound earlier
evidence. That earlier evidence need not be the immediately preceding revision.
Provenance stays outside model-facing material; later current evidence or
regenerated questions never replace historical inputs.

The runtime uses subject-derived UUID5 identities and exact versioned snapshots
in existing evaluation storage. Creation commits before the provider call; calls
run outside database transactions; completion commits separately. Existing
completed or incomplete attempts replay without provider initialization or
redispatch. Source or definition conflicts are rejected. Diagnostic integration
adds no schema, claim event family, orchestration ledger or retry mechanism.

`read_diagnostic` distinguishes absence, incomplete attempts, valid findings and
failures, with timestamps, original response JSON, supported metadata and
provenance. Stored `DIAGNOSTIC`/`STALE` disposition is separate from current,
historical-state or historical-evidence attribution. Historical or stale
findings remain usable. Reads corroborate immutable sources and never dispatch.
Expected provider and interpretation failures remain diagnostic; failed J3 is
shown as `UNAVAILABLE`. Absence and incomplete attempts are not failures.
Unexpected database/programming exceptions propagate while prior commits remain
durable. Interrupted attempts are not resumed; replay never catches up missing
diagnostics or resumes historical handoffs.

Required J4 display disclaimer:

> This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.

API/UI integration and Decision Details presentation remain deferred, including
exposing diagnostic metadata, probabilities, failures, incomplete attempts,
historical attribution and the disclaimer. FastAPI, background execution,
automatic retries, reconciliation and Benefits Team case processing are outside
this milestone's implemented scope.

## Milestone 22 — Slice 1: local HTTP reads

The FastAPI factory is `expense_approval.api:create_app`. Start the read-only
surface on loopback with:

```powershell
uv run --locked --offline uvicorn expense_approval.api:create_app --factory --host 127.0.0.1 --port 8000
```

`JEV_DATABASE_PATH` selects the SQLite file; the default is
`expense-approval.sqlite3` in the launch directory. Startup creates schema v2 for
an empty database or validates an existing database. Existing v1 databases are
rejected without automatic upgrade. Importing the module or building the app
factory creates no database. Each synchronous endpoint opens, uses and closes
its own connection in its worker, with one consistent read snapshot.

Dotenv is opt-in: set `$env:JEV_ENV_FILE = ".env"` before launching to load that
exact file. There is no dotenv search or interpolation; process environment
values override file values. The engine's `load_settings(mapping)` contract is
unchanged. Missing/blank provider credentials do not prevent startup or reads;
these endpoints never construct a provider or issue remote calls. The factory
also accepts explicit database, environment, dotenv path and clock arguments.

Implemented GET endpoints:

- `/api/claims?employee_id=...&limit=50&offset=0`: normalized employee filtering,
  all statuses, submitted-time/claim-ID ordering, at most 100 items per page and
  `next_offset`. Separate pages do not promise a frozen data set during writes.
- `/api/claims/{claim_id}`: current accepted evidence/anchor, status/reason and
  message, four counters/limits, corroborated context/question, available actions,
  active inability reference and authoritative named technical-retry descriptor.
  Action availability is a snapshot observation; submitted candidate fields and
  current command guards still require validation. Historical semantic-context
  references have explicit attribution and do not decide newer evidence.
- `/api/allowances?employee_id=...&invoice_date=YYYY-MM-DD`: all six policies,
  invoice-derived calendar periods and exact INR cap/consumed/remaining strings.
  Uncapped values are null. Reads reserve no allowance.

Money and exact threshold values are decimal strings, never floating-point
approximations. Errors use controlled codes/messages without input values,
configuration secrets or internal exception text. OpenAPI is available at
`/openapi.json`; the usual FastAPI documentation routes are available locally.

Employee command endpoints, the precommit credential safeguard, history and
Decision Details endpoints remain for separately authorized slices. UI work,
interrupted-attempt reconciliation and actual Benefits Team case processing
remain deferred. No decision gate, persistence schema or provider configuration
was changed by this slice.

## Milestone 22 — Completed HTTP surface (Slices 2–3)

This checkpoint supersedes the API deferrals in the historical Slice 1 note
above. All ten endpoints are now implemented. UI work remains for M23; this
checkpoint does not declare formal milestone closure.

### Local startup and configuration

Use the locked environment and bind to loopback:

```powershell
$env:JEV_ENV_FILE = ".env"  # explicitly opts into this file
uv run --locked --offline uvicorn expense_approval.api:create_app --factory --host 127.0.0.1 --port 8000
```

Copy `.env.example` to your local `.env` and supply your own
`OPENROUTER_API_KEY` when remote evaluation is needed. `JEV_DATABASE_PATH`
selects the database; its default is `expense-approval.sqlite3` in the launch
directory. Process environment overrides the explicitly selected dotenv file;
there is no implicit dotenv search, interpolation or environment mutation.
Thresholds are backend configuration. The model pin, 30-second provider timeout,
zero retries and disabled compression remain unchanged. Startup and local GETs,
cancellation and inability reporting work without a provider key. Schema v1 is
rejected without automatic migration. `/docs` and `/openapi.json` describe the
local request and response models. No authentication, hosting or payment is
provided by this local educational demo.

### Endpoint usage

All paths have the `/api` prefix. Dates use `YYYY-MM-DD`; money and exact model
numeric values use decimal strings. Times are server-generated aware timestamps.

| Method and path | Purpose and request |
|---|---|
| `POST /claims` | Initial admission and bounded progression: `admission_operation_id`, full `plan`, opaque `raw_input` object. |
| `POST /claims/{claim_id}/revisions` | Full replacement submission with explicit `action`, full `target` anchor, `context_event_id`, `admission_operation_id`, full `plan`, `raw_input`, and optional exact `resolves_inability_operation_id`. |
| `POST /claims/{claim_id}/component-inability` | Explicit `operation_id`, full `target`, `context_event_id` and `kind`: `COMPONENT_UNIDENTIFIABLE`, `COMPONENT_AMOUNT_UNIDENTIFIABLE` or `INSEPARABLE_BUNDLE`. |
| `POST /claims/{claim_id}/cancellations` | `operation_id`, full `target` and optional `cancellation_reason`. |
| `POST /claims/{claim_id}/technical-retries` | Echo the current named-retry descriptor's `target`, `admission_operation_id` and exact `retry` (`question_kind`, `failed_evaluation_id`); supply a fresh full `plan`. |
| `GET /claims?employee_id=...` | Employee-filtered summaries; `limit` 1–100 (default 50), nonnegative `offset`, `next_offset`. Separate pages are not a frozen snapshot during concurrent writes. |
| `GET /claims/{claim_id}` | Current evidence, anchor, counters, corroborated context/question, advisory actions, active inability and authoritative named retry descriptor. |
| `GET /claims/{claim_id}/history` | Accepted/failed revisions with available type-tagged submitted captures, events, typed operation receipts, all evaluations and diagnostics. |
| `GET /claims/{claim_id}/decision-details` | Current state producer and decision, retained semantic reference, historical operations, saved critical interpretations and independent diagnostics. |
| `GET /allowances?employee_id=...&invoice_date=...` | Invoice-period caps, consumption and remaining allowance for all six policies; uncapped amounts are null. No reservation is made. |

Revision actions are `ORDINARY_CORRECTION`, `UNCERTAIN_ITEM_RESPONSE`,
`RELIABLE_ITEM_RESPONSE`, `CATEGORY_RESPONSE` and `SEMANTIC_RESPONSE`. The client
must declare the action; edited fields do not implicitly select a counted
response. Full revised evidence reaches application admission without defaults,
money coercion, normalization or premature claim-model validation. Invalid
revisions retain their required durable audit and consume no response opportunity.
JSON is parsed once. Duplicate keys (including nested keys), malformed JSON and
nonstandard constants are rejected before admission.

### Stable identifiers, HTTP outcomes and replay

Generate and retain canonical UUID4 operation IDs before submission. Generate
all execution-plan slots without deciding semantic routing:
`evaluation_run_id`, both `j1`/`j2` objects containing `evaluation_id`,
`application_operation_id`, `allowance_restriction_operation_id`, and
`final_operation_id`. Plan slots must be distinct and separate from admission.
The engine selects which slots run; unused slots produce no records. UUID4
strings also satisfy the domain's nonblank evaluation/run identifier contracts.
Retain the same complete plan and operation ID when repeating that command.
Claim/revision/context/question IDs and evidence/state versions come from the
server and must be echoed exactly. Diagnostic IDs are server-derived.

Command responses separate `request_operation_id`, historical `command_result`,
`replayed`, `progression` and a fresh `current_claim`. Initial persisted admission
or policy restriction returns 201 with `Location`, including exact replay.
Revision admission/restriction, successful inability and cancellation return 200.
Invalid evidence returns 422; duplicate, stale, prohibited and limit outcomes
return 409. Replay preserves the recorded classification. An unrecorded rejected
initial submission is evaluated afresh on a subsequent request.

For named retries, a recorded decision, employee action or critical technical
failure returns 200. Stale, superseded or blocked continuation returns 409.
An incomplete attempt returns 200 with an explicit incomplete stop, without a
promise of background completion. An earlier handoff is not a completed overall
decision. Missing targets return 404; malformed JSON returns 400; invalid command
metadata returns 422; recognized identity/replay conflicts return 409. Controlled
provider-configuration and SQLite busy/locked errors return 503. Unexpected,
malformed-history and response-schema errors return a sanitized 500. Business
restrictions, clarification requests and recorded technical referrals are normal
application outcomes. `PROCESSABLE` means eligible for processing, never paid.

Before committing a fresh admission that can need remote work, the API performs
one pure missing/blank-key check inside the real caller-owned admission
transaction. Fresh initial `ADMITTED` and accepted `SEMANTIC_RESPONSE` require a
key. Other accepted revisions use the public J1 prerequisite assessor at the
new exact anchor. Eligible prerequisites require a key; conclusive local stops,
deterministic rejection, historical replay and persisted restrictions remain
available without it. Missing required credentials roll back fresh evidence,
receipt and response count and return `503 / PROVIDER_CONFIGURATION_REQUIRED`;
the same IDs can be resubmitted after configuration. No SDK is constructed
inside admission. Progression reassesses normal guards after commit.

This safeguard is deliberately conservative: J1 preflight can require a key
even when later historical-J1 resolution blocks dispatch. It is not dispatch
authority. A nonblank but remotely rejected key follows the existing persisted
provider-failure path. An exceptional configuration failure after an exact
qualifying decision preserves that corroborated decision/consumption and normal
HTTP classification with a supplemental diagnostic issue; no attempt is invented.

Historical replay never resumes admission-only work, unapplied captures or
unfinished handoffs. Named technical retry requires the exact corroborated
current J1/J2 failure witness and a new plan; it is not a generic continuation
action. J3/J4 failures and incomplete attempts do not create retry witnesses.
For revision/cancellation, a rejected future-version assertion has no existing
revision identity to bind at its original observation. Changing only that
redundant revision ID can replay the original `STALE` rejection; it cannot
authorize mutation. Inability receipts bind their complete target directly.
There is no whole-response cache or general cross-command deduplication ledger.

### History and Decision Details

Each GET opens and closes its connection in its worker and assembles one read
snapshot. GETs construct no provider, perform no writes, repair no history and
never catch up a missing diagnostic. Submitted evidence captures retain their
type tags, omissions and nulls; capture support is separate from acceptance.
Opaque/unsupported records retain metadata with explicit support status, without
an attested finding or current authority. Arbitrary receipt bodies, SDK response
bodies, secrets and internal exception text are not exposed.

Current state-producing operations are identified by corroborated result anchors
and actual state changes, never by the latest timestamp. A retained older
semantic reference has independent `CURRENT`, `HISTORICAL_STATE` or
`HISTORICAL_EVIDENCE` attribution and does not decide newer evidence. J1/J2 views
use saved interpretations, thresholds, complete distributions, confidence,
margin and reliability. They retain source admission, selected J1, historical
reuse and named-retry provenance. Capture, application and finalization presence
remain separate; historical J2 reuse is not introduced. M23 renders these server
projections instead of reconstructing routing or historical applicability.

J3/J4 views distinguish `ABSENT`, `INCOMPLETE`, `UNSUPPORTED`, `FINDING` and
`FAILURE`. Absence describes a qualifying historical subject with no attempt;
it is not a failed or queued attempt. Completion, stored `DIAGNOSTIC`/`STALE`
disposition and current/historical attribution are independent. Valid historical
findings remain visible. Failed J3 displays `UNAVAILABLE`, without invented
confidence. J4 exposes fractional score, confidence, full rubric probabilities,
legend and exact earlier-question/accepted-response bindings. Informational
diagnostics do not change decisions, counters or allowance consumption. The J4
display includes:

> This score indicates how completely the clarification question was answered; it does not determine reimbursement eligibility or the final decision.

Automatic retries, interrupted-work reconciliation, a command ledger, UI/static
assets, payments and actual Benefits Team case processing remain outside this
implementation. Benefits Team guidance is referral information only.


## Milestone 23 — Local employee UI and usage

This section supersedes the earlier UI/static-asset deferrals. The basic employee
page is served by the same FastAPI process as the ten API endpoints. No frontend
build, separate web server, authentication, deployment or payment is provided.

### Launch locally

Use the existing locked environment. If you do not already have a local `.env`,
copy `.env.example` to `.env` and replace its placeholder API key before remote
work. From the repository directory, run:

```powershell
$env:JEV_ENV_FILE = ".env"
uv run --locked --offline uvicorn expense_approval.api:create_app --factory --host 127.0.0.1 --port 8000
```

Open [the employee UI](http://127.0.0.1:8000/). Local API documentation remains at
[/docs](http://127.0.0.1:8000/docs). `.env` loading is explicit; process variables
override it. `JEV_DATABASE_PATH` chooses the SQLite file, relative to the launch
directory unless absolute. Assets resolve relative to the application module.

Startup, reads, cancellation and inability reporting need no provider key.
Fresh admissions that require remote work need the developer's configured
`OPENROUTER_API_KEY`; missing credentials can roll back the latest admission.
A nonblank but rejected key follows the recorded technical-failure path. Never
enter keys into claim evidence or browser controls.

### Employee workflows and views

- Enter an Employee ID and choose **Load employee** to filter claims, including
  terminal claims. **Previous page** and **Next page** follow the API's pagination;
  separate pages and read panels are separate snapshots, not a frozen session.
- **Use form for new claim** preserves entered form values. Enter the claim's
  employee ID explicitly (the list filter does not fill it), merchant, invoice
  number/date, Invoice Item Name, item amount, category, requested reimbursement
  and justification. Line number is optional and defaults to 1; use the actual
  line number for distinct invoice lines. Money is entered as INR decimal text;
  the server validates it and never silently reduces the request.
- Select a claim to inspect its current evidence, status/reason, independent
  counters, outstanding question and projected actions. `PROCESSABLE` means
  eligible for processing, not paid. Benefits Team guidance is referral only.
- For a revision, choose **Load selected evidence for revision** and confirm
  replacement of unsaved form edits. Choose the explicit ordinary-correction or
  counted-response action, edit the complete evidence and submit. An unchanged
  anchor refresh preserves the draft/action; a changed anchor blocks submission
  without rebasing dirty evidence. Explicitly review/reload current evidence to
  establish a new binding and choose the action again.
- Use the explicit component-inability kind to report an unidentifiable component,
  amount or inseparable bundle. To assert resolution, load its current evidence,
  choose an available revision action and check the active-report resolution
  assertion. Cancellation and **Retry named critical failure** use only projected
  availability and exact current coordinates; retry targets the named J1/J2
  failure. No frontend routing, allocation or retry selection is performed.
- Choose an allowance invoice date separately for the selected employee's period.
  Amounts are exact strings, uncapped policies are labelled, and no reservation
  is made. **History** includes failed revisions and typed captures. Expand
  **Developer Decision Details** and individual records for saved distributions,
  thresholds, authority, version attribution and J3/J4 diagnostics. Historical
  favorable findings do not become current decisions; diagnostics never override
  eligibility. J4 includes its full informational disclaimer.

Keyboard activation of claim selection and pagination moves focus to stable
headings. A focused command button moves focus to the retained-command notice
when submission disables it. Read refreshes preserve entered form evidence.

### Retained requests, errors and incomplete work

One unresolved command is frozen and saved in `sessionStorage` before dispatch.
Navigation and edits cannot replace its endpoint, IDs, execution plan or payload;
new commands are blocked until it is resolved or explicitly forgotten. If initial
storage fails, nothing is sent. Subsequent storage failures keep identities in
memory and block replacement; keep that tab open and follow its storage message.
A failed local retirement can be retried without sending another POST.

After an ambiguous response or reload, use **Resubmit exact command** explicitly.
Reload never sends automatically. It repeats the original bytes and IDs; changed
evidence/actions or a new named retry are new logical commands. Storage is scoped
to the browser tab's session; recovery across browser closure is not guaranteed.
**Forget unresolved command** requires confirmation: it removes local tracking
only, does not cancel/undo persisted work, and another command can conflict or
duplicate work. Forgetting is disabled while submission is in flight.

The last POST result is separate from the refreshed current claim. A failed GET
cannot invalidate a definitive receipt. Validation/conflict results, provider
configuration issues and uncertainty are distinct. A rollback message applies to
the latest invocation; earlier uncertainty and known source information remain
visible when unresolved. Exact replay can return historical admission without
continuing execution; there is no general cross-command exactly-once guarantee.

An admitted claim, captured-but-unapplied evaluation or unfinished handoff can
remain incomplete with no recovery action. **No completed decision recorded**
does not promise active/background work or eventual completion. There is no
automatic retry, resumption, reconciliation or diagnostic catch-up. Refresh reads
observes data only. J3/J4 absence, failure and incomplete states stay distinct.

### Representative examples and focused UI checks

Use unique invoice/line identities and a date inside the original submission
window. Semantic outcomes vary by model; these are educational scenarios:

| Example | What to inspect |
|---|---|
| Wellness running shoes, employee's daily running | Matching category/purpose; eligible processing still requires final financial checks. |
| Gift for someone else or movie/entertainment purpose | Excluded purpose; favorable diagnostic scores cannot override a restriction. |
| Garmin selected as Smartphone; an iPad selected as a covered category | Explicit category correction or uncovered-item outcome, without silent recategorization. |
| Vague business journey versus an exceptional client meeting | Outstanding broad question versus clear legitimate business purpose. |
| Mobile plan with complimentary streaming versus separately charged streaming | Correct cellular component and actual charge; never invent a split. |
| Partially answered clarification | Explicit counted semantic response, saved J4 rubric and independent J2 decision. |
| Too-old invoice, insufficient balance, repeated invoice line | Validation with no new claim, persisted allowance restriction, and duplicate conflict respectively. |

Focused checks use isolated data and controlled/forbidden providers:

```powershell
$env:UV_CACHE_DIR = "$PWD/.uv-cache"
$env:TEMP = "$PWD/.tmp"
$env:TMP = "$PWD/.tmp"
uv run --python 3.12.14 --locked --offline pytest tests/test_ui_static.py -q
node --test tests/ui_reads.test.cjs tests/ui_commands.test.cjs tests/ui_history.test.cjs tests/ui_focus.test.cjs
```

The JavaScript checks use Node's built-in runner and a DOM double, not a browser
automation dependency. Browser acceptance separately covers populated API views,
mobile/laptop layout, keyboard focus and controlled response loss/reload replay;
storage-denial and deterministic race faults also have automated coverage.

<!-- END PRESERVED README BODY -->

---

## Completion addenda — subsequent accepted evidence

These addenda supplement the historical checkpoints above. They do not replace
or retrospectively rewrite the implementation records or experimental findings.

### M18 — subsequently completed live provider execution

The historical M18 section records the single live J1 smoke check as instructions
not yet run at that checkpoint. Successful live provider execution was subsequently
established and accepted in M18. This was a scoped real-provider execution and
persistence check, not live end-to-end application or browser verification.
Later integration and browser acceptance used controlled providers and isolated
fixtures; they must not be represented as additional live-provider acceptance.

### M24 — recorded allowance-restriction explanations

M24 completed the precise amount explanations required by specification section 5.
Presentation uses the saved financial assessment of the supported restriction
producer: initial admission, attempted revision admission, pre-execution restriction
(including named critical retries), or final processing. It reports the requested
INR amount, recorded remaining allowance, category and invoice calendar period.
These are historical observations, never substituted with a newly queried balance.

An allowance-restricted revision is explicitly attributed to the attempted revision;
the last valid accepted evidence is preserved. Exact decimal text retains redundant
zeros and negative remaining amounts, without rounding or clamping. For example:

> Requested INR 35000.010, exceeding the recorded remaining allowance of INR 30000 for WELLNESS (ANNUAL 2026).

Admission and progression receipts, current claim, history and Decision Details
present the applicable recorded explanation. Replay formats the saved outcome;
an admission-only replay still has no progression and does not invent finalization.
An independently refreshed current claim can show a later restriction separately.
Semantic restrictions, duplicate/invalid/stale results and nonrestricting financial
observations do not acquire an invented allowance explanation.

If a restriction's supported producer cannot be established, presentation explicitly
states: "The recorded allowance-restriction amount explanation is unavailable."
Malformed required assessments or contradictory supported history retain reader
errors and sanitized HTTP failure behavior; they are not silently recast as
unavailable amounts. M24 changed presentation only, without new financial,
lifecycle, schema, consumption or recovery behavior.

Accepted focused M24 verification included Python API checks, JavaScript rendering
and receipt/read checks, controlled-provider HTTP integration, lint/format and
whitespace checks. It did not add live-provider or new browser acceptance runs.

### Final V1 completion and milestone closure

Milestones 1–24 are formally closed. V1 is functionally complete: the accepted final
specification-completeness assessment identified precise allowance explanations as
its sole mandatory functional gap, and M24 resolved that gap. No Milestone 25 is
required. Final documentation consolidation is separate documentation work.

The accepted local-demo exclusions and recovery limitations remain applicable.
`PROCESSABLE` means eligible for processing, not paid or actual payment approval.
The authoritative contract remains [the working specification](../JEV_EXPENSE_AUDIT_WORKING_SPEC.md),
with the explicit approved later decisions governing where applicable.

## Former product README

This snapshot preserves the product guide that followed the milestone history.
It records the setup, workflows, recovery behavior and verification described
before the live-evaluation README redesign. UI labels and verification scope
reflect that checkpoint. Commands assume execution from the repository root.
See the [current product guide](../README.md) and [published live evaluation](../live_runs/README.md).

<!-- BEGIN FORMER PRODUCT README -->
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

See [.env.example](../.env.example), [dependency declarations](../pyproject.toml) and
[the lockfile](../uv.lock).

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

The [full policy definitions](../JEV_EXPENSE_AUDIT_WORKING_SPEC.md#3-fictional-reimbursement-policies--prior-agreed-rules-fully-expanded)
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
part of M24. See the [preserved verification records and completion addenda](IMPLEMENTATION_HISTORY.md#completion-addenda--subsequent-accepted-evidence).

Manual identifiers do not prove uniqueness; omitted line numbers default to `1`
and can collide. Mixed-item detection is best-effort. Thresholds are provisional,
and experimental observations are not general accuracy guarantees. Browser testing
was not an exhaustive device or screen-reader audit; storage-denial and race faults
also have deterministic test coverage. These accepted limits remain part of V1.

This demo provides no authentication, hosting, OCR/PDF ingestion, invoice
verification, fraud determination, payment execution or Benefits Team integration.
JEV judgments assess semantics, not honesty or verified invoice authenticity.

## Further reading

- [Authoritative specification](../JEV_EXPENSE_AUDIT_WORKING_SPEC.md) — current sections 1–11 and historical supersession record.
- [Implementation history](IMPLEMENTATION_HISTORY.md#completion-addenda--subsequent-accepted-evidence) — preserved incremental records and completion addenda.
- Flowcharts: [main evaluation source](../flowchart/Flowchart_1.txt) / [PNG](../flowchart/Flowchart_1.png), [revision source](../flowchart/Flowchart_2.txt) / [PNG](../flowchart/Flowchart_2.png), [financial integrity source](../flowchart/Flowchart_3.txt) / [PNG](../flowchart/Flowchart_3.png). Mermaid sources define the current editable diagrams; PNGs are retained supporting images.
- [Experiments index](../experiments/README.md) — category validation, purpose alignment and evidence quality, with reports and saved observations.
- [Policy-conditions and revisions experiment](../experiments/policy_conditions_and_revisions/README.md) — fourth experiment area and [findings](../experiments/policy_conditions_and_revisions/JEV_POLICY_CONDITIONS_AND_REVISIONS_RESULTS.md).
- [Archive manifest](../experiments/ARCHIVE_MANIFEST.json) — locations and provenance of the 19 protected artifacts.

Historical experiments and their routing recommendations remain evidence;
the authoritative specification and explicit approved later decisions govern V1.
<!-- END FORMER PRODUCT README -->
