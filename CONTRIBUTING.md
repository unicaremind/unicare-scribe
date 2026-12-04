# Contributing to unicare-scribe

Thank you for your interest in contributing to `unicare-scribe`!

## Development Setup

```bash
pip install -e ".[dev]"
```

## Required Quality Gates

Before opening a Pull Request, ensure all three architectural gates and test suites pass:

```bash
make gates          # Independence / template overlay / prompt SHA-256 gates
make test           # Unit tests
make browser-test   # Browser script & WebCrypto tests (Node 20+)
make package-smoke  # Wheel build & out-of-tree startup verification
```

## Key Architectural Rules

1. **Zero `unicare-os` runtime dependency**: `services/core/unicare_scribe` must never import `kernel.*` or `unicare_sdk.*`.
2. **SaMD boundary**: QC rules only verify physician-dictated content, explicit selections, and template-mandated required fields—never clinical knowledge or automated ICD coding.
3. **No secrets or real PHI**: Use synthetic fixtures only; never commit API keys, tokens, or real clinical records.

## License

By contributing, you agree that your contributions will be licensed under the Apache License 2.0.
