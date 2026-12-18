"""Check the contributed catalog without rewriting it or touching Colab."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[3]


def test_pin(pair: tuple[str, str]) -> tuple[bool, str]:
    repo, revision = pair
    url = urlsplit(repo)
    slug = url.path.strip("/").removesuffix(".git")
    if (url.scheme != "https" or url.netloc != "github.com"
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug)
            or not re.fullmatch(r"[a-fA-F0-9]{7,40}", revision)):
        return False, f"NOT CHECKED {repo!r} @ {revision!r}: not a GitHub HTTPS pin"
    req = Request(
        f"https://api.github.com/repos/{slug}/commits/{revision}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "BetterColab-catalog-verification"},
    )
    try:
        with urlopen(req, timeout=15) as response:
            actual = json.load(response).get("sha", "")
        ok = actual.lower().startswith(revision.lower())
        return ok, f"{'OK' if ok else 'MISMATCH'} {slug} @ {revision}: {actual!r}"
    except HTTPError as exc:
        return False, f"UNRESOLVED {slug} @ {revision}: GitHub HTTP {exc.code}"
    except (URLError, TimeoutError, ValueError):
        return False, f"INCONCLUSIVE {slug} @ {revision}: network or response unavailable"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--online", action="store_true", help="Also read the public GitHub commit API.")
    args = p.parse_args(argv)
    shared = args.root / "shared"
    manifests = json.loads((shared / "recipes/catalog.v1.json").read_text("utf-8"))["models"]
    schema = json.loads((shared / "schemas/model-manifest.schema.json").read_text("utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    ok = True
    for m in manifests:
        errors = list(validator.iter_errors(m))
        if errors:
            ok = False
            for exc in errors:
                loc = ".".join(str(seg) for seg in exc.path)
                print(f"SCHEMA {m.get('id')!r} {loc}: {exc.message}")
    if args.online:
        pins = set()
        for manifest in manifests:
            pin = manifest["pinnedEnv"]
            pins.add((pin["repoUrl"], pin["engineCommit"]))
            pins.update((node["repoUrl"], node["commit"]) for node in pin.get("customNodes", []))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for passed, message in pool.map(test_pin, sorted(pins)):
                print(message)
                ok = ok and passed
    print("Catalog checks passed." if ok else "Catalog validation failed; no file or pin was changed.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
