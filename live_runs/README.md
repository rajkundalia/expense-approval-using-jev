# JEV Expenses live evaluation

Fifteen synthetic demonstrations exercised the reimbursement workflow on application baseline `5f246d963c7fc23ff2ef809fda50df1b3a79692a`. The run produced 23 formal action observations, 14 claims, 18 evidence revisions and 42 of 50 budgeted provider attempts. `PROCESSABLE` means eligible for processing. The demo executes no payments.

Phases 0–7 are independently approved and closed. The mastered narrated showcase passed independent technical review. Phase 8 publication is complete and independently accepted. The videos and captions are available in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1).

## Start here

| Read | Contents |
| --- | --- |
| [Consolidated evaluation report](DEMONSTRATION_REPORT.md) | Method, planned and observed outcomes, model measurements, financial and lifecycle checks, limitations and cumulative accounting. |
| [Approved evaluation plan](EVALUATION_PLAN.md) | Original expectations and synthetic inputs, including employee IDs, invoices, amounts and scripted responses. Its pending language describes the state when the plan was written. |
| [Sanitized observations](evidence/observations.sanitized.jsonl) | One JSON object per formal action with synthetic evidence, model results, financial and lifecycle witnesses, receipt status, provider counts and provenance. Join records using `scenario_id` and `observation_id`. |
| [Progress](EVALUATION_PROGRESS.md) | Current phase status and per-scenario provider attempts. |
| [Video index](VIDEO_INDEX.md) | Fifteen individual videos, eight thematic videos, a 05:12.726 silent showcase and its mastered narrated edition. |
| [Release manifest](RELEASE_MANIFEST.json) | Filenames, byte counts and SHA-256 hashes for all 51 approved assets. |
| [Showcase narration script](narration/JEV_showcase_narration_v01.md) | Final timestamped script spoken in the mastered showcase. |
| [Evidence contract](evidence/README.md) | How the evaluation records and reconciles actions, assessments and artifacts. |

## Selected screenshots

These six reviewed PNG copies show the synthetic app viewport. D14 shows an actual server response in the UI. D15 shows UI action availability.

| Scenario | Checkpoint |
| --- | --- |
| D01 | [Decision Explorer · eligibility for processing](screenshots/D01-processing-decision.png). The demo made no payment. |
| D07 | [Second clarification question left open as planned](screenshots/D07-outstanding-question.png). |
| D12 | [B’s recorded INR 10,000 restriction](screenshots/D12-recorded-restriction.png) and [current INR 4,000 allowance after C](screenshots/D12-current-allowance.png). |
| D14 | [The browser displays the HTTP 422 server validation receipt](screenshots/D14-server-validation.png). |
| D15 | [Finalized claim actions in the UI](screenshots/D15-finalized-actions.png). The separate endpoint rejections are summarized in observations D15-1 and D15-2. |

## Repository publication set

The 20-file Git publication set includes `.gitignore`, this README, the evaluation plan, consolidated report, progress ledger, video index, Release manifest, [Phase 6](PHASE_6_VIDEO_PRODUCTION_REPORT.md) and [Phase 7](PHASE_7_VIDEO_PRODUCTION_REPORT.md) reports, [final script](narration/JEV_showcase_narration_v01.md), [narration production notes](narration/JEV_showcase_narration_production_notes_v01.md), [mastering notes](narration/JEV_showcase_narration_production_notes_v02.md), the evidence contract, sanitized JSONL and the six PNGs above.

The sanitized copy retains synthetic inputs, generated provenance IDs and timestamps. It omits local command guard tokens, provider body pointers, transport routes and private artifact references. The preserved original `observations.jsonl` remains ignored. Local databases and backups, browser profiles, logs, raw command and provider evidence, raw recordings and working video exports are also ignored. The unchanged Phase 0–4 reports are maintainer source records with historical phase status and local references.

The selected PNGs show the synthetic evaluation workspace and were visually reviewed. The screenshot names and observation IDs provide stable evidence references in a GitHub checkout. The video index uses source IDs and timestamps to identify the preserved captures.

## GitHub Release

[GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1) contains all 51 approved assets. The [tag-specific download links](VIDEO_INDEX.md) were verified without signing in. The [manifest](RELEASE_MANIFEST.json) covers 24 silent MP4s and their WebVTT files, the mastered narrated MP4, and its WebVTT and SRT captions. The videos and caption files are attached to the Release. [GitHub Release assets](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)
