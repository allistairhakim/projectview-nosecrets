#!/usr/bin/env python3
"""
firebase_docker_builder_api.py

HTTP API to:
  - download a build context from Firebase Storage (GCS) via a gs:// URL
  - docker build the image
  - docker run the container (detached) with randomized host ports (-P)
  - start a Cloudflare Quick Tunnel to the first published host port
  - return the public tunnel URL
  - shut it all down on demand

Endpoints:
  POST /deploy
    JSON: { "bucket_url": "gs://bucket/prefix", "gcp_credentials": null|"/path/key.json",
            "dockerfile": "Dockerfile", "cloudflared_path": "cloudflared",
            "image_name_hint": "myapp", "tag_hint": "v1", "run_args": "" }
  DELETE /instances/{id}
  GET /instances
  GET /instances/{id}

Requirements:
  pip install flask google-cloud-storage
  (and have Docker + cloudflared installed on the host)

Notes:
  * Multiple parallel deployments are supported; each gets a unique workdir, names, and ports.
  * We publish ports with `-P` so Docker chooses random host ports; then we `docker inspect`
    to discover the host port and tunnel that.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple, List
import shlex
from flask import Flask, request, jsonify

# ----------------------------- Optional GCS -------------------------------- #

try:
    from google.cloud import storage
    from google.api_core.exceptions import NotFound
except Exception:
    storage = None
    NotFound = Exception  # fallback

# ----------------------------- Logging ------------------------------------- #

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# ----------------------------- Helpers ------------------------------------- #

DEFAULT_ENV_CONTENT = """# Generated .env
# Add key=value pairs, one per line. Example:
# PORT=8080
"""

STRICT_TUNNEL_URL_RE = re.compile(
    r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com(?:/[^\s\)\],\"<>]*)?"
)

def _spawn_proc(cmd: List[str]) -> subprocess.Popen:
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    if os.name == "nt":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        return subprocess.Popen(cmd, creationflags=CREATE_NEW_PROCESS_GROUP, **kwargs)
    else:
        return subprocess.Popen(cmd, preexec_fn=os.setsid, **kwargs)

def _terminate_proc_tree(proc: Optional[subprocess.Popen], name: str, timeout: float = 5.0):
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except Exception:
                proc.terminate()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
        deadline = time.time() + timeout
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if proc.poll() is None:
            proc.kill()
    finally:
        logging.info("Terminated %s.", name)

def ensure_docker_cli():
    try:
        subprocess.run(["docker", "--version"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as exc:
        raise EnvironmentError("Docker CLI not found/working.") from exc

def ensure_cloudflared(path: str):
    try:
        subprocess.run([path, "--version"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as exc:
        raise EnvironmentError(f"'cloudflared' not found at '{path}'.") from exc

def parse_gs_url(url: str) -> Tuple[str, str]:
    # gs://bucket/prefix...
    if not url.startswith("gs://"):
        raise ValueError("bucket_url must be a gs:// URL, e.g., gs://my-bucket/path/")
    rest = url[len("gs://"):]
    if "/" in rest:
        bucket, prefix = rest.split("/", 1)
    else:
        bucket, prefix = rest, ""
    return bucket, prefix

def make_storage_client(gcp_credentials: Optional[str]) -> storage.Client:
    if storage is None:
        raise RuntimeError("google-cloud-storage not installed. pip install google-cloud-storage")
    if gcp_credentials:
        logging.info("Using provided GCP credentials: %s", gcp_credentials)
        return storage.Client.from_service_account_json(gcp_credentials)
    logging.info("Using ADC for GCS (Application Default Credentials).")
    return storage.Client.from_service_account_json("../serviceAccountKey.json")

def download_prefix(client: storage.Client, bucket_name: str, prefix: str, dest_dir: Path) -> int:
    bucket = client.bucket(bucket_name)
    prefix = prefix.lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    dest_dir.mkdir(parents=True, exist_ok=True)
    logging.info("Downloading gs://%s/%s → %s", bucket_name, prefix, dest_dir)
    blobs = client.list_blobs(bucket, prefix=prefix)
    count = 0
    for blob in blobs:
        rel_key = blob.name[len(prefix):] if prefix else blob.name
        if not rel_key:
            continue
        local_path = dest_dir / rel_key
        local_path.parent.mkdir(parents=True, exist_ok=True)
        blob.download_to_filename(str(local_path))
        count += 1
    if count == 0:
        raise FileNotFoundError(f"No objects found under gs://{bucket_name}/{prefix or ''}")
    logging.info("Downloaded %d object(s).", count)
    return count

def verify_dockerfile(context_dir: Path, dockerfile: str) -> Path:
    df = context_dir / dockerfile
    if not df.is_file():
        raise FileNotFoundError(f"{dockerfile!r} not found in {context_dir}")
    return df

def build_image(context_dir: Path, image_name: str, tag: str, dockerfile: str) -> str:
    ensure_docker_cli()
    verify_dockerfile(context_dir, dockerfile)
    image_ref = f"{image_name}:{tag}"
    cmd = ["docker", "build", "-f", dockerfile, "-t", image_ref, ".", "--no-cache"]
    logging.info("Building %s …", image_ref)
    subprocess.run(cmd, check=True, cwd=str(context_dir))
    logging.info("Build complete: %s", image_ref)
    return image_ref

def _ensure_envfiles_exist_and_resolve(run_args: str, base_dir: Path) -> List[str]:
    if not run_args:
        return []
    parts = shlex.split(run_args, posix=False)
    out: List[str] = []
    i = 0
    while i < len(parts):
        token = parts[i]
        if token == "--env-file" and (i + 1) < len(parts):
            p = Path(parts[i + 1])
            if not p.is_absolute():
                p = (base_dir / p).resolve()
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(DEFAULT_ENV_CONTENT, encoding="utf-8")
                logging.info("Created missing env file at %s", p)
            out.extend(["--env-file", str(p)])
            i += 2
            continue
        if token.startswith("--env-file="):
            _, _, val = token.partition("=")
            p = Path(val)
            if not p.is_absolute():
                p = (base_dir / p).resolve()
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(DEFAULT_ENV_CONTENT, encoding="utf-8")
                logging.info("Created missing env file at %s", p)
            out.extend(["--env-file", str(p)])
            i += 1
            continue
        out.append(token)
        i += 1
    return out

import zipfile

def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Prevent zip-slip and extract."""
    with zipfile.ZipFile(zip_path, 'r') as zf:
        for member in zf.infolist():
            out_path = (dest_dir / member.filename).resolve()
            if not str(out_path).startswith(str(dest_dir.resolve()) + os.sep):
                raise RuntimeError(f"Unsafe zip member path: {member.filename}")
        zf.extractall(dest_dir)

def download_zip_or_prefix(
    client: "storage.Client",
    bucket_name: str,
    object_or_prefix: str,
    dest_dir: Path
) -> int:
    """
    If object_or_prefix is an exact ZIP object -> download + extract.
    Else if prefix contains exactly one ZIP -> download + extract.
    Else -> download all objects under prefix as-is.
    Returns number of files placed into dest_dir (post-extraction if zip).
    """
    bucket = client.bucket(bucket_name)
    key = object_or_prefix.lstrip("/")
    dest_dir.mkdir(parents=True, exist_ok=True)

    # 1) Exact object hit?
    blob = bucket.get_blob(key)  # None if not exact object
    if blob:
        name_lower = key.lower()
        is_zip = name_lower.endswith(".zip") or (blob.content_type or "").lower() in {
            "application/zip", "application/x-zip-compressed"
        }
        if is_zip:
            tmp_zip = dest_dir / "_ctx.zip"
            blob.download_to_filename(str(tmp_zip))
            _safe_extract_zip(tmp_zip, dest_dir)
            tmp_zip.unlink(missing_ok=True)
            return sum(1 for _ in dest_dir.rglob("*") if _.is_file())

    # 2) Treat as prefix -> see if exactly one zip exists
    prefix = key
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    zips = []
    files = []
    for b in client.list_blobs(bucket, prefix=prefix):
        rel = b.name[len(prefix):] if prefix else b.name
        if not rel:
            continue
        files.append(b)
        if rel.lower().endswith(".zip") or (b.content_type or "").lower() in {
            "application/zip", "application/x-zip-compressed"
        }:
            zips.append(b)

    if not files:
        raise FileNotFoundError(f"No objects found under gs://{bucket_name}/{key}")

    if len(zips) == 1:
        tmp_zip = dest_dir / "_ctx.zip"
        zips[0].download_to_filename(str(tmp_zip))
        _safe_extract_zip(tmp_zip, dest_dir)
        tmp_zip.unlink(missing_ok=True)
        return sum(1 for _ in dest_dir.rglob("*") if _.is_file())

    # 3) Fallback: download entire prefix (as before)
    count = 0
    for b in files:
        rel = b.name[len(prefix):] if prefix else b.name
        out = dest_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        b.download_to_filename(str(out))
        count += 1
    return count

def parse_gs_url(url: str) -> Tuple[str, str]:
    # Accept full object path, including .zip
    if not url.startswith("gs://"):
        raise ValueError("bucket_url must be gs://…")
    rest = url[len("gs://"):]
    if "/" in rest:
        bucket, key = rest.split("/", 1)
    else:
        bucket, key = rest, ""
    return bucket, key

def run_container_detached(image_ref: str, extra_run_args: List[str], name_hint: str, workdir: Optional[Path]) -> str:
    ensure_docker_cli()
    # Force detached, randomized publish of all EXPOSEd ports with -P
    cmd = ["docker", "run", "--rm", "-d", "-P"]
    container_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"{name_hint}-{int(time.time())}-{uuid.uuid4().hex[:6]}")
    cmd += ["--name", container_name]
    if sys.stdin.isatty():
        cmd.append("-t")
    cmd += extra_run_args
    cmd += [image_ref]
    logging.info("Starting container: %s", container_name)
    subprocess.run(cmd, check=True, cwd=str(workdir) if workdir else None)
    return container_name

def docker_inspect_ports(container_name: str) -> Dict[str, List[Dict[str, str]]]:
    proc = subprocess.run(["docker", "inspect", container_name], check=True, stdout=subprocess.PIPE, text=True)
    info = json.loads(proc.stdout)[0]
    return info.get("NetworkSettings", {}).get("Ports", {}) or {}

def first_host_port(ports_mapping: Dict[str, List[Dict[str, str]]]) -> Optional[int]:
    # ports_mapping example: { "80/tcp": [{"HostIp":"0.0.0.0","HostPort":"49153"}, ...], "8000/tcp": [...] }
    for _container_proto, lst in ports_mapping.items():
        if not lst:
            continue
        try:
            return int(lst[0]["HostPort"])
        except Exception:
            continue
    return None

def run_cloudflare_quick_tunnel(cloudflared_path: str, target_url: str) -> Tuple[subprocess.Popen, Optional[str]]:
    ensure_cloudflared(cloudflared_path)
    # isolate from user config (avoid ingress surprises)
    fd, cfg_path = tempfile.mkstemp(prefix="cf-empty-", suffix=".yml")
    os.close(fd)
    base_cmd = [
        cloudflared_path, "tunnel",
        "--url", target_url,
    ]
    # Log the exact command we run
    try:
        cmd_str = shlex.join(base_cmd)
    except AttributeError:
        cmd_str = " ".join(base_cmd)
    proc = _spawn_proc(base_cmd)
    # Stream stdout fully on a background thread; detect URL as soon as it appears.
    assert proc.stdout is not None
    url_box: Dict[str, Optional[str]] = {"url": None}
    url_event = threading.Event()

    def _stream():
        try:
            for line in iter(proc.stdout.readline, ""):
                if not line:
                    break
                line = line.rstrip("\n")
                logging.info("[cloudflared] %s", line)
                if not url_event.is_set():
                    m = STRICT_TUNNEL_URL_RE.search(line)
                    if m:
                        url_box["url"] = m.group(0)
                        url_event.set()
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    t = threading.Thread(target=_stream, name="cloudflared-stream", daemon=True)
    t.start()

    # Give the URL a moment to appear, but don't block streaming.
    url_event.wait(timeout=60)
    return proc, url_box["url"]

# ----------------------------- Orchestrator -------------------------------- #
def _looks_like_single_topdir(dir_path: Path) -> Optional[Path]:
    """If dir_path contains exactly one top-level directory (and any number of hidden files like __MACOSX),
    return that directory; otherwise None."""
    entries = [p for p in dir_path.iterdir() if not p.name.startswith("__MACOSX")]
    dirs = [p for p in entries if p.is_dir()]
    files = [p for p in entries if p.is_file()]
    if len(dirs) == 1 and len(files) == 0:
        return dirs[0]
    return None

def _case_insensitive_candidates(dir_path: Path, name: str) -> list[Path]:
    """Return files under dir_path whose basename equals name (case-insensitive)."""
    target = name.lower()
    out = []
    for p in dir_path.rglob("*"):
        if p.is_file() and p.name.lower() == target:
            out.append(p)
    return out

def choose_build_context(base_context: Path, dockerfile_name: str) -> Path:
    """
    Decide which directory to use as docker build context:
      1) If Dockerfile exists in base_context -> use base_context
      2) Else if exactly one top-level dir -> try that dir
      3) Else search for Dockerfile anywhere; if found, use its parent
      4) Else raise FileNotFoundError
    """
    # 1) Direct hit?
    df = base_context / dockerfile_name
    if df.exists():
        return base_context

    # 1b) Case-insensitive fallback (Windows archives sometimes have 'dockerfile')
    ci = _case_insensitive_candidates(base_context, dockerfile_name)
    if ci:
        return ci[0].parent

    # 2) Single top-level dir?
    top = _looks_like_single_topdir(base_context)
    if top:
        df2 = top / dockerfile_name
        if df2.exists():
            return top
        ci2 = _case_insensitive_candidates(top, dockerfile_name)
        if ci2:
            return ci2[0].parent

    # 3) Global search (first match wins)
    any_df = _case_insensitive_candidates(base_context, dockerfile_name)
    if any_df:
        return any_df[0].parent

    # 4) Give up
    raise FileNotFoundError(f"'{dockerfile_name}' not found in {base_context}")

@dataclass
class Instance:
    id: str
    workdir: Path
    image_ref: str
    container_name: str
    host_port: int
    tunnel_proc: Optional[subprocess.Popen] = None
    public_url: Optional[str] = None
    created_at: float = field(default_factory=time.time)

class Orchestrator:
    def __init__(self):
        self._lock = threading.Lock()
        self._instances: Dict[str, Instance] = {}

    def deploy(
        self,
        bucket_url: str,
        gcp_credentials: Optional[str],
        dockerfile: str,
        image_name_hint: str,
        tag_hint: str,
        run_args: str,
        cloudflared_path: str,
    ) -> Instance:
        bucket, prefix = parse_gs_url(bucket_url)

        client = make_storage_client(gcp_credentials)

        # Isolated temp workdir per deploy
        workdir = Path(tempfile.mkdtemp(prefix="gcs-build-"))
        context_dir = workdir / "context"
        context_dir.mkdir(parents=True, exist_ok=True)

        # Download
        download_zip_or_prefix(client, bucket, prefix, context_dir)
        context_dir = choose_build_context(context_dir, dockerfile)
        
        # Randomized image name+tag (safe for parallel)
        iid = uuid.uuid4().hex[:10]
        image_name = re.sub(r"[^a-z0-9_.-]", "-", f"{image_name_hint}-{iid}")
        tag = re.sub(r"[^a-z0-9_.-]", "-", f"{tag_hint}-{int(time.time())}")

        # Build
        image_ref = build_image(context_dir, image_name, tag, dockerfile)

        # Run detached with -P (random host ports). Normalize env-file paths inside workdir.
        extra = _ensure_envfiles_exist_and_resolve(run_args, context_dir)
        container_name = run_container_detached(image_ref, extra, name_hint=f"{image_name}-{tag}", workdir=context_dir)

        # Discover host port to tunnel
        ports_map = docker_inspect_ports(container_name)
        host_port = first_host_port(ports_map)
        if host_port is None:
            # If nothing published, stop and fail cleanly
            try:
                subprocess.run(["docker", "stop", container_name], check=False)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            raise RuntimeError(
                "Container started without any published ports. "
                "Ensure your Dockerfile exposes a port (EXPOSE) or pass -p/--publish in run_args."
            )

        # Start tunnel
        tunnel_proc, public_url = run_cloudflare_quick_tunnel(cloudflared_path, f"http://localhost:{host_port}")

        inst = Instance(
            id=iid,
            workdir=workdir,
            image_ref=image_ref,
            container_name=container_name,
            host_port=host_port,
            tunnel_proc=tunnel_proc,
            public_url=public_url,
        )

        with self._lock:
            self._instances[iid] = inst

        return inst

    def shutdown(self, iid: str) -> bool:
        with self._lock:
            inst = self._instances.get(iid)
        if not inst:
            return False

        # stop tunnel first
        _terminate_proc_tree(inst.tunnel_proc, "cloudflared")
        # stop container
        try:
            subprocess.run(["docker", "stop", inst.container_name], check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception:
            pass
        # best-effort cleanup of workdir
        try:
            shutil.rmtree(inst.workdir, ignore_errors=True)
        except Exception:
            pass

        with self._lock:
            self._instances.pop(iid, None)
        return True

    def list(self) -> List[Dict]:
        with self._lock:
            items = list(self._instances.values())
        out = []
        for inst in items:
            out.append({
                "id": inst.id,
                "container": inst.container_name,
                "image": inst.image_ref,
                "host_port": inst.host_port,
                "public_url": inst.public_url,
                "workdir": str(inst.workdir),
                "created_at": inst.created_at,
            })
        return out

    def get(self, iid: str) -> Optional[Dict]:
        with self._lock:
            inst = self._instances.get(iid)
        if not inst:
            return None
        return {
            "id": inst.id,
            "container": inst.container_name,
            "image": inst.image_ref,
            "host_port": inst.host_port,
            "public_url": inst.public_url,
            "workdir": str(inst.workdir),
            "created_at": inst.created_at,
        }

# ----------------------------- Flask API ----------------------------------- #

app = Flask(__name__)
orch = Orchestrator()

@app.route("/deploy", methods=["POST"])
def deploy():
    data = request.get_json(force=True, silent=True) or {}
    bucket_url = data.get("bucket_url")
    if not bucket_url:
        return jsonify({"error": "bucket_url (gs://...) is required"}), 400

    # optional overrides; all have sane defaults
    gcp_credentials = data.get("gcp_credentials")

    dockerfile = data.get("dockerfile", "Dockerfile")
    cloudflared_path = data.get("cloudflared_path", "cloudflared")
    image_name_hint = data.get("image_name_hint", "app")
    tag_hint = data.get("tag_hint", "run")
    run_args = data.get("run_args", "")

    try:
        inst = orch.deploy(
            bucket_url=bucket_url,
            gcp_credentials=gcp_credentials,
            dockerfile=dockerfile,
            image_name_hint=image_name_hint,
            tag_hint=tag_hint,
            run_args=run_args,
            cloudflared_path=cloudflared_path,
        )
        return jsonify({
            "id": inst.id,
            "public_url": inst.public_url,
            "container": inst.container_name,
            "image": inst.image_ref,
            "host_port": inst.host_port,
            "workdir": str(inst.workdir),
        }), 200
    except NotFound as nf:
        return jsonify({"error": f"GCS NotFound: {nf}"}), 404
    except subprocess.CalledProcessError as cpe:
        return jsonify({"error": f"Command failed ({cpe.returncode}): {cpe}"}), 500
    except Exception as exc:
        logging.exception("deploy failed")
        return jsonify({"error": str(exc)}), 500

@app.route("/instances", methods=["GET"])
def list_instances():
    return jsonify(orch.list()), 200

@app.route("/instances/<iid>", methods=["GET"])
def get_instance(iid: str):
    info = orch.get(iid)
    if not info:
        return jsonify({"error": "not found"}), 404
    return jsonify(info), 200

@app.route("/instances/<iid>", methods=["DELETE"])
def delete_instance(iid: str):
    ok = orch.shutdown(iid)
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"status": "stopped"}), 200

# ----------------------------- Entrypoint ---------------------------------- #

if __name__ == "__main__":
    # Run the API; for production put behind a real WSGI/ASGI server.
    # Default bind: 0.0.0.0:8088
    host = os.environ.get("API_HOST", "0.0.0.0")
    port = int(os.environ.get("API_PORT", "8088"))
    app.run(host=host, port=port)
