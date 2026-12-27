# hermes-grokbot-bridge

[日本語版 README](README.ja.md)

A small MCP server that lets **Grok Bot drive a self-hosted [Hermes](https://github.com/NousResearch/hermes-agent) agent** over a private tunnel.

Grok Bot connects to the bridge as an MCP connector (streamable HTTP). It can hand a self-contained instruction to Hermes, come back later, and collect the result. The bridge runs on the machine where Hermes lives, binds to localhost only, and exposes exactly four fixed-shape tools. There is no generic shell tool.

State a goal to Grok Bot. It handles planning, judgment, verification, and packaging a working flow as a reusable skill, and it delegates local compute and ongoing remote work to self-hosted Hermes over this private MCP bridge.

Two production workflows already run this way:

- **Autonomous remote operations.** Housekeeping, health and backup verification, and read-only checks while away from the machine.
- **Creative production orchestration.** Grok Bot directs the brief, character consistency checks, and audio QA, while Hermes runs local ffmpeg stitching and BGM generation with a locally installed open music model on a shared 16 GB Mac mini.

**Direction.** An ongoing focus is a simpler creative instruction interface across video, manga and comics, design, games, and other mediums. The human-facing side stays as simple as possible: focused questions and clear choices, so a creator's exact intent is reproduced faithfully without wrestling with complex prompt engineering. Grok Bot guides that interaction; behind it, disciplined data organization and prompt optimization do the rest, and Hermes runs local generation and processing. The broader goal is to help people with genuine creative talent, who have not been able to express it because of technical barriers, time, or other constraints, bring their work into the light.

## Architecture

```mermaid
flowchart LR
    G["Grok Bot<br/>(MCP client)"] -- "HTTPS + bearer token" --> T["Private tunnel<br/>(Tailscale Funnel / cloudflared / ...)"]
    T -- "http://127.0.0.1:8765/mcp" --> B["hermes-bridge<br/>(this repo)"]
    B -- "hermes chat --query-file ...<br/>(one subprocess per job)" --> H["Hermes agent<br/>(your machine)"]
    B -. "jobs/*.json, *.log" .-> D[("Job files")]
    B -. "audit.jsonl" .-> A[("Audit log")]
```

- One launchd (macOS) or systemd (Linux) service runs the bridge; a second one keeps the tunnel up.
- Each `hermes_dispatch` call writes the prompt to a file and starts one background thread that runs `hermes chat --query-file <file> -Q --oneshot --continue <session> --create-if-missing`.
- Job state is kept in memory and persisted as JSON under `BRIDGE_HOME/jobs/`, so `hermes_result` still works after a bridge restart.

## Tools

| Tool | Arguments | What it does |
|---|---|---|
| `hermes_dispatch` | `prompt`, `session="remote-ops"`, `wait_seconds=0` | Starts a Hermes run. With `wait_seconds=0` it returns a `job_id` immediately. With `wait_seconds>0` (capped at 120) it waits up to that long and returns the output if the job finishes in time. |
| `hermes_result` | `job_id`, `tail_chars=6000` | Returns status (`running` / `ok` / `error` / `timeout`), exit code, timings, and the last `tail_chars` characters of output (500–20000). Works for jobs from earlier bridge runs too. |
| `hermes_jobs` | `limit=5` | Lists recent jobs started since the bridge process started (newest first, max 20), with status and a 160-char prompt preview. |
| `hermes_status` | – | Reports bridge up, Hermes gateway status (`hermes gateway status`), running job ids, total jobs, free disk, and the configured model label. |

Semantics worth knowing:

- **Async by design.** Tunnels often cut long HTTP responses, so the intended pattern is `wait_seconds=0` + `hermes_result` later.
- **Sessions.** `session` is a conversation name (`[A-Za-z0-9_-]{1,64}`) passed to Hermes via `--continue <name> --create-if-missing`, so context carries across calls that reuse a name. Session handling itself is done by Hermes; if your Hermes version refuses a second concurrent run on the same session, that error shows up in the job output.
- **Limits.** Prompt ≤ 8000 chars, job timeout 900 s, at most 3 running jobs (extra dispatches return a `busy` error), 30 dispatches/minute. All configurable via environment variables (see `.env.example`).
- **Model/provider** are *not* passed on the command line; Hermes uses its own profile config. `BRIDGE_MODEL` / `BRIDGE_PROVIDER` are just labels shown by `hermes_status`.

## Security model

| Layer | What it does |
|---|---|
| Bearer token | Every path except `/health` requires `Authorization: Bearer <BRIDGE_TOKEN>`. For connector UIs that cannot set headers, `?token=<BRIDGE_TOKEN>` is also accepted. Checked with a constant-time comparison. The server refuses to start without a token of ≥ 24 characters. |
| Localhost bind | Listens on `127.0.0.1` by default. Only the tunnel process should reach it. |
| Tunnel | Public exposure is whatever tunnel you place in front (Tailscale Funnel, cloudflared, ngrok...). The bridge itself has no TLS. |
| Fixed tool surface | Four tools, fixed arguments. The only process the bridge starts is the `hermes` CLI (plus `hermes gateway status` and the optional `hermes send` mirror). |
| Input limits | Prompt size cap, session-name regex, concurrency cap, per-minute rate limit. |
| Log redaction | uvicorn access logs mask sensitive query parameters, so `?token=...` never lands in logs. |
| Audit log | `BRIDGE_HOME/logs/audit.jsonl` records dispatches (job id, session, prompt length and short hash — not the prompt), job completions, and rejected auth attempts. |
| Optional DNS-rebinding guard | Set `BRIDGE_ALLOWED_HOSTS` to a stable hostname to enable MCP's host check. Off by default because quick-tunnel hostnames change. |

**Important:** the bridge does not sandbox Hermes. Whoever holds the token can make Hermes do whatever *its* toolset and approval settings allow on your machine. Treat the token like an SSH key: use a long random value, rotate it if it leaks, and consider running Hermes under a dedicated profile with a restricted toolset for bridge use.

Prompts and outputs are stored in plain text under `BRIDGE_HOME/jobs/`; protect that directory and prune it as you see fit.

## Setup

Requirements: Python 3.10+, the `hermes` CLI installed and working, and a tunnel of your choice.

```bash
git clone <this repo> hermes-grokbot-bridge && cd hermes-grokbot-bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# generate a token and put it in .env as BRIDGE_TOKEN
openssl rand -hex 32
chmod 600 .env

./run.sh                 # foreground; or use the service templates below
./scripts/check.sh       # -> {"status":"ok",...}
```

### Run as a service

- **macOS (launchd):** copy `deploy/com.example.hermes-bridge.plist`, replace the `/path/to/...` placeholders and the label, then
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<your-label>.plist`.
  `deploy/com.example.hermes-bridge-tunnel.plist` is an optional template that keeps a `cloudflared` quick tunnel running.
- **Linux:** wrap `run.sh` in a systemd unit (`ExecStart=/path/to/run.sh`, `Restart=always`).

### Expose it

Pick one tunnel that forwards to `http://127.0.0.1:8765`:

```bash
# Tailscale Funnel (stable URL)
tailscale funnel --bg 8765

# or a Cloudflare quick tunnel (URL changes on restart)
cloudflared tunnel --url http://127.0.0.1:8765
```

### Connect Grok Bot

Add a custom MCP connector pointing at `https://<your-tunnel-host>/mcp` and authenticate with `Authorization: Bearer <BRIDGE_TOKEN>` (or append `?token=<BRIDGE_TOKEN>` if the UI has no header field). The four tools then appear in Grok Bot.

## Example usage

Ask Grok Bot in plain language; it calls the tools for you. Under the hood:

```text
hermes_status()
  -> {"bridge": "up", "gateway": "running", "jobs_running": [], "disk_free_gb": 120.3, ...}

hermes_dispatch(
  prompt="Summarize the last 24h of errors in ~/.hermes/logs and write the summary to notes/errors.md. Do not modify anything else.",
  session="housekeeping",
  wait_seconds=0)
  -> {"job_id": "3f9c1a7b20de", "session": "housekeeping", "status": "running", "hint": "poll hermes_result(job_id) ..."}

hermes_result(job_id="3f9c1a7b20de")
  -> {"status": "ok", "elapsed_s": 212.4, "output": "..."}
```

**Fire-and-collect with a one-off routine.** For work that takes a few minutes, tell Grok Bot something like:

> Dispatch this to Hermes now, then schedule a one-off routine in 15 minutes that calls `hermes_result` for that job id and tells me the outcome.

This keeps Grok Bot from polling, and the bridge's 900 s per-job limit and 3-job cap keep runaway work bounded.

## Operational patterns learned in production

These practices kept remote Hermes work reliable:

- **Fresh session per task.** Start a dedicated session name for each task instead of appending endlessly to one long session. Context stays small, and token and bridge cost stay under control.
- **Separate status-check session.** Run quick health or progress checks in a separate session so they never queue behind a long-running job.
- **Bounded prompts and fire-and-collect.** Name the exact target files and commands, keep the tool-call budget bounded (around 20 calls), and dispatch with `wait_seconds=0`. Collect the outcome later with a one-off scheduled `hermes_result` check instead of polling.
- **Reusable skills from proven runs.** Once a multi-step flow works end-to-end, such as the short-video pipeline, package it as a reusable skill so later runs skip trial-and-error.

## Limitations

- Jobs run on the Hermes host with whatever access your Hermes profile has; there is no per-tool sandboxing or human approval step inside the bridge.
- `hermes_jobs` only lists jobs started since the current bridge process started (use `hermes_result` with a known id for older ones).
- If the bridge restarts while a job is running, that job's subprocess dies with it and its stored state may remain `running`.
- Model and provider cannot be chosen per call; they come from the Hermes profile. Recent Hermes versions refuse creation-time overrides when resuming a session.
- Cloudflare quick tunnels have been observed to return 502 for responses that take ~100 s, and their URLs change when `cloudflared` restarts. Use `wait_seconds=0`, or a stable tunnel such as Tailscale Funnel.
- Tested against the Hermes CLI flags used in `hermes_bridge/server.py`; other Hermes versions may differ.
- No test suite yet beyond manual MCP calls.

## Use case: short-video production

Grok Bot and Hermes can share creative production work, not only server administration. On 2026-12-16, Grok Bot directed an anime-style short-video pipeline, and Hermes did the heavy local work on a shared Mac mini (Apple M2, 16 GB) through this bridge.

**Why it matters.** Grok Bot confirms the brief, chooses the steps and checks the results. Hermes runs the local compute: installing and running a music model, and stitching clips with ffmpeg. Resource limits, time windows, output locations and cleanup are applied as part of the job.

### Flow

1. Grok Bot asks about the goal and confirms the specification.
2. It prepares a reference sheet for an original test character and generates clips with Grok Imagine image-to-video, passing one combined sheet as a character reference rather than as the first frame.
3. It checks the clips for identity consistency.
4. Through the bridge, Hermes stitches the clips with ffmpeg and generates 5 background tracks of about 60 seconds with a locally installed music model.
5. Grok Bot checks the audio: duration, clipping, loudness (-16 LUFS / -1 dBTP) and silence breaks. The requested silence breaks were missing, so it cut them in post and kept the unedited versions.
6. Status checks ran in a separate Hermes session, so they did not queue behind the long job.

### Guardrails and measured results

- One track at a time, with memory and swap checked after each.
- Free memory never dropped below 31%; swap peaked at 1.16 GB of 2 GB.
- Heavy-use hours were avoided, with an automatic stop before 22:50 JST.
- Output stayed apart from other projects' folders, and the model service was stopped afterward.
- About 4 minutes per track; all 5 ran from 18:50 to 19:14 JST.

The music was generated locally with an open music model. Check the model's license before using generated audio publicly or commercially.

## License

MIT — see [LICENSE](LICENSE).
