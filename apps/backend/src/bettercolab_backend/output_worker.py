"""Standalone VM worker. Easy submits once on loopback. Native tasks use observe only."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.request
import urllib.error
from uuid import UUID
from uuid import uuid4


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def publish(path, data):
    tmp = path.with_name(uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf8") as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        if json.loads(path.read_bytes()) != data:
            raise OSError("receipt mismatch")
    finally:
        tmp.unlink(missing_ok=True)


def find_output(outputs, root, extensions):
    for node in outputs.values():
        for key in ("videos", "gifs", "audio", "images", "artifacts"):
            for item in node.get(key, []):
                if not isinstance(item, dict) or item.get("type", "output") != "output":
                    continue
                name = item["filename"]
                path = root / item.get("subfolder", "") / name
                if (Path(name).name != name or path.resolve() != path or
                        not path.is_relative_to(root) or not path.is_file()):
                    raise ValueError("invalid output")
                if path.suffix.lower() in extensions:
                    return path
    raise ValueError("missing output")


def mounted(drive):
    return os.path.ismount(drive) and (drive / "MyDrive").is_dir()


def save(source, drive, row):
    if not mounted(drive):
        raise OSError("unmounted")
    folder = drive / "MyDrive/BetterColab/outputs" / row["model"]
    if folder.resolve() != folder:
        raise ValueError("unexpected storage")
    folder.mkdir(exist_ok=True, parents=True)
    target = folder / ("BC_" + row["job"] + source.suffix.lower())
    if target.is_symlink():
        raise ValueError("unexpected target")
    # Exclusive publication. Never replace another work, including on Drive FUSE.
    # An interrupted copy has no verified receipt and is never offered as saved.
    created = False
    try:
        if not target.exists():
            with source.open("rb") as inp, target.open("xb") as out:
                created = True
                for chunk in iter(lambda: inp.read(1 << 20), b""):
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        if (not row["size"] or target.stat().st_size != row["size"]
                or digest(target) != row["sha256"] or not mounted(drive)):
            raise OSError("incomplete")
        verified = dict(row, state="saved", path=str(target))
        receipt = folder / (row["job"] + ".json")
        if receipt.exists():
            if json.loads(receipt.read_bytes()) != verified:
                raise ValueError("conflicting receipt")
        else:
            publish(receipt, verified)
        return verified
    except Exception:
        if created and mounted(drive):
            target.unlink(missing_ok=True)
        raise


def locate(get, key):
    queue = get("/queue")
    def matches(entry):
        return len(entry) > 3 and isinstance(entry[3], dict) and entry[3].get("client_id") == key
    for entry in queue["queue_running"] + queue["queue_pending"]:
        if matches(entry):
            return entry[1]
    for ticket, record in get("/history?max_items=8").items():
        if matches(record.get("prompt", [])):
            return ticket


def observe(cfg, get, drive=Path("/content/drive")):
    root = Path(cfg["root"])
    key = cfg["job"]
    local = root / ("bc-" + key + ".json")
    row = {k: cfg[k] for k in ("job", "account", "model")}
    row.update(state="waiting", ticket=cfg.get("ticket", ""))
    if row["ticket"]:
        row["state"] = "running"
    publish(local, row)
    start = time.monotonic()
    while time.monotonic() - start < 43200:
        try:
            if not row["ticket"]:
                ticket = locate(get, key)
                if ticket and re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", ticket):
                    row.update(ticket=ticket, state="running")
                    publish(local, row)
                elif time.monotonic() - start > 300:
                    break
            if row["ticket"]:
                ticket = row["ticket"]
                record = get("/history/" + ticket).get(ticket, {})
                status = record.get("status", {})
                if status.get("status_str") in ("error", "failed", "cancelled"):
                    publish(local, dict(row, state="failed"))
                    return
                if status.get("completed") or status.get("status_str") == "success":
                    break
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(2 if time.monotonic() - start < 120 else 6)
    else:
        publish(local, dict(row, state="unknown"))
        return
    if not row["ticket"]:
        publish(local, dict(row, state="unknown"))
        return
    try:
        source = find_output(record["outputs"], root, cfg["extensions"])
        row.update(state="saving", size=source.stat().st_size, sha256=digest(source),
                   source=source.relative_to(root).as_posix())
        publish(local, row)
        if cfg.get("backup", True):
            row = save(source, drive, row)
        else:
            row["state"] = "local_only"
    except Exception as exc:
        row.update(state="unsaved", error=type(exc).__name__, code=getattr(exc, "errno", None))
    publish(local, row)


def rejection(body):
    """Extract only identifiers. Engine details can contain user input or local paths."""
    def field(value):
        return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_:.%-]{1,70}", value) else ""

    result = {}
    try:
        value = json.loads(body)
        result["reason"] = field(value["error"]["type"])
        for node_id, node in value.get("node_errors", {}).items():
            for failure in node.get("errors", []):
                result.update(node=field(node_id), kind=field(node.get("class_type")),
                              issue=field(failure.get("type")),
                              input=field(failure.get("extra_info", {}).get("input_name")))
                return result
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def execute(cfg, payload, *, port=8188, drive=Path("/content/drive")):
    """Only this process owns POST /prompt. A missing response never triggers another POST."""
    root = Path(cfg["root"])
    key = cfg["job"]
    ticket = str(UUID(hex=key))
    if (UUID(ticket).hex != key or payload.get("client_id") != key
            or payload.get("prompt_id") != ticket):
        raise ValueError("invalid task identity")
    cfg["ticket"] = ticket
    local = root / ("bc-" + key + ".json")
    row = {k: cfg[k] for k in ("job", "account", "model", "ticket")}
    # A persistent exclusive claim survives loss of the Jupyter reply and worker restarts.
    claim = root.parent / ("submitted-" + key)
    with claim.open("xb"):
        pass
    publish(local, dict(row, state="submitting"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    base = f"http://127.0.0.1:{port}"

    def get(path):
        with opener.open(base + path, timeout=15) as response:
            return json.load(response)

    req = urllib.request.Request(base + "/prompt", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(req, timeout=60) as response:
            reply = json.load(response)
        if not isinstance(reply, dict) or reply.get("prompt_id") != ticket:
            raise ValueError("unexpected prompt acknowledgement")
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500 and exc.code != 408:
            details = rejection(exc.read(65536)) if exc.code != 429 else {"reason":"rate_limited"}
            publish(local, dict(row, state="rejected", code=exc.code, **details))
            return
        publish(local, dict(row, state="checking", code=exc.code))
    except (OSError, ValueError):
        publish(local, dict(row, state="checking"))
    else:
        observe(cfg, get, drive)
        return
    # Ambiguous response: reconcile the deterministic id against the original engine only.
    for _ in range(8):
        try:
            if ticket in get("/history/" + ticket) or locate(get, key) == ticket:
                observe(cfg, get, drive)
                return
        except (OSError, ValueError, TypeError, KeyError):
            pass
        time.sleep(3)
    publish(local, dict(row, state="unknown"))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        message = json.load(sys.stdin)
        execute(message["cfg"], message["payload"])
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

        def request(path):
            with opener.open("http://127.0.0.1:8188" + path, timeout=15) as response:
                return json.load(response)

        observe(json.loads(sys.argv[1]), request)
