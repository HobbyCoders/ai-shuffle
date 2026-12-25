"""A fake fal.ai for the dev loop: catalog, prices, the job queue and its files.

    python -m scripts.devloop up --fake-fal
    python -m scripts.devloop.fake_fal --port 18996 --log PATH      # on its own

Loopback only, plain HTTP, no fal account and no network. The app's real Node
worker and the real ``@fal-ai/client`` talk to it: :func:`install` writes a
``node`` shim into the instance's scratch directory that preloads
``fake_fal_fetch.cjs``, which sends every ``*.fal.run``, ``*.fal.ai`` and
``*.fal.media`` request here and refuses every other host. :func:`point_app`
points the app's four fal catalog and price addresses here too. Both live only in this
package and act only on a launcher-marked throwaway instance.

A request arrives as ``/<fal host>/<path>``:

* ``queue.fal.run``: ``POST /<endpoint>`` queues a job; ``GET
  /<owner>/<app>/requests/<id>/status`` and ``GET .../requests/<id>``.
* ``api.fal.ai``: ``/v1/models`` (catalog, or one model's schema),
  ``/v1/models/pricing`` and ``/v1/models/pricing/estimate`` (the price of one
  request, for the models in :data:`ESTIMATED`; or a usual cost).
* ``v3b.fal.media``: the finished files.

Test controls: ``POST /_fake/jobs`` ``{"seconds", "outcome", "bytes",
"lost_files", "answer_after", "times"}`` sets how the next ``times`` submissions behave (default: all later ones).
``outcome`` is ``ok``, ``fail`` (fal finishes the job with a 422),
``submit-504`` (the job is queued, but the submit answers 504) or
``submit-drop`` (queued, and the connection is closed without an answer);
``bytes`` pads the main file and ``text`` the reply of a text model; the first ``lost_files`` downloads answer 503;
``answer_after`` holds the submit's answer for that many seconds after the job is queued.
``POST /_fake/outage`` ``{"seconds"}`` makes
every queue read answer 503 for that long. ``GET /_fake/state`` lists each
submission with its reads and downloads. Request bodies are logged by field
name only.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import struct
import sys
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PRELOAD = Path(__file__).resolve().parent / "fake_fal_fetch.cjs"
#: Names the running fake inside a dev instance's directory (outside DATA_DIR).
URL_FILE = "fake-fal-url"
#: Not a key: the fake accepts anything, and real fal would refuse it.
FAKE_KEY = "dev-fake-fal-key-not-secret"
FILES = "https://v3b.fal.media/files/fake"


def _field(kind: str, default=None, enum=None) -> dict:
    return {"type": kind, **({} if default is None else {"default": default}), **({"enum": enum} if enum else {})}


# Input fields as fal publishes them for these endpoints, trimmed
# (https://fal.ai/api/openapi/queue/openapi.json?endpoint_id=<id>).
_MESHY = {
    "texture_prompt": _field("string"), "should_remesh": _field("boolean", False),
    "enable_pbr": _field("boolean", False), "topology": _field("string", "triangle", ["quad", "triangle"]),
    "target_polycount": _field("integer", 30000), "seed": _field("integer"),
}
#: endpoint: (name, category, unit price, unit, input fields, required)
MODELS: dict[str, tuple] = {
    "meshy/v7.5/image-to-3d": ("Meshy 7.5 Image to 3D", "image-to-3d", 1.2, "generations",
                               {"image_url": _field("string"), **_MESHY}, ["image_url"]),
    "meshy/v7.5/text-to-3d": ("Meshy 7.5 Text to 3D", "text-to-3d", 1.2, "generations",
                              {"prompt": _field("string"), **_MESHY}, ["prompt"]),
    "fal-ai/flux/schnell": ("FLUX.1 schnell", "text-to-image", 0.003, "images",
                            {"prompt": _field("string"), "num_images": _field("integer", 1)}, ["prompt"]),
    "fal-ai/flux-pro/kontext": ("FLUX.1 Kontext", "image-to-image", 0.04, "images",
                                {"prompt": _field("string"), "image_url": _field("string")}, ["prompt", "image_url"]),
    "fal-ai/kling-video/v2.1/master/text-to-video": (
        "Kling 2.1 Master", "text-to-video", 1.4, "videos",
        {"prompt": _field("string"), "duration": _field("string", "5", ["5", "10"])}, ["prompt"]),
    "fal-ai/lyria2": ("Lyria 2", "text-to-audio", 0.1, "generations", {"prompt": _field("string")}, ["prompt"]),
    # Takes no prompt and answers with text.
    "fal-ai/florence-2-large/caption": ("Florence-2 Large", "vision", 0.002, "images", {"image_url": _field("string")}, ["image_url"]),
}
#: What fal estimates one request at; it answers "not_supported" for any other
#: model. FLUX costs more here than its rate says, as fal's base rates do.
ESTIMATED = {
    "fal-ai/flux/schnell": lambda body: 0.15 * int(body.get("num_images") or 1),
    "fal-ai/kling-video/v2.1/master/text-to-video": lambda body: 0.28 * int(body.get("duration") or 5),
}
CAPTION = "A small red robot stands on a wooden table."


def estimate(endpoint: str, body: dict) -> dict:
    if endpoint in ESTIMATED:
        return {"status": "complete", "error": None, "cost_total": f"{ESTIMATED[endpoint](body):g}",
                "per_request": {"confidence": "exact", "components": []}}
    kind = "not_supported" if endpoint in MODELS else "endpoint_not_found"
    return {"status": "unavailable", "cost_total": None, "per_request": None, "error": {"type": kind, "message": "", "errors": []}}


def png(red: int = 90, green: int = 140, blue: int = 220, side: int = 64) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = (b"\x00" + bytes((red, green, blue)) * side) * side
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def glb(pad: int = 0, name: str = "") -> bytes:
    """A valid binary glTF: one triangle called ``name``, plus ``pad`` unused bytes."""
    points = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    blob = points + b"\x00" * (pad + (-pad % 4))
    document = json.dumps({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0, "name": name}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}], "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [{"buffer": 0, "byteLength": len(points)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3",
                       "min": [0, 0, 0], "max": [1, 1, 0]}],
    }).encode()
    document += b" " * (-len(document) % 4)
    return (b"glTF" + struct.pack("<II", 2, 28 + len(document) + len(blob))
            + struct.pack("<I", len(document)) + b"JSON" + document + struct.pack("<I", len(blob)) + b"BIN\x00" + blob)


def wav() -> bytes:
    data = b"\x00\x00" * 8000
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16) + b"data" + struct.pack("<I", len(data)) + data)


def _file(request_id: str, name: str, mime: str) -> dict:
    return {"url": f"{FILES}/{request_id}/{name}", "content_type": mime, "file_name": name, "file_size": 4096}


def output(endpoint: str, request_id: str, images: int = 1, text: int = 0) -> dict:
    """The result body of a finished job, in the shape fal documents."""
    category = MODELS[endpoint][1]
    if category.endswith("3d"):
        # V75ImageTo3dOutput / V75TextTo3dOutput: File objects throughout, with
        # the thumbnail first, as the published schema lists it.
        model = _file(request_id, "model.glb", "model/gltf-binary")
        return {"thumbnail": _file(request_id, "preview.png", "image/png"), "texture_urls": [], "seed": 7,
                "model_glb": model,
                "model_urls": {"pre_remeshed_glb": _file(request_id, "before.glb", "model/gltf-binary"), "glb": model, "fbx": _file(request_id, "model.fbx", "application/octet-stream"),
                               "obj": _file(request_id, "model.obj", "text/plain"),
                               "usdz": _file(request_id, "model.usdz", "model/vnd.usdz+zip"), "stl": None}}
    if category.endswith("video"):
        return {"video": _file(request_id, "output.mp4", "video/mp4")}
    if category.endswith("audio"):
        return {"audio": _file(request_id, "output.wav", "audio/wav")}
    if category == "vision":
        return {"results": CAPTION.ljust(text, ".")}
    return {"images": [{**_file(request_id, f"image{index or ''}.png", "image/png"), "width": 64, "height": 64}
                       for index in range(images)], "seed": 7, "prompt": ""}


class State:
    def __init__(self, log: Path | None = None) -> None:
        self.lock = threading.Lock()
        self.log = log
        if log:
            log.touch()  # read before the first job too: it says that nothing was submitted
        self.jobs: dict[str, dict] = {}
        self.default = {"seconds": 1.0, "outcome": "ok", "bytes": 0, "text": 0, "lost_files": 0, "answer_after": 0}
        self.next: list[dict] = []
        self.outage_until = 0.0

    def record(self, **entry) -> None:
        if self.log:
            with self.lock, self.log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": round(time.time(), 3), **entry}) + "\n")

    def plan(self, body: dict) -> dict:
        with self.lock:
            rule = {**self.default, **{k: body[k] for k in self.default if k in body}}
            if times := int(body.get("times") or 0):
                self.next += [rule] * times
            else:
                self.default = rule
            return {"default": self.default, "next": self.next}

    def submit(self, endpoint: str, body: dict) -> dict:
        with self.lock:
            rule = self.next.pop(0) if self.next else self.default
            job = {"request_id": str(uuid.uuid4()), "endpoint": endpoint, "fields": sorted(body), "at": time.time(),
                   "images": min(int(body.get("num_images") or 1), 4),
                   "status_reads": 0, "result_reads": 0, "downloads": [], **rule}
            self.jobs[job["request_id"]] = job
            return job


def _urls(endpoint: str, request_id: str) -> dict:
    root = f"https://queue.fal.run/{'/'.join(endpoint.split('/')[:2])}/requests/{request_id}"
    return {"request_id": request_id, "response_url": root, "status_url": f"{root}/status", "cancel_url": f"{root}/cancel"}


def make_handler(state: State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args) -> None:
            pass

        def _send(self, status: int, body, mime: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                value = json.loads(raw or b"{}")
            except ValueError:
                return {}
            return value if isinstance(value, dict) else {}

        def do_POST(self) -> None:
            path, body = urlsplit(self.path).path.strip("/"), self._body()
            if path == "_fake/jobs":
                return self._send(200, state.plan(body))
            if path == "_fake/outage":
                state.outage_until = time.time() + float(body.get("seconds") or 0)
                return self._send(200, {"until": state.outage_until})
            host, _, endpoint = path.partition("/")
            if path == "api.fal.ai/v1/models/pricing/estimate":
                if "items" not in body:  # what runs cost on average: 0 is fal's "no figure"
                    return self._send(200, {"total_cost": 0, "currency": "USD"})
                return self._send(200, {"currency": "USD", "items": [
                    estimate(item["endpoint_id"], item.get("input") or {}) for item in body["items"]]})
            if host != "queue.fal.run" or endpoint not in MODELS:
                state.record(event="unknown", path=path)
                return self._send(404, {"detail": f"Application {endpoint!r} not found"})
            missing = [name for name in MODELS[endpoint][5] if not body.get(name)]
            if missing:
                return self._send(422, {"detail": [{"loc": ["body", missing[0]], "msg": "field required",
                                                    "type": "missing"}]})
            job = state.submit(endpoint, body)
            state.record(event="submit", endpoint=endpoint, request_id=job["request_id"], fields=job["fields"])
            time.sleep(float(job["answer_after"]))
            if job["outcome"] == "submit-504":
                return self._send(504, {"detail": "Gateway timeout"})
            if job["outcome"] == "submit-drop":
                self.close_connection = True
                return self.connection.close()
            return self._send(200, {"status": "IN_QUEUE", "queue_position": 0, **_urls(endpoint, job["request_id"])})

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            path, query = parts.path.strip("/"), parse_qs(parts.query)
            if path == "_fake/state":
                return self._send(200, {"submissions": len(state.jobs), "jobs": list(state.jobs.values())})
            host, _, rest = path.partition("/")
            if host == "api.fal.ai":
                return self._catalog(rest, query)
            if host == "queue.fal.run":
                return self._queue(rest)
            if host == "v3b.fal.media":
                return self._download(rest)
            return self._send(404, {"detail": "Not found"})

        def _catalog(self, path: str, query: dict) -> None:
            wanted = query.get("endpoint_id") or list(MODELS)
            known = [name for name in wanted if name in MODELS]
            if path == "v1/models/pricing":
                return self._send(200, {"prices": [
                    {"endpoint_id": name, "unit_price": MODELS[name][2], "unit": MODELS[name][3], "currency": "USD"}
                    for name in known]})
            models = []
            for name in known:
                title, category, _price, _unit, fields, required = MODELS[name]
                entry = {"endpoint_id": name, "metadata": {
                    "display_name": title, "category": category, "description": f"{title} (fake)", "status": "active",
                    "updated_at": "2026-12-01T00:00:00Z"}}
                if query.get("expand"):
                    entry["openapi"] = {
                        "paths": {f"/{name}": {"post": {"requestBody": {"content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Input"}}}}}}},
                        "components": {"schemas": {"Input": {
                            "type": "object", "properties": fields, "required": required}}}}
                models.append(entry)
            return self._send(200, {"models": models, "has_more": False, "next_cursor": None})

        def _queue(self, path: str) -> None:
            if time.time() < state.outage_until:
                return self._send(503, {"detail": "Service unavailable"})
            request_id = path.partition("/requests/")[2].split("/")[0]
            job = state.jobs.get(request_id)
            if job is None:
                return self._send(404, {"detail": "Request not found"})
            left = job["at"] + float(job["seconds"]) - time.time()
            if path.endswith("/status"):
                job["status_reads"] += 1
                status = "COMPLETED" if left <= 0 else ("IN_PROGRESS" if job["status_reads"] > 1 else "IN_QUEUE")
                return self._send(200 if left <= 0 else 202, {"status": status, **_urls(job["endpoint"], request_id)})
            if left > 0:
                return self._send(400, {"detail": "Request is still in progress"})
            job["result_reads"] += 1
            state.record(event="result", request_id=request_id, outcome=job["outcome"])
            if job["outcome"] == "fail":
                return self._send(422, {"detail": [{"loc": ["body", "image_url"], "type": "image_load_error",
                                                    "msg": "Failed to load the image. Please ensure the image file "
                                                           "is not corrupted and is in a supported format."}]})
            return self._send(200, output(job["endpoint"], request_id, job["images"], int(job["text"])))

        def _download(self, path: str) -> None:
            request_id, name = path.split("/")[-2:]
            job = state.jobs.get(request_id)
            if job is None:
                return self._send(404, {"detail": "File not found"})
            if job["lost_files"] > 0:
                job["lost_files"] -= 1
                return self._send(503, {"detail": "File temporarily unavailable"})
            job["downloads"].append(name)
            state.record(event="download", request_id=request_id, name=name)
            pad = int(job["bytes"])  # no two jobs make the same bytes: chat files are stored by hash
            if name.endswith(".glb"):
                return self._send(200, glb(pad, f"{request_id}/{name}"), "model/gltf-binary")
            if name.endswith(".png"):
                return self._send(200, png() + f"{request_id}/{name}".encode() + b"\x00" * pad, "image/png")
            if name.endswith(".wav"):
                return self._send(200, wav(), "audio/wav")
            if name.endswith(".mp4"):
                return self._send(200, b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * (64 + pad), "video/mp4")
            return self._send(200, b"Kaydara FBX Binary  \x00" + f"{request_id}/{name}".encode(), "application/octet-stream")

    return Handler


class FakeFal:
    """The server, on a thread of the process that starts it."""

    def __init__(self, *, port: int = 0, log_path: Path | None = None) -> None:
        self.state = State(log_path)
        self.server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self.state))
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, name="fake-fal", daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def install(directory: Path, url: str, path: str) -> str:
    """Write the ``node`` shim and :data:`URL_FILE` under ``directory``, a dev
    instance's scratch directory, and return ``path`` with the shim first."""
    real = shutil.which("node", path=path)
    if real is None:
        raise RuntimeError("--fake-fal needs node on PATH")
    bin_dir = Path(directory).resolve() / "fake-fal-bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    shim = bin_dir / "node"
    shim.write_text("#!/bin/sh\n"
                    f"DEVLOOP_FAKE_FAL_URL={shlex.quote(url)}\nexport DEVLOOP_FAKE_FAL_URL\n"
                    f"exec {shlex.quote(real)} --require {shlex.quote(str(PRELOAD))} \"$@\"\n", encoding="utf-8")
    shim.chmod(stat.S_IRWXU)
    (Path(directory) / URL_FILE).write_text(url, encoding="utf-8")
    return os.pathsep.join([str(bin_dir), path])


def point_app(directory: Path) -> bool:
    """Inside the dev app process, at every start: use the fake's catalog,
    schema, price and estimate addresses, and store its dummy key if none is stored.
    False when this instance was started without ``--fake-fal``."""
    marker = Path(directory) / URL_FILE
    if not marker.is_file():
        return False
    from app.core import encryption, fal_credential
    from app.db import database
    from app.services import fal_catalog, fal_pricing, fal_schema

    models = f"{marker.read_text(encoding='utf-8').strip()}/api.fal.ai/v1/models"
    fal_catalog.FAL_CATALOG_API = fal_schema.FAL_MODELS_API = models
    fal_pricing.PRICING_URL = f"{models}/pricing"
    fal_pricing.ESTIMATE_URL = f"{models}/pricing/estimate"
    if not fal_credential.key_stored():
        ready = encryption.is_encryption_ready()
        database.set_system_setting(fal_credential.API_KEY_SETTING,
                                    encryption.encrypt_value(FAKE_KEY) if ready else FAKE_KEY)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args(argv)
    fake = FakeFal(port=args.port, log_path=args.log)
    print(fake.url, flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        fake.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
