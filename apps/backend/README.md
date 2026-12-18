# BetterColab Windows sidecar backend

FastAPI + Uvicorn, Python 3.11+, only bound to `127.0.0.1` (default port 8765). This back end does not contain a desktop UI. Keep the project-level `docs/` and `shared/` alongside `apps/` when unpacking. The two original files superseded by the later model ID and recipe-status instruction are saved in `docs/original-contract/`. The versioned API and WebSocket schemas are under `shared/schemas/`.

## Local development and build

Run from `apps/backend` in an isolated virtual environment:

```sh
python -m pip install ".[test]"
python -m pytest
python -m bettercolab_backend.main --port 8765
```

For a native x64 Windows build, install the pinned build extra and use the included PowerShell script:

```powershell
python -m pip install ".[build]"
./scripts/build-sidecar.ps1
# Add -CopyToTauri only in a source tree where that target directory is desired.
```

The output is `dist/bettercolab-backend-x86_64-pc-windows-msvc.exe`. In Tauri, use `binaries/bettercolab-backend` as the `bundle.externalBin` base, without the architecture suffix. Frozen artifacts include the exact schema/catalog files and the small remote verification/downloader Python helpers as source. This script must be run on x64 Windows, not Linux.

## Google authorization and runtime

- Prefer the official Google Cloud CLI (gcloud) on PATH for desktop binding. With no custom client file, the default route uses Google's browser flow, an isolated temporary Google CLI profile and the four scopes in the [official Colab CLI documentation](https://github.com/googlecolab/google-colab-cli#global-options). The OS keyring stores only this application's credentials. No global ADC file, Colab CLI token store, browser cookies, or third-party OAuth client secrets are borrowed. Locked credential store, unavailable CLI, cancelled consent, denied scope, or unreadable assignment list cannot produce a successful binding. A successful identity + read-only Colab assignments request is not a GPU allocation. See [setup and proxy guide](../../docs/GOOGLE_AUTH.md).
- Advanced installations can set `BETTERCOLAB_GOOGLE_OAUTH_CONFIG` to an authorized Google Desktop OAuth client JSON file, or place it at `~/.bettercolab/google-oauth-client.json`. Do not commit private configuration or tokens. Custom OAuth keeps PKCE, a random state, and an ephemeral loopback-only callback.
- Leave `networkProxyUrl` empty for the system/environment proxy or set an HTTP(S) proxy with optional port, not credentials or a URL path. The setting applies to the sidecar's external HTTP/WSS operations and its gcloud child; the browser has its own network configuration. Local REST, OAuth callbacks and inference do not use the remote proxy. The desktop proxy is never passed to Colab. For model weights the cloud VM needs its own access to the upstream publisher.
- Install the Windows OpenSSH client, or use the OS-appropriate OpenSSH client during development. The service and forwarding endpoints are local-only. The user's Google account must permit the requested Colab GPU and SSH access. In particular, free runtimes with no positive compute-unit balance do not permit SSH or remote controls under the [Colab FAQ](https://research.google.com/colaboratory/faq.html).
- Local tests do not log in, allocate an instance, consume credits, or connect to a user's computer. For a separately authorized live check, see `python scripts/colab_integration.py --help`. The script defaults to dry run and requires explicit opt-in for a live allocation.
- The Native provider uses Google's first-party protocol as implemented by the pinned [official CLI](https://github.com/googlecolab/google-colab-cli/tree/v0.8.1); not every endpoint used by that implementation is a documented stable public REST API. The cloud protocol can change independently of this application.

## Model storage, cleanup and remaining validation

- When a download or resume sends `backupLocal: true`, the sidecar first verifies remote weights, then streams them into its own `<state>/models` directory. It checks exact length and any catalog SHA-256 before atomic publication; never selects the artwork folder. Partial mirror transfers resume only when a trusted digest is available. Without `backupLocal`, only Drive is used.
- Uninstall accepts catalog model/variant IDs and a scope, never a file path. Only exact files in that variant's dedicated namespace and their `.part/.tmp/.aria2` siblings are considered. Scope `local` is usable offline and returns a local verification report, not a Drive gate. Drive/both require an existing connected runtime. Concurrent downloads, active jobs/models, unsafe links or overlapping output directories are refused. There is no cross-store filesystem transaction: if a remote failure interrupts a request, re-verify before retrying; missing files make retries idempotent.
- App cache maintenance clears scan/log caches and known abandoned atomic-config temp files, not finished works, weights, tokens or recipes. Reset requires a disconnected runtime and keeps localOutputDir.
- All five bundled recipes remain templates until verified on an actual GPU. See [per-model pin evidence and limitations](../../docs/RECIPE_PIN_AUDIT.md). Remote metadata and a working fixture do not prove a production model can render on a real account.

## Resolve a template, then verify it on a GPU

This is a two-step evidence process; fetching a real Git SHA and HEAD size does not prove a workflow renders.

1. Run `python scripts/recipe_pin_resolver.py --help`. The default reports a plan. In resolve mode select one model, resolve public GitHub stable tags to immutable commits, obtain pinned Hugging Face file sizes via HEAD, and write a **new** candidate JSON. Set explicit upstream refs or file URLs where the template's sources do not exist. Use the resolver output as a *candidate*, not a verified release.
2. Set `BETTERCOLAB_CATALOG_PATH` to the candidate and start the backend. A staged template can go through the Manifest Gate, whereas the unresolved bundled example cannot start a download or deploy. Make sure the engine-compatible workflow, a complete exact dependency lock, and the matching Drive weights are available. Use the integration script's explicit render and receipt options for a real run. It does not download weights implicitly.
3. Only after the script successfully renders, verifies the returned artifact, and confirms its instance was released, pass that local receipt back to the resolver to write a **new** catalog marked `verified_for_gpu` for that recipe. The receipt ties an actual test to the manifest bytes, variant, task and GPU used. It is not a cryptographic attestation, nor evidence that all other variants and workflows passed.

Some supplied templates refer to files or dependency sets that are not complete. Git pin and HEAD resolution cannot add missing components, turn a research model into a supported wheel set, or invent a ComfyUI graph. See `scripts/audit_catalog.py --online` for a read-only upstream pin diagnostic. Neither audit nor resolver mode uses a Google account or requests Colab compute.

For example, in PowerShell from `apps/backend`:

```powershell
# Offline preview, only lists the planned sources.
python scripts/recipe_pin_resolver.py --model minimax-h3
# Public metadata requests; refuses an existing output path.
python scripts/recipe_pin_resolver.py --resolve --model minimax-h3 --output candidate.json
$env:BETTERCOLAB_CATALOG_PATH = (Resolve-Path candidate.json).Path
python -m bettercolab_backend.main
```

If a source cannot be resolved, the tool stops without publishing a partial catalog. Add `--pin OWNER/REPO=TAG_OR_SHA` or `--weight MODEL/VARIANT/FILE_ID=HF_URL` only for an explicitly reviewed source. `--model` limits the candidate to the selected model(s). After preparing and checking weights, a separate local terminal can run the following **only when you intend to use real Colab units**:

```powershell
python scripts/colab_integration.py --live --allow-cu --login --gpu A100_40G --render-request job.json --catalog candidate.json --receipt-out gpu-receipt.json
python scripts/recipe_pin_resolver.py --catalog candidate.json --receipt gpu-receipt.json --output verified-catalog.json
```

`job.json` contains the exact API fields `modelId`, `variantId`, `taskId` and `params`. No instance is requested if the backend is serving different candidate manifests or already has an active runtime. A failed Drive weight gate prevents deployment and rendering; the test requests release of its instance before exiting. For an end-to-end render, the tested artifact and receipt must stay on the same machine through promotion.

### Workflow bindings for recipes without a built-in graph

A ComfyUI graph, in API JSON format, can be supplied at
`~/.bettercolab/workflows/<modelId>/<variantId>/<engineCommit>/<taskId>.json`.
Use complete values such as `"$param.prompt"`, `"$param.seed"` or
`"$file.<file-id>"` where needed, and match node names to the locked engine's
capabilities. This graph is local configuration, not a new manifest field.
MiniMax H3 needs a graph and weight roles from the same compatible integration;
the example folder is not sufficient to claim H3 video works. For native custom
engines, use a reviewed pinned driver compatible with the worker's explicit
adapter protocol, not an unpinned installation script.
