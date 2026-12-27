"""Signed, staged application updates supervised inside the stable Docker image.

Never edits /app, installs OS packages, or opens the Docker socket. Builds run
unprivileged with a credential-free environment. State and versions live on the
existing data volume. An update that declares the same database level as the
version it replaces (app/db/compatibility.json) takes no database copy: if its
first start fails, the previous version starts again over the same database.
Any other update copies the stopped application's database first; if that
first start fails, the copy is put back and the previous version runs again.
Without a copy or a matching level, a failed first boot blocks rollback over
migrated data.
"""
from __future__ import annotations

import base64
import bz2
from contextlib import ExitStack, contextmanager
import gzip
import hashlib
import lzma
import json
import os
import platform
import tarfile
import tempfile
from urllib.parse import urlsplit
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import zipfile

import httpx
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

def atomic_json(path, value):
    # Manifest verification is also used by offline publication checks. Do not
    # initialize app settings/database imports until the updater writes state.
    from app.core.application_updates import atomic_json as write_json

    return write_json(path, value)

# Immutable interpreter from the Dockerfile's python base image. A handed-over
# supervisor's sys.executable may belong to an overlay or an older release venv.
IMAGE_PYTHON = "/usr/local/bin/python3"
# Bump when the venv/pip installation recipe changes independently of signed inputs.
PYTHON_DEPENDENCY_RECIPE = 1
PYTHON_DEPENDENCY_PROBES = ("fastapi", "uvicorn", "httpx", "pydantic", "cryptography")
ORIGIN = "https://hobbycoders.com"
REVISION = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_ARCHIVE = 512 * 1024**2
MAX_NOTES = 4000
# "0.9.0" on a release, "0.9.0-dev.12+gabc1234" on an edge build.
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[.+-][A-Za-z0-9.+-]{1,60})?")
# stable: tagged releases, signed only after the release image passed container
# verification. nightly: daily main builds; edge is a one-release alias.
# The signed channel prevents the hub from relabeling nightly as stable.
CHANNELS = ("stable", "nightly", "edge")
_alias_logged = False


def normalize_channel(channel):
    return "nightly" if channel == "edge" else channel
# Image capabilities (docker/update_contract.py): a source update lists what it
# requires, an image what it provides.
CAPABILITY = re.compile(r"[a-z0-9][a-z0-9.-]{0,39}")
IMAGE_REQUIRED = "Needs a newer Docker image. This version keeps working."
IMAGE_NOTICE = ("A coming update needs a newer Docker image. This version keeps working; "
                "update the image when convenient.")


SNAPSHOT = re.compile(r"ai_shuffle_rollback_[0-9a-f]{12}")


class UpdateError(Exception):
    pass


def _log(message):
    print(f"container runtime: {message}", file=sys.stderr, flush=True)


def tree_lines(files):
    """Canonical listing signed as the manifest's tree (see scripts/source_archive.py)."""
    return b"".join(f"{path}\0{digest}\n".encode() for path, digest in sorted(files))


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_tree(directory, manifest):
    """Re-hash every signed source file before its code is built or run.

    The listing is kept beside the build and must hash to the signed tree
    digest, and every listed file must still match. Build outputs (venv,
    node_modules, dist, app/static) are not in the listing; they are rebuilt
    from these files and are not covered.
    """
    tree = manifest.get("tree")
    if not tree:
        raise UpdateError("This application build has no signed source tree; install a newer image")
    try:
        listing = (directory / "tree.txt").read_bytes()
    except FileNotFoundError:
        raise UpdateError("Application source listing is missing; download the update again") from None
    if hashlib.sha256(listing).hexdigest() != tree:
        raise UpdateError("Application source listing does not match the signed release")
    source = directory / "source"
    for line in listing.decode().splitlines():
        relative, digest = line.split("\0")
        path = source.joinpath(*PurePosixPath(relative).parts)
        if path.is_symlink() or not path.is_file() or file_digest(path) != digest:
            raise UpdateError("Application source files changed after download; download the update again")


def trusted_keys(public_key):
    """Parse public-only Ed25519 PEM blocks, refusing an empty trust bundle."""
    keys = []
    for block in re.findall(rb"-----BEGIN PUBLIC KEY-----[\s\S]*?-----END PUBLIC KEY-----", public_key):
        try:
            key = load_pem_public_key(block)
        except (ValueError, UnsupportedAlgorithm):
            continue
        if isinstance(key, Ed25519PublicKey):
            keys.append(key)
    if not keys:
        raise UpdateError("No valid Ed25519 update trust keys")
    return keys


def verify_manifest(text, public_key):
    if len(text) > 32768:
        raise UpdateError("Source manifest exceeds limits")
    try:
        envelope = json.loads(text)
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        for key in trusted_keys(public_key):
            try:
                key.verify(signature, payload)
                break
            except InvalidSignature:
                continue
        else:
            raise InvalidSignature
        result = json.loads(payload)
        if (result["format"] != 2 or not REVISION.fullmatch(result["revision"])
                or not DIGEST.fullmatch(result["sha256"])
                or type(result["size"]) is not int or not 0 < result["size"] <= MAX_ARCHIVE
                or type(result["sequence"]) is not int or not 0 < result["sequence"] < 2**53):
            raise ValueError("invalid fields")
        # Fields added after format 2 shipped. Older launchers ignore them; this
        # one requires channel and tree on every download and launch.
        if ("channel" in result and result["channel"] not in CHANNELS
                or "tree" in result and not (isinstance(result["tree"], str) and DIGEST.fullmatch(result["tree"]))
                or "version" in result and not (isinstance(result["version"], str) and VERSION.fullmatch(result["version"]))
                or "notes" in result and not (isinstance(result["notes"], str) and len(result["notes"]) <= MAX_NOTES)):
            raise ValueError("invalid release fields")
        container = result.get("container", {})
        if (type(container.get("sequence")) is not int or not 0 < container["sequence"] < 2**53
                or not DIGEST.fullmatch(container.get("runtime", ""))):
            raise UpdateError("This source update needs a newer container release")
        for field in ("requires", "recommends"):
            if field in container and not (isinstance(container[field], list) and len(container[field]) <= 32
                                           and all(isinstance(n, str) and CAPABILITY.fullmatch(n) for n in container[field])):
                raise ValueError("invalid container capabilities")
        validate_overlays(container)
        return result
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("Invalid or unsigned source manifest") from exc


def missing_capabilities(container, image):
    """What this image lacks to run the source, as a list; empty when it can.

    Manifests and images from before capabilities (#1821) compare the runtime
    string, as those images themselves still do. A base-1 release publishes
    the frozen string old images carry, so both sides agree.
    """
    requires, provides = container.get("requires"), image.get("provides")
    if requires is None or not isinstance(provides, list):
        return [] if container["runtime"] == image.get("runtime") else ["runtime"]
    return sorted(set(requires) - set(provides))


# Runtime overlays are opt-in, content-addressed and selected by the signed release,
# never by a global "current" symlink. Keeping selection with the source revision
# makes the existing database/source rollback restore runtimes as well.
MAX_RUNTIME_ARCHIVE = 512 * 1024**2
MAX_RUNTIME_EXPANDED = 2 * 1024**3
MAX_RUNTIME_STORE = 8 * 1024**3
RUNTIME_RESERVE = 256 * 1024**2
RUNTIME_KINDS = ("python", "node", "chromium", "tools")
# How the build starts an interpreter overlay once before using it.
RUNTIME_PROBES = {"python": ("-I", "-c", "pass"), "node": ("--version",)}


def runtime_platform():
    return "linux-" + {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine().lower())


def runtime_path(value):
    if (not isinstance(value, str) or not value or "\\" in value
            or PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts
            or str(PurePosixPath(value)) in ("", ".")):
        raise ValueError("invalid runtime path")
    return value


def runtime_url(value):
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("runtime downloads require credential-free HTTPS URLs")
    return value


def validate_overlays(container):
    overlays = container.get("overlays", [])
    if not isinstance(overlays, list) or len(overlays) > 16:
        raise ValueError("invalid runtime overlays")
    if overlays and "runtime-overlays-v1" not in container.get("requires", []):
        raise ValueError("runtime overlays require an overlay-aware image bootstrap")
    seen = set()
    for item in overlays:
        if not isinstance(item, dict) or item.get("kind") not in RUNTIME_KINDS:
            raise ValueError("unsupported runtime overlay (PostgreSQL and base OS stay in the image)")
        capability = item.get("capability")
        if (not isinstance(capability, str) or not CAPABILITY.fullmatch(capability)
                or not capability.startswith(item["kind"] + "-")
                or capability not in container.get("requires", [])):
            raise ValueError("overlay must provide a required, namespaced capability")
        if item.get("platform") not in ("linux-x86_64", "linux-aarch64"):
            raise ValueError("unsupported runtime platform")
        identity = (item["platform"], item["kind"])
        if identity in seen:
            raise ValueError("ambiguous runtime overlays")
        seen.add(identity)
        if (not isinstance(item.get("sha256"), str) or not DIGEST.fullmatch(item["sha256"])
                or type(item.get("size")) is not int or not 0 < item["size"] <= MAX_RUNTIME_ARCHIVE
                or type(item.get("unpacked_size")) is not int
                or not 0 < item["unpacked_size"] <= MAX_RUNTIME_EXPANDED):
            raise ValueError("invalid runtime checksum or size bounds")
        runtime_url(item["url"])
        runtime_path(item["executable"])
        if "library_path" in item:
            runtime_path(item["library_path"])


def selected_overlays(container, image):
    """Only supply missing capabilities; ordinary manifests keep the image path."""
    missing = set(missing_capabilities(container, image))
    return [item for item in container.get("overlays", [])
            if item["platform"] == runtime_platform() and item["capability"] in missing]


def unsatisfied_capabilities(container, image):
    supplied = {item["capability"] for item in selected_overlays(container, image)}
    return sorted(set(missing_capabilities(container, image)) - supplied)


def venv_python_paths(directory):
    """Read dependency paths without running an unverified interpreter."""
    python = directory / "venv/bin/python"
    config = directory / "venv/pyvenv.cfg"
    if config.is_symlink() or not config.is_file():
        raise UpdateError("Application Python environment has no valid configuration; rebuild the update")
    values = dict(line.split(" = ", 1) for line in config.read_text().splitlines() if " = " in line)
    if not values.get("home") or not values.get("executable"):
        raise UpdateError("Application Python environment has no base interpreter; rebuild the update")
    return python.resolve(), Path(values["home"]).resolve(), Path(values["executable"]).resolve()


def verify_venv_python(directory, runtime_python=None):
    """Every retained venv must use the base selected by its signed manifest."""
    binary, home, executable = venv_python_paths(directory)
    expected = Path(runtime_python or IMAGE_PYTHON).resolve()
    if home != expected.parent or executable != expected:
        raise UpdateError("Application Python interpreter differs from the signed runtime selection; rebuild the update")
    if binary != expected and (not binary.is_file() or file_digest(binary) != file_digest(expected)):
        raise UpdateError("Application Python executable differs from its verified base interpreter")


# Signed unpacked_size bounds all decompressed bytes, with only this fixed
# allowance for small archives' tar headers/padding. Large archives must include
# structural overhead in their signed bound. Metadata has separate tighter caps.
TAR_HEADER_ALLOWANCE = 64 * 1024
MAX_TAR_METADATA = 16 * 1024
MAX_TAR_METADATA_TOTAL = 64 * 1024
MAX_TAR_HEADERS = 50000


def _native_link(linkname):
    """A runtime archive's relative link target (always "/"-separated) as this OS stores it."""
    return linkname.replace("/", os.sep)


class BoundedTarStream:
    """Validate raw tar records BEFORE tarfile can allocate extended metadata."""
    def __init__(self, stream, unpacked_size, stop):
        self.stream, self.stop = stream, stop
        self.limit = unpacked_size + TAR_HEADER_ALLOWANCE
        self.payload_limit = unpacked_size
        self.total = self.payload = self.metadata = self.headers = self.padding = 0
        self.body = 0
        self.header = bytearray()
        self.pax = None
        self.pax_size = 0
        self.ended = False

    @staticmethod
    def validate_pax(payload):
        # Keep framing identical to the raw ustar headers: PAX size overrides
        # (including inherited global ones) can make tarfile seek into what this
        # guard considers payload. No size override is needed below our 2 GiB cap.
        # Allow only metadata that cannot change byte offsets or enable sparse
        # maps, rather than trying to enumerate every vendor extension.
        allowed = {b"path", b"linkpath", b"mtime", b"atime", b"ctime", b"uid", b"gid",
                   b"uname", b"gname", b"comment", b"hdrcharset"}
        offset = 0
        while offset < len(payload):
            space = payload.find(b" ", offset)
            digits = payload[offset:space] if space >= 0 else b""
            if not re.fullmatch(rb"[1-9][0-9]{0,4}", digits):
                raise UpdateError("Runtime archive has malformed PAX metadata")
            end = offset + int(digits)
            if end > len(payload) or end <= space + 2 or payload[end - 1:end] != b"\n":
                raise UpdateError("Runtime archive has malformed PAX metadata")
            key, separator, _ = payload[space + 1:end - 1].partition(b"=")
            if not separator or not key or b"\n" in key or b"\0" in key:
                raise UpdateError("Runtime archive has malformed PAX metadata")
            if key.startswith(b"GNU.sparse"):
                raise UpdateError("Runtime archive sparse files are not supported")
            if bytes(key) not in allowed:
                raise UpdateError("Runtime archive has an unsupported PAX key (size/offset overrides are forbidden)")
            offset = end

    def read(self, size=-1):
        if self.stop.is_set():
            raise UpdateError("Runtime archive interrupted")
        request = min(64 * 1024, self.limit - self.total + 1)
        if size >= 0:
            request = min(request, size)
        data = self.stream.read(request)
        self.total += len(data)
        if self.total > self.limit:
            raise UpdateError("Runtime archive exceeds signed decompressed size")
        offset = 0
        while offset < len(data):
            if self.ended:
                tail = data[offset:]
                self.padding += len(tail)
                if any(tail) or self.padding > tarfile.RECORDSIZE:
                    raise UpdateError("Runtime archive has excessive or nonzero trailing padding")
                break
            if self.body:
                count = min(self.body, len(data) - offset)
                if self.pax is not None:
                    self.pax.extend(data[offset:offset + count])
                    if count == self.body:
                        # tarfile parses the padded block, not just member.size.
                        # Reject hidden records in padding before handing it over.
                        if any(self.pax[self.pax_size:]):
                            raise UpdateError("Runtime archive has nonzero PAX padding")
                        self.validate_pax(self.pax[:self.pax_size])
                        self.pax = None
                self.body -= count
                offset += count
                continue
            count = min(512 - len(self.header), len(data) - offset)
            self.header.extend(data[offset:offset + count])
            offset += count
            if len(self.header) != 512:
                continue
            header = bytes(self.header)
            self.header.clear()
            if header == bytes(512):
                self.ended, self.padding = True, 512
                continue
            self.headers += 1
            if self.headers > MAX_TAR_HEADERS:
                raise UpdateError("Runtime archive has too many headers")
            if header[156:157] == tarfile.GNUTYPE_SPARSE:
                raise UpdateError("Runtime archive sparse files are not supported")
            member = tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
            if member.size < 0:
                raise UpdateError("Runtime archive has a negative size")
            if member.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
                self.metadata += member.size
                if member.size > MAX_TAR_METADATA or self.metadata > MAX_TAR_METADATA_TOTAL:
                    raise UpdateError("Runtime archive PAX/GNU metadata exceeds bounds")
                if member.type in (tarfile.XHDTYPE, tarfile.XGLTYPE) and member.size:
                    self.pax, self.pax_size = bytearray(), member.size
            elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                self.payload += member.size
                if self.payload > self.payload_limit:
                    raise UpdateError("Runtime archive exceeds signed expanded size")
            elif member.type not in (tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE) or member.size:
                raise UpdateError("Runtime archive contains a special file or invalid header")
            self.body = (member.size + 511) // 512 * 512
        if not data and (self.body or self.header):
            raise UpdateError("Runtime archive is truncated")
        return data


def runtime_tar_stream(stack, archive, item, stop):
    raw = stack.enter_context(archive.open("rb"))
    magic = raw.read(6)
    raw.seek(0)
    if magic.startswith(b"\x1f\x8b"):
        stream = stack.enter_context(gzip.GzipFile(fileobj=raw))
    elif magic.startswith(b"BZh"):
        stream = stack.enter_context(bz2.BZ2File(raw))
    elif magic.startswith(b"\xfd7zXZ\x00"):
        stream = stack.enter_context(lzma.LZMAFile(raw))
    else:
        stream = raw
    return BoundedTarStream(stream, item["unpacked_size"], stop)


class RuntimeOverlays:
    def __init__(self, root, stop=None):
        self.root = Path(root) / "runtime-overlays"
        self.stop = stop or threading.Event()

    def directory(self, item):
        path = self.root / item["sha256"]
        if self.root.is_symlink() or path.is_symlink():
            raise UpdateError("Linked runtime overlay directory is not supported")
        return path

    def installed(self, item):
        directory = self.directory(item)
        try:
            # Verify the retained signed archive AND its extracted contents on
            # reuse/launch. A local receipt alone is not a trust root.
            archive = directory / "runtime.tar"
            if archive.is_symlink() or (directory / "payload").is_symlink():
                raise UpdateError("Linked runtime overlay payload is not supported")
            if archive.stat().st_size != item["size"] or file_digest(archive) != item["sha256"]:
                raise UpdateError("Runtime overlay checksum or size mismatch")
            self.unpack(archive, directory / "payload", item, verify=True)
            executable = directory / "payload" / item["executable"]
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise UpdateError("Runtime overlay executable is missing or not executable")
            if "library_path" in item and not (directory / "payload" / item["library_path"]).is_dir():
                raise UpdateError("Runtime overlay library directory is missing")
        except (OSError, ValueError, tarfile.TarError) as exc:
            raise UpdateError("Runtime overlay is incomplete; download the update again") from exc
        return directory / "payload"

    def download(self, item, target):
        url = item["url"]
        size, digest = 0, hashlib.sha256()
        # Do not send the hub lease or inherited proxy credentials to artifact
        # hosts. GitHub release URLs redirect to HTTPS object storage.
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=120) as client:
            for redirects in range(6):
                with client.stream("GET", url) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and redirects < 5:
                        url = runtime_url(str(response.url.join(response.headers["location"])))
                        continue
                    if response.status_code != 200:
                        raise UpdateError(f"Runtime download failed ({response.status_code})")
                    with target.open("xb") as output:
                        for chunk in response.iter_bytes():
                            size += len(chunk)
                            if self.stop.is_set() or size > item["size"]:
                                raise UpdateError("Runtime download interrupted or exceeds signed size")
                            digest.update(chunk)
                            output.write(chunk)
                    break
        if size != item["size"] or digest.hexdigest() != item["sha256"]:
            raise UpdateError("Runtime overlay checksum or size mismatch")

    def unpack(self, archive, target, item, verify=False):
        total, seen, links, expected = 0, set(), [], set()
        with ExitStack() as stack:
            bounded = runtime_tar_stream(stack, archive, item, self.stop)
            tar = stack.enter_context(tarfile.open(fileobj=bounded, mode="r|"))
            for member in tar:
                if member.isdir() and str(PurePosixPath(member.name)) == ".":
                    continue
                name = str(PurePosixPath(runtime_path(member.name)))
                if name in seen or len(seen) >= 50000 or self.stop.is_set():
                    raise UpdateError("Runtime archive has duplicate paths, too many files or was interrupted")
                seen.add(name)
                expected.add(name)
                expected.update(str(parent) for parent in PurePosixPath(name).parents if str(parent) != ".")
                path = target / name
                if not path.resolve().is_relative_to(target.resolve()):
                    raise UpdateError("Runtime archive path escapes its directory")
                if member.issym() or member.islnk():
                    link = member.linkname
                    if not link or PurePosixPath(link).is_absolute() or "\\" in link:
                        raise UpdateError("Runtime archive has an unsafe link")
                    destination = (path.parent if member.issym() else target) / link
                    if not destination.resolve().is_relative_to(target.resolve()):
                        raise UpdateError("Runtime archive link escapes its directory")
                    links.append((path, destination, member))
                elif member.isdir():
                    if verify and (path.is_symlink() or not path.is_dir()):
                        raise UpdateError("Installed runtime directory does not match signed archive")
                    if not verify:
                        path.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    total += member.size
                    if total > item["unpacked_size"]:
                        raise UpdateError("Runtime archive exceeds signed expanded size")
                    stream = tar.extractfile(member)
                    if verify:
                        if path.is_symlink() or not path.is_file() or file_digest(path) != hashlib.file_digest(stream, "sha256").hexdigest():
                            raise UpdateError("Installed runtime file does not match signed archive")
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with path.open("xb") as output:
                            shutil.copyfileobj(stream, output, 1024 * 1024)
                        path.chmod(0o755 if member.mode & 0o111 else 0o644)
                        # The signed time, not the unpack time: Python checks
                        # the archive's .pyc files against their source times.
                        os.utime(path, (member.mtime, member.mtime))
                else:
                    raise UpdateError("Runtime archive contains a special file")
            # tarfile stops at its end marker. Still consume the decompressor
            # through the cap, rejecting padding bombs and concatenated data.
            while bounded.read(64 * 1024):
                pass
        # Links are last: no file can be extracted through a symlink.
        for path, destination, member in links:
            destination = destination.resolve()
            if (not destination.is_relative_to(target.resolve())
                    or not path.parent.resolve().is_relative_to(target.resolve())):
                raise UpdateError("Runtime archive has an escaping link")
            if verify:
                if member.issym():
                    if not path.is_symlink() or os.readlink(path) != _native_link(member.linkname):
                        raise UpdateError("Installed runtime link does not match signed archive")
                elif not path.is_file() or file_digest(path) != file_digest(destination):
                    raise UpdateError("Installed runtime hard link does not match signed archive")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                if member.issym():
                    # Native separators and the target's kind: Windows does not
                    # resolve "/" in a relative link, nor a file link to a folder.
                    path.symlink_to(_native_link(member.linkname), target_is_directory=destination.is_dir())
                elif destination.is_file() and not destination.is_symlink():
                    os.link(destination, path)
                else:
                    raise UpdateError("Runtime archive has an unsafe hard link")
        # Resolve after all links exist: portable Python archives may carry a
        # python -> python3 -> python3.x chain in either order.
        for path, _, _ in links:
            if not path.resolve().is_relative_to(target.resolve()) or not path.exists():
                raise UpdateError("Runtime archive has a dangling or escaping link")
        if verify and {path.relative_to(target).as_posix() for path in target.rglob("*")} != expected:
            raise UpdateError("Installed runtime contains files absent from signed archive")

    def prepare(self, items):
        if not items:
            return
        if self.root.is_symlink():
            raise UpdateError("Linked runtime overlay directory is not supported")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.root.chmod(0o755)  # public signed runtimes, read-only to the isolated agent
        for item in items:
            directory = self.directory(item)
            if directory.exists():
                self.installed(item)
                continue
            need = item["size"] + item["unpacked_size"]
            used = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
            if used + need > MAX_RUNTIME_STORE or shutil.disk_usage(self.root).free < need + RUNTIME_RESERVE:
                raise UpdateError("Not enough disk space for runtime overlays; current version is unchanged")
            stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
            try:
                archive = stage / "runtime.tar"
                self.download(item, archive)
                payload = stage / "payload"
                payload.mkdir()
                self.unpack(archive, payload, item)
                executable = payload / item["executable"]
                if not executable.is_file() or not os.access(executable, os.X_OK):
                    raise UpdateError("Runtime overlay executable is missing or not executable")
                if "library_path" in item and not (payload / item["library_path"]).is_dir():
                    raise UpdateError("Runtime overlay library directory is missing")
                stage.chmod(0o755)
                # Nothing writes into a signed runtime once it is installed:
                # an interpreter would otherwise rewrite or add bytecode in its
                # own library, and the next verification refuses the overlay.
                for path in [payload, *payload.rglob("*")]:
                    if path.is_dir() and not path.is_symlink():
                        path.chmod(0o555)
                stage.rename(directory)
            finally:
                if stage.exists():
                    remove_tree(stage)

    def environment(self, items, env):
        env = dict(env)
        python = None
        for item in items:
            payload = self.installed(item)
            executable = payload / item["executable"]
            env["PATH"] = str(executable.parent) + os.pathsep + env.get("PATH", "")
            if item["kind"] == "python":
                python = str(executable)
            elif item["kind"] == "chromium":
                env["CHROME_EXECUTABLE"] = str(executable)
            if "library_path" in item:
                env["LD_LIBRARY_PATH"] = str(payload / item["library_path"]) + (
                    os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
        return env, python

    def prune(self, keep):
        if not self.root.exists() or self.root.is_symlink():
            return
        for path in self.root.iterdir():
            if (DIGEST.fullmatch(path.name) or path.name.startswith(".staging-")) and path.name not in keep:
                if path.is_dir() and not path.is_symlink():
                    remove_tree(path)


def remove_tree(path: Path) -> None:
    """shutil.rmtree for an overlay, whose payload directories are read-only."""
    for directory, _, _ in os.walk(path):
        if not os.path.islink(directory):
            os.chmod(directory, 0o755)
    shutil.rmtree(path)


# What a hand-over runs from the update's source (docker/container_runtime.py).
# Compile the app, Fluid, the dependencies and the standard library into this
# update's own bytecode directory while the old version is still running. The
# app runs with PYTHONDONTWRITEBYTECODE=1 and with sys.pycache_prefix pointing
# at that directory (dependencies.pth), so without this step nothing there is
# ever written and EVERY start compiles every module it imports from source
# (measured: 3.4 s against 1.65 s to import app.main). Reads verified sources
# only, and writes nowhere but the prefix: it stops when the prefix is not the
# one this update owns, so shared installations stay untouched.
BYTECODE_SCRIPT = """
import compileall, os, re, sys, sysconfig
source, workers, prefix = sys.argv[1], int(sys.argv[2]), sys.argv[3]
if sys.pycache_prefix != prefix:
    sys.exit(3)
skip = re.compile(r"[/\\\\](site-packages|test|tests|idlelib|lib2to3|turtledemo|tkinter|ensurepip)[/\\\\]")
folders = [(source, None), (sysconfig.get_path("stdlib"), skip)]
folders += [(entry, None) for entry in sys.path if entry.endswith("site-packages") and os.path.isdir(entry)]
for folder, rx in folders:
    try:
        compileall.compile_dir(folder, quiet=2, workers=workers, rx=rx)
    except Exception:
        pass
"""
BYTECODE_WORKERS = 8


HANDOVER_FILES = ("docker/container_runtime.py", "docker/application_updates.py",
                  "docker/chrome-supervisor.sh", "docker/start-chrome.sh")


# The database compatibility level a source tree declares (the file is part of
# the signed tree). A release raises it when its migrations remove, rename or
# retype something older code reads (scripts/ci/database_compatibility.py).
DATABASE_COMPATIBILITY = "app/db/compatibility.json"
# The image capability (docker/update_contract.py) that says the image's own
# supervisor understands state["compatible"]. A container restart during an
# update's first start is handled by the image's code, not the update's.
LEVEL_CAPABILITY = "database-level-v1"


def database_level(source):
    """The level ``source`` declares, or None when it declares none (code from
    before levels) or the file cannot be read."""
    path = Path(source) / DATABASE_COMPATIBILITY
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            return None
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    level = data.get("level") if isinstance(data, dict) and data.get("format") == 1 else None
    return level if type(level) is int and 0 < level < 2**31 else None


def discard_name(snapshot):
    """What the database an update left behind is renamed to on rollback."""
    return snapshot.replace("_rollback_", "_failed_", 1)


def handover_target(root, image, public_key):
    """The active update whose own supervisor this image may start, or None.

    Read-only. Only a healthy, verified, compatible active update qualifies:
    never while a first boot is pending or blocked, never for a revision whose
    supervisor did not reach a healthy app last time (handover.json), and never
    when the image is newer than the update (the image's code then runs, and
    ContainerUpdates resets the state). Returns (revision, python, script).
    """
    root = Path(root)
    try:
        state = json.loads((root / "state.json").read_text())
    except FileNotFoundError:
        return None
    if not isinstance(state, dict):
        raise UpdateError("Invalid container update state")
    revision = state.get("active")
    if (not isinstance(revision, str) or not REVISION.fullmatch(revision) or state.get("booting")
            or state.get("blocked") or revision in (state.get("failed") or [])):
        return None
    try:
        trial = json.loads((root / "handover.json").read_text())
    except FileNotFoundError:
        trial = None
    if isinstance(trial, dict) and trial.get("revision") == revision:
        raise UpdateError(f"The supervisor of update {revision[:12]} did not reach a healthy start before")
    directory = root / "versions" / revision
    if directory.is_symlink():
        raise UpdateError("Linked application directory is not supported")
    manifest = verify_manifest((directory / "release.json").read_bytes(), public_key)
    if manifest["revision"] != revision:
        raise UpdateError("Installed revision mismatch")
    if image["sequence"] > manifest["container"]["sequence"] or unsatisfied_capabilities(manifest["container"], image):
        return None
    _, runtime_python = RuntimeOverlays(root).environment(selected_overlays(manifest["container"], image), {})
    source, python = directory / "source", directory / "venv/bin/python"
    script = source / "docker/container_runtime.py"
    if not (directory / "complete").is_file() or not python.is_file() or not script.is_file():
        return None
    verify_tree(directory, manifest)
    verify_venv_python(directory, runtime_python)
    # verify_tree checks the files the signed listing names; what the image
    # will run must be among them, not merely present beside them.
    listed = {line.split("\0")[0] for line in (directory / "tree.txt").read_text().splitlines()}
    if not set(HANDOVER_FILES) <= listed:
        return None
    return revision, python, script


def extract_source(archive, target, revision):
    """Bound ZIP expansion, reject aliases, links, devices and traversal before writing."""
    with zipfile.ZipFile(archive) as zipped:
        entries = zipped.infolist()
        if len(entries) > 100000 or sum(item.file_size for item in entries) > 2 * 1024**3:
            raise UpdateError("Source archive expansion exceeds limits")
        roots, seen = set(), set()
        for item in entries:
            name = item.filename.rstrip("/")
            parts = name.split("/")
            mode = item.external_attr >> 16
            if (not name or name.startswith("/") or "\\" in name
                    or any(part in ("", ".", "..") or ":" in part or "\0" in part for part in parts)
                    or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                    or name.casefold() in seen or item.flag_bits & 1):
                raise UpdateError("Unsafe source archive entry")
            roots.add(parts[0])
            seen.add(name.casefold())
        if len(roots) != 1 or not re.fullmatch(
                rf"(?:ai-shuffle-{revision}|HobbyCoders-ai-shuffle-{revision[:7]}[a-f0-9]*)",
                next(iter(roots)), re.IGNORECASE):
            raise UpdateError("Unexpected source archive root")
        root = roots.pop()
        target.mkdir()
        files = []
        for item in entries:
            relative = PurePosixPath(item.filename).parts[1:]
            if not relative:
                continue
            destination = target.joinpath(*relative)
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with zipped.open(item) as source, destination.open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        output.write(chunk)
                # The archive's executable bit and nothing else of its mode: a
                # shipped launcher (app/core/jq_shim/bin/jq) must stay runnable.
                if (item.external_attr >> 16) & 0o111:
                    destination.chmod(0o755)
                files.append(("/".join(relative), digest.hexdigest()))
        return files


def build_environment(home):
    # No database descriptor, provider keys, cloud tokens, proxy or pip/npm config.
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "CI": "true",
            "LANG": "C.UTF-8", "PIP_CONFIG_FILE": os.devnull,
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONNOUSERSITE": "1",
            "NPM_CONFIG_USERCONFIG": os.devnull, "ELECTRON_SKIP_BINARY_DOWNLOAD": "1"}


# Check the release manifest shortly after launch, then once a day. A
# check can also be requested from the app at any time.
FIRST_CHECK_SECONDS = 15
CHECK_INTERVAL_SECONDS = 24 * 3600


class ContainerUpdates:
    def __init__(self, root, image, public_key, allowed, lifecycle, channel="stable", database=None, *,
                 refresh_mode="unknown", image_root=None):
        if channel not in CHANNELS:
            raise UpdateError("Unknown update channel")
        global _alias_logged
        if channel == "edge" and not _alias_logged:
            print("Update channel edge is deprecated; using nightly", flush=True)
            _alias_logged = True
        self.channel = normalize_channel(channel)
        # The supervisor's managed database (container_runtime.Database), for
        # the copy taken before an update's first start. None keeps the
        # original contract: a failed first boot blocks.
        self.database = database
        # The image's own code (/app), for the database level it declares.
        self.image_root = Path(image_root) if image_root else None
        self.offer = {}
        # Set when the feed's release recommends a capability this image lacks.
        self.notice = None
        self.root = Path(root)
        self.image = image
        self.public_key = public_key
        self.allowed = allowed
        self.lifecycle = lifecycle
        self.state = {}
        # Capture the code actually loaded, not GIT_SHA (which names the app).
        handed = os.environ.get("SHUFFLE_HANDED_OVER")
        self.updater_revision = (handed if handed and REVISION.fullmatch(handed)
                                 and Path(__file__).resolve().parents[2].name == handed
                                 else None if handed else image.get("revision"))
        self.refresh_mode = refresh_mode  # supplied by the owning supervisor, not the app
        self.diagnostics = None
        self.diagnostic_started = None
        self.refresh_requested = threading.Event()  # legacy intents are refused by the supervisor
        self.stop = threading.Event()
        self.overlays = RuntimeOverlays(self.root, self.stop)
        self.thread = None
        self.install_requested = threading.Event()
        self.running = None
        # The revision whose failed first start was last rolled back, if any.
        self.rolled_back = None
        # When the feed was last read (epoch seconds). Workers compare it with
        # each other's to tell "checked and found nothing" from "not checked
        # since another worker found an update".
        self.checked_at = None
        self.next_check = time.monotonic() + FIRST_CHECK_SECONDS
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            from app.core.application_updates import safe_update_metadata
            self.diagnostics = safe_update_metadata({"diagnostics": json.loads(
                (self.root / "diagnostics.json").read_text())})["diagnostics"]
        except (OSError, ValueError, TypeError):
            pass
        self.state_path = self.root / "state.json"
        self.request_path = self.root / "request.json"
        try:
            self.state = json.loads(self.state_path.read_text())
            if not isinstance(self.state, dict):
                raise ValueError("state")
            for field in ("active", "previous", "pending", "booting"):
                if field in self.state and not REVISION.fullmatch(self.state[field]):
                    raise ValueError("revision")
            for revision in self.state.get("failed", []):
                if not REVISION.fullmatch(revision):
                    raise ValueError("failed revision")
            if "snapshot" in self.state and not SNAPSHOT.fullmatch(self.state["snapshot"]):
                raise ValueError("snapshot")
            if "compatible" in self.state and self.state["compatible"] is not True:
                raise ValueError("compatible")
        except FileNotFoundError:
            pass
        except Exception as exc:
            raise UpdateError("Invalid container update state; files retained") from exc
        # An interrupted explicit restart must not become permission on next boot.
        self.request_path.unlink(missing_ok=True)
        if self.state.get("booting"):
            # Power loss or a kill during an update's first start: put the
            # database copy back and run the previous version.
            self.failed()
        self.discard_copies()
        pending = self.state.get("pending")
        if pending:
            staged_manifest = self.manifest(pending)
            staged = staged_manifest["container"]
            if (staged["sequence"] <= self.image["sequence"] or unsatisfied_capabilities(staged, self.image)
                    or normalize_channel(staged_manifest.get("channel")) != self.channel):
                self.state.pop("pending")
                self.save()
            else:
                self.remember(staged_manifest)
        retained = [self.manifest(revision) for revision in
                    {*self.state.get("failed", []), self.state.get("active")} if revision]
        if retained and all(self.image["sequence"] > m["container"]["sequence"] for m in retained):
            # A milestone strictly newer than every possibly migrated revision.
            self.state = {"pending": self.state["pending"]} if self.state.get("pending") else {}
            self.save()
        if self.state.get("blocked"):
            raise UpdateError("An application update failed first boot. Install a newer image; older code cannot safely run over this database. Files retained.")
        if not self.rolled_back:
            self.publish("ready" if self.state.get("pending") else "idle")

    def directory(self, revision):
        if not REVISION.fullmatch(revision):
            raise UpdateError("Invalid revision")
        directory = self.root / "versions" / revision
        if directory.is_symlink():
            raise UpdateError("Linked application directory is not supported")
        return directory

    def manifest(self, revision):
        manifest = verify_manifest((self.directory(revision) / "release.json").read_bytes(), self.public_key)
        if manifest["revision"] != revision:
            raise UpdateError("Installed revision mismatch")
        return manifest

    def save(self):
        atomic_json(self.state_path, self.state)

    def remember(self, manifest):
        """The release name and notes shown beside the update button."""
        self.offer = {"revision": manifest["revision"], "release": manifest.get("version"), "notes": manifest.get("notes")}

    def updater_status(self):
        refresh = self.refresh_mode
        if refresh in ("available", "container_restart_required"):
            # A legacy supervisor may still pass "available". Live refresh is
            # deferred until admission can be fenced without stopping new work.
            refresh = "container_restart_required"
            identified = isinstance(self.updater_revision, str) and REVISION.fullmatch(self.updater_revision)
            if (not identified or not self.state.get("active") or self.state.get("active") == self.updater_revision
                    or self.state.get("booting") or self.state.get("blocked") or self.state.get("pending")):
                refresh = ("current" if identified
                           and self.state.get("active") == self.updater_revision else "unknown")
        return {"revision": self.updater_revision,
                "capabilities": ["stage-diagnostics-v1", "dependency-cache-v1", "prebuilt-ui-v1",
                                 "node-output-cache-v1"],
                "refresh": refresh}

    def begin_diagnostics(self, revision):
        self.diagnostic_started = time.monotonic()
        self.diagnostics = {"revision": revision, "stages": [], "total_elapsed_ms": 0}

    def record_stage(self, stage, started, outcome):
        if self.diagnostics is None:
            return
        item = {"stage": stage, "elapsed_ms": round(max(0, time.monotonic() - started) * 1000, 3),
                "outcome": outcome}
        self.diagnostics["stages"] = [*self.diagnostics["stages"], item][-96:]
        self.diagnostics["total_elapsed_ms"] = round(max(0, time.monotonic() - self.diagnostic_started) * 1000, 3)
        # No commands, paths, environment, URLs or exception messages.
        try:
            _log(json.dumps({"event": "update_stage", **item}, sort_keys=True))
        except (OSError, ValueError):
            pass

    @contextmanager
    def stage(self, name):
        started, result = time.monotonic(), {"outcome": "completed"}
        try:
            yield result
        except BaseException:
            result["outcome"] = "failed"
            raise
        finally:
            self.record_stage(name, started, result["outcome"])

    def publish(self, phase, message=None, error=None, version=None):
        pending = self.state.get("pending")
        if phase == "ready" and pending and self.offer.get("revision") != pending:
            # "ready" always names the staged build, even after a check offered a
            # newer one that was not downloaded (#98): never B's name over A's install.
            try:
                self.remember(self.manifest(pending))
            except Exception:
                self.offer = {"revision": pending}
        offered = self.offer if phase in ("available", "ready", "downloading") else {}
        if self.diagnostics is not None:
            try:
                atomic_json(self.root / "diagnostics.json", self.diagnostics)
            except OSError:
                pass  # diagnostics cannot prevent an update or rollback
        atomic_json(self.root / "status.json", {"phase": phase, "message": message,
                    "error": error, "version": (version or self.state.get("pending") or self.running or "")[:12] or None,
                    "staged_version": pending if pending != self.running else None,
                    "release": offered.get("release"), "notes": offered.get("notes"), "channel": self.channel,
                    "checked_at": self.checked_at, "notice": self.notice,
                    "updater": self.updater_status(), "diagnostics": self.diagnostics})

    def release_name(self, revision):
        try:
            return self.manifest(revision).get("version") or revision[:12]
        except Exception:
            return revision[:12]

    def failed(self):
        """An update's first start failed. Returns True when the previous
        version (state["active"], or the image's own code) may run again:
        the update's database copy was put back, or the update needed none
        (state["compatible"]: both versions declare the same database level,
        so the previous one reads whatever this one migrated). The update
        stays in state["failed"] and is not offered automatically again.
        Otherwise, or when putting the copy back fails, the worker is
        blocked as before: older code never runs over a database a newer
        level may have migrated.

        The caller has stopped the failed application first."""
        revision = self.state.get("booting")
        if not revision:
            return False
        snapshot = self.state.get("snapshot")
        compatible = self.state.get("compatible") is True and not snapshot
        restored = False
        if snapshot and self.database is not None:
            try:
                self.database.restore_snapshot(snapshot, discard_name(snapshot))
                restored = True
            except Exception as exc:
                _log(f"could not put back the database copy taken before update {revision[:12]} "
                     f"({type(exc).__name__}); the copy {snapshot} is kept")
        self.state.pop("booting")
        self.state["failed"] = sorted({*self.state.get("failed", []), revision})
        self.state.pop("pending", None)
        if not restored and not compatible:
            self.state["blocked"] = True
            self.save()
            return False
        self.state.pop("snapshot", None)
        self.state.pop("compatible", None)
        self.save()
        self.rolled_back = revision
        self.running = None
        if restored:
            _log(f"application update {revision[:12]} failed to start; restored the database copy "
                 "and starting the previous version")
            self.drop_copy(discard_name(snapshot))
            kept = "Your data is as it was before the update."
        else:
            _log(f"application update {revision[:12]} failed to start; it needed no database copy, "
                 "starting the previous version over the same database")
            kept = "This update needed no copy of the database, so your data was kept as it is."
        self.publish("error", error=(
            f"Version {self.release_name(revision)} failed to start, so this worker went back to the "
            f"previous version. {kept}"), version=revision)
        return True

    def drop_copy(self, name):
        try:
            self.database.drop_update_database(name)
        except Exception as exc:
            _log(f"could not remove the database copy {name} ({type(exc).__name__}); "
                 "it is removed at the next start")

    def discard_copies(self):
        """Remove database copies no update state refers to (an interrupted
        activation or clean-up). Never blocks a start."""
        if self.database is None or self.state.get("blocked"):
            return  # a blocked worker keeps everything for the operator
        try:
            names = self.database.update_databases()
        except Exception as exc:
            _log(f"could not list update database copies ({type(exc).__name__})")
            return
        for name in names:
            if name != self.state.get("snapshot"):
                self.drop_copy(name)

    def healthy(self):
        if self.state.get("booting") == self.running and self.running:
            if self.state.get("active"):
                self.state["previous"] = self.state["active"]
            self.state["active"] = self.running
            self.state.pop("pending", None)
            self.state.pop("booting", None)
            snapshot = self.state.pop("snapshot", None)
            self.state.pop("compatible", None)
            if self.running in self.state.get("failed", []):
                # An earlier failed attempt of this revision, retried by request.
                self.state["failed"] = [r for r in self.state["failed"] if r != self.running]
                if not self.state["failed"]:
                    self.state.pop("failed")
            self.save()
            if snapshot and self.database is not None:
                self.drop_copy(snapshot)
            self.publish("idle", "Updated version is running.")
            self.prune()

    def prune_overlays(self):
        if not self.overlays.root.exists() or self.state.get("blocked"):
            return
        try:
            keep = set()
            revisions = {self.state.get(field) for field in ("active", "previous", "pending", "booting")}
            revisions.add(os.environ.get("SHUFFLE_HANDED_OVER"))
            revisions.update(self.state.get("failed", []))
            for revision in revisions:
                if revision:
                    keep.update(item["sha256"] for item in selected_overlays(self.manifest(revision)["container"], self.image))
                    directory = self.directory(revision)
                    if (directory / "venv").exists():
                        # Protect inherited dependencies from older updaters too.
                        # Launch refuses a manifest/base mismatch, but cleanup
                        # must not silently break a retained venv.
                        for path in venv_python_paths(directory):
                            if path.is_relative_to(self.overlays.root.resolve()):
                                name = path.relative_to(self.overlays.root.resolve()).parts[0]
                                if DIGEST.fullmatch(name):
                                    keep.add(name)
            self.overlays.prune(keep)
        except (OSError, UpdateError):
            # Never guess which runtimes are disposable when retained manifests
            # are unreadable, or turn a successful boot into a cleanup failure.
            _log("runtime overlay cleanup deferred; retained runtimes are kept")

    def prune(self):
        self.prune_overlays()
        # Keep one prior build for diagnosis, never for automatic rollback.
        # Failed revisions are retained until superseded by a newer image.
        keep = {self.state.get(field) for field in ("active", "previous", "pending", "booting")}
        keep.update(self.state.get("failed", []))
        keep.add(os.environ.get("SHUFFLE_HANDED_OVER"))
        try:
            for candidate in (self.root / "versions").iterdir():
                if (REVISION.fullmatch(candidate.name) and candidate.name not in keep
                        and candidate.is_dir() and not candidate.is_symlink()):
                    shutil.rmtree(candidate)
        except OSError:
            self.publish("idle", "Application updated. Some old build files could not be removed.")
        self.prune_dependencies()

    def require_resolved_first_boot(self):
        if self.state.get("booting"):
            raise UpdateError("The update is still starting. Wait for its first start to finish before restarting again.")

    def launch(self, env, activate=False):
        revision = self.state.get("active")
        if activate:
            self.require_resolved_first_boot()
            if not self.allowed():
                raise UpdateError("Application updates are disabled")
            revision = self.state.get("pending")
            if not revision:
                raise UpdateError("No application update is ready")
        if not revision:
            if not activate:
                self.running = None  # the image's own code
            return [IMAGE_PYTHON, "-m", "app.main"], None, env
        manifest = self.manifest(revision)
        if unsatisfied_capabilities(manifest["container"], self.image):
            raise UpdateError(self.runtime_mismatch(manifest))
        directory = self.directory(revision)
        source = directory / "source"
        python = directory / "venv/bin/python"
        if not (directory / "complete").is_file() or not (source / "app/static/index.html").is_file() or not python.is_file():
            raise UpdateError("Application build is incomplete")
        verify_tree(directory, manifest)
        env = dict(env, GIT_SHA=revision, PYTHONNOUSERSITE="1", TOOLS_DIR=str(source / "tools"),
                   BROWSER_MCP_ENTRY=str(source / "browser-mcp/dist/index.js"))
        if manifest.get("version"):
            env["APP_VERSION"] = manifest["version"]
        for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(key, None)
        selected = selected_overlays(manifest["container"], self.image)
        env.pop("SHUFFLE_RUNTIME_OVERLAYS", None)
        env, runtime_python = self.overlays.environment(selected, env)
        verify_venv_python(directory, runtime_python)
        if selected:
            env["SHUFFLE_RUNTIME_OVERLAYS"] = "1"
        env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
        if not activate:
            self.running = revision
        return [str(python), "-m", "app.main"], str(source), env

    def runtime_mismatch(self, manifest):
        """Why the installed update cannot start on this image, and the way out.

        Reached only for the active update: a staged one built for another
        image is dropped at startup, and an image newer than the update never
        keeps it. So the image is at or behind the update on main, and its
        bundled code is refused over a database that update may have migrated.
        """
        container = manifest["container"]
        release = manifest.get("version") or manifest["revision"][:12]
        return (f"The installed application update {release} ({manifest.get('channel', 'stable')} channel, "
                f"main revision {container['sequence']}) was built for a different container image. "
                f"This image ({self.image['revision'][:12]}, main revision {self.image['sequence']}) is not newer "
                "than that update, so its own code is not run over the update's database. Change to an image "
                f"built from main revision {container['sequence']} or later, or, to run this image's code over "
                "the existing data anyway, stop the container and delete application-updates/state.json "
                "from the data volume; files retained.")

    def restore_point_needed(self, revision):
        """Whether installing ``revision`` takes a database copy first.

        Not when it and the version running now declare the same database
        level: its migrations then only add, the previous version runs over
        the migrated database, and a failed first start goes back by starting
        that version again. A level that differs or is unknown on either side
        (code from before levels, an unreadable file) keeps the copy, as do
        AI_SHUFFLE_UPDATE_RESTORE_POINT=always and an image built before
        LEVEL_CAPABILITY: if the container restarts during the first start,
        that image's own supervisor would find no copy and block."""
        if os.environ.get("AI_SHUFFLE_UPDATE_RESTORE_POINT", "").strip().lower() == "always":
            return True
        if LEVEL_CAPABILITY not in (self.image.get("provides") or []):
            return True
        try:
            active = self.state.get("active")
            current = self.directory(active) / "source" if active else self.image_root
            if not revision or current is None:
                return True
            level = database_level(current)
            return level is None or level != database_level(self.directory(revision) / "source")
        except UpdateError:
            return True

    def snapshot_room(self):
        """Refuse an install before stopping anything when the database copy
        would not fit; the message says how much space is needed."""
        if self.database is None or not self.restore_point_needed(self.state.get("pending")):
            return
        try:
            free, need = self.database.snapshot_space()
        except Exception as exc:
            raise UpdateError("Could not check free disk space for the update; the current version keeps running") from exc
        if free < need:
            raise UpdateError(
                "Not enough free disk space for the copy of the database the update keeps until the new "
                f"version has started ({free / 1024**3:.1f} GB free, {need / 1024**3:.1f} GB needed). "
                "Free some space on the data volume and try again; the current version keeps running.")

    def activating(self):
        # After the old app stopped, before anything could migrate the DB: copy
        # it when this update needs a copy (restore_point_needed), then record
        # the first start. A failed copy raises before booting is saved, and
        # the old version is started again over the same data.
        self.require_resolved_first_boot()
        revision = self.state["pending"]
        needed = self.restore_point_needed(revision)
        snapshot = None
        if needed and self.database is not None:
            snapshot = f"ai_shuffle_rollback_{revision[:12]}"
            self.database.snapshot(snapshot)
        self.running = revision
        self.state["booting"] = revision
        self.state.pop("compatible", None)
        if snapshot:
            self.state["snapshot"] = snapshot
        elif not needed:
            self.state["compatible"] = True
            _log(f"application update {revision[:12]}: no database copy; it declares the same database "
                 "level as the version it replaces")
        self.save()

    def fetch(self, endpoint, destination=None, manifest=None):
        if not re.fullmatch(r"manifest|manifest/(?:nightly|edge)|sources/[a-f0-9]{40}", endpoint):
            raise UpdateError("Invalid source endpoint")
        limit = manifest["size"] if manifest else 32768
        chunks, size, digest = [], 0, hashlib.sha256()
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=120) as client:
            with client.stream("GET", ORIGIN + "/v1/desktop/" + endpoint) as response:
                if response.status_code != 200:
                    raise UpdateError(f"Source request failed ({response.status_code})")
                output = destination.open("xb") if destination else None
                try:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if self.stop.is_set() or size > limit:
                            raise UpdateError("Source download interrupted or exceeds signed size")
                        digest.update(chunk)
                        if output:
                            output.write(chunk)
                        else:
                            chunks.append(chunk)
                finally:
                    if output:
                        output.close()
        if manifest and (size != manifest["size"] or digest.hexdigest() != manifest["sha256"]):
            raise UpdateError("Source checksum or size mismatch")
        return b"".join(chunks)

    def run_build(self, command, cwd, env):
        with self.stage("command"), (self.root / "build.log").open("ab") as log:
            child = subprocess.Popen(command, cwd=cwd, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
            deadline = time.monotonic() + 900
            try:
                while child.poll() is None:
                    if self.stop.wait(.2) or time.monotonic() >= deadline:
                        raise UpdateError("Application build interrupted or timed out")
                if child.returncode:
                    raise UpdateError("Application build failed; see application-updates/build.log on the data volume")
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()

    def probe_runtimes(self, selected: list[dict], cwd: Path, env: dict[str, str]) -> None:
        """Start each selected interpreter once before building on it. An
        overlay this image cannot execute (built for another processor or for
        newer system libraries) is then refused by name instead of as a failed
        build, before anything is activated."""
        for item in selected:
            if item["kind"] not in RUNTIME_PROBES:
                continue
            executable = self.overlays.directory(item) / "payload" / item["executable"]
            try:
                self.run_build([str(executable), *RUNTIME_PROBES[item["kind"]]], cwd, env)
            except (UpdateError, OSError) as exc:
                if self.stop.is_set():
                    raise
                raise UpdateError(
                    f"The {item['capability']} runtime this update needs does not start on "
                    f"this image ({runtime_platform()}); it may be built for another "
                    "processor or newer system libraries. This version keeps working; a "
                    "newer Docker image or a corrected release is needed.") from exc

    def dependency_identity(self, kind, executable, source, env):
        """Probe the selected runtime, never the handed-over supervisor's runtime.

        An unreadable identity disables reuse, not the existing build path.
        Include the executable identity too: two overlay paths are not
        interchangeable even if they report the same language version.
        """
        if kind == "python":
            code = ("import json,platform,sys,sysconfig,ensurepip,importlib.metadata,importlib.util; print(json.dumps({"
                    "'version':sys.version,'platform':sys.platform,'machine':platform.machine(),"
                    "'ensurepip':ensurepip.version(),"
                    "'pip':importlib.metadata.version('pip') if importlib.util.find_spec('pip') else None,"
                    "'abi':sysconfig.get_config_var('SOABI'),'tag':sys.implementation.cache_tag,"
                    "'site':sysconfig.get_path('purelib',vars={'base':'','platbase':''}).lstrip('/')}))")
            command = [executable, "-I", "-c", code]
        else:
            command = ["node", "-p", "JSON.stringify([process.version,process.platform,process.arch,process.versions.modules])"]
        try:
            output = subprocess.check_output(command, cwd=source, env=env, text=True,
                                             stderr=subprocess.DEVNULL, timeout=30)
            identity = json.loads(output)
            if kind == "python":
                if not isinstance(identity, dict) or not re.fullmatch(r"lib(?:64)?/python[0-9.]+/site-packages", identity.get("site", "")):
                    return None
                if not isinstance(identity.get("ensurepip"), str) or not identity["ensurepip"]:
                    return None
                if identity.get("pip") is not None and (not isinstance(identity["pip"], str) or not identity["pip"]):
                    return None
                identity["executable"] = str(Path(executable).resolve())
                identity["binary"] = file_digest(Path(executable))
            else:
                if not isinstance(identity, list) or len(identity) != 4 or not all(isinstance(item, str) and item for item in identity):
                    return None
                npm = subprocess.check_output(["npm", "--version"], cwd=source, env=env,
                                              text=True, stderr=subprocess.DEVNULL, timeout=30).strip()
                if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", npm):
                    return None
                identity.append(npm)
            return identity
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    @staticmethod
    def dependency_key(source, names, identity):
        if identity is None or any(not (source / name).is_file() for name in names):
            return None
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode())
        for name in names:
            digest.update(b"\0" + name.encode() + b"\0" + (source / name).read_bytes())
        return digest.hexdigest()

    @staticmethod
    def dependency_contents(directory, group):
        """Fingerprint all file metadata and critical executable contents.

        Full-file hashing cost 23s with cold-data hints on a realistic NVMe
        installation. Check paths/stat/link metadata, including mtime and ctime.
        Hash all Python sources, entrypoints, installation metadata and native
        code. This is local damage detection,
        not a security boundary against an owner forging cache files/metadata.
        """
        payload = directory / ("venv" if group == "python" else "node_modules")
        if payload.is_symlink() or not payload.is_dir():
            raise ValueError("Missing dependency payload")
        resolved = payload.resolve()
        digest = hashlib.sha256(b"dependency-contents-3\0")
        critical, directory_modes, nonempty = set(), {}, set()

        def unreadable(error):
            raise error

        def exported_paths(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for child in value.values():
                    yield from exported_paths(child)
            elif isinstance(value, list):
                for child in value:
                    yield from exported_paths(child)

        for base, directories, files in os.walk(payload, onerror=unreadable):
            base = Path(base)
            directory_modes[base.relative_to(payload).as_posix()] = base.stat().st_mode
            links = [name for name in directories if (base / name).is_symlink()]
            directories[:] = sorted(name for name in directories if name not in links)
            if files or links:
                parent = base
                while parent != payload.parent:
                    nonempty.add(parent.relative_to(payload).as_posix())
                    parent = parent.parent
            for name in sorted(files + links):
                entry = base / name
                relative = entry.relative_to(payload)
                info = entry.lstat()
                link = os.readlink(entry) if stat.S_ISLNK(info.st_mode) else None
                record = [relative.as_posix(), info.st_mode, info.st_size, info.st_mtime_ns,
                          info.st_ctime_ns, info.st_ino, info.st_dev, link]
                digest.update(json.dumps(record, separators=(",", ":")).encode() + b"\n")
                if link is not None:
                    target = entry.resolve(strict=True)
                    if target.is_relative_to(resolved):
                        if target.is_file():
                            critical.add(target.relative_to(resolved))
                    else:
                        if group != "python" or relative.parent != Path("bin") or not name.startswith("python") or not target.is_file():
                            raise ValueError("External dependency link")
                        digest.update(file_digest(target).encode())
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Non-regular dependency payload")
                native = name.endswith((".so", ".pyd", ".dll", ".node", ".wasm", ".dylib")) or ".so." in name
                if native or info.st_mode & 0o111:
                    critical.add(relative)
                if group == "python":
                    # A stale timestamp-valid .pyc can hide a changed nested
                    # source from the import probe. Check every installed .py.
                    if name.endswith(".py"):
                        critical.add(relative)
                    parts = relative.parts
                    if "site-packages" in parts:
                        parts = parts[parts.index("site-packages") + 1:]
                        top_bytecode = name.endswith(".pyc") and (
                            len(parts) == 2 and parts[0] == "__pycache__" or
                            len(parts) == 3 and parts[1] == "__pycache__" and name.startswith(("__init__.", "__main__.")))
                        metadata = any(part.endswith(".dist-info") for part in parts)
                        if top_bytecode or metadata:
                            critical.add(relative)
                    if name.endswith(".pth") or name == "pyvenv.cfg":
                        critical.add(relative)
                elif name in ("package.json", "package-lock.json", ".package-lock.json"):
                    critical.add(relative)
                    if name == "package.json":
                        package = json.loads(entry.read_bytes())
                        if not isinstance(package, dict):
                            raise ValueError("Invalid installed package manifest")
                        declared = [package.get(field) for field in ("main", "module", "exports", "bin", "browser")]
                        for value in ["index.js", *exported_paths(declared)]:
                            if "*" in value or "?" in value:
                                continue
                            target = (base / value).resolve()
                            if target.is_relative_to(resolved):
                                for candidate in (target, Path(str(target) + ".js"), target / "index.js"):
                                    if candidate.is_file():
                                        critical.add(candidate.relative_to(resolved))
                                        break
        # Ignore only unused empty directories (e.g. Vite's transient temp dir).
        for name in sorted(nonempty):
            digest.update(json.dumps([name, directory_modes[name]]).encode() + b"\n")
        for relative in sorted(critical):
            digest.update(b"\0critical\0" + os.fsencode(relative.as_posix()) + b"\0")
            digest.update(file_digest(payload / relative).encode())
        return digest.hexdigest()

    @staticmethod
    def probe_dependencies(directory, env=None):
        # A bounded smoke import catches unusable core packages beyond metadata.
        # -I ignores ambient module paths; -B never changes shared bytecode.
        code = ("import importlib,importlib.util; "
                f"[importlib.import_module(name) for name in {PYTHON_DEPENDENCY_PROBES!r} "
                "if importlib.util.find_spec(name)]")
        try:
            subprocess.run([str(directory / "venv/bin/python"), "-I", "-B", "-c", code],
                           env=env, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def complete_dependencies(self, directory, group, key, env=None):
        try:
            if group == "python" and not self.probe_dependencies(directory, env):
                raise ValueError("Dependency import probe failed")
            contents = self.dependency_contents(directory, group)
            atomic_json(directory / ".complete", {"format": 2, "key": key, "contents": contents})
        except (OSError, ValueError, RuntimeError):
            # Still usable by this revision, but never publish an unverified cache.
            _log("Dependency installation cannot be verified; keeping it private to this revision")

    def cached_dependencies(self, group, key, env=None):
        root = self.root / "dependencies" / group / key
        root.mkdir(parents=True, exist_ok=True)
        for candidate in sorted(root.iterdir(), key=lambda p: p.lstat().st_mtime, reverse=True):
            try:
                if candidate.is_symlink():
                    continue
                marker = json.loads((candidate / ".complete").read_text())
                if (isinstance(marker, dict)
                        and marker.get("format") == 2 and marker.get("key") == key
                        and marker.get("contents") == self.dependency_contents(candidate, group)
                        and (group != "python" or self.probe_dependencies(candidate, env))):
                    return candidate, True
            except (OSError, ValueError, RuntimeError):
                pass
        # Venvs embed absolute paths. Build at the FINAL path and atomically
        # publish only the marker, never rename/copy an installed environment.
        return Path(tempfile.mkdtemp(prefix="build-", dir=root)), False

    def python_dependencies(self, directory, source, env, runtime_python):
        names = ["requirements.lock", "requirements-native.lock", "requirements-voice.lock",
                 "fluid/pyproject.toml", "app/core/voice_dependencies.py"]
        if not all((source / name).is_file() for name in names):
            return None
        identity = self.dependency_identity("python", runtime_python or IMAGE_PYTHON, source, env)
        if identity is not None:
            identity = {**identity, "install_recipe": PYTHON_DEPENDENCY_RECIPE}
        key = self.dependency_key(source, names, identity)
        if key is None:
            return None
        started = time.monotonic()
        cached, complete = self.cached_dependencies("python", key, env)
        self.record_stage("python_cache", started, "hit" if complete else "miss")
        if not complete:
            self.install_python_dependencies(cached, source, env, runtime_python, cache=True)
        verify_venv_python(cached, runtime_python)
        # Current application code NEVER enters the shared third-party venv.
        # A cheap per-revision venv puts its own site-packages first, and pip
        # (loaded from the base) installs Fluid into that revision's sys.prefix.
        self.run_build([runtime_python or IMAGE_PYTHON, "-m", "venv", "--without-pip", str(directory / "venv")], source, env)
        verify_venv_python(directory, runtime_python)
        site = directory / "venv" / identity["site"]
        site.mkdir(parents=True, exist_ok=True)
        dependencies = cached / "venv" / identity["site"]
        # Keep import-generated bytecode outside the shared installation, so
        # normal imports never change its integrity manifest or retained code.
        bytecode = str(directory / "pycache")
        (site / "dependencies.pth").write_text(
            f"import sys, site; sys.pycache_prefix = sys.pycache_prefix or {bytecode!r}; "
            f"site.addsitedir({str(dependencies)!r})\n")
        return cached

    def install_python_dependencies(self, directory, source, env, runtime_python, cache=False):
        self.run_build([runtime_python or IMAGE_PYTHON, "-m", "venv", str(directory / "venv")], source, env)
        verify_venv_python(directory, runtime_python)
        python = str(directory / "venv/bin/python")
        pip = [python, "-m", "pip", "install", "--prefer-binary", "--timeout", "120", "--retries", "10"]
        # Every third-party package, including Fluid's build backend, remains
        # hash-pinned to this verified source. Optional failure stays usable by
        # THIS revision, but is never published as a reusable complete cache.
        # -P keeps app/core/platform.py from shadowing the stdlib (#429).
        self.run_build(pip + ["--require-hashes", "-r", "requirements.lock"], source, env)
        try:
            self.run_build([python, "-P", "app/core/voice_dependencies.py", "--install"], source, env)
        except UpdateError:
            _log("Optional ChatGPT voice libraries unavailable; call start can retry")
        else:
            if cache:
                self.complete_dependencies(directory, "python", directory.parent.name, env)

    def node_dependencies(self, package, source, env, identity):
        folder = source / package
        key = self.dependency_key(folder, ["package.json", "package-lock.json"], identity)
        if key is None:
            self.run_build(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], folder, env)
            return None
        started = time.monotonic()
        cached, complete = self.cached_dependencies("node/" + package, key)
        self.record_stage(package.replace("-", "_") + "_cache", started, "hit" if complete else "miss")
        if not complete:
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(folder / name, cached / name)
            self.run_build(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cached, env)
            # npm may omit node_modules for an empty dependency closure.
            (cached / "node_modules").mkdir(exist_ok=True)
            self.complete_dependencies(cached, "node/" + package, key)
        (folder / "node_modules").symlink_to(cached / "node_modules", target_is_directory=True)
        return cached

    @staticmethod
    def node_tree(directory, inputs=False):
        """Byte-hash package inputs/outputs; never follow links into another tree."""
        digest, count = hashlib.sha256(), 0
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Missing Node build input/output")
        def unreadable(error):
            raise error
        for base, directories, files in os.walk(directory, onerror=unreadable):
            directories[:] = sorted(name for name in directories
                                    if not inputs or name not in ("node_modules", "dist", ".git"))
            for name in directories + sorted(files):
                path = Path(base) / name
                relative = path.relative_to(directory)
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise ValueError("Non-regular Node build input/output")
                if path.is_file():
                    digest.update(relative.as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
                    count += 1
        if not count:
            raise ValueError("Empty Node build input/output")
        return digest.hexdigest()

    def node_output_key(self, package, source, identity):
        # Same bounded contract as desktop source-build: only revision-independent
        # tools/browser output. UI and Fluid must always belong to this revision.
        if package not in ("tools", "browser-mcp") or identity is None:
            return None
        digest = hashlib.sha256(json.dumps([1, package, identity], sort_keys=True).encode())
        digest.update(self.node_tree(source / package, inputs=True).encode())
        for path in sorted(source.iterdir()):
            if path.is_file() and (path.suffix == ".json" or path.name == ".npmrc"):
                if path.is_symlink():
                    raise ValueError("Linked build configuration")
                digest.update(path.name.encode() + b"\0" + path.read_bytes())
        return digest.hexdigest()

    def node_output(self, package, source, env, identity):
        output = source / package / "dist"
        reuse = os.environ.get("AI_SHUFFLE_PERF_DOCKER_BUILD_REUSE", "").strip().lower() not in ("0", "false", "off")
        try:
            key = self.node_output_key(package, source, identity) if reuse else None
        except (OSError, ValueError):
            key = None
        root = self.root / "dependencies/builds" / package
        cached = root / key if key else None
        with self.stage(package.replace("-", "_") + "_build") as result:
            if cached:
                try:
                    marker = json.loads((cached / ".complete").read_text())
                    if cached.is_symlink() or marker != {"key": key, "tree": self.node_tree(cached / "dist")}:
                        raise ValueError("Invalid Node output cache")
                    shutil.copytree(cached / "dist", output)
                    if self.node_tree(output) != marker["tree"]:
                        raise ValueError("Node output changed during reuse")
                    result["outcome"] = "hit"
                    return
                except (OSError, ValueError):
                    if output.exists():
                        shutil.rmtree(output)
            result["outcome"] = "miss" if cached else "disabled"
            self.run_build(["npm", "run", "build"], source / package, env)
            if cached:
                temporary = None
                try:
                    if key != self.node_output_key(package, source, identity):
                        return
                    root.mkdir(parents=True, exist_ok=True)
                    temporary = Path(tempfile.mkdtemp(prefix="partial-", dir=root))
                    shutil.copytree(output, temporary / "dist")
                    atomic_json(temporary / ".complete", {"key": key, "tree": self.node_tree(temporary / "dist")})
                    if cached.exists():
                        shutil.rmtree(cached)
                    temporary.rename(cached)
                    # Copies, not references: two warm generations per package suffice.
                    for old in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[2:]:
                        if old.is_dir() and not old.is_symlink():
                            shutil.rmtree(old)
                except (OSError, ValueError):
                    _log("Node build output cache unavailable; keeping this revision's build")
                finally:
                    if temporary is not None and temporary.exists():
                        shutil.rmtree(temporary)

    def prune_dependencies(self):
        """Keep referenced environments plus two warm entries per package.

        Never guess when a retained revision's references cannot be read.
        Partial/unpublished entries have no warm retention at all.
        """
        root = self.root / "dependencies"
        if not root.exists() or self.state.get("blocked"):
            return
        try:
            keep = set()
            for reference in (self.root / "versions").glob("*/dependency-cache.json"):
                for relative in json.loads(reference.read_text()):
                    path = (root / relative).resolve()
                    if not path.is_relative_to(root.resolve()):
                        raise ValueError("invalid dependency reference")
                    keep.add(path)
            groups = {}
            for entry in [*root.glob("python/*/*"), *root.glob("node/*/*/*")]:
                if entry.is_dir() and not entry.is_symlink():
                    group = entry.parent.parent
                    groups.setdefault(group, []).append(entry)
            for entries in groups.values():
                warm = 0
                for entry in sorted(entries, key=lambda p: p.stat().st_mtime, reverse=True):
                    if entry.resolve() in keep:
                        continue
                    if (entry / ".complete").is_file() and warm < 2:
                        warm += 1
                    else:
                        shutil.rmtree(entry)
            for key in [*root.glob("python/*"), *root.glob("node/*/*")]:
                if key.is_dir() and not key.is_symlink() and not any(key.iterdir()):
                    key.rmdir()
        except (OSError, ValueError, TypeError, RuntimeError):
            _log("dependency cleanup deferred; retained dependencies are kept")

    def prebuilt_ui(self, directory, manifest):
        """Optional acceleration only: trust failures use the unchanged local build.

        The asset name is derived, not an arbitrary URL from update metadata.
        Existing runtime artifact transport already bounds bytes, validates
        HTTPS redirects and never sends worker credentials to GitHub.
        """
        if os.environ.get("AI_SHUFFLE_PERF_PREBUILT_UI", "").strip().lower() in ("0", "false", "off"):
            return None
        ui = manifest.get("ui")
        if ui is None:
            return None
        archive, target = directory / "ui.zip", directory / "ui"
        try:
            if (not isinstance(ui, dict) or ui.get("format") != 1
                    or ui.get("revision") != manifest["revision"] or not manifest.get("version")
                    or ui.get("version") != manifest["version"]
                    or not isinstance(ui.get("sha256"), str) or not DIGEST.fullmatch(ui["sha256"])
                    or not isinstance(ui.get("tree"), str) or not DIGEST.fullmatch(ui["tree"])
                    or type(ui.get("size")) is not int or not 0 < ui["size"] <= 64 * 1024**2):
                raise UpdateError("Invalid UI bundle metadata")
            url = ("https://github.com/HobbyCoders/ai-shuffle/releases/download/desktop-sources/"
                   f"{manifest['revision']}-{ui['sha256']}-ui.zip")
            self.overlays.download({**ui, "url": url}, archive)
            with zipfile.ZipFile(archive) as zipped:
                if len(zipped.infolist()) > 20000 or sum(item.file_size for item in zipped.infolist()) > 256 * 1024**2:
                    raise UpdateError("UI bundle expansion exceeds limits")
            listing = tree_lines(extract_source(archive, target, manifest["revision"]))
            if hashlib.sha256(listing).hexdigest() != ui["tree"]:
                raise UpdateError("UI bundle tree does not match signed metadata")
            stamp = json.loads((target / "ui-build.json").read_text())
            if stamp != {"format": 1, "revision": manifest["revision"], "version": manifest["version"]}:
                raise UpdateError("UI bundle build constants do not match this release")
            if not all((target / name).is_file() for name in ("index.html", "mobile/index.html")):
                raise UpdateError("UI bundle is missing a desktop or phone shell")
            return target
        except (OSError, ValueError, KeyError, UpdateError, httpx.HTTPError, zipfile.BadZipFile):
            if target.exists():
                shutil.rmtree(target)
            if self.stop.is_set():
                raise UpdateError("Application build interrupted")
            _log("Prebuilt UI unavailable or invalid; building the UI from verified source")
            return None
        finally:
            archive.unlink(missing_ok=True)

    def build(self, directory, revision, version=None):
        source = directory / "source"
        home = directory / "build-home"
        home.mkdir()
        env = build_environment(home)
        env["GITHUB_SHA"] = revision
        if version:
            env["APP_VERSION"] = version  # the frontend stamps it into the UI
        python = directory / "venv/bin/python"
        if not (source / "requirements.lock").is_file():
            raise UpdateError("This source update has no hash-pinned requirements.lock; install a newer image")
        manifest = self.manifest(revision)
        selected = selected_overlays(manifest["container"], self.image)
        env, runtime_python = self.overlays.environment(selected, env)
        self.probe_runtimes(selected, source, env)
        reuse = os.environ.get("AI_SHUFFLE_PERF_DOCKER_DEPENDENCY_REUSE", "").strip().lower() not in ("0", "false", "off")
        references = []
        with self.stage("python_dependencies") as result:
            cached = self.python_dependencies(directory, source, env, runtime_python) if reuse else None
            if cached is None:
                result["outcome"] = "fallback" if reuse else "disabled"
                self.install_python_dependencies(directory, source, env, runtime_python)
            else:
                references.append(str(cached.relative_to(self.root / "dependencies")))
        own_bytecode = cached is not None  # dependencies.pth names this update's pycache
        pip = [str(python), "-m", "pip", "install", "--prefer-binary", "--timeout", "120", "--retries", "10"]
        with self.stage("fluid"):
            self.run_build(pip + ["--no-deps", "--no-build-isolation", "./fluid"], source, env)
        with self.stage("bytecode") as result:
            result["outcome"] = self.precompile(directory, source, env, python) if own_bytecode else "disabled"
        with self.stage("prebuilt_ui") as result:
            ui = self.prebuilt_ui(directory, manifest)
            disabled = os.environ.get("AI_SHUFFLE_PERF_PREBUILT_UI", "").strip().lower() in ("0", "false", "off")
            result["outcome"] = "hit" if ui else "disabled" if disabled or not manifest.get("ui") else "fallback"
        identity = self.dependency_identity("node", None, source, env) if reuse else None
        for package in (("tools", "browser-mcp") if ui else ("frontend", "tools", "browser-mcp")):
            self.publish("downloading", f"Building {package}…", version=revision)
            with self.stage(package.replace("-", "_") + "_dependencies"):
                cached = self.node_dependencies(package, source, env, identity)
                if cached is not None:
                    references.append(str(cached.relative_to(self.root / "dependencies")))
            self.node_output(package, source, env, identity)
        atomic_json(directory / "dependency-cache.json", references)
        shutil.copytree(ui or source / "frontend/build", source / "app/static")
        atomic_json(directory / "complete", revision)

    def precompile(self, directory, source, env, python):
        """Compile this update's bytecode before it is ever started; see
        BYTECODE_SCRIPT. Never fails an update: without it the app compiles
        on every start, as before."""
        if os.environ.get("AI_SHUFFLE_PERF_UPDATE_BYTECODE", "").strip().lower() in ("0", "false", "off"):
            return "disabled"
        workers = max(1, min(BYTECODE_WORKERS, os.cpu_count() or 1))
        try:
            # -I: no ambient module paths or PYTHON* settings; site still runs,
            # so dependencies.pth sets the prefix exactly as it does for the app.
            self.run_build([str(python), "-I", "-c", BYTECODE_SCRIPT, str(source / "app"), str(workers),
                            str(directory / "pycache")], source, env)
        except (UpdateError, OSError):
            if self.stop.is_set():
                raise UpdateError("Application build interrupted") from None
            _log("Bytecode was not compiled ahead of the first start; the app compiles as it starts")
            return "failed"
        return "completed"

    def drop_superseded(self, revision):
        """Remove a staged build that a newer download replaced. Never one that
        ran, is starting, failed or was handed over: those stay for recovery."""
        keep = {self.state.get(field) for field in ("active", "previous", "pending", "booting")}
        keep.update(self.state.get("failed", []))
        keep.add(os.environ.get("SHUFFLE_HANDED_OVER"))
        if revision in keep:
            return
        try:
            directory = self.directory(revision)
            if directory.is_dir():
                shutil.rmtree(directory)
        except (OSError, UpdateError) as exc:
            _log(f"could not remove the replaced update {revision[:12]} ({type(exc).__name__}); "
                 "it is removed after the next update")
        self.prune_overlays()

    def check(self, download=False):
        if not self.allowed():
            raise UpdateError("Application updates are disabled")
        staged = self.state.get("pending")
        if staged and (self.state.get("booting") or self.install_requested.is_set()):
            # Being installed or starting: that build is the one to finish.
            self.publish("ready", "Update ready. Choose Update and restart.")
            return
        # A staged build must not hide a newer release (#98): read the feed
        # anyway. It stays staged unless a newer download completes.
        self.publish("checking")
        signed = self.fetch("manifest" if self.channel == "stable" else "manifest/nightly")
        manifest = verify_manifest(signed, self.public_key)
        self.checked_at = time.time()
        if normalize_channel(manifest.get("channel")) != self.channel:
            raise UpdateError(f"The update feed did not return a signed {self.channel} release")
        if not manifest.get("tree"):
            raise UpdateError("The update has no signed source tree; install a newer image")
        revision = manifest["revision"]
        # Said ahead of the release that needs it, while this one still installs.
        lacking = set(manifest["container"].get("recommends") or []) - set(self.image.get("provides") or [])
        self.notice = IMAGE_NOTICE if lacking else None
        try:
            active = self.manifest(self.state["active"])["container"] if self.state.get("active") else self.image
        except (OSError, UpdateError):
            if not staged:
                raise
            # Unknown running metadata cannot justify withdrawing a download.
            # Still allow the verified staged offer to survive a plain check.
            active = None
        staged_manifest = self.manifest(staged) if staged else None
        if (staged and active is not None and revision != staged
                and (revision in (self.state.get("active"), self.image["revision"])
                     or manifest["container"]["sequence"] <= active["sequence"])
                and not self.install_requested.is_set() and not self.state.get("booting")
                and not self.state.get("blocked") and not self.state.get("snapshot")
                and staged not in (self.state.get("active"), self.state.get("previous"))
                and staged not in self.state.get("failed", [])):
            # A verified feed no longer offers an update. Unselect only a build
            # that never started; retain its files and every recovery reference.
            self.state.pop("pending")
            self.save()
            self.remember(manifest)
            self.publish("idle", "You are up to date.")
            return
        if staged:
            if (revision == staged or manifest["container"]["sequence"] <= staged_manifest["container"]["sequence"]
                    or unsatisfied_capabilities(manifest["container"], self.image)
                    or (revision in self.state.get("failed", []) and not download)):
                # Nothing newer that this image can run: the staged build stays the offer.
                self.remember(staged_manifest)
                self.publish("ready", "Update ready. Choose Update and restart.")
                return
        if active is None:
            # Outside the retained-offer path, preserve fail-closed validation.
            active = self.manifest(self.state["active"])["container"]
        if revision in (self.state.get("active"), self.image["revision"]) or manifest["container"]["sequence"] <= active["sequence"]:
            self.publish("idle", "You are up to date.")
            return
        if unsatisfied_capabilities(manifest["container"], self.image):
            # The offered revision, not the running one: a status naming the
            # running revision reads as "Already up to date" (#1901).
            missing = ", ".join(unsatisfied_capabilities(manifest["container"], self.image))
            message = IMAGE_REQUIRED + " No compatible runtime overlay for: " + missing
            if any(name.startswith("postgres") for name in manifest["container"].get("requires", [])):
                message += ". PostgreSQL stays on the image version; major upgrades need a tested backup and migration plan."
            self.publish("image-required", message, version=revision)
            return
        if revision in self.state.get("failed", []) and not download:
            # Rolled back once already: never offered on its own again. An
            # explicit download (the Update button) may try it once more.
            self.publish("error", error=(
                f"Version {manifest.get('version') or revision[:12]} failed to start on this worker and was "
                "rolled back. Choose Update to try it again, or wait for a newer release."), version=revision)
            return
        self.remember(manifest)
        if not download:
            # With a build staged, Update downloads this one in its place.
            self.publish("available", "An application update is available.", version=revision)
            return
        directory = self.directory(revision)
        if directory.exists():
            # Only unactivated, unretained partial builds can be discarded.
            shutil.rmtree(directory)
        directory.mkdir(parents=True, mode=0o700)
        archive = directory / "source.zip"
        self.begin_diagnostics(revision)
        try:
            self.publish("downloading", "Downloading verified source…", version=revision)
            with self.stage("source_download"):
                self.fetch("sources/" + revision, archive, manifest)
            with self.stage("source_extract"):
                listing = tree_lines(extract_source(archive, directory / "source", revision))
            archive.unlink()
            if hashlib.sha256(listing).hexdigest() != manifest["tree"]:
                raise UpdateError("Source files do not match the signed release")
            (directory / "tree.txt").write_bytes(listing)
            (directory / "release.json").write_bytes(signed)
            self.prune_overlays()
            with self.stage("runtimes"):
                self.overlays.prepare(selected_overlays(manifest["container"], self.image))
            with self.stage("assembly"):
                self.build(directory, revision, manifest.get("version"))
            with self.stage("source_verify"):
                verify_tree(directory, manifest)
            (directory / "release.json").write_bytes(signed)
            if not self.allowed():
                raise UpdateError("Updates were disabled while preparing; no update was activated")
            self.state["pending"] = revision
            self.save()
        except Exception:
            shutil.rmtree(directory)
            self.prune_dependencies()
            self.prune_overlays()
            if staged:
                # The staged build is still the one Update and restart installs.
                self.remember(self.manifest(staged))
            raise
        if staged:
            self.drop_superseded(staged)
        self.prune_dependencies()
        self.publish("ready", "Update ready. Choose Update and restart.")

    def service(self, requested_only=False):
        try:
            action = None
            try:
                request = json.loads(self.request_path.read_text())
                self.request_path.unlink()
                # Old queued requests are never replayed after a busy/offline period.
                action = request.get("action") if request.get("expires_at", 0) >= time.time() else None
            except FileNotFoundError:
                pass
            if action == "refresh-updater":
                # Refuse stale request.json writers too, without setting a restart intent.
                raise UpdateError("In-app updater refresh is unavailable. Reloading the updater requires a separately approved container restart.")
            if action == "install":
                self.require_resolved_first_boot()
                if not self.allowed():
                    raise UpdateError("Application updates are disabled")
                if not self.state.get("pending"):
                    raise UpdateError("No application update is ready")
                self.install_requested.set()
                return
            if action in ("check", "download") or (not requested_only and time.monotonic() >= self.next_check):
                self.next_check = time.monotonic() + CHECK_INTERVAL_SECONDS
                if self.allowed():
                    self.check(download=action == "download")
        except Exception as exc:
            self.publish("ready" if self.state.get("pending") else "error",
                         error=str(exc) if isinstance(exc, UpdateError) else "Application update failed; current version is unchanged")

    def tick(self, requested_only=False):
        if not self.thread or not self.thread.is_alive():
            self.thread = threading.Thread(target=self.service, args=(requested_only,),
                                           daemon=True, name="application-updates")
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=125)
