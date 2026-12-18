# JEV Expenses

Employees describe purchases in everyday language. Reimbursement depends on the item, its purpose and the employee’s remaining allowance. JEV Expenses is a local application for submitting one invoice line at a time, correcting evidence, answering clarification questions and inspecting the recorded decision.

JEV interprets free-text item names and purposes against six fictional policies. Deterministic Python applies reproducible rules for evidence validation, policy routing, financial eligibility, allowance consumption and claim lifecycle. The stack is **Python 3.12**, **FastAPI**, **SQLite** and **uv**, with the **Typesafe SDK** calling **JEV** through **OpenRouter**.

**`PROCESSABLE` means eligible for processing. The application executes no payments.**

This local demo has no authentication, OCR or PDF ingestion, invoice authenticity verification, fraud detection, payment execution or external Benefits Team integration.

## See it in action

**[Watch the mastered narrated showcase (05:12.726, MP4)](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/JEV_showcase_narrated_v02.mp4)**

![Decision Explorer showing the processing eligibility and reasons for a running-shoes claim](live_runs/screenshots/D01-processing-decision.png)

[Open clarification question (D07)](live_runs/screenshots/D07-outstanding-question.png) · [Recorded allowance restriction (D12)](live_runs/screenshots/D12-recorded-restriction.png)

| Functionality | Direct MP4 |
| --- | --- |
| Eligible versus ineligible reimbursement purpose | [T01](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T01_wellness-category-and-purpose_v01.mp4) |
| Device classification and category correction | [T02](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T02_device-scope-and-correction_v01.mp4) |
| Clarification establishing eligibility | [T03](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T03_business-travel-clarification_v01.mp4) |
| Clarification completeness versus eligibility | [T04](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T04_completeness-and-eligibility_v01.mp4) |
| Complimentary benefits, mixed bundles and human review | [T05](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T05_complimentary-benefits-and-bundles_v01.mp4) |
| Allowance limits, progressive consumption and historical balances | [T06](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T06_allowance-and-recorded-history_v01.mp4) |
| Duplicate prevention and amount validation | [T07](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T07_duplicate-and-amount-validation_v01.mp4) |
| Finalized claim lifecycle protection | [T08](https://github.com/rajkundalia/expense-approval-using-jev/releases/download/jev-evaluation-v1/T08_finalized-claim-lifecycle_v01.mp4) |

[Full video index and captions](live_runs/VIDEO_INDEX.md) · [GitHub Release](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1) · [Evaluation report](live_runs/DEMONSTRATION_REPORT.md) · [Sanitized observations](live_runs/evidence/observations.sanitized.jsonl) · [Release manifest](live_runs/RELEASE_MANIFEST.json)

## Reimbursement policies

Caps apply per employee and category and reset by **invoice** calendar year or month. Uncapped policies have no allowance reset and still require qualifying evidence and Python validation.

| Category | INR allowance and reset | Eligibility and examples | Exclusions or insufficient evidence |
| --- | --- | --- | --- |
| Wellness | 30,000 per calendar year | Employee’s own fitness or wellbeing, such as running shoes, a Garmin fitness watch, workout headphones or gym fees | Entertainment, fashion or another person’s use |
| Smartphone | 100,000 per calendar year | A smartphone handset for the employee’s own use, including personal use | Tablets, watches, accessories and service charges |
| Broadband | 3,000 per calendar month | Fixed home broadband or fiber, including personal home internet | Office connectivity, mobile hotspots and mobile-data products |
| Mobile bill | 750 per calendar month | Prepaid or postpaid cellular voice/data, including a plan with complimentary streaming | Handsets and separately charged streaming or entertainment extras |
| Business hotel | Uncapped | Overnight accommodation for client work, training, an offsite or another stated work purpose | Personal stays. A hotel location alone leaves the purpose unresolved |
| Business transport | Uncapped | Work journeys such as a taxi to a client site, a train to training or exceptional office travel required by a specific business event | Ordinary commuting. Colleague attendance or an unspecified event alone is insufficient |

## JEV assessment contracts

J1 and J2 are **Choice** questions whose interpreted results feed Python’s routing rules. J3 and J4 are diagnostics. Each assessment is tied to the evidence it evaluated.

```mermaid
flowchart TD
    Check["Python · Validate claim and check allowance"]
    J1["J1 · Classify item or reuse a valid match"]
    J2["J2 · Assess reimbursement purpose"]
    Decide["Python · Apply policy, decide status and record allowance use"]
    J3["J3 · Advisory policy support"]
    J4["J4 · Advisory answer completeness"]

    Check -->|"If prechecks pass"| J1
    Check -->|"If prechecks stop the claim"| Decide
    J1 -->|"Reliable category match"| J2
    J1 -->|"Otherwise"| Decide
    J2 --> Decide
    Decide -.->|"Qualifying outcome after both Choice assessments"| J3
    Check -.->|"Accepted clarification response only"| J4
```

### J1 — Choice · Invoice item classification

J1 classifies the named invoice item or service from the candidate definitions. Python compares a covered label with the employee’s selected category. The selected category and the employee’s purpose do not drive the classification.

| Label | Item identity and example |
| --- | --- |
| `WELLNESS` | Fitness and wellbeing candidates such as running shoes, a Garmin fitness wearable or headphones. Actual use is assessed in J2. |
| `SMARTPHONE` | A smartphone handset, such as an iPhone. |
| `BROADBAND` | Fixed home internet service, such as a monthly fiber subscription. |
| `MOBILE_BILL` | Cellular voice or data service, such as a postpaid plan with free streaming. |
| `BUSINESS_HOTEL` | Hotel accommodation, such as an invoice for a hotel room. |
| `BUSINESS_TRANSPORT` | Passenger travel service, such as a taxi, rail ticket or airfare. |
| `OTHER` | Identified item outside the six categories, such as a tablet or a separately claimed paid streaming subscription. |
| `INSUFFICIENT_INFORMATION` | Item identity is too vague to classify, such as a bare brand name. |
| `MIXED_ITEMS` | The claimed purchase spans distinct products or services, such as a handset plus headphones, with no specific claimed line identified. |

- **Reliable covered label:** A match unlocks J2. A mismatch produces `NEED_INFO` for explicit category correction, for example selecting Wellness for a Garmin fitness watch. Two accepted category corrections are available before an unresolved mismatch goes to `HUMAN_REVIEW`.
- **Reliable `OTHER`:** Python records `POLICY_RESTRICTION` and skips J2.
- **Reliable `INSUFFICIENT_INFORMATION` or `MIXED_ITEMS`:** Python asks for a specific item or one identifiable component and its actual charge. These labels share one accepted correction. A still-unresolved item or an employee report that the component or amount cannot be identified goes to `HUMAN_REVIEW`.
- **Unreliable result:** Python requests a more precise item name. There is one separate correction opportunity before unresolved classification goes to `HUMAN_REVIEW`.

### J2 — Choice · Reimbursement purpose assessment

J2 runs after a reliable covered J1 match, including an applicable saved match. It assesses the item and the employee’s explanation against the selected policy.

| Label | Meaning and example | Workflow when reliable |
| --- | --- | --- |
| `SUPPORTED` | The explanation establishes a qualifying, consistent purpose, such as shoes for the employee’s daily running. | Run final Python checks. |
| `UNRELATED` | The explanation establishes an excluded purpose, such as shoes bought as a gift or a taxi for an ordinary commute. | `POLICY_RESTRICTION`. |
| `UNCLEAR` | The purpose is unresolved, such as a taxi described only as “for work.” | Ask the category’s predefined clarification question. |
| `INCONSISTENT` | A potentially qualifying explanation materially conflicts with the item or explicit service terms, such as a postpaid cellular plan described as fixed home fiber. | `HUMAN_REVIEW` with Benefits Team guidance. |

Any unreliable J2 result follows the clarification branch. For example, Business Transport asks the employee to explain the business purpose and why the trip was necessary. Python accepts at most two valid responses to outstanding questions. If the second still leaves the purpose unresolved, it refers the claim to `HUMAN_REVIEW`. Invalid submissions leave the response count unchanged. Missing or malformed J1/J2 results follow the technical review path, with a same-claim retry for a recorded eligible critical failure.

### J1/J2 reliability and reuse

JEV returns the selected label, a full distribution over the labels and separate model-reported confidence. Python saves these and requires **both** confidence **≥ 0.70** and a top-two probability margin **≥ 0.30** by default. The margin is the highest label probability minus the runner-up’s. For example, a distribution of `0.76, 0.18, 0.05, 0.01` has a margin of `0.58`. With confidence `0.74`, both gates pass. With confidence `0.68`, it fails even with the same distribution.

Reliability determines how Python uses a label. A reliable label can still identify an uncovered item, an excluded purpose or an unresolved purpose. A claim reaches `PROCESSABLE` only after a covered category match, reliable `SUPPORTED` purpose and final Python checks. The defaults are configurable experimental safeguards.

Python can reuse a compatible saved J1 result on the same claim if the item name and selected category remained unchanged through the relevant accepted evidence, no item or category correction intervened, and the result is still a reliable match under the current thresholds. A justification-only response can therefore run J2 without a fresh J1 call. An item name or selected category change requires fresh classification.

### J3 — Noul · Advisory semantic-support probability

J3 evaluates this proposition using the revision’s item name, selected policy and employee justification:

> The employee-entered evidence for the evaluated revision affirmatively supports the qualifying semantic requirements of the selected reimbursement policy.

Noul returns a probability from **0 to 1** for that proposition. It measures the model’s assessment of semantic support in the supplied text. Earlier model judgments and the final decision are outside the proposition’s scope. Python calls J3 after recording a qualifying outcome if both required Choice evaluations completed successfully, including valid J1 reuse. This can include a request for clarification, a semantic referral or restriction, a final financial restriction or a processing-eligible outcome. A precheck stop, a J1-only branch or a critical assessment failure skips J3. J3 has no authority over eligibility, allowance or claim lifecycle. A failure leaves the outcome intact and the diagnostic unavailable.

| Observation | J2 and recorded outcome | J3 |
| --- | --- | ---: |
| D01 · Running shoes for the employee’s own daily running | `SUPPORTED` · `PROCESSABLE` | 0.99 |
| D02 · Matching Wellness item bought as a gift | `UNRELATED` · `POLICY_RESTRICTION` | 0.01 |

### J4 — Score · Clarification-response completeness

J4 compares the exact outstanding semantic question, its corresponding earlier evidence and the employee’s accepted response. It runs only on a deterministically valid, accepted response to that question. Initial submissions, ordinary corrections, invalid responses and standalone technical retries do not trigger it.

| Rubric level | Meaning |
| --- | --- |
| 0 | Question not addressed. The response provides none of the requested information. |
| 1 | Partially answered. The response provides relevant information and leaves part of the question open. |
| 2 | Fully answered. The response supplies the requested information, including an explicit excluded purpose or a correction of earlier evidence. |

The response contains a possibly fractional score from **0 to 2**, a probability for each rubric level and separate confidence. J4 has no routing threshold. Its result or failure leaves Python’s decisions and allowance consumption independent of the score.

| Accepted response | J4 score · confidence | Independent outcome |
| --- | --- | --- |
| D06 · Explained why travel to a client-site kickoff was necessary | 1.91/2 · 0.88 | `PROCESSABLE` after J2 found a supported purpose and Python finalized the claim. |
| D07 · Gave a partial answer | 0.99/2 · 0.92 | `NEED_INFO` at evidence v2. The second question was left unanswered by design. |
| D08 · Explained that the trip was an ordinary commute | 1.73/2 · 0.61 | `POLICY_RESTRICTION` after J2 found an excluded purpose. |

[Observed assessments and outcomes](live_runs/DEMONSTRATION_REPORT.md#observed-semantic-results)

## Architecture and claim flow

```mermaid
flowchart LR
    UI["Employee UI"] --> API["FastAPI application"]
    API --> PY["Deterministic Python controls"]
    PY --> DB[("SQLite · claims, evidence, decisions and allowance usage")]
    PY -->|"Conditional assessments via Typesafe SDK"| OR["OpenRouter"]
    OR --> JEV["JEV"]
    JEV -.->|"Assessment results via OpenRouter"| PY
```

```mermaid
sequenceDiagram
    actor Employee
    participant API as UI / FastAPI
    participant Python as Python controls and SQLite
    participant JEV as JEV via OpenRouter
    Employee->>API: Submit invoice line or revise a claim
    API->>Python: Validate evidence, state, duplicate key and allowance
    alt Prechecks stop progression
        Python-->>API: Validation, conflict or policy outcome
    else Accepted for evaluation
        opt Accepted response to a semantic question
            Python->>JEV: J4 completeness diagnostic
        end
        alt Applicable saved J1 match
            Note over Python: Reuse J1 and record its provenance
        else Fresh classification required
            Python->>JEV: J1 item classification
        end
        opt Reliable covered category matches
            Python->>JEV: J2 purpose assessment
        end
        alt Reliable supported purpose
            Python->>Python: Atomically recheck state, duplicates and allowance
            Note over Python: Record processing eligibility or restriction
        else Earlier branch determines the outcome
            Note over Python: Record correction, clarification, restriction or review
        end
        opt Both required Choice evaluations succeeded and outcome qualifies
            Python->>JEV: J3 semantic-support diagnostic
        end
        Python-->>API: Recorded disposition and available actions
    end
    API-->>Employee: View outcome or respond when allowed
```

## Workflow and safeguards

- **Evidence and duplicate checks.** Submit one identifiable invoice item, its actual cost, the requested INR amount and a justification. Python validates required fields, positive amounts representable in paise and a request at or below item cost. Invoice dates must be in the inclusive three-calendar-month window ending on the original submission’s India business date. Active and processing-eligible claims block another claim on the same normalized employee, merchant, invoice number and line.
- **Corrections, clarification and review.** Employees can revise eligible claims or answer an outstanding question. A mixed bill requires the eligible component and its actual charge. Inseparable bundles or unknown component charges can be referred to the Benefits Team without inventing a split. `HUMAN_REVIEW` is a referral with guidance.
- **Allowance and history.** Only `PROCESSABLE` claims consume allowance. Each finalization atomically records usage after fresh checks. An over-limit request is restricted without silently reducing the amount. Historical explanations keep the balance at the time of restriction. D12 records INR 10,000 remaining when claim B was restricted and shows INR 4,000 current after claim C.
- **Finalized claims and inspection.** Python blocks editing, cancellation or reversal of `PROCESSABLE` claims and guards against outdated revisions. **History** shows saved evidence versions and actions. **Decision Explorer** shows the recorded reasons, model results and advisory diagnostics. Invoice details are entered manually and remain unverified.

## Live evaluation results

| Activity | Recorded result |
| --- | --- |
| Workflow | 15 scenarios, 23 formal actions, 14 persisted claims and 18 evidence revisions |
| Provider use | 42 of 50 budgeted attempts, plus three historical J1 reuses with zero additional J1 calls |
| Final claim states | 7 `PROCESSABLE`, 5 `POLICY_RESTRICTION`, 1 `NEED_INFO`, 1 `HUMAN_REVIEW` |
| Published media | 25 videos and 26 caption assets |

The scenarios were selected to demonstrate specific workflows with synthetic evidence. The results describe those runs and do not estimate model accuracy across a representative claim population. No payments were executed. [Consolidated evaluation report](live_runs/DEMONSTRATION_REPORT.md)

## Run locally

Use [Astral uv](https://docs.astral.sh/uv/) and Python 3.12. The accepted setup pins Python 3.12.14, Typesafe SDK 0.7.5 and `typesafe/jev-1.14-20261014` through OpenRouter. Run from the repository root in PowerShell:

```powershell
uv python install 3.12.14  # If this interpreter is unavailable
uv sync --locked
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

For requests that need JEV, set your own `OPENROUTER_API_KEY` in the local `.env` or the launching process environment. Keep it out of version control and claim evidence. `JEV_ENV_FILE` opts into dotenv loading, with process variables taking precedence. Set `JEV_DATABASE_PATH` for a custom database path, or leave it at `expense-approval.sqlite3`. Startup creates schema v2 for a new or empty database and validates existing databases. The parent directory must exist and be writable. [Environment template](.env.example)

```powershell
$env:JEV_ENV_FILE = ".env"
uv run --python 3.12.14 --locked --offline uvicorn expense_approval.api:create_app --factory --host 127.0.0.1 --port 8000
```

The UI ships with FastAPI and needs no separate frontend build. Startup and browsing work without a provider key. The uv `--offline` flag disables dependency fetching during launch. Semantic assessment still uses OpenRouter. [Employee UI](http://127.0.0.1:8000/) · [API docs](http://127.0.0.1:8000/docs) · [OpenAPI schema](http://127.0.0.1:8000/openapi.json)

1. In **New claim**, enter a claim employee ID separately from the employee you are viewing. Use a unique merchant and invoice number combination, the actual line number and an eligible invoice date in `YYYY-MM-DD`.
2. Try `Running shoes` under Wellness, with item cost and request both `2500.00` and the purpose `For my daily running`. Submit and inspect the receipt and saved claim.
3. In **My claims**, select the claim, review its available actions and open **History** or **Decision Explorer**. Use **Allowances** to inspect the balance for the invoice period.

## Further reading

- [Authoritative specification](JEV_EXPENSE_AUDIT_WORKING_SPEC.md)
- [Development and implementation history](docs/IMPLEMENTATION_HISTORY.md)
- [Live evaluation documentation](live_runs/README.md)
- [Experiments and saved findings](experiments/README.md) · [Protected archive manifest](experiments/ARCHIVE_MANIFEST.json)
- [Detailed workflow diagrams](JEV_EXPENSE_AUDIT_WORKING_SPEC.md#10-flowcharts--current-mermaid-sources)
