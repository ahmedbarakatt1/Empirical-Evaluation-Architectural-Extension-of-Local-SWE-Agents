"""Stage digest-verified Docker Hub images on a separate disk for sequential grading."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@contextmanager
def exclusive_cache(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "grading.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            if not lock.read(1):
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Closing the handle releases the lock even when the grader exits unexpectedly.
        yield


def fetch(cache, repo, kind, digest, get_token, log):
    if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise ValueError("Invalid image content digest")
    path = cache / digest[7:]
    if path.is_file():
        try:
            verify(path, digest)
            return path
        except ValueError:
            log.write(f"Replacing damaged cache object {digest}\n")
            path.unlink()
    request = Request(f"https://registry-1.docker.io/v2/{repo}/{kind}/{digest}")
    request.add_unredirected_header("Authorization", "Bearer " + get_token())
    request.add_header("Accept", "application/vnd.oci.image.manifest.v1+json,"
                       "application/vnd.docker.distribution.manifest.v2+json")
    log.write(f"Fetching {kind}/{digest} into external cache\n")
    log.flush()
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as temp:
        partial = Path(temp.name)
        try:
            with urlopen(request, timeout=150) as stream:
                shutil.copyfileobj(stream, temp, length=1024 * 1024)
        except BaseException:
            temp.close()
            partial.unlink(missing_ok=True)
            raise
    try:
        verify(partial, digest)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def verify(path, digest):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            checksum.update(block)
    if "sha256:" + checksum.hexdigest() != digest:
        raise ValueError(f"Corrupt image object {digest} in {path.parent}")


def load_archive(config, layers, tag, log):
    # Docker's save/load format accepts gzip-compressed layer members. Stream the
    # archive so there is no second image archive on the host's system volume.
    config_name = config.name + ".json"
    layer_names = [path.name + ".tar.gz" for path in layers]
    manifest = json.dumps([{"Config": config_name, "RepoTags": [tag], "Layers": layer_names}]).encode()
    with subprocess.Popen(["docker", "image", "load"], stdin=subprocess.PIPE,
                          stdout=log, stderr=subprocess.STDOUT) as proc:
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|") as archive:
                info = tarfile.TarInfo("manifest.json")
                info.size = len(manifest)
                archive.addfile(info, io.BytesIO(manifest))
                archive.add(config, config_name, recursive=False)
                for path, name in zip(layers, layer_names):
                    archive.add(path, name, recursive=False)
        finally:
            proc.stdin.close()
        if proc.wait() != 0:
            raise subprocess.CalledProcessError(proc.returncode, proc.args)


@contextmanager
def cached_image(cache, repo, digest, tag, log):
    with exclusive_cache(cache):
        # A completely cached case works offline.
        access_token = None
        renew_at = 0.0

        def get_token():
            nonlocal access_token, renew_at
            if access_token is None or time.monotonic() >= renew_at:
                params = urlencode({"service": "registry.docker.io", "scope": f"repository:{repo}:pull"})
                with urlopen("https://auth.docker.io/token?" + params, timeout=45) as response:
                    auth = json.load(response)
                access_token = auth["token"]
                renew_at = time.monotonic() + max(1, auth.get("expires_in", 60) - 30)
            return access_token

        def get(kind, sha):
            return fetch(cache, repo, kind, sha, get_token, log)

        spec = json.loads(get("manifests", digest).read_bytes())
        if not all("gzip" in layer["mediaType"] for layer in spec["layers"]):
            raise ValueError("Expected compressed Linux image layers in the pinned grading snapshot")
        config_sha = spec["config"]["digest"]
        config = get("blobs", config_sha)
        layers = [get("blobs", layer["digest"]) for layer in spec["layers"]]
        # Callers use a fresh per-run tag. Never remove an image tag that predates this run.
        lookup = ["docker", "image", "inspect", tag, "--format", "{{.Id}}"]
        exists = subprocess.run(lookup, capture_output=True, text=True)
        if exists.returncode == 0:
            raise ValueError(f"Temporary grading image tag already exists: {tag}")
        try:
            load_archive(config, layers, tag, log)
            actual = subprocess.check_output(lookup, text=True).strip()
            if actual != config_sha:
                raise ValueError("Docker loaded an unexpected image config")
            yield actual
        finally:
            if subprocess.run(lookup, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                subprocess.run(["docker", "image", "rm", tag], stdout=log, stderr=subprocess.STDOUT, check=True)
