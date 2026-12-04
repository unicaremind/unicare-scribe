# unicare-scribe

[中文说明](README.md)

Deterministic outpatient clinical dictation engine — **evidence-anchored core + no-HIS draft workbench**.

## Overview

`unicare-scribe` converts a physician's outpatient voice dictation into a structured, reviewable clinical note draft while enforcing strict clinical safety boundaries:

- **Outpatient, physician-only dictation**: Built for single-speaker clinical dictation during outpatient consultations.
- **Zero runtime coupling**: Runs independently with zero dependency on `unicare-os` (enforced in CI by `scripts/check_no_kernel_import.py`).
- **Evidence-anchored & deterministic**: Extracted candidates must anchor verbatim to transcript spans (`evidence.py`, `domain/facts.py`). Note rendering uses deterministic base/overlay templates and token-subset + medication-relation anti-hallucination guards (`composer_guard.py`) rather than freeform LLM rewriting.
- **SaMD-safe QC boundary**: Quality-control rules check only what the physician dictated, explicitly selected, or template-mandated required fields—never clinical decision support or automated ICD coding.
- **Versioned prompts & contracts**: Prompts are SHA-256 pinned in `prompts/manifest.json` (`scripts/check_prompt_hash.py`); F1 DTOs and JSON Schemas live in `contracts/v1/`.

## Companion Frontend

Doctor-facing clients (WeChat MiniProgram and Web PC sidebar) live in **[unicare-doctor-assistant](https://github.com/unicaremind/unicare-doctor-assistant)** and connect to this engine via `/assistant/scribe`.

## Quickstart

```bash
pip install -e ".[dev]"
make init-local  # Generate a local dev account in .local/scribe/accounts.json
make serve       # Start local workbench at [http://127.0.0.1:8080](http://127.0.0.1:8080)
```

## Quality Gates & Testing

```bash
make gates          # Zero-coupling / template overlay / prompt SHA-256 gates
make contracts      # Schema & DTO contract verification
pytest -q           # Full Python test suite (Core, HTTP, JWT, QC, Memory)
make browser-test   # Browser privacy masking & WebCrypto storage tests (Node 20+)
make test-ui        # Review workbench UI tests
make package-smoke  # Wheel build and out-of-tree startup verification
```

## Documentation

- [Documentation Index (zh-CN)](docs/README.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Running & Deployment Scope](docs/RUNNING.md)
- [F1 Executable Contracts](contracts/v1/README.md)

## License

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
