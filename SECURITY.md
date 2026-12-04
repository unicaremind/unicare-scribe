# Security Policy

## Reporting a Vulnerability

Please do **not** open public GitHub issues for suspected security vulnerabilities or PHI/PII leakage risks.

Report vulnerabilities privately via GitHub Security Advisories (`Security -> Advisories -> Report a vulnerability`) in this repository. Include reproduction steps, affected versions, and impact. We aim to acknowledge reports within 48 hours.

## Clinical & Data Safety Boundaries

- Never commit real patient audio, transcripts, clinical notes, API keys, or internal server addresses to this repository.
- External ASR/LLM endpoints must use HTTPS in non-local environments; credentials are never sent to the browser.
- `unicare-scribe` is a deterministic clinical documentation drafting tool and is **not** a clinical decision support system (SaMD). All generated drafts require explicit physician review and confirmation.
