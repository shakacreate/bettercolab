# BetterColab verification · 2026-12-17

- Exact BACKEND_SPEC §5 subset: **12 passed**. No substitutions, xfails or skips.
- Full clean-source pytest suite: **62 passed** (includes the 12), one non-failing Starlette TestClient deprecation notice.
- Python 3.12.16 on Linux (Dot cloud). Real Uvicorn loopback subprocess: health, configurable port, disconnected initial state, five template records, early rejection of an unpinned deploy with no allocation, no public docs route, rejection of unrelated browser origins.
- Offline fixtures exercise exact-byte and temporary-file blocks, an actual generated remote checker on an isolated local fixture, resuming only missing/corrupt weights, locked Git checkouts, idle release, unload-before-load, local output and optional backups, WebSocket events, public API protocol mocks, native OAuth PKCE loopback, resolver, artifact checksums and receipt handling.
- The recipe resolver was run in its default offline-plan mode. Its GitHub/Hugging Face metadata paths were tested against controlled HTTP responses. The live Colab integration script was run only in its no-allocation dry-run mode.
- **Not verified in this release:** native Windows binary build or launch, real Google login/Drive mount/SSH, real Colab GPU render, or fitness of the original example pins/workflows. No user account, Windows PC, CU, or real Google runtime was used.
- All five supplied examples are marked `template_needs_pin`. No entry is represented as `verified_for_gpu`.

See apps/backend/README.md for the distinct candidate-resolution and opt-in live promotion steps.
