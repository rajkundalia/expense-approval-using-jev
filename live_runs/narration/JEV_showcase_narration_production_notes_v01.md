# Narrated showcase v01 production notes

**Historical production record.** The independently reviewed mastered v02 is published in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1). The v01 MP4 and WAV below identify historical files by checksum. The 05:12.726 narrated edition carries the accepted silent picture, visual annotations and burned-in captions. The 1920 × 1080 H.264 video was stream-copied. It has one English mono AAC track at 48 kHz and 128 kbps. The separate mono WAV master is 24 kHz, 16-bit PCM. The narration is voice only.

## Voice and editing

- Approved Kokoro v1.0 `am_michael`, American English (`en-us`), at the audition's 1.00× synthesis speed. Synthesis ran locally with kokoro-onnx 0.6.1, ONNX Runtime 1.32.0 and the eSpeak NG phonemizer. Sentences and clauses were shortened or repositioned within the edit where needed while retaining the approved speech rate.
- JEV uses the explicit IPA override `/dʒɛv/`, rhyming with “rev.” The possessive adds `/z/`. The three rendered phoneme inputs were checked at 00:18.400, 02:50.550, 05:02.794. J1–J4 and HTTP are read as separate letters and numbers as applicable. Amounts are read in rupees. Written source captions retain their original spelling.
- Narration phrases use short edge fades and restrained level matching. The WAV peak was -3.23 dBFS and decoded AAC peak was -3.26 dBFS. Phrase RMS ranged from -24.1 to -21.5 dBFS.
- The model card identifies Apache 2.0 for the Kokoro model and the ONNX wrapper uses MIT. Publication credits can identify the voice as synthetic. Model or runtime redistribution would require retaining applicable license and notice files. [Kokoro model card](https://huggingface.co/hexgrad/Kokoro-82M) · [Voice list](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md) · [ONNX wrapper](https://github.com/thewh1teagle/kokoro-onnx)

## Verification

- Reconciled the narration with the demonstration report, the 34 visual cues and the Phase 7 source timecodes. Reviewed J1/J2 semantic interpretation and reliability, advisory J3/J4, Python's financial and lifecycle authority, D07's unanswered follow-up, D08's reliable restriction, D12's historical and current balances, D15's local receipt provenance, and the no-payment and selected-run scope.
- The 7,238 video packet payloads and timestamps matched the silent source. The new container derives frame durations from those timestamps. FFmpeg decoded the complete picture and audio streams. The decoded AAC matched the master at all 74 speech cues. All cue gaps in the WAV were silent.
- Edge played continuously through the final frame in an accelerated QA pass and observed 74 caption displays and audio activity in 74 speech windows. WebVTT and SRT share text and timings, use at most two 42-character lines per cue, and stay at or below 21 characters per second before timestamp rounding. The WebVTT's placement leaves room for the burned-in source captions. SRT placement follows the playback application's settings.
- Pronunciation verification used the phoneme inputs and the decoded output alignment. This check records the original v01 technical verification.

Source references are the [silent showcase and captions in the video index](../VIDEO_INDEX.md#finished-thematic-videos-and-showcase), [Phase 7 source map](../PHASE_7_VIDEO_PRODUCTION_REPORT.md#sh--how-jev-expenses-evaluates-a-reimbursement-claim), and [consolidated report](../DEMONSTRATION_REPORT.md).

## Checksums

| File | Bytes | SHA-256 |
| --- | ---: | --- |
| `JEV_showcase_narrated_v01.mp4` | 27,539,296 | `2b990ba5d9b61696b74f7290b99dc2c4a1c306d45d64cffa9387fe4040912f46` |
| `JEV_showcase_narration_v01.wav` | 15,010,892 | `0fe745bd1fae179e0fefd8c1d8ddc3331b8a8a71c6abeffdfe3dd766de6f9f83` |
| `JEV_showcase_narrated_v01.srt` | 6,071 | `d1f54056a4f064ea080c8a005350bb098ba8a45b6db14596d85e0e6089954b37` |
| `JEV_showcase_narrated_v01.vtt` | 6,532 | `8cef98948710005f0670bfd4980a0c46bcf82700f18e12635ce02da603d50c8a` |
| `JEV_showcase_narration_v01.md` | 5,458 | `57b82d8aefb01cdfb5afac782b334d7ec9af89e38b0f1afee2bd618b4d1e62a4` |
| `JEV_showcase_v01.mp4` | 23,619,463 | `5df09ec4ba43759ba242647f656500cb740ab957df09fa5064e1ce60684f1bba` |
| `JEV_showcase_v01.vtt` | 3,814 | `93e6afe9c14f7f78f9692a01422cc55202e23d54dfc7ddd67ca3d6adf004db4d` |

The 16 accepted raw recording hashes and all 24 accepted silent MP4/WebVTT pairs matched their recorded hashes. The original pilot WAV also matched. Production used no additional JEV provider attempts, application or database writes, or external publication.
