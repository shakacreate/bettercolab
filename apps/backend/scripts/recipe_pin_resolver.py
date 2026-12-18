#!/usr/bin/env python3
"""Prepare a separate, immutable BetterColab recipe candidate.

Default is an offline plan. Explicit --resolve accesses GitHub/Hugging Face
metadata; an explicit --output creates a *new* file. Never runs model code,
downloads weight bodies, modifies the supplied template, or allocates compute.

GitHub release refs: https://docs.github.com/rest/releases/releases#get-the-latest-release
HF HEAD contract: https://huggingface.co/docs/huggingface_hub/package_reference/file_download
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
from jsonschema import Draft202012Validator


SHA40 = re.compile(r"[0-9a-fA-F]{40}\Z")
SHA64 = re.compile(r"[0-9a-fA-F]{64}\Z")
SEGMENT = re.compile(r"[A-Za-z0-9._-]+\Z")
GIT_DEFAULTS = {"main", "master", "latest", "head", "develop", "development", "trunk"}
REDIRECTS = {301, 302, 303, 307, 308}
GPU_TIERS = {"T4", "L4", "A100_40G", "A100_80G", "H100", "G4"}
HUB_HOST = "huggingface.co"
GIT_API = "https://api.github.com"
KNOWN_CDN_SUFFIXES = (".huggingface.co", ".hf.co", ".amazonaws.com")
KNOWN_CDN_HOSTS = {"huggingface.co", "hf.co"}
# Large models routinely exceed 2^32; reject nonsense instead of overflowing.
MAX_FILE_BYTES = 2**63 - 1


class PinError(ValueError):
    pass


@dataclass(frozen=True)
class WeightPin:
    url: str
    size: int
    sha256: str | None


def parse_pairs(values: list[str], flag: str) -> dict[str, str]:
    result = {}
    for spec in values:
        key, sep, value = spec.partition("=")
        if not (sep and key and value) or key in result:
            raise PinError(f"{flag} expects unique KEY=VALUE")
        result[key] = value
    return result


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes(), parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite JSON")))
    except (OSError, ValueError) as exc:
        raise PinError(f"Cannot read valid JSON from {path.name}") from exc


def manifest_sha256(m: dict[str, Any]) -> str:
    canonical = json.dumps(
        {k: v for k, v in m.items() if k != "recipeStatus"}, sort_keys=True,
        ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _positive(value: str | None, label: str) -> int:
    if value is None or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise PinError(f"Missing or invalid {label}")
    n = int(value)
    if not 0 < n <= MAX_FILE_BYTES:
        raise PinError(f"{label} is not a positive byte length")
    return n


def _identifier(x: str) -> bool:
    return bool(SEGMENT.fullmatch(x) and x not in {".", ".."})


def _https(url: str) -> Any:
    try:
        if not isinstance(url, str) or len(url) > 16000 or any(c.isspace() or ord(c) < 33 for c in url):
            raise ValueError
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.username or p.password or p.port not in (None, 443):
            raise ValueError
        return p
    except (TypeError, ValueError):
        raise PinError("Expected a safe HTTPS URL") from None


def github_repo(url: str) -> str:
    p = _https(url)
    parts = p.path.strip("/").removesuffix(".git").split("/")
    if p.hostname != "github.com" or p.query or p.fragment or len(parts) != 2 or not all(map(_identifier, parts)):
        raise PinError("GitHub engine and custom-node repositories must be https://github.com/OWNER/REPO")
    return "/".join(parts)


def hf_file(url: str) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    p = _https(url)
    parts = p.path.strip("/").split("/")
    if p.hostname != HUB_HOST or p.query or p.fragment or "resolve" not in parts[:4]:
        raise PinError("Hugging Face weight must be a public canonical /resolve/ file URL (no token/query)")
    index = parts.index("resolve")
    repo = tuple(unquote(x) for x in parts[:index])
    tail = tuple(unquote(x) for x in parts[index + 1:])
    if (index not in (2, 3) or (index == 3 and repo[0] != "datasets") or
            not all(map(_identifier, repo)) or len(tail) < 2 or
            any(not x or x in {".", ".."} or "\\" in x or "/" in x or
                any(ord(c) < 32 for c in x) for x in tail[1:]) or
            any(ord(c) < 32 for c in tail[0])):
        raise PinError("Invalid Hugging Face /resolve/ repository, revision or filename")
    return repo, tail[0], tail[1:]


def hf_url(repo: tuple[str, ...], rev: str, file: tuple[str, ...]) -> str:
    return "https://" + HUB_HOST + "/" + "/".join(quote(x, safe="") for x in (*repo, "resolve", rev, *file))


def _sha40(value: Any, what: str) -> str:
    if not isinstance(value, str) or not SHA40.fullmatch(value):
        raise PinError(f"{what} did not return a full Git SHA")
    return value.lower()


class Resolver:
    def __init__(self, http: httpx.Client, *, github_token: str = "", hf_token: str = ""):
        self.http = http
        self.github_token = github_token
        self.hf_token = hf_token
        self._git_cache: dict[tuple[str, str | None], str] = {}
        self._weight_cache: dict[str, WeightPin] = {}
        self._repo_revisions: dict[tuple[tuple[str, ...], str], str] = {}

    def _request(self, method: str, url: str, *, headers: dict[str, str], what: str) -> httpx.Response:
        try:
            response = self.http.request(method, url, headers=headers, follow_redirects=False)
        except httpx.HTTPError:
            # Exception URLs can contain signed CDN query parameters; do not emit them.
            raise PinError(f"{what}: network request failed") from None
        if response.status_code == 429 or (
            response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0"
        ):
            retry = response.headers.get("retry-after", "")
            note = f", Retry-After {retry}s" if retry.isdecimal() and len(retry) < 8 else ""
            raise PinError(f"{what}: rate limit (HTTP {response.status_code}{note}); retry later")
        return response

    def _git(self, path: str, *, missing: str | None = None) -> dict:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "bettercolab-recipe-pin-resolver/1"}
        if self.github_token:
            headers["Authorization"] = "Bearer " + self.github_token
        r = self._request("GET", GIT_API + path, headers=headers, what=f"GitHub {path}")
        if r.status_code == 404 and missing:
            raise PinError(missing)
        if r.status_code != 200:
            raise PinError(f"GitHub {path}: HTTP {r.status_code}")
        try:
            result = r.json()
        except ValueError:
            raise PinError("GitHub returned invalid JSON") from None
        if not isinstance(result, dict):
            raise PinError("GitHub returned an unexpected response")
        return result

    def _tag_commit(self, prefix: str, tag: str) -> str:
        if (not isinstance(tag, str) or not tag or len(tag) > 250 or tag.lower() in GIT_DEFAULTS
                or tag.startswith(("/", "refs/")) or any(not _identifier(x) for x in tag.split("/"))):
            raise PinError("Expected a concrete stable GitHub release tag, not a moving branch")
        obj = self._git(f"{prefix}/git/ref/tags/{quote(tag, safe='/')}",
                        missing=f"GitHub release tag {tag} not found; supply an existing tag or full SHA").get("object")
        visited = set()
        for _ in range(10):
            if not isinstance(obj, dict):
                raise PinError("GitHub release tag did not resolve to an object")
            sha = _sha40(obj.get("sha"), "GitHub tag")
            if sha in visited:
                raise PinError("GitHub tag recursion cycle")
            visited.add(sha)
            if obj.get("type") == "commit":
                return sha
            if obj.get("type") != "tag":
                raise PinError("GitHub release tag did not resolve to a commit")
            obj = self._git(f"{prefix}/git/tags/{sha}").get("object")
        raise PinError("GitHub annotated tag nesting too deep")

    def git_pin(self, url: str, stable_ref: str | None, existing_pin: str | None = None) -> str:
        repo = github_repo(url)
        ref = stable_ref or existing_pin
        key = (repo.lower(), ref)
        if key in self._git_cache:
            return self._git_cache[key]
        prefix = "/repos/" + repo
        if ref is None:
            release = self._git(f"{prefix}/releases/latest", missing=(
                f"GitHub {repo}: no latest stable release (HTTP 404), or repository inaccessible; "
                f"use --pin {repo}=TAG_OR_FULL_SHA to select a reviewed revision."
            ))
            if release.get("draft") is not False or release.get("prerelease") is not False:
                raise PinError(f"GitHub {repo}: latest release is not stable")
            ref = release.get("tag_name")
        if not isinstance(ref, str):
            raise PinError(f"GitHub {repo}: release tag missing")
        sha = ref.lower() if SHA40.fullmatch(ref) else self._tag_commit(prefix, ref)
        commit = _sha40(self._git(f"{prefix}/commits/{sha}").get("sha"), "GitHub commit")
        if sha != commit:
            raise PinError("GitHub did not return the requested exact commit")
        self._git_cache[key] = sha
        return sha

    def _head(self, url: str, *, what: str) -> tuple[httpx.Headers, int, str | None]:
        # Never replay credentials to a redirected origin. Never use GET to
        # fetch a potentially multi-gigabyte file; HEAD only.
        target = url
        linked_size: int | None = None
        linked_hash: str | None = None
        repo_commit: str | None = None
        is_hub_origin = True
        for _ in range(7):
            p = _https(target)
            if p.fragment:
                raise PinError("Hugging Face returned a redirect with a URL fragment")
            if not (p.hostname in KNOWN_CDN_HOSTS or p.hostname.endswith(KNOWN_CDN_SUFFIXES)):
                raise PinError("Hugging Face redirected outside its recognized weight hosts")
            is_hub_origin = is_hub_origin and p.hostname == HUB_HOST
            headers = {"Accept-Encoding": "identity", "User-Agent": "bettercolab-recipe-pin-resolver/1"}
            if is_hub_origin and self.hf_token:
                headers["Authorization"] = "Bearer " + self.hf_token
            r = self._request("HEAD", target, headers=headers, what=what)
            if is_hub_origin and 200 <= r.status_code < 400:
                size_header = r.headers.get("x-linked-size")
                if size_header is not None:
                    n = _positive(size_header, "X-Linked-Size")
                    if linked_size is not None and n != linked_size:
                        raise PinError(f"{what}: conflicting Hugging Face linked sizes")
                    linked_size = n
                rev = r.headers.get("x-repo-commit")
                if rev is not None:
                    known = _sha40(rev, "Hugging Face repository metadata")
                    if repo_commit is not None and known != repo_commit:
                        raise PinError(f"{what}: conflicting repository commit headers")
                    repo_commit = known
                # The Hub documents linked ETag as the SHA-256 for a linked LFS blob.
                # Do not turn CDN ETags, X-Xet-Hash, or Git object ETags into a SHA-256.
                etag = (r.headers.get("x-linked-etag") or "").strip('"')
                if size_header is not None and SHA64.fullmatch(etag):
                    known_hash = etag.lower()
                    if linked_hash is not None and known_hash != linked_hash:
                        raise PinError(f"{what}: conflicting publisher LFS hashes")
                    linked_hash = known_hash
            if r.status_code in REDIRECTS:
                loc = r.headers.get("location")
                if not loc:
                    raise PinError(f"{what}: redirect did not specify a destination")
                target = urljoin(target, loc)
                continue
            if r.status_code != 200:
                raise PinError(f"{what}: HEAD HTTP {r.status_code}; file missing, gated, or HEAD unsupported")
            if r.headers.get("content-encoding", "identity").lower() != "identity":
                raise PinError(f"{what}: compressed HEAD response length is not file length")
            content_type = r.headers.get("content-type", "").partition(";")[0].strip().lower()
            if content_type == "text/html":
                raise PinError(f"{what}: expected file data but received an error or login page")
            length = r.headers.get("content-length")
            if linked_size is not None:
                if length is not None and _positive(length, "Content-Length") != linked_size:
                    raise PinError(f"{what}: publisher LFS size disagrees with backing file length")
                size = linked_size
            else:
                size = _positive(length, "Content-Length")
            combined = httpx.Headers()
            if linked_hash is not None:
                combined["trusted-lfs-sha256"] = linked_hash
            return combined, size, repo_commit
        raise PinError(f"{what}: too many Hugging Face redirects")

    def weight_pin(self, url: str, *, what: str) -> WeightPin:
        if url in self._weight_cache:
            return self._weight_cache[url]
        repo, ref, file = hf_file(url)
        bound = ref.lower() if SHA40.fullmatch(ref) else self._repo_revisions.get((repo, ref))
        existing_size, existing_hash = None, None
        if bound is None:
            metadata, existing_size, bound = self._head(hf_url(repo, ref, file), what=what)
            if bound is None:
                raise PinError(f"{what}: missing X-Repo-Commit; cannot lock mutable reference {ref!r}")
            existing_hash = metadata.get("trusted-lfs-sha256")
            self._repo_revisions[(repo, ref)] = bound
        pinned = hf_url(repo, bound, file)
        verified, size, stamp = self._head(pinned, what=what)
        if stamp is not None and stamp != bound:
            raise PinError(f"{what}: immutable Hugging Face URL returned a different commit")
        if existing_size is not None and size != existing_size:
            raise PinError(f"{what}: source reference changed while pinning; retry explicitly")
        digest = verified.get("trusted-lfs-sha256")
        if existing_hash is not None and digest != existing_hash:
            raise PinError(f"{what}: publisher SHA-256 changed while pinning")
        pin = WeightPin(pinned, size, digest)
        self._weight_cache[url] = self._weight_cache[pinned] = pin
        return pin


def _fresh_model_pin(model: dict, resolver: Resolver, git_pins: dict[str, str], weights: dict[str, str],
                     used_pins: set[str], used_weights: set[str]) -> dict:
    model = deepcopy(model)
    model["recipeStatus"] = "template_needs_pin"
    env = model["pinnedEnv"]
    for entry, pin_key in [(env, "engineCommit"), *((n, "commit") for n in env.get("customNodes", ())) ]:
        repo = github_repo(entry["repoUrl"]).lower()
        override = git_pins.get(repo)
        if override is not None:
            used_pins.add(repo)
        old_value = entry.get(pin_key)
        locked = old_value if isinstance(old_value, str) and SHA40.fullmatch(old_value) else None
        entry[pin_key] = resolver.git_pin(entry["repoUrl"], override, locked)
    for variant in model["variants"]:
        for file in variant["files"]:
            key = "/".join((model["id"], variant["id"], file["id"]))
            override = weights.get(key)
            if override is not None:
                used_weights.add(key)
            pin = resolver.weight_pin(override or file["downloadUrl"], what=key)
            if unquote(urlsplit(pin.url).path.rsplit("/", 1)[-1]) != file["filename"]:
                # An override may choose another publisher filename; its role
                # and expected local load path remain explicit from the recipe.
                if override is None:
                    raise PinError(f"{key}: weight URL basename differs from recipe filename")
            file["downloadUrl"], file["sizeBytes"] = pin.url, pin.size
            if pin.sha256 is None:
                file.pop("sha256", None)
            else:
                file["sha256"] = pin.sha256
        variant["totalSizeBytes"] = sum(f["sizeBytes"] for f in variant["files"])
    return model


def check_manifest_pins(model: dict) -> None:
    env = model["pinnedEnv"]
    github_repo(env["repoUrl"])
    _sha40(env["engineCommit"], "engineCommit")
    for node in env.get("customNodes", []):
        github_repo(node["repoUrl"])
        _sha40(node["commit"], "custom-node commit")
    for variant in model["variants"]:
        for file in variant["files"]:
            _, ref, _ = hf_file(file["downloadUrl"])
            _sha40(ref, "Hugging Face weight revision")
            if type(file["sizeBytes"]) is not int or file["sizeBytes"] <= 0:
                raise PinError("Invalid file size in staged recipe")
            if "sha256" in file and not SHA64.fullmatch(file["sha256"]):
                raise PinError("Invalid SHA-256 in staged recipe")
        if sum(f["sizeBytes"] for f in variant["files"]) != variant["totalSizeBytes"]:
            raise PinError("Staged variant totalSizeBytes does not match its files")


def check_receipt(receipt: dict, model: dict, catalog_hash: str) -> str:
    if not isinstance(receipt, dict) or not (
        type(receipt.get("version")) is int and receipt["version"] == 1
        and receipt.get("live") is True and receipt.get("status") == "completed"
        and receipt.get("modelId") == model["id"]
    ):
        raise PinError("Invalid live integration receipt")
    expected = manifest_sha256(model)
    if receipt.get("manifestSha256") != expected or receipt.get("catalogSha256") != catalog_hash:
        raise PinError("Live receipt does not match these exact staged catalog/manifest bytes")
    check_manifest_pins(model)
    variant = next((v for v in model["variants"] if v["id"] == receipt.get("variantId")), None)
    task = next((t for t in model["tasks"] if t["id"] == receipt.get("taskId")), None)
    gpu = receipt.get("gpuTier")
    if variant is None or task is None or not isinstance(gpu, str) or gpu not in GPU_TIERS:
        raise PinError("Live receipt GPU/variant/task does not match the recipe")
    name, total = receipt.get("gpuName"), receipt.get("vramTotalGb")
    if (not isinstance(name, str) or not name.strip() or type(total) not in (int, float)
            or not variant["minVramGb"] <= total < 65536):
        raise PinError("Live receipt has no matching observed GPU hardware")
    if not isinstance(receipt.get("jobId"), str) or not receipt["jobId"]:
        raise PinError("Live receipt is missing a job ID")
    try:
        parsed_time = datetime.fromisoformat(receipt["timestamp"].replace("Z", "+00:00"))
        if parsed_time.tzinfo is None:
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError):
        raise PinError("Live receipt lacks a timezone-qualified timestamp") from None
    count, digest = receipt.get("artifactBytes"), receipt.get("artifactSha256")
    if (type(count) is not int or count <= 0 or not isinstance(digest, str) or not SHA64.fullmatch(digest)
            or not isinstance(receipt.get("artifactPath"), str)):
        raise PinError("Live receipt is missing a valid local artifact digest or byte count")
    artifact = Path(receipt["artifactPath"])
    if not artifact.is_absolute() or artifact.is_symlink() or not artifact.is_file():
        raise PinError("Live receipt local artifact was not found as an absolute regular file")
    try:
        n = 0
        h = hashlib.sha256()
        with artifact.open("rb") as f:
            if os.fstat(f.fileno()).st_size != count:
                raise PinError("Live artifact size has changed")
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
                n += len(chunk)
    except OSError as exc:
        raise PinError("Cannot read live receipt artifact") from exc
    if n != count or not hmac.compare_digest(h.hexdigest(), digest.lower()):
        raise PinError("Live artifact bytes do not match the recorded SHA-256")
    return f'{model["id"]}/{variant["id"]}/{task["id"]} on {gpu}'


def _write_new(path: Path, data: str) -> None:
    # Write+fsync a sibling temp, then publish without ever replacing an existing file.
    if path.exists() or path.is_symlink():
        raise PinError(f"Refusing to overwrite existing output {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "nt":
            os.rename(tmp, path)  # Windows rename fails on existing destination.
        else:
            try:
                os.link(tmp, path)  # POSIX rename could overwrite an existing path.
            except FileExistsError:
                raise PinError(f"Refusing to overwrite existing output {path.name}") from None
    finally:
        tmp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    shared = Path(__file__).resolve().parents[3] / "shared"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=shared / "recipes/catalog.v1.json")
    parser.add_argument("--schema", type=Path, default=shared / "schemas/model-manifest.schema.json")
    parser.add_argument("--model", action="append", default=[], metavar="MODEL_ID",
                        help="resolve only selected models, and output only those models")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--resolve", action="store_true", help="query official GitHub and Hugging Face metadata")
    actions.add_argument("--receipt", action="append", type=Path, default=[],
                         help="offline promotion using a receipt from an explicitly authorized live run")
    parser.add_argument("--output", type=Path, help="write a new candidate; never overwrites")
    parser.add_argument("--pin", action="append", default=[], metavar="OWNER/REPO=TAG_OR_SHA")
    parser.add_argument("--weight", action="append", default=[], metavar="MODEL/VARIANT/FILE_ID=HF_URL")
    parser.add_argument("--github-token-env", help="optional environment variable containing a GitHub token")
    parser.add_argument("--hf-token-env", help="optional environment variable containing a Hugging Face token")
    args = parser.parse_args(argv)
    try:
        if args.output and (not (args.resolve or args.receipt) or args.output.resolve() == args.catalog.resolve()):
            raise PinError("--output needs --resolve or --receipt and must not be the input catalog")
        if (args.pin or args.weight or args.github_token_env or args.hf_token_env) and not args.resolve:
            raise PinError("pin, weight and optional credentials are only used with explicit --resolve")
        if args.output and (args.output.exists() or args.output.is_symlink()):
            raise PinError("Refusing to overwrite existing output")
        original = args.catalog.read_bytes()
        catalog_digest = hashlib.sha256(original).hexdigest()
        catalog = json.loads(original, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite JSON")))
        if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list) or not catalog["models"]:
            raise PinError("Expected a BetterColab catalog with a nonempty models array")
        models = catalog["models"]
        by_id = {m["id"]: m for m in models}
        if len(by_id) != len(models):
            raise PinError("Catalog contains duplicate model IDs")
        unknown = set(args.model) - by_id.keys()
        if unknown:
            raise PinError(f"Unknown model ID(s): {', '.join(sorted(unknown))}")
        if args.model:
            models = [m for m in models if m["id"] in args.model]
        if not (args.resolve or args.receipt):
            plan = {
                "mode": "offline-plan",
                "inputCatalogSha256": catalog_digest,
                "models": [{
                    "id": m["id"], "repos": [m["pinnedEnv"]["repoUrl"],
                              *[n["repoUrl"] for n in m["pinnedEnv"].get("customNodes", [])]],
                    "weightFileCount": sum(len(x["files"]) for x in m["variants"]),
                } for m in models],
                "next": "Use --resolve to fetch metadata; optionally --model, --pin, --weight, --output.",
            }
            print(json.dumps(plan, indent=2, ensure_ascii=False))
            return 0
        cases: list[dict] = []
        errors: list[str] = []
        validator = Draft202012Validator(read_json(args.schema))
        if args.resolve:
            gh_pins = {github_repo("https://github.com/" + k).lower(): v for k, v in parse_pairs(args.pin, "--pin").items()}
            weights = parse_pairs(args.weight, "--weight")
            used_pins: set[str] = set()
            used_weights: set[str] = set()
            def optional_token(var: str | None) -> str:
                if var is None:
                    return ""
                result = os.environ.get(var, "")
                if not result or not result.isascii() or any(c.isspace() or ord(c) < 33 for c in result):
                    raise PinError("Explicit token environment variable is not set to a valid value")
                return result
            with httpx.Client(timeout=20.0, trust_env=True, follow_redirects=False) as http:
                resolver = Resolver(http, github_token=optional_token(args.github_token_env),
                                    hf_token=optional_token(args.hf_token_env))
                for m in models:
                    try:
                        resolved = _fresh_model_pin(m, resolver, gh_pins, weights, used_pins, used_weights)
                        err = next(validator.iter_errors(resolved), None)
                        if err is not None:
                            p = "/".join(map(str, err.path))
                            raise PinError(f"Manifest schema fails at {p or '<root>'} ({err.validator})")
                        check_manifest_pins(resolved)
                        cases.append(resolved)
                    except (PinError, KeyError, TypeError) as exc:
                        errors.append(f'{m["id"]}: {exc}')
            if not errors:
                unused = sorted((*set(gh_pins).difference(used_pins), *set(weights).difference(used_weights)))
                if unused:
                    errors.append(f"Unused overrides: {', '.join(unused)}")
        else:
            receipts = [read_json(path) for path in args.receipt]
            chosen = {m["id"] for m in models}
            if any(not isinstance(r, dict) or r.get("modelId") not in chosen for r in receipts):
                raise PinError("Receipt does not belong to one of the selected models")
            for m in models:
                err = next(validator.iter_errors(m), None)
                if err is not None:
                    p = "/".join(map(str, err.path))
                    errors.append(f'{m["id"]}: manifest schema fails at {p or "<root>"}')
                    continue
                selected_receipts = [r for r in receipts if r.get("modelId") == m["id"]]
                candidate = deepcopy(m)
                if selected_receipts:
                    verified = [check_receipt(r, m, catalog_digest) for r in selected_receipts]
                    candidate["recipeStatus"] = "verified_for_gpu"
                    for proof in verified:
                        print(f"Live receipt verified: {proof}", file=sys.stderr)
                cases.append(candidate)
        if errors:
            raise PinError("\n".join(errors))
        resolved_catalog = {**catalog, "models": cases}
        if "updatedAt" in resolved_catalog:
            resolved_catalog["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        data = json.dumps(resolved_catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if args.output:
            _write_new(args.output, data)
            print(f"Wrote separate candidate: {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(data)
        return 0
    except (PinError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Pin resolver blocked: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
