# Architecture Decision Records

Use ADRs for decisions that affect component boundaries, protocols, persistent data, deployment compatibility, or contributor/agent workflow.

## Format

Create `NNNN-short-title.md` with:

- status and date;
- context and constraints;
- decision;
- consequences and rejected alternatives;
- compatibility, rollout, and rollback when applicable.

Do not rewrite accepted history. Supersede an ADR with a new numbered record and link the two.

## Index

- [0001 — Repository-owned development workflow](0001-repository-owned-development-workflow.md)
- [0002 — Publish BME688 calibration state as a balena device tag](0002-bme688-calibration-device-tag.md)
- [0003 — Migrate on-device ASR to NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD via ONNX Runtime](0003-parakeet-tdt-onnx-asr.md)
- [0004 — Remove user speech audio persistence and upload (pure in-memory ASR pipeline)](0004-remove-speech-audio-upload.md)

