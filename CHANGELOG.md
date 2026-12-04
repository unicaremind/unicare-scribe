# Changelog

## v0.3.0 (2026-12-04)

- Initial public open-source release under Apache-2.0.
- Deterministic outpatient clinical dictation core (`evidence.py`, `composer_guard.py`, `template.py`, `qc/`).
- No-HIS outpatient draft workbench with follow-up visit support, optional browser-local encrypted plan history (WebCrypto AES-256-GCM), and rule-based identifier masking.
- Three automated architectural gates (`check_no_kernel_import.py`, `check_template_overlay.py`, `check_prompt_hash.py`) and open-source hygiene CI guard.
- Companion doctor-facing clients (WeChat MiniProgram & Web PC sidebar) decoupled into `unicare-doctor-assistant`.
