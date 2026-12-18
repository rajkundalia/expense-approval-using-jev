# Phase 6 individual video production report

All 15 individual videos were rendered, verified locally and independently approved. Phase 6 is closed. The individual videos and captions are published in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1).

Accepted application baseline `5f246d963c7fc23ff2ef809fda50df1b3a79692a`. Editing used the existing 16 approved scenario recordings, genuine checkpoint screenshots, sanitized observations, local D15 endpoint receipts and consolidated report. Phase 6 made zero claim submissions or provider calls. Cumulative accounting stays at **42/50**, with all eight contingency attempts unused.

## Pilot and editing style

D01 established the style before production of D02–D15. Its rendered decision frame and five checkpoint samples were reviewed at native playback size. The persistent title, labeled annotation panel and caption band sit outside the app viewport. Color reinforces the written labels for employee input, JEV, Python policy, clarification or correction, and claim state. The orange pointer comes from the source recording. Motion excerpts use the genuine pointer and actions. Captured stills and held recorded frames give viewers time to read amounts, decisions and control states.

The installed Edge and Playwright canvas workflow encoded H.264 MP4 locally, with web requests blocked in the rendering context. The included WebVTT files follow the visible captions. No audio track is present.

## Deliverables and verification

| Video | Duration | Bytes | Verification |
| --- | ---: | ---: | --- |
| D01 | 00:29.274 | 3,070,892 | Passed |
| D02 | 00:25.668 | 2,124,508 | Passed |
| D03 | 00:25.706 | 2,516,874 | Passed |
| D04 | 00:40.490 | 4,142,223 | Passed |
| D05 | 00:24.108 | 1,882,780 | Passed |
| D06 | 00:35.989 | 3,583,770 | Passed |
| D07 | 00:30.958 | 2,855,492 | Passed |
| D08 | 00:32.023 | 3,110,719 | Passed |
| D09 | 00:27.497 | 3,022,598 | Passed |
| D10 | 00:35.468 | 2,888,652 | Passed |
| D11 | 00:24.670 | 2,353,298 | Passed |
| D12 | 00:45.945 | 3,686,772 | Passed |
| D13 | 00:20.727 | 1,862,633 | Passed |
| D14 | 00:25.410 | 2,226,376 | Passed |
| D15 | 00:23.504 | 2,575,531 | Passed |

The 15 MP4 files total **41,903,118 bytes** and **00:07:27.438** of material. The outputs contain one 1920×1080 AVC video track each (`avc1.640029` (15)) and no audio or auxiliary tracks. Every exported file was reopened from disk and played to the end in Edge. Each edit was sampled at the midpoint of every beat, including the input, result and financial checkpoints. The review checked caption overlap, reading time, evidence attribution, legibility and the absence of credentials or unrelated desktop content. All 16 original scenario recording hashes match the accepted index. Source clips, screenshots and original command evidence were read in place.

The [export index](VIDEO_INDEX.md#finished-individual-videos) lists video and caption names, exact byte counts, SHA-256 hashes, source ranges and the specific stills used. The decoded-frame grids, D01 full-size samples and playback receipts are retained privately.

## Editorial decisions for review

- **D04** joins two source takes on the same claim. It retains the original mismatch and the explicit category correction. The first take's inactive interval was omitted.
- **D05** returned a stale frame in one seek-based preview. Continuous playback from the exported file confirmed the intended terminal Actions frame and its caption. The full-size playback checkpoint is saved as `D05-playback-3.png` in the local review folder.
- **D06–D08** label historical J1 reuse, J2 purpose routing, advisory J3 and J4 completeness separately. D07 ends with the outstanding question by design. D08 retains the exact approved title and describes the answer as more complete. The original app screen and the exact J4 score of 1.73/2 are preserved.
- **D12** uses a separate checkpoint for each amount and ends with B's historical INR 10,000 alongside the current INR 4,000 in consecutive views. The same-employee sequence shows two processable claims and one restriction.
- **D13–D14** show server rejection evidence. **D15** separates recorded UI action availability from an editorial card sourced from the actual correction and cancellation endpoint receipts. The card is labeled as editorial evidence.
- The app's original prospective payment wording remains visible on some decision screens. The annotations describe `PROCESSABLE` as eligibility for processing, and the demo made no payment.

The 15 individual pairs are in the [Release manifest](RELEASE_MANIFEST.json). The independently approved thematic cuts and consolidated showcase are recorded in the [Phase 7 report](PHASE_7_VIDEO_PRODUCTION_REPORT.md).
