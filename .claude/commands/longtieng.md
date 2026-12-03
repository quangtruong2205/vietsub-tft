---
description: Lồng tiếng Việt cho video có sẵn phụ đề tiếng Trung (OCR sub cứng -> dịch -> duyệt -> dub giọng AI -> render).
argument-hint: <video path> [project-id] [--voice "Preset"]
---

Lồng tiếng Việt: $ARGUMENTS

Follow the workflow and translation rules in `CLAUDE.md`, with these choices fixed:

- Source: the video has Chinese subtitles burned in → `init` then `ocr` (NOT `transcribe`).
  Check `work/ocr_band.jpg` once.
- Project id: the one given, otherwise a short kebab-case id from the video file name.
  Glossary: `glossaries/tft.yaml` unless given.
- Resume: if `projects/<id>/` exists, run `status` and continue from the reported stage — never
  re-OCR or re-translate finished chunks.
- Translate chunk by chunk, then `build-script` and STOP for review as usual.
- After the user approves: `approve` → `subs` → `dub` (preset voice "Trúc Ly" (female) unless `--voice` was
  given; do not clone) → `render` (uses the dub automatically, keeps the Vietnamese subtitles burned in).
- Report: output path, duration, the dub's `sped_up` / `delayed>1s` numbers, and 1 line on the check frames.
