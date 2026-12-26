"""Explicit live Colab smoke test with opt-in manifest-driven downloads and generation.

Start a fresh backend separately. The default only prints the proposed steps.
Connectivity requires --live --allow-cu. To verify a candidate end to end, add
--render-request JOB.json --catalog CANDIDATE.json --receipt-out RECEIPT.json.
The backend must already serve the identical candidate manifest and have its
weights in Drive, unless --download-missing explicitly allows new weight writes.
There is no notebook or automatic Drive backup of generated artifacts.
Run without other clients: this command owns the fresh session it requests.
Receipts are local evidence of a successful test, not cryptographic attestation.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


GPU_TIERS = ("T4", "L4", "A100_40G", "A100_80G", "H100", "G4", "AUTO")


class SmokeFailure(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _load(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise SmokeFailure("JSON input contains duplicate keys")
            result[key] = value
        return result
    def invalid_constant(_):
        raise SmokeFailure("JSON input contains a non-finite number")
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)


def _manifest_digest(manifest):
    canonical = json.dumps({k: v for k, v in manifest.items() if k != "recipeStatus"},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                           allow_nan=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _selected_manifest(catalog, model_id):
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        raise SmokeFailure("Candidate JSON must be a catalog containing models")
    matches = [row for row in catalog["models"] if isinstance(row, dict) and row.get("id") == model_id]
    if len(matches) != 1:
        raise SmokeFailure("Exactly one candidate manifest must match the requested model")
    return matches[0]


def _render_inputs(options):
    candidate = options.catalog.read_bytes()
    job = _load(options.render_request.read_bytes())
    if (not isinstance(job, dict) or set(job) != {"modelId", "variantId", "taskId", "params"}
            or not isinstance(job.get("modelId"), str) or not re.fullmatch("[a-z0-9][a-z0-9.-]*", job["modelId"])
            or not isinstance(job.get("variantId"), str) or not isinstance(job.get("taskId"), str)
            or not isinstance(job.get("params"), dict)):
        raise SmokeFailure("Render request must contain modelId, variantId, taskId and params")
    if options.model and (options.model, options.variant) != (job["modelId"], job["variantId"]):
        raise SmokeFailure("--model and --variant do not match the render request")
    manifest = _selected_manifest(_load(candidate), job["modelId"])
    selected = next((v for v in manifest["variants"] if v["id"] == job["variantId"]), None)
    if not selected or not selected["files"] or not any(t["id"] == job["taskId"] for t in manifest["tasks"]):
        raise SmokeFailure("Render request is not a task and nonempty variant of the candidate")
    output = options.receipt_out
    if not output.parent.is_dir() or output.exists() or output.is_symlink():
        raise SmokeFailure("Receipt needs an existing parent and a new filename")
    if getattr(options, "download_missing", False):
        if not all(
            urlsplit(item["downloadUrl"]).netloc == "huggingface.co"
            and urlsplit(item["downloadUrl"]).scheme == "https"
            and re.fullmatch(r"/[^/]+/[^/]+/resolve/[a-f0-9]{40}/.+", urlsplit(item["downloadUrl"]).path)
            and not (urlsplit(item["downloadUrl"]).query or urlsplit(item["downloadUrl"]).fragment)
            and type(item.get("sizeBytes")) is int and item["sizeBytes"] > 0
            for item in selected["files"]
        ):
            raise SmokeFailure("Download requires immutable HTTPS weight pins and exact positive byte counts")
    job["backupToDrive"] = False
    return job, manifest, hashlib.sha256(candidate).hexdigest()


def _gpu_class(name, vram):
    if not isinstance(name, str) or type(vram) not in (int, float):
        return None
    name = name.upper()
    if re.search(r"\bA100\b", name):
        return "A100_40G" if 35 <= vram < 55 else "A100_80G" if 70 <= vram < 95 else None
    if re.search(r"\bT4\b", name) and 12 <= vram < 20:
        return "T4"
    if re.search(r"\bL4\b", name) and 20 <= vram < 30:
        return "L4"
    if re.search(r"\bH100\b", name) and vram >= 70:
        return "H100"
    if "RTX PRO 6000" in name and "BLACKWELL" in name and 85 <= vram < 105:
        return "G4"
    return None


def _save_receipt(path, receipt):
    """Publish a complete file, never replace an older test receipt."""
    data = json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".receipt-", suffix=".tmp", delete=False) as temp:
        staged = Path(temp.name)
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        # Windows rename in the same directory never replaces a destination.
        # Some Windows profiles permit renames but block hard links. POSIX
        # rename can replace an existing file, so keep exclusive link there.
        if os.name == "nt":
            os.rename(staged, path)
        else:
            os.link(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def run(options: argparse.Namespace) -> None:
    download_missing = getattr(options, "download_missing", False)
    if download_missing and not options.render_request:
        raise SmokeFailure("--download-missing requires an exact candidate catalog and render request")
    if not options.live:
        print("Dry run only. To connect, explicitly pass --live --allow-cu.")
        print("Checks: health → OAuth status → fresh Colab → mounted Drive")
        if options.render_request:
            print("Optional render: candidate digest → verify → deploy → local artifact hash → receipt")
            if download_missing:
                print("Opt-in download: write only missing or invalid manifest weights to Drive, then verify again.")
        elif options.model:
            print(f"Then read-only verify: {options.model} / {options.variant}")
        print("Always confirm release first. No instance requested.")
        return
    if not options.allow_cu:
        raise SmokeFailure("Refusing to request Colab resources without --allow-cu")

    render = _render_inputs(options) if options.render_request is not None else None
    job, manifest, catalog_hash = render if render else (None, None, None)
    model_id, variant_id = (job["modelId"], job["variantId"]) if job else (options.model, options.variant)
    digest = _manifest_digest(manifest) if render else None
    base = f"http://127.0.0.1:{options.port}/api/v1"
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def api(method: str, path: str, data: dict | None = None) -> dict:
        raw = json.dumps(data, allow_nan=False).encode("utf-8") if data is not None else None
        req = Request(base + path, method=method, data=raw)
        if raw is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with opener.open(req, timeout=options.timeout) as response:
                body = response.read()
                return _load(body) if body else {}
        except HTTPError as exc:
            raise SmokeFailure(f"{method} {path} returned HTTP {exc.code}") from None

    def poll(fetch, check, msg):
        deadline = time.monotonic() + options.timeout
        while time.monotonic() < deadline:
            value = fetch()
            if check(value):
                return value
            time.sleep(0.5)
        raise SmokeFailure(msg)

    def wait_for(state):
        def reached(status):
            if status.get("state") == "error" and state == "connected":
                raise SmokeFailure("Colab reports an instance error")
            return status.get("state") == state
        return poll(lambda: api("GET", "/colab/status"), reached,
                    f"Timed out waiting for Colab state {state!r}")

    def validate_gpu(status):
        actual_name, reported_tier = status.get("gpuName"), status.get("gpuTier")
        vram = status.get("vramTotalGb")
        actual_tier = _gpu_class(actual_name, vram)
        if (actual_tier is None or reported_tier not in {actual_tier, "AUTO"}
            or (options.gpu != "AUTO" and actual_tier != options.gpu)):
            raise SmokeFailure("Actual GPU details did not confirm the selected runtime class")
        return actual_tier, actual_name, vram

    def attest(status):
        actual_tier, actual_name, vram = validate_gpu(status)
        selection = {"modelId": model_id, "variantId": variant_id}
        api("POST", "/deploy/start", selection)

        def ready(pipeline):
            value = pipeline.get("overallStatus")
            if value in {"blocked", "error"}:
                raise SmokeFailure("Candidate failed the second manifest gate or pinned deployment")
            if value != "ready":
                return False
            if (pipeline.get("targetModelId"), pipeline.get("targetVariantId")) != (model_id, variant_id):
                raise SmokeFailure("Pipeline target does not match the candidate")
            stages = pipeline.get("stages", [])
            ids = [row["id"] for row in stages]
            if (ids != ["auth", "instance", "drive", "verify", "deploy", "tunnel"]
                    or any(row["status"] != "done" for row in stages)):
                raise SmokeFailure("Pinned deployment did not report all six completed stages")
            return True
        poll(lambda: api("GET", "/deploy/status"), ready, "Timed out waiting for pinned deployment")

        result = api("POST", "/jobs", job)
        job_id = result.get("id")
        if not isinstance(job_id, str) or not re.fullmatch("[A-Za-z0-9_-]+", job_id):
            raise SmokeFailure("Backend did not return a valid job ID")

        def find_job():
            return next((j for j in api("GET", "/jobs")["jobs"] if j["id"] == job_id), {})
        def finished(current):
            if current.get("status") in {"failed", "cancelled"}:
                raise SmokeFailure("Real generation did not complete")
            return current.get("status") == "completed"
        checked = poll(find_job, finished, "Timed out waiting for generation")
        if ((checked.get("modelId"), checked.get("variantId"), checked.get("taskId"))
            != (model_id, variant_id, job["taskId"]) or checked.get("driveBackupPath")):
            raise SmokeFailure("Completed generation used unexpected settings or wrote a Drive backup")
        output = Path(checked["localOutputPath"])
        configured = Path(api("GET", "/config")["localOutputDir"]).expanduser().resolve(strict=True)
        if (output.is_symlink() or not output.is_file() or output.resolve().parent != configured
                or not (configured / "bettercolab_meta" / (job_id + ".json")).is_file()):
            raise SmokeFailure("Artifact or metadata was not found in the configured export folder")
        with output.open("rb") as file:
            initial = os.fstat(file.fileno())
            if initial.st_size <= 0:
                raise SmokeFailure("Generation produced an empty video/image/audio artifact")
            sha = hashlib.file_digest(file, "sha256").hexdigest()
            final = os.fstat(file.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise SmokeFailure("Artifact changed during hashing")

        return {"version": 1, "live": True, "status": "completed", "modelId": model_id,
                "variantId": variant_id, "taskId": job["taskId"], "jobId": job_id,
                "manifestSha256": digest, "catalogSha256": catalog_hash,
                "gpuTier": actual_tier, "gpuName": actual_name, "vramTotalGb": vram,
                "timestamp": datetime.now(UTC).isoformat(), "artifactPath": str(output.resolve()),
                "artifactSha256": sha, "artifactBytes": final.st_size}

    if api("GET", "/health").get("status") != "ok":
        raise SmokeFailure("Backend health result was not OK")
    if api("GET", "/colab/status").get("state") != "disconnected":
        raise SmokeFailure("Existing runtime session found; will not touch it")
    if render:
        served = [row["manifest"] for row in api("GET", "/models")["models"]]
        live_manifest = _selected_manifest({"models": served}, model_id)
        if _manifest_digest(live_manifest) != digest:
            raise SmokeFailure("Backend is not serving the exact candidate manifest")
    credentials = api("GET", "/auth/status")
    if not credentials.get("authenticated") and options.login:
        credentials = api("POST", "/auth/login")
    if not credentials.get("authenticated"):
        raise SmokeFailure("Authenticate via the backend first or add --login for browser OAuth")

    receipt = None
    try:
        # Even a timed-out connect response may have allocated a runtime.
        api("POST", "/colab/connect", {"gpuTier": options.gpu, "highMem": options.high_mem})
        status = wait_for("connected")
        tunnel = status.get("tunnelPort")
        if tunnel is not None and (type(tunnel) is not int or not 1 <= tunnel <= 65535):
            raise SmokeFailure("Connected state advertises an invalid local tunnel port")
        if not api("GET", "/auth/status").get("driveMounted"):
            raise SmokeFailure("Runtime was connected without Drive mounting")
        print("Drive mounted; provider SSH probe completed")
        if render:
            validate_gpu(status)
        if model_id:
            route = f"/models/{model_id}"
            selection = {"variantId": variant_id}

            def passed(report):
                return (
                    report.get("passed") is True
                    and type(report.get("verifiedCount")) is int
                    and report["verifiedCount"] > 0
                    and report["verifiedCount"] == report.get("totalCount")
                )

            def fresh_verify():
                return api("POST", route + "/verify", selection)

            if not passed(fresh_verify()):
                if not download_missing:
                    raise SmokeFailure("Existing Drive files did not pass the weight manifest; nothing was downloaded")
                # The download route starts an exclusive background operation.
                # Wait for its completed report, then re-check the actual Drive
                # instead of treating a cached report or HTTP 202 as evidence.
                api("POST", route + "/resume-missing", selection)

                def download_report():
                    return next(
                        (row.get("verifyByVariant", {}).get(variant_id, {})
                         for row in api("GET", "/models").get("models", [])
                         if row.get("manifest", {}).get("id") == model_id),
                        {},
                    )

                poll(download_report, passed, "The Drive download did not pass the manifest within the timeout")
                if not passed(fresh_verify()):
                    raise SmokeFailure("Fresh verification failed after download")
                print("Drive weights downloaded and independently re-verified.")
        if render:
            receipt = attest(status)
    finally:
        try:
            api("POST", "/colab/disconnect")
            wait_for("disconnected")
            print("Backend confirmed runtime released.")
        except Exception:
            print("Automatic cleanup not verified. Check Colab immediately to avoid extra CU usage.", file=sys.stderr)
            raise
    if receipt:
        _save_receipt(options.receipt_out, receipt)
        print("Local render, checksum and release verified; receipt written.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--allow-cu", action="store_true")
    parser.add_argument("--login", action="store_true", help="Permit browser OAuth consent if needed")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--gpu", choices=GPU_TIERS, default="T4")
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--model", help="Optionally verify this already-downloaded model")
    parser.add_argument("--variant", help="The already-downloaded variant of --model")
    parser.add_argument("--download-missing", action="store_true", help="Explicitly allow missing or invalid candidate weights to be written to Drive")
    parser.add_argument("--render-request", type=Path, help="JSON: modelId, variantId, taskId, params")
    parser.add_argument("--catalog", type=Path, help="Exact staged catalog JSON the backend serves")
    parser.add_argument("--receipt-out", type=Path, help="Write the successful live test receipt to a new file")
    opts = parser.parse_args()
    if not 1 <= opts.port <= 65535 or not 0 < opts.timeout <= 3600:
        parser.error("port must be in 1..65535, timeout in (0,3600] seconds")
    if bool(opts.model) != bool(opts.variant) or (opts.model and not re.fullmatch("[a-z0-9][a-z0-9.-]*", opts.model)):
        parser.error("valid --model and --variant must be supplied together")
    file_flags = tuple(p is not None for p in (opts.render_request, opts.catalog, opts.receipt_out))
    if any(file_flags) and not all(file_flags):
        parser.error("--render-request, --catalog and --receipt-out must be supplied together")
    if opts.download_missing and not all(file_flags):
        parser.error("--download-missing requires --render-request, --catalog and --receipt-out")
    try:
        run(opts)
    except Exception as exc:
        print(str(exc) if isinstance(exc, SmokeFailure) else type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
