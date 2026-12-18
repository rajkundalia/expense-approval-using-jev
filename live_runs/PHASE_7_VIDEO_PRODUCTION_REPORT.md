# Phase 7 thematic videos and showcase

All eight thematic cuts and the consolidated showcase were rendered, verified locally and independently approved. The showcase runs **05:12.726**. Phase 7 is closed. The thematic cuts and silent showcase are published in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1).

Accepted application baseline `5f246d963c7fc23ff2ef809fda50df1b3a79692a`. Production used approved footage, checkpoint screenshots and recorded evidence. It used **zero provider attempts**. The accepted total remains **42/50**, with all eight contingency attempts unused.

## Exports

| Output | Release filename | Duration | Bytes | SHA-256 | Playback and captions |
| --- | --- | ---: | ---: | --- | --- |
| T01 | `T01_wellness-category-and-purpose_v01.mp4` | 00:42.002 | 2,495,895 | `882c94f14664215a3f500913902aaa2e14ff875c89829aaf361489d233aa87c0` | Passed |
| T02 | `T02_device-scope-and-correction_v01.mp4` | 00:49.053 | 4,184,253 | `1fac0a49880876917375fc65ca2cfbe062deee99f571348e3bead6b4198e5a5e` | Passed |
| T03 | `T03_business-travel-clarification_v01.mp4` | 00:39.323 | 3,502,424 | `b7a90f2b9c2669b4e7283a1597a13773c62d7f9bec7f41e05ff6e3bde3abe81e` | Passed |
| T04 | `T04_completeness-and-eligibility_v01.mp4` | 00:54.833 | 4,747,097 | `a4e466ee61c518dc0adf3027a1194cd6ebbf68f9acd7bae6aeee189686794ae0` | Passed |
| T05 | `T05_complimentary-benefits-and-bundles_v01.mp4` | 00:44.035 | 3,705,423 | `c18fb4d02ce4dd2c203bfc78627bb338086d645b2a999f349c8d4fb0a67ee6b6` | Passed |
| T06 | `T06_allowance-and-recorded-history_v01.mp4` | 01:00.365 | 4,418,402 | `658942461bbae6953894378daa65813c447f5eeba86d4e9277ed868ec87b63cb` | Passed |
| T07 | `T07_duplicate-and-amount-validation_v01.mp4` | 00:32.199 | 2,500,048 | `2f3abf0a9678d863cc8f8e58a0e6c01fe689a9ca37e2eda4b5f1a0949c28a468` | Passed |
| T08 | `T08_finalized-claim-lifecycle_v01.mp4` | 00:30.568 | 2,773,925 | `c8db2d7047d12e9521ff45e6be32d51de6ac039eeeb0331c4e5c4a50b54f994f` | Passed |
| SH | `JEV_showcase_v01.mp4` | 05:12.726 | 23,619,463 | `5df09ec4ba43759ba242647f656500cb740ab957df09fa5064e1ce60684f1bba` | Passed |

The nine MP4s total 51,946,930 bytes. They contain one 1920×1080 H.264 video track each and no audio. Visible captions and time-aligned WebVTT files accompany each export. The [video index](VIDEO_INDEX.md#finished-thematic-videos-and-showcase) records caption paths, codecs and chapter starts. The files are listed as Release assets in the manifest.

## Verification and editorial choices

- Reopened each MP4 from disk and played it through to the final frame in Edge. Checked 78 annotated beats during playback and reconciled every WebVTT cue with its rendered segment. Confirmed frame dimensions and a single AVC video track in every MP4.
- Reviewed rendered input, receipt, decision and allowance checkpoints for readable annotations, sufficient hold time and evidence attribution. Detail views crop genuine app screens and are labeled. Comparison frames place captured excerpts together and add editorial labels beneath them.
- The thematic cuts use shared questions, transitions and evidence comparisons to connect the individual cases. The showcase follows the planned seven sections. D08 preserves the unreliable initial `UNRELATED` result, the ordinary-commute clarification and the reliably unrelated revision. J3 remains advisory and J4 measures answer completeness separately from eligibility.
- D12 shows A, B and C for the same employee and period, then compares B's recorded INR 10,000 with the current INR 4,000. D15 preserves the distinction between disabled or unavailable UI actions and an editorial summary of actual local endpoint HTTP receipts.
- App screens are synthetic, and the edits contain no unrelated desktop, credentials or private operational data. Any prospective payment wording in original app footage is paired with the evaluation's processing eligibility scope. The demo made no payments.
- Verified hashes for all 16 accepted raw scenario recordings, all 15 Phase 6 MP4s and their WebVTT sidecars. Review frames and playback receipts are retained privately.
- The metadata writer stopped after encoding T01, T02, T03, T04, T05, T06, SH. Metadata was recovered from the untouched MP4s and their original caption files. Each recovered export then passed independent playback and track verification.

## Source timecodes

Times on the left are in the final exports. Raw clip times are in minutes, seconds and milliseconds and refer to the named source in the [raw recording inventory](VIDEO_INDEX.md#local-recording-inventory). Screenshot holds have no source timecode because they use the listed PNG. Editorial frames identify their supporting recorded evidence.

### T01 · Why the purpose matters for Wellness

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:07.039 | `D01_02-initial-input.png` |
| 00:07.039–00:14.027 | `D02_02-initial-input.png` |
| 00:14.027–00:24.004 | `D01_03-initial-decision.png`, `D02_03-initial-decision.png` · source detail |
| 00:24.004–00:31.113 | Editorial card · D01-1 and D02-1, consolidated report |
| 00:31.113–00:42.002 | `D01_03-initial-allowance-after.png`, `D02_03-initial-allowance-after.png` · source detail |

### T02 · How the policy routes phones, fitness watches and tablets

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:10.873 | `D03_03-initial-decision.png` |
| 00:10.873–00:16.460 | D04a raw `00:15.150–00:17.650`, then a held frame |
| 00:16.460–00:23.163 | D04b raw `00:02.180–00:04.600`, then a held frame |
| 00:23.163–00:31.034 | `D04_05-revision-decision.png` |
| 00:31.034–00:39.006 | `D05_03-initial-decision.png` |
| 00:39.006–00:49.053 | Editorial card · D03–D05, consolidated report |

### T03 · From vague travel to a supported business purpose

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:07.015 | `D06_03-initial-decision.png` |
| 00:07.015–00:14.018 | `D06_03-initial-available-actions.png` |
| 00:14.018–00:22.010 | `D06_04-revision-input.png` · source detail |
| 00:22.010–00:31.593 | `D06_05-revision-decision.png` |
| 00:31.593–00:39.323 | D06 raw `00:42.900–00:44.400`, then a held frame |

### T04 · A complete answer can still establish an ineligible purpose

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:06.006 | Editorial card · D07–D08, consolidated report |
| 00:06.006–00:14.005 | `D07_05-revision-decision.png` |
| 00:14.005–00:21.035 | `D07_06-outstanding-question.png` |
| 00:21.035–00:29.036 | `D08_03-initial-decision.png` |
| 00:29.036–00:37.013 | `D08_04-revision-input.png` · source detail |
| 00:37.013–00:46.020 | `D08_05-revision-decision.png` |
| 00:46.020–00:54.833 | Editorial card · D07-2 and D08-2, consolidated report |

### T05 · Complimentary benefits and inseparable bundles

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:07.002 | `D09_02-initial-input.png` |
| 00:07.002–00:14.019 | `D09_03-initial-allowance-after.png` |
| 00:14.019–00:20.041 | Editorial card · D09 and D10, consolidated report |
| 00:20.041–00:28.760 | `D10_03-initial-decision.png` |
| 00:28.760–00:35.010 | D10 raw `00:15.350–00:17.860`, then a held frame |
| 00:35.010–00:44.035 | `D10_05-inability-summary.png` |

### T06 · How allowance limits and historical balances work

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:08.013 | `D11_D11-decision.png` |
| 00:08.013–00:15.024 | `D12_A-input.png` |
| 00:15.024–00:22.018 | `D12_A-allowance-after.png` |
| 00:22.018–00:30.010 | `D12_B-receipt.png` · source detail |
| 00:30.010–00:38.004 | `D12_C-receipt.png` |
| 00:38.004–00:49.012 | `D12_B-historical-after-C-decision.png`, `D12_current-balance-after-reopening-B.png` · source detail |
| 00:49.012–01:00.365 | Editorial card · D11 and D12, consolidated report |

### T07 · Duplicate invoice and amount checks at admission

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:06.175 | Editorial card · D13-1 and D14-1, consolidated report |
| 00:06.175–00:14.004 | D13 raw `00:05.680–00:07.940`, then a held frame |
| 00:14.004–00:22.015 | `D14_amount-validation-receipt.png` · source detail |
| 00:22.015–00:32.199 | `D14_empty-claim-list.png` |

### T08 · Finalized claims stay intact

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:07.005 | `D15_finalized-actions.png` |
| 00:07.005–00:16.121 | Editorial card · D15-1 and D15-2 local endpoint receipts |
| 00:16.121–00:23.004 | D15 raw `00:15.400–00:17.750`, then a held frame |
| 00:23.004–00:30.568 | Editorial card · D15-1 and D15-2, consolidated report |

### SH · How JEV Expenses evaluates a reimbursement claim

| Output time | Evidence source or editorial reference |
| --- | --- |
| 00:00.000–00:08.018 | Editorial card · Consolidated report, objective and responsibilities |
| 00:08.018–00:18.029 | `D01_02-initial-input.png` |
| 00:18.029–00:30.014 | `D01_03-initial-decision.png` |
| 00:30.014–00:39.028 | `D02_02-initial-input.png` |
| 00:39.028–00:51.009 | `D01_03-initial-decision.png`, `D02_03-initial-decision.png` · source detail |
| 00:51.009–01:01.003 | Editorial card · D01–D02, consolidated report |
| 01:01.003–01:15.031 | `D01_03-initial-allowance-after.png`, `D02_03-initial-allowance-after.png` · source detail |
| 01:15.031–01:22.012 | `D06_03-initial-decision.png` |
| 01:22.012–01:30.039 | `D06_04-revision-input.png` · source detail |
| 01:30.039–01:39.006 | `D06_05-revision-decision.png` |
| 01:39.006–01:46.001 | `D07_05-revision-decision.png` |
| 01:46.001–01:52.005 | `D07_06-outstanding-question.png` |
| 01:52.005–01:59.005 | `D08_03-initial-decision.png` |
| 01:59.005–02:06.002 | `D08_04-revision-input.png` · source detail |
| 02:06.002–02:15.039 | `D08_05-revision-decision.png` |
| 02:15.039–02:22.074 | `D09_02-initial-input.png` |
| 02:22.074–02:29.029 | `D09_03-initial-allowance-after.png` |
| 02:29.029–02:37.270 | `D10_03-initial-decision.png` |
| 02:37.270–02:43.008 | D10 raw `00:15.350–00:17.860`, then a held frame |
| 02:43.008–02:50.001 | `D10_05-inability-summary.png` |
| 02:50.001–03:01.007 | `D11_D11-decision.png` |
| 03:01.007–03:10.018 | `D12_A-input.png` |
| 03:10.018–03:20.007 | `D12_A-allowance-after.png` |
| 03:20.007–03:30.003 | `D12_B-receipt.png` · source detail |
| 03:30.003–03:40.014 | `D12_C-receipt.png` |
| 03:40.014–03:54.002 | `D12_B-historical-after-C-decision.png`, `D12_current-balance-after-reopening-B.png` · source detail |
| 03:54.002–04:05.093 | Editorial card · D11 and D12, consolidated report |
| 04:05.093–04:13.000 | D13 raw `00:05.680–00:07.940`, then a held frame |
| 04:13.000–04:21.009 | `D14_amount-validation-receipt.png` · source detail |
| 04:21.009–04:28.015 | `D15_finalized-actions.png` |
| 04:28.015–04:38.054 | Editorial card · D15-1 and D15-2 local endpoint receipts |
| 04:38.054–04:45.015 | D15 raw `00:15.400–00:17.750`, then a held frame |
| 04:45.015–04:57.011 | Editorial card · Consolidated report, accounting |
| 04:57.011–05:12.726 | Editorial card · Consolidated report, scope and payment boundary |

These exports are listed in the [Release manifest](RELEASE_MANIFEST.json). The [mastered narrated edition](VIDEO_INDEX.md#mastered-narrated-edition-v02) is included in the same Release. All Release download links were verified.
