---
description: Vietsub a Chinese video (transcribe zh -> Claude translates vi -> burn/mux subtitles). Resumes automatically if the project already exists.
argument-hint: <video path> [project-id] [glossary path]
---

Vietsub: $ARGUMENTS

Follow the workflow and translation rules in `CLAUDE.md`.

Project id: use the one given, otherwise derive a short kebab-case id from the video file name.
Glossary: the one given, otherwise `glossaries/tft.yaml`.

Resume rule: if `projects/<id>/` exists, run `python scripts/vietsub.py status --project <id>`
and continue from the reported stage — never re-transcribe or re-translate finished chunks.
