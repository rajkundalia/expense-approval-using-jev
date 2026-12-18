# Formal live evaluation plan

**Historical plan.** All 15 scenarios have since been completed. See the [consolidated evaluation report](DEMONSTRATION_REPORT.md) and the [verified Release downloads](VIDEO_INDEX.md).

Baseline `5f246d963c7fc23ff2ef809fda50df1b3a79692a`. All scenarios are pending. Follow the [working specification](../JEV_EXPENSE_AUDIT_WORKING_SPEC.md) §§2–9 and the current UI. The model is `typesafe/jev-1.14-20261014` through OpenRouter, SDK 0.7.5, confidence ≥0.70 and top-two margin ≥0.30.

## Common execution and evidence

- All amounts below are INR. Employee values are synthetic. Merchant names are fixture labels. Use actual invoice line `1` and the stated invoice identifier. Use the execution day's Asia/Kolkata date as the planned invoice date, unless the case requires a shared date. For D12 reuse its first invoice date across all three invoices. For D13 reuse D01's date and keep D01 and D13 within the three-calendar-month admission window. Verify all dates before execution and log the actual YYYY-MM-DD values. Never change the system clock.
- Start each scenario with its stated prerequisite and no unresolved browser command. Explicitly fill Employee ID in the claim form. Independently set the employee filter and invoice date for allowance reads. Start recording before entering evidence. Capture input, command receipt, status and available actions, then current evidence, relevant decision/history details and the before/after allowance view. Capture the same checkpoints after each action within compound cases. Preserve the exact command receipt even if admission fails and no claim ID exists.
- For applicable J1/J2, record labels, confidence, full distribution, margin, thresholds, policy/question version and evidence version. J1 must resolve reliably to the selected covered category for J2 to run. A saved matching J1 can be reused when evidence permits. With successful J1/J2 prerequisites, record J3's advisory proposition and probability when available, including after an unclear or unrelated J2. J4 is informational, runs on an accepted semantic response and records fractional 0–2 score, rubric probabilities and confidence. No J4 score is a gate.
- These semantic expectations describe anticipated branches. If a different label, low reliability, technical failure or unavailable action occurs, preserve the actual branch. Skip blocked downstream actions and mark the demonstration partial or blocked. Only named critical-failure retries and planned, applicable revisions may use contingency budget. Never submit again for a preferred label or cleaner recording. For ambiguous transport, preserve the unresolved command and follow the UI's exact replay workflow after inspecting current state. Count any actual provider dispatch and conservatively charge uncertain dispatches until reconciled.
- Only `PROCESSABLE` consumes the requested amount, once, following the final duplicate and balance guard. Other results consume and reserve zero. Reads, rejected validation/duplicates, pre-semantic allowance restriction, component inability and terminal action rejection use zero provider attempts. Capture before/after amounts and lifecycle checks even when inference is skipped.

## Phase 1

### D01 · Successful running-shoes reimbursement

`LIVE-EMP-001` · Decathlon · `JEV-D01-001` · Running shoes · `WELLNESS` · item and request 2500.00. Purpose “For my daily running and personal fitness activities.” No planned clarification. Start fresh and submit once in Phase 1. Anticipate matching J1 and supported J2, then advisory J3. If processable, verify annual remaining 30000.00 → 27500.00, final event and unchanged evidence on a refresh. Capture receipt, Decision Explorer and allowance. Preserve resulting ID/line for D13/D15.

### D02 · Running shoes purchased as a gift

`LIVE-EMP-002` · Decathlon · `JEV-D02-001` · Running shoes · `WELLNESS` · item/request 2500.00. Purpose “I bought these as a birthday gift for my brother, for his use.” Fresh employee, submit once. Anticipate category match then unrelated J2 with J3. Reliable unrelated means terminal restriction and 30000.00 remaining. Capture how category and purpose differ, the reason and unchanged balance. If genuinely asked for clarification, the planned factual response is “My brother will wear them. I will not use them for my fitness.”

### D03 · Smartphone reimbursement

`LIVE-EMP-003` · Demo Mobile Shop · `JEV-D03-001` · Samsung Galaxy A55 smartphone handset · `SMARTPHONE` · item/request 32000.00. Purpose “This is my own smartphone handset for everyday personal use.” Fresh employee, submit once, no planned clarification. Anticipate matching J1, supported J2 and J3. If processable, annual remaining 100000.00 → 68000.00. Capture selected policy, status and saved financial decision.

### D04 · Incorrect category and category correction

`LIVE-EMP-004` · Demo Sports Tech · `JEV-D04-001` · Garmin Forerunner 165 fitness running watch · initially `SMARTPHONE` · item/request 21000.00. Purpose “I use it to track my own runs and workouts.” Fresh employee. A reliable Wellness mismatch should request category correction with J2/J3 unreached. Load selected evidence in Revision Studio and change only category to `WELLNESS` using the ordinary correction action when offered. No clarification text change. Check same claim ID, new evidence version, one category correction and zero semantic responses, rerun J1, then conditional J2/J3. Compare both policies before/after. If processed, Wellness remaining 9000.00 and Smartphone 100000.00. Show initial mismatch and explicit category change in the recording.

### D05 · Uncovered tablet

`LIVE-EMP-005` · Demo Electronics · `JEV-D05-001` · Apple iPad 10th-generation tablet · `SMARTPHONE` · item/request 31000.00. Purpose “This is my personal tablet for reading and browsing.” Fresh employee, submit once, no planned clarification. Anticipate reliable J1 OTHER and terminal restriction, J2/J3 unreached, 100000.00 unchanged. Capture the classification and absent edit/cancel actions if restricted.

## Phase 2

All three cases start from a fresh employee, with a taxi invoice submitted once. When J2 asks a semantic question, capture its exact displayed wording. Load the same evidence and use the explicit counted response action, preserving every field other than justification. Capture question, response, new version and count, current J2, separate J4 and applicable J3. The transport policy is uncapped. Verify the exact consumed amount if processable, or zero, and an uncapped remaining balance throughout.

### D06 · Vague business travel and clarification

`LIVE-EMP-006` · Demo City Taxi · `JEV-D06-001` · Taxi journey · `BUSINESS_TRANSPORT` · item/request 850.00. Initial purpose “Travel for work.” Anticipate reliable matching J1 and unclear J2, J3 and broad clarification. Response “I took this taxi from our office to a client's site for a scheduled project kickoff because I needed to attend in person.” Anticipate supported J2 after accepted response and applicable J1 reuse. Verify count 1 and if finalized, consumption of 850.00 once. Capture the question and the change in decision.

### D07 · Partial clarification and J4 scoring

`LIVE-EMP-007` · Demo City Taxi · `JEV-D07-001` · Taxi journey · `BUSINESS_TRANSPORT` · item/request 900.00. Initial purpose “I went to an event.” Response “I went to an event with colleagues.” Anticipate initial clarification. On accepted response, partial completeness is plausible and J2 may stay unresolved. Verify count 1, exact observed J4 and separate J2 routing. If still open, record the second question and end this demonstration there. The planned demonstration uses one partial response. Capture the score explanation and compare it with the actual lifecycle reason.

### D08 · Complete clarification establishing excluded purpose

`LIVE-EMP-008` · Demo City Taxi · `JEV-D08-001` · Taxi journey · `BUSINESS_TRANSPORT` · item/request 650.00. Initial purpose “Trip to the office.” If asked, respond “This was my regular daily commute from home to my usual office for a normal workday. No unusual event or offsite work required the trip.” Anticipate an informative J4 and reliable unrelated J2, yielding restriction and no consumption. Verify count 1 if accepted. If the first J2 excludes the trip directly, record restriction and mark the J4 demonstration blocked. Show the J4/J2 distinction if reached.

## Phase 3

### D09 · Mobile plan with complimentary entertainment

`LIVE-EMP-009` · Demo Mobile Network · `JEV-D09-001` · Monthly cellular voice/data plan with complimentary streaming at no separate charge · `MOBILE_BILL` · item/request 699.00. Purpose “My monthly cellular voice and mobile data plan. Streaming is a free benefit, with no separate charge.” Fresh employee, submit once. Anticipate matching J1, supported J2 and applicable J3. If processed, monthly remaining 750.00 → 51.00. If asked a semantic question, use “I use the cellular service for my calls and data. The invoice charges only for cellular service.” Show the single cost and actual policy outcome.

### D10 · Mixed smartphone bundle and component inability

`LIVE-EMP-010` · Demo Mobile Shop · `JEV-D10-001` · Single-price smartphone handset plus wireless earbuds bundle · `SMARTPHONE` · item/request 45000.00. Purpose “The handset is for my personal use. The seller lists one inseparable price for the handset and earbuds.” Fresh employee. Anticipate reliable J1 MIXED_ITEMS and field correction with no J2/J3. If the component inability action is offered, select the inseparable bundle reason and submit it on the same claim. No clarification response or invented split. Verify `HUMAN_REVIEW` with Benefits Team guidance, unchanged evidence amount and 100000.00 remaining. Capture unresolved item, inability action and resulting state. If live classification yields a different branch, record it and mark inability blocked if unavailable. V1 provides a referral message only.

## Phase 4

### D11 · Reimbursement exceeding allowance

`LIVE-EMP-011` · Demo Fitness Store · `JEV-D11-001` · Home treadmill · `WELLNESS` · item/request 35000.00. Purpose “For my own indoor running workouts.” Fresh employee. Submit once. Expect a persisted `POLICY_RESTRICTION` with recorded remaining 30000.00 and the invoice calendar year, unchanged balance and request, no J1–J4. Capture exact amount explanation and terminal actions.

### D12 · Progressive allowance consumption and historical explanation

`LIVE-EMP-012` · Demo Fitness Store · same annual invoice period for three distinct lines on distinct invoices. For A `JEV-D12-A`, home treadmill, item/request 20000.00, purpose “For my daily indoor running workouts.” For B `JEV-D12-B`, exercise bike, item/request 11000.00, purpose “For my own stationary cycling workouts.” For C `JEV-D12-C`, adjustable dumbbell set, item/request 6000.00, purpose “For my own regular strength training at home.” All `WELLNESS`, no planned clarifications. Submit A and require observed `PROCESSABLE` (matching reliable J1, supported J2, applicable J3) before B. Record annual remaining 10000.00. Submit B and verify persisted restriction referring to 11000.00 requested and 10000.00 recorded, no semantic calls or consumption. Then submit C, and if processable verify remaining 4000.00. Reopen B in History/Decision Explorer and show its recorded 10000.00 while today's same-period remaining is 4000.00. Record each command and allowance transition. If A fails to process, block B/C sequence. If C fails to process, keep B's genuine restriction and mark the changed-balance demonstration blocked.

### D13 · Duplicate invoice prevention

Reuse D01 `LIVE-EMP-001`, Decathlon, `JEV-D01-001`, its date, line 1, Running shoes, `WELLNESS`, item/request 2500.00 and its original purpose. Require D01 `PROCESSABLE`. Submit as a **new claim command** using the same invoice identity (optionally lower-case merchant to demonstrate normalization). Expect duplicate conflict, no new claim or semantic attempts, unchanged 27500.00 before/after. Capture conflict and one saved claim. Do not use exact-command replay for this check.

### D14 · Request exceeds invoice item amount

`LIVE-EMP-014` · Demo Fitness Store · `JEV-D14-001` · Yoga mat · `WELLNESS` · item 1200.00, request 1500.00. Purpose “For my own yoga workouts at home.” Fresh employee, no clarification. Try submitting once. Capture validation and confirm empty claim list, remaining 30000.00 and no provider attempts. If a client guard prevents the POST, label that as UI evidence. For server evidence send one correctly shaped command to the existing local POST endpoint in the authorized live phase, verify its validation receipt and unchanged state, and capture it separately from browser validation.

### D15 · Finalized claim correction and cancellation restrictions

Reuse the exact D01 claim ID, accepted synthetic fields, invoice date and version. Require D01 `PROCESSABLE`; no new invoice, submit or clarification. Inspect its available actions and capture disabled or absent revision/cancel affordances. The employee UI cannot send a prohibited action when its controls are unavailable. For actual server rejection evidence in the authorized live phase, use the existing local revisions/cancellations endpoints with new command IDs, the current target witness and valid command shapes, proposing request 2400.00 on the revision and reason “Formal terminal-state check” on cancellation. Confirm rejection on current terminal state (not malformed input), unchanged current evidence/version, `PROCESSABLE`, historical receipts as available and 27500.00 remaining. No semantic assessments are applicable. V1 has no reversal workflow.

## Provider budget

| Phase | Planned per scenario | Planned attempts | Cumulative |
| --- | --- | ---: | ---: |
| 0 · Preparation | None | 0 | 0 |
| 1 | D01 3, D02 3, D03 3, D04 4, D05 1 | 14 | 14 |
| 2 | D06 6, D07 6, D08 6 | 18 | 32 |
| 3 | D09 3, D10 1 | 4 | 36 |
| 4 | D11 0, D12 6, D13 0, D14 0, D15 0 | 6 | 42 |
| 5–7 · Reporting and editing | Existing footage/evidence | 0 | 42 |

Reserve 8 for legitimate model-dependent clarification/correction, applicable J1 re-execution or named technical retry. Typical resolved initial including advisory J3 is 3. A mismatch adds one J1 before corrected resolution. A semantic response usually adds J2/J3/J4 with J1 reuse, or up to four attempts if J1 runs again. A failed request counts when dispatched. SDK automatic retries are disabled. Track budget before every command. If the maximum possible command path exceeds the available balance, defer the action and record the blocker. Hard ceiling 50, including unsuccessful or ambiguous attempts. See [evidence contract](evidence/README.md) for reconciliation.
