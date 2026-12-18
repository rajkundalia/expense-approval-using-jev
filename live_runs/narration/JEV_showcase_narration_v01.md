# How JEV Expenses evaluates a reimbursement claim

Final narration script · Showcase runtime 05:12.726 · Michael (Kokoro `am_michael`)

The ranges mark the rendered speech windows. Pauses between them leave time to read the footage. JEV is pronounced “Jev,” rhyming with “rev.” J1 through J4 are read as “jay one” through “jay four.” Amounts are spoken in rupees.

## The same purchase can lead to different decisions

| Speech window | Narration |
| --- | --- |
| 00:00.350–00:05.094 | What should an expense system infer from a receipt, and what should it decide by rule? |
| 00:08.350–00:16.318 | Start with a pair of running shoes. The employee requests two thousand five hundred rupees and says the shoes are for personal fitness. |
| 00:18.400–00:28.026 | JEV interprets the item and the stated purpose. Python applies the policy and controls eligibility, allowance use, and what happens to the claim. |
| 00:30.550–00:36.101 | Now the same shoes show up at the same price. This time, they're a gift for the employee's brother. |
| 00:39.550–00:47.505 | J1 still sees a Wellness item. J2 picks up that the shoes are for someone else. That purpose falls outside the policy. |
| 00:51.450–00:59.146 | Python checks confidence and the top-two probability gap. J3 gives an advisory estimate of policy support. |
| 01:01.550–01:10.030 | The personal fitness claim uses allowance when it becomes processable. The gift claim uses none. You can see the difference in the balances. |

## Clarification can support or rule out a claim

| Speech window | Narration |
| --- | --- |
| 01:15.400–01:20.253 | A taxi receipt documents a trip. The policy asks why it was necessary. |
| 01:22.350–01:28.043 | The reply supplies the missing link. The employee needed to attend a kickoff at a client's site. |
| 01:30.350–01:37.040 | The category assessment is reused. J2 reassesses the new explanation and supports the trip. |
| 01:39.400–01:44.076 | In the next claim, riding with colleagues still leaves the business reason unclear. |
| 01:46.450–01:50.864 | The claim still needs information. The second question stays unanswered. |
| 01:52.450–01:57.853 | J2's unrelated result fails both checks. Python asks for clarification. |
| 01:59.450–02:04.811 | The employee describes an ordinary commute. J2 can now reassess the purpose. |
| 02:06.300–02:14.956 | The revised J2 passes both checks, so Python restricts the claim. J4's advisory score measures answer completeness. |

## What the invoice actually charges

| Speech window | Narration |
| --- | --- |
| 02:16.050–02:20.622 | The mobile bill mentions streaming. The only charge is for cellular service. |
| 02:22.450–02:27.887 | Six hundred ninety-nine rupees come out of the mobile allowance, leaving fifty-one. |
| 02:29.500–02:36.088 | The phone and earbuds share one price. J1 finds mixed items. The app asks for itemization. |
| 02:37.650–02:42.198 | The employee gives the bundle price and reports they can't itemize it. |
| 02:43.400–02:48.552 | The claim goes to human review with its evidence intact and zero new model calls. |

## Allowance checks preserve the decision-time balance

| Speech window | Narration |
| --- | --- |
| 02:50.550–02:59.404 | Python checks the available balance before calling JEV. When a request exceeds it, Python records the restriction and leaves the balance intact. |
| 03:01.500–03:08.340 | Three invoices share one employee's annual allowance. Each submission is checked against the available balance. |
| 03:10.450–03:17.512 | Claim A qualifies for processing. Its charge brings the allowance from thirty thousand rupees to ten thousand. |
| 03:20.450–03:28.387 | Claim B asks for eleven thousand. Python stops it before semantic assessment and records the ten thousand available at the time. |
| 03:30.450–03:37.381 | Claim C qualifies and consumes another six thousand rupees. The employee now has four thousand left. |
| 03:40.550–03:49.953 | Reopen B and its explanation still shows ten thousand rupees. That was the balance when B was restricted. The current balance reflects claim C. |
| 03:54.500–04:01.347 | Only the two processable claims consumed allowance. B's restriction remains part of the decision history. |

## The server enforces admission and finalization

| Speech window | Narration |
| --- | --- |
| 04:06.000–04:11.971 | A new submission ID points to the same invoice line. The server rejects the duplicate. |
| 04:13.400–04:19.890 | The server also rejects requests above the invoice line amount. Here's the rejection receipt in the browser. |
| 04:21.450–04:27.078 | The recorded screen shows correction and cancellation are unavailable after finalization. |
| 04:28.550–04:36.904 | This summary comes from two local server receipts. Both returned HTTP four oh nine because the claim was finalized. |
| 04:38.500–04:43.308 | The original evidence survives both attempts, and the allowance balance holds steady. |

## What the demonstration establishes

| Speech window | Narration |
| --- | --- |
| 04:45.500–04:55.350 | We observed forty-two provider attempts in fifteen selected demonstrations. A representative model accuracy benchmark needs different evidence. |
| 04:57.550–05:09.000 | Processable means eligible for processing. The demo made zero payments. JEV's interpretation is recorded. Python governs eligibility, allowance, and claim state. |
