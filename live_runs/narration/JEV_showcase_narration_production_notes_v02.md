# Narrated showcase v02 mastering notes

The mastered edition runs **05:12.726**. It uses the approved Michael narration from the original v01 WAV. Mastering changed the audio level and dynamics. The existing narration recording, delivery, edits, pauses and subtitle timing carry through to v02. The [v01 production notes](JEV_showcase_narration_production_notes_v01.md) retain the voice settings, pronunciation, licensing and source references.

## Mastering and measurements

FFmpeg applied a 1.7:1 RMS compressor with a −20 dBFS threshold, soft knee, 8 ms attack and 90 ms release. It added 9.45 dB of gain, then used a lookahead limiter at 192 kHz with a −1.6 dBFS ceiling, 5 ms lookahead, 65 ms release and delay compensation. The master is mono 48 kHz, 24-bit PCM. The MP4 uses mono 48 kHz AAC at 128 kbps with the original H.264 video stream copied directly.

| Source | Integrated loudness | True peak | Loudness range |
| --- | ---: | ---: | ---: |
| v01 MP4 | −25.1 LUFS | −3.1 dBTP | 5.5 LU |
| v02 mastered WAV | −17.3 LUFS | −1.6 dBTP | 5.1 LU |
| v02 MP4, decoded AAC | −17.3 LUFS | −1.6 dBTP | 5.1 LU |

## Verification

- Measured each complete audio stream with FFmpeg's EBU R128 loudness and true-peak meter. Both v02 outputs had a measured sample peak of −1.6 dBFS and zero full-scale samples.
- The mastered WAV retained the original duration. Waveform comparison found zero sample offset at 48 kHz in all 74 speech windows, in both the WAV and decoded AAC. The 14,661 AAC packet timestamps and durations matched v01.
- All 7,238 encoded video packet payloads and their timestamps matched v01 and the accepted silent source. The v02 video decoded end to end.
- The same captions and [timestamped script](JEV_showcase_narration_v01.md) serve both editions. The [Release assets](../VIDEO_INDEX.md#mastered-narrated-edition-v02) include the WebVTT and SRT sidecars under the v02 name. Both subtitle checksums matched the accepted v01 record.

| v02 file | Bytes | SHA-256 |
| --- | ---: | --- |
| `JEV_showcase_narrated_v02.mp4` | 27,611,792 | `3368eb6c1322aa15e3a9cd939b4d17d69a46b50f3fc221898f68dcf064adbc43` |
| `JEV_showcase_narration_v02.wav` | 45,032,646 | `283623591f7ef47af2a5c44e695319182a41e8be0d5fafe645e30c01dc55535a` |

Mastering and verification ran locally using the existing audio. The v01 checksum record and the v02 mastered WAV are preserved. Mastering used zero additional JEV provider calls. The mastered showcase is published in [GitHub Release jev-evaluation-v1](https://github.com/rajkundalia/expense-approval-using-jev/releases/tag/jev-evaluation-v1). The MP4 and both caption download links were verified.
