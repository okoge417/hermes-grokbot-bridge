#!/usr/bin/env python3
"""Hermes bridge — minimal MCP (streamable HTTP) server exposing a self-hosted Hermes agent.

Design rules (do not relax casually):
  * Exactly four tools, all fixed-shape. No generic shell tool, ever.
  * The only process this server can start is `hermes chat --query-file ...`.
  * Prompts are capped in size, sessions are name-sanitised, concurrency is capped.
  * Bearer token required on every path except /health.
  * Binds 127.0.0.1 only; the public surface is whatever private tunnel you put in front of it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

# ── configuration ────────────────────────────────────────────────────────────
BASE = Path(os.environ.get("BRIDGE_HOME", "~/.hermes-bridge")).expanduser()
JOBS_DIR = BASE / "jobs"
LOGS_DIR = BASE / "logs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

TOKEN = os.environ.get("BRIDGE_TOKEN", "").strip()
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))
HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
MODEL = os.environ.get("BRIDGE_MODEL", "(hermes profile default)")
PROVIDER = os.environ.get("BRIDGE_PROVIDER", "(hermes profile default)")
MAX_PROMPT = int(os.environ.get("BRIDGE_MAX_PROMPT", "8000"))
JOB_TIMEOUT = int(os.environ.get("BRIDGE_JOB_TIMEOUT", "900"))
MAX_JOBS = int(os.environ.get("BRIDGE_MAX_JOBS", "3"))
RATE_PER_MIN = int(os.environ.get("BRIDGE_RATE_PER_MIN", "30"))
MIRROR = os.environ.get("BRIDGE_TELEGRAM_MIRROR", "0") == "1"

# The bridge is reachable through a tunnel, so the Host header is never
# "localhost". MCP's DNS-rebinding guard only understands exact hostnames (no
# "*" wildcard), and a quick tunnel's hostname can change on every restart, so the
# guard is OFF unless BRIDGE_ALLOWED_HOSTS names the stable host(s) explicitly.
# The bearer token is the real gate; localhost bind + auth + rate limit remain.
_rh = os.environ.get("BRIDGE_ALLOWED_HOSTS", "").strip()
_allowed_hosts = [h.strip() for h in _rh.split(",") if h.strip() and h.strip() != "*"]
_allowed_origins = [o.strip() for o in os.environ.get("BRIDGE_ALLOWED_ORIGINS", "").split(",") if o.strip()]
_dns_guard = bool(_allowed_hosts)

HERMES_BIN = os.environ.get("BRIDGE_HERMES_BIN") or shutil.which("hermes") or "hermes"

SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# ── job registry ─────────────────────────────────────────────────────────────
_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_rate: list[float] = []


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _audit(event: dict) -> None:
    event["ts"] = _now()
    try:
        with (LOGS_DIR / "audit.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _persist(job: dict) -> None:
    try:
        (JOBS_DIR / f"{job['job_id']}.json").write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _run_job(job_id: str) -> None:
    """Worker thread: run one Hermes turn and record the result."""
    with _lock:
        job = _jobs[job_id]
    prompt_path = Path(job["prompt_path"])
    log_path = Path(job["log_path"])
    # Hermes >= 0.22 freezes a session's launch policy at creation and REFUSES any
    # creation flag on -c/--continue ("Resume retains gateway session policy; creation
    # overrides are unsupported on resume"). That includes -c <name> --create-if-missing,
    # which resolves-or-creates through the resume path and then starts fresh from the
    # profile defaults -- so -m/--provider/--max-turns/--run-budget both fail there and
    # were never actually applied. The route (model/provider) comes from the profile's
    # config.yaml at session creation; change it there, not on this command line.
    # The run is still bounded by the JOB_TIMEOUT subprocess timeout below.
    cmd = [
        HERMES_BIN,
        "chat",
        "--query-file",
        str(prompt_path),
        "-Q",
        "--oneshot",
        "--continue",
        job["session"],
        "--create-if-missing",
    ]
    started = time.time()
    status, code, output = "error", -1, ""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=JOB_TIMEOUT,
            cwd=str(Path.home()),
            env={**os.environ, "NO_COLOR": "1", "TERM": "dumb"},
        )
        code = proc.returncode
        out = proc.stdout or ""
        err = proc.stderr or ""
        # On success Hermes still prints informational notices to stderr
        # (e.g. "session not found, starting new") — keep them only if useful.
        if code == 0 and out.strip():
            err = ""
        output = out + (("\n[stderr]\n" + err) if err.strip() else "")
        status = "ok" if code == 0 else "error"
    except subprocess.TimeoutExpired as exc:
        output = f"[timeout after {JOB_TIMEOUT}s] {(exc.stdout or '')}"
        status = "timeout"
        code = 124
    except Exception as exc:  # pragma: no cover - defensive
        output = f"[bridge error] {type(exc).__name__}: {exc}"
        status, code = "error", -1

    elapsed = round(time.time() - started, 1)
    # strip the trailing "session_id: ..." line Hermes prints in quiet mode
    clean = re.sub(r"\n*session_id:\s*\S+\s*$", "", output).strip()
    if not clean:
        clean = output.strip()

    try:
        log_path.write_text(
            f"# job {job_id} session={job['session']} status={status} code={code} {elapsed}s\n{clean}\n",
            encoding="utf-8",
        )
    except Exception:
        pass

    with _lock:
        job.update(
            status=status,
            exit_code=code,
            elapsed_s=elapsed,
            finished_at=_now(),
            output=clean[-20000:],
        )
        _persist(job)

    if MIRROR:
        try:
            body = clean if len(clean) <= 3500 else clean[:3400] + "\n…(truncated)"
            subprocess.run(
                [HERMES_BIN, "send", "-t", "telegram", "-s", f"Hermes {job['session']} [{status}]", body],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception:
            pass

    _audit(
        {
            "event": "job_finished",
            "job_id": job_id,
            "status": status,
            "exit_code": code,
            "elapsed_s": elapsed,
            "session": job["session"],
        }
    )


def _rate_ok() -> bool:
    now = time.time()
    with _lock:
        cutoff = now - 60
        while _rate and _rate[0] < cutoff:
            _rate.pop(0)
        if len(_rate) >= RATE_PER_MIN:
            return False
        _rate.append(now)
    return True


# ── MCP server ───────────────────────────────────────────────────────────────
mcp = FastMCP(
    "hermes-bridge",
    instructions=(
        "Bridge to a self-hosted Hermes Agent instance. "
        "Use hermes_dispatch to hand a fully-formed instruction to Hermes, then "
        "poll hermes_result with the returned job_id. Hermes runs with the tool "
        "access configured on that machine; write precise, self-contained instructions."
    ),
    host=HOST,
    port=PORT,
    streamable_http_path="/mcp",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=_dns_guard,
        allowed_hosts=_allowed_hosts,
        allowed_origins=_allowed_origins,
    ),
)


@mcp.tool()
def hermes_dispatch(prompt: str, session: str = "remote-ops", wait_seconds: int = 0) -> dict:
    """Hand a self-contained instruction to Hermes.

    Args:
        prompt: Full instruction for Hermes. Be explicit; it runs autonomously.
        session: Conversation name to keep context across calls (default remote-ops).
        wait_seconds: 0 = return immediately with a job_id. >0 = wait up to this
            many seconds and return the finished output if it completes in time.
    """
    if not TOKEN:
        return {"error": "bridge token not configured on server"}
    if not prompt or not prompt.strip():
        return {"error": "prompt is empty"}
    if len(prompt) > MAX_PROMPT:
        return {"error": f"prompt too long ({len(prompt)} > {MAX_PROMPT} chars)"}
    if not SESSION_RE.match(session or ""):
        return {"error": "session must match [A-Za-z0-9_-]{1,64}"}
    if not _rate_ok():
        return {"error": f"rate limit: max {RATE_PER_MIN} dispatches/min"}

    with _lock:
        running = sum(1 for j in _jobs.values() if j["status"] == "running")
    if running >= MAX_JOBS:
        return {"error": f"busy: {running} jobs already running (max {MAX_JOBS})"}

    job_id = uuid.uuid4().hex[:12]
    prompt_path = JOBS_DIR / f"{job_id}.prompt"
    prompt_path.write_text(prompt, encoding="utf-8")
    job = {
        "job_id": job_id,
        "session": session,
        "prompt_preview": prompt[:300],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
        "prompt_chars": len(prompt),
        "prompt_path": str(prompt_path),
        "log_path": str(JOBS_DIR / f"{job_id}.log"),
        "status": "running",
        "started_at": _now(),
        "finished_at": None,
        "exit_code": None,
        "elapsed_s": None,
        "output": "",
    }
    with _lock:
        _jobs[job_id] = job
    _persist(job)
    _audit(
        {
            "event": "dispatch",
            "job_id": job_id,
            "session": session,
            "chars": len(prompt),
            "sha256_16": job["prompt_sha256"],
        }
    )

    threading.Thread(target=_run_job, args=(job_id,), daemon=True).start()

    deadline = time.time() + max(0, min(int(wait_seconds or 0), 120))
    while time.time() < deadline:
        time.sleep(1.0)
        with _lock:
            cur = dict(_jobs[job_id])
        if cur["status"] != "running":
            break

    with _lock:
        cur = dict(_jobs[job_id])
    result = {
        "job_id": job_id,
        "session": session,
        "status": cur["status"],
        "elapsed_s": cur["elapsed_s"],
        "hint": "poll hermes_result(job_id) for the output" if cur["status"] == "running" else None,
    }
    if cur["status"] != "running":
        result["output"] = cur["output"]
    return {k: v for k, v in result.items() if v is not None}


@mcp.tool()
def hermes_result(job_id: str, tail_chars: int = 6000) -> dict:
    """Fetch the current state and output of a dispatched job."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            path = JOBS_DIR / f"{job_id}.json"
            if not path.exists():
                return {"error": "unknown job_id"}
            job = json.loads(path.read_text(encoding="utf-8"))
        job = dict(job)
    out = job.get("output") or ""
    tail = out[-max(500, min(int(tail_chars or 6000), 20000)) :]
    return {
        "job_id": job["job_id"],
        "session": job.get("session"),
        "status": job.get("status"),
        "exit_code": job.get("exit_code"),
        "elapsed_s": job.get("elapsed_s"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "output": tail if tail else ("(still running)" if job.get("status") == "running" else "(no output)"),
    }


@mcp.tool()
def hermes_jobs(limit: int = 5) -> dict:
    """List recent bridge jobs (newest first) with status and prompt preview."""
    with _lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["started_at"], reverse=True)
    limit = max(1, min(int(limit or 5), 20))
    return {
        "jobs": [
            {
                "job_id": j["job_id"],
                "session": j["session"],
                "status": j["status"],
                "started_at": j["started_at"],
                "elapsed_s": j["elapsed_s"],
                "prompt_preview": j["prompt_preview"][:160],
            }
            for j in jobs[:limit]
        ]
    }


@mcp.tool()
def hermes_status() -> dict:
    """Health of the Hermes host: gateway service, running jobs, disk headroom."""
    gw = "unknown"
    try:
        p = subprocess.run(
            [HERMES_BIN, "gateway", "status"], capture_output=True, text=True, timeout=30
        )
        gw = "running" if "supervised by launchd" in (p.stdout or "") else (p.stdout or "")[:400].strip()
    except Exception as exc:
        gw = f"probe failed: {exc}"
    with _lock:
        running = [j["job_id"] for j in _jobs.values() if j["status"] == "running"]
        total = len(_jobs)
    usage = shutil.disk_usage(str(Path.home()))
    return {
        "bridge": "up",
        "gateway": gw,
        "jobs_total": total,
        "jobs_running": running,
        "disk_free_gb": round(usage.free / 1e9, 1),
        "model": f"{PROVIDER}:{MODEL}",
        "telegram_mirror": MIRROR,
        "now": _now(),
    }


# ── HTTP surface ─────────────────────────────────────────────────────────────
class BearerAuth(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path in ("/health", "/healthz"):
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        presented = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        method = "bearer"
        if not presented:
            # Some connector UIs cannot set custom headers; allow the token as a
            # query parameter (https://host/mcp?token=...). Same secret, same
            # constant-time check, just an alternate carrier.
            presented = (request.query_params.get("token") or request.query_params.get("key") or "").strip()
            method = "query"
        expected = TOKEN or ""
        if not expected or not presented or not hmac.compare_digest(presented, expected):
            _audit({"event": "auth_reject", "path": request.url.path, "ip": request.client.host if request.client else None})
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        request.state.auth_method = method
        return await call_next(request)


app = mcp.streamable_http_app()
app.add_middleware(BearerAuth)


@app.route("/health")
async def _health(_request):  # type: ignore[override]
    with _lock:
        running = sum(1 for j in _jobs.values() if j["status"] == "running")
    return JSONResponse({"status": "ok", "jobs_running": running, "now": _now()})


# uvicorn access lines used to record "/mcp?token=<secret>".
# Mask sensitive query params in every uvicorn log line. Auth behaviour is unchanged.
import copy as _copy
import logging as _logging
from urllib.parse import parse_qsl as _parse_qsl, urlencode as _urlencode

_SENSITIVE = r"(?:token|key|auth|secret|passw|pwd|sig|credential|session)"
_SENSITIVE_RE = re.compile(_SENSITIVE, re.I)
_INLINE_RE = re.compile(r"(?i)([?&][^=&\s\"]*" + _SENSITIVE + r"[^=&\s\"]*=)[^&\s\"]*")


def _redact_target(value):
    if not isinstance(value, str) or "?" not in value:
        return value
    path, _, qs = value.partition("?")
    try:
        pairs = _parse_qsl(qs, keep_blank_values=True)
    except Exception:
        return path + "?***"
    return path + "?" + _urlencode([(k, "***" if _SENSITIVE_RE.search(k) else v) for k, v in pairs], safe="*")


class _RedactFilter(_logging.Filter):
    def filter(self, record):
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_target(a) for a in record.args)
            if isinstance(record.msg, str) and "?" in record.msg:
                record.msg = _INLINE_RE.sub(r"\1***", record.msg)
        except Exception:
            pass
        return True


def _redacting_log_config():
    from uvicorn.config import LOGGING_CONFIG
    cfg = _copy.deepcopy(LOGGING_CONFIG)
    cfg.setdefault("filters", {})["redact"] = {"()": _RedactFilter}
    for h in cfg.get("handlers", {}).values():
        h.setdefault("filters", []).append("redact")
    return cfg


def main() -> None:
    if not TOKEN or len(TOKEN) < 24:
        raise SystemExit("BRIDGE_TOKEN missing or too short (need >=24 chars)")
    _audit({"event": "bridge_start", "host": HOST, "port": PORT, "model": MODEL})
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", log_config=_redacting_log_config())


if __name__ == "__main__":
    main()
