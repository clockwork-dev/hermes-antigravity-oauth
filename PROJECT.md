# Project: hermes-antigravity-oauth

## Architecture
- `antigravity-oauth` is an official-standard `model-provider` plugin for Hermes Agent.
- Bridges Google Antigravity OAuth subscriptions into Hermes Agent using the local `agy` CLI binary.
- Module boundaries:
  - `antigravity_oauth/__init__.py`: Plugin entry point, `AntigravityOAuthProfile`, provider registration, desktop dashboard account status, auth lifecycle methods.
  - `antigravity_oauth/client.py`: `AntigravityClient`, subprocess management, keyring caching, length-prefixed message fingerprinting, worker lock.
  - `antigravity_oauth/models.py`: Model catalog, context windows, capability flags (`supports_reasoning`, `supports_vision`, `supports_tools`), `picker_catalog`, catalog cache invalidation.
  - `antigravity_oauth/prompt.py`: Message formatting, tool definitions, pointer-free structural hash tool schema caching, full digest message fingerprints.
  - `antigravity_oauth/stream.py`: Hot streaming path, NDJSON parsing, `<tool_call>` extraction, reasoning chunks, thinking tokens accounting.
  - `antigravity_oauth/process.py`: Process spawning (cross-platform), environment isolation, token synchronization, `_force_rmtree()`.
  - `antigravity_oauth/usage.py`: Quota retrieval, usage parsing, cost calculation.
  - `plugin.yaml`: Manifest declaration, requirements, capabilities.
  - `tests/`: Pytest suite for unit, invariant, and integration testing.

## Code Layout
```
hermes-antigravity-oauth/
├── plugin.yaml
├── AGENTS.md
├── GEMINI.md
├── PROJECT.md
├── antigravity_oauth/
│   ├── __init__.py
│   ├── client.py
│   ├── models.py
│   ├── prompt.py
│   ├── stream.py
│   ├── process.py
│   └── usage.py
└── tests/
    └── test_antigravity_oauth.py
```

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | R1.1 Hermes & agy Update & Probe | Check & update Hermes and agy locally (Windows) and remotely on Linux (hermes-test). Record logs, versions, help, models, /usage. | M0 | R1 |
| 2 | R1.2 Compatibility Audit | Audit fresh Hermes Core (base.py, web_server_oauth.py, etc.) and agy CLI/protocols to produce precise specification. | M1 | R1, R2 |
| 3 | R1.3 Performance Audit | Audit hot paths: binary resolution, keyring checks, isolation setup, stream text buffer, tool parsing, fingerprint hashing. | M2 | R3 |
| 4 | R2.1 Model Catalog & Capabilities | Update models, capabilities, EFFORT_LEVELS, aliases, vision/aux model resolution, picker catalog, cache invalidation. | M3 | R2 |
| 5 | R2.2 Dashboard & Auth Lifecycle | Implement subprocess/network-free `account_status()`, `account_card`, `setup_status()`, `external_auth_evidence()`, credential refresh. | M3 | R2 |
| 6 | R2.3 Error Classification & Wire Protocol | Update `_classify_error` with latest agy error patterns and update stream event handling. | M3 | R2 |
| 7 | R3.1 Keyring & Binary Caching | Cache `resolve_antigravity_binary()` and OS keyring probes with short TTL + explicit invalidation while preserving zero-exfiltration. | M4 | R3 |
| 8 | R3.2 Fingerprint & Tool Optimization | Full content/tool_call digests for fingerprints; cache static `tools` JSON schema serialization; optimize isolation setup. | M4 | R3 |
| 9 | R3.3 Hot Streaming & Import Speed | Optimize text buffer, tool call delimiter matching, log error watcher polling, import speed. | M4 | R3 |
| 10 | R4.1 Invariants & Security | Verify Zero Secret Exfiltration, Hermes isolated account, token write-back 0600 permissions, ProviderProfile dataclass contract. | M5 | R4 |
| 11 | R4.2 Comprehensive Unit Tests | Expand pytest test suite to cover all new capabilities, optimizations, error patterns, and edge cases (100% pass rate). | M5 | R1-R4 |
| 12 | R4.3 Hermes Plugin Validation | `hermes plugins validate` with 0 warnings, 0 failures, security scan: safe on Windows and Linux. | M5 | R1-R4 |
| 13 | R4.4 Cross-Platform Linux Verification | Remote verification on `hermes-test` (hermesagent2) via SSH: validate plugin, run tests, verify systemd/env compatibility. | M5 | R1-R4 |

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M0 | Environment Audit & Update (`env-updater`) | Check & update Hermes and agy locally and on hermes-test; record CLI/API outputs. | none | DONE |
| M1 | Hermes & Antigravity Compatibility Audit (`hermes-auditor`) | Research & architecture spec for fresh Hermes Core and agy. | M0 | DONE |
| M2 | Performance & Systems Audit (`perf-auditor`) | Audit latency, subprocess overhead, streaming hot path, memory. | M0 | DONE |
| M3 | Native Integration Implementation (`integration-impl`) | Implement R2 features (models, capabilities, dashboard, auth lifecycle, wire protocol). | M1 | DONE |
| M4 | Performance & Resource Optimization (`optimizer-impl`) | Implement R3 optimizations (caching, digests, stream buffering, imports). | M2, M3 | DONE |
| M5 | Dual-Platform QA Verification & Hardening (`qa-verifier` + wave verifiers) | Pytest suite expansion, invariant audit, plugin validation, remote Linux validation. | M3, M4 | DONE |

## Interface Contracts
### Hermes Core ↔ ProviderProfile
- `ProviderProfile.account_status(hermes_dir: Path | None = None) -> AccountStatus`: Non-blocking, subprocess-free, network-free.
- `ProviderProfile.account_card(hermes_dir: Path | None = None) -> dict`: Card rendering metadata for Hermes Web UI / Dashboard.
- `ProviderProfile.setup_status() -> dict`: Status of setup and configuration.
- `ProviderProfile.external_auth_evidence() -> dict`: Evidence of external auth (file timestamps, sizes, existence).
- `ProviderProfile.model_capabilities(model: str) -> dict`: Returns capabilities dict including `supports_reasoning`, `supports_vision`, `supports_tools`, `context_window`, `model_family`.
- `ProviderProfile.invalidate_catalog_cache() -> None`: Clears dynamic model catalog caches.
- `ProviderProfile.resolve_aux_model(vision: bool = False) -> str`: Resolves aux model.
- `ProviderProfile.default_vision_model() -> str`: Returns default vision model.
- `ProviderProfile.get_max_tokens(model: str) -> int`: Returns max tokens for model.
- `ProviderProfile.get_usage_cost(...) -> float`: Cost calculation if applicable.

### AntigravityClient ↔ OS / agy Subprocess
- Zero Secret Exfiltration: No secret tokens in memory/logs. Keyring queries via metadata probes only.
- `resolve_antigravity_binary()`: Cached with TTL, invalidable.
- Keyring checks: Cached with TTL, invalidable.
- Tokens write-back: `sync_updated_isolated_tokens()` strictly syncs non-symlink token files with `0600` permissions.
