---
description: Vietsub a Chinese video (transcribe speech or OCR burned-in zh subtitles -> Claude translates vi -> burn/mux subtitles; on-screen text on request; optional Vietnamese AI dub). Resumes automatically if the project already exists.
argument-hint: <video path> [project-id] [glossary path]
---

Vietsub: $ARGUMENTS

Follow the workflow and translation rules in `CLAUDE.md`.

Project id: use the one given, otherwise derive a short kebab-case id from the video file name.
Glossary: the one given, otherwise `glossaries/tft.yaml`.

Source: if the user says the video already has Chinese subtitles burned in, use `ocr` instead of
`transcribe` (see CLAUDE.md "Nguồn phụ đề"). If they want the Chinese voice replaced by a Vietnamese
AI voice, run `dub` after approval (CLAUDE.md "Lồng tiếng Việt").

Bilibili link instead of a file (`bilibili.com/video/BV...`, `b23.tv/...`): use `fetch`, translate,
and let the user watch on the web via `serve` + userscript (CLAUDE.md "Xem trên Bilibili").

Resume rule: if `projects/<id>/` exists, run `python scripts/vietsub.py status --project <id>`
and continue from the reported stage — never re-transcribe/re-OCR or re-translate finished chunks.
