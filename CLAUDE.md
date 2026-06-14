# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

This is a **deployed-service fork** of [opendatalab/MinerU](https://github.com/opendatalab/MinerU) — a document parsing engine that converts PDF/DOCX/PPTX/XLSX/images into Markdown and JSON. The upstream `mineru` Python package is unchanged in spirit; the local value-add lives in the **Docker deployment** (`docker/compose.yaml`, `scripts/systemd/`) plus small deployment patches to `mineru/cli/api_request.py` and `mineru/cli/gradio_app.py`. Lab-facing docs are in Chinese (`LAB_GUIDE.md`, `scripts/systemd/README.md`).

If a change is about *how the service runs on this host*, it almost certainly belongs in `docker/` or `scripts/`, not in the `mineru/` package.

## Commands

```bash
# Install for development (editable, with all engines)
uv pip install -e ".[core]"        # vlm + pipeline + gradio
uv pip install -e ".[all]"         # + s3, platform-specific vllm/lmdeploy/mlx

# Lint (ruff, line-length 128, rules C/E/F/W/ANN)
ruff check mineru/

# Tests — the suite is a single end-to-end test, run with coverage
pytest tests/unittest/test_e2e.py
pytest tests/unittest/test_e2e.py -k <name>   # single test by keyword

# CLI entry points (see [project.scripts] in pyproject.toml)
mineru            # main parse client (mineru.cli.client:main)
mineru-api        # FastAPI server, /file_parse endpoint (mineru.cli.fast_api)
mineru-gradio     # Gradio WebUI (mineru.cli.gradio_app)
mineru-openai-server   # serve VLM via vLLM as OpenAI-compatible endpoint
mineru-models-download # download model weights
```

`requires-python` is `>=3.10,<3.14`. Coverage config runs `test_e2e.py` and omits the CLI/server entrypoints (`gradio_app.py`, `fast_api.py`, `client.py`, etc.) — they are not unit-tested.

## Architecture

### Backends (the central abstraction)
A "backend" selects the parsing engine. Canonical names are defined in [mineru/cli/backend_options.py](mineru/cli/backend_options.py) — **always use these constants/validators, don't hardcode strings**:

- `pipeline` — traditional multi-model OCR pipeline (layout/MFD/MFR/OCR/table), runs on CPU or GPU, 109 languages, no hallucination.
- `vlm-engine` — vision-language model, in-process inference (torch/vllm/lmdeploy/mlx).
- `hybrid-engine` — VLM + native text extraction, default backend (`DEFAULT_BACKEND`). Has an `effort` parameter (`medium` default / `high`).
- `vlm-http-client` / `hybrid-http-client` — same parsing, but inference is delegated to a remote OpenAI-compatible server via `server_url` instead of running in-process.

`normalize_backend()` resolves legacy aliases and validates; `*-http-client` backends require the local pipeline deps and are gated by `ensure_backend_dependencies()` in [common.py](mineru/cli/common.py).

### Parse flow
`mineru/cli/common.py` is the hub. `do_parse()` / `aio_do_parse()` take `backend`, dispatch to `_process_pipeline` / `_process_vlm` / office analyzers, then `_process_output` renders Markdown/JSON. Each backend has a parallel module structure under `mineru/backend/<name>/`:
- `*_analyze.py` — runs the model(s)
- `*_magic_model.py` — wraps raw model output
- `*_middle_json*.py` — converts to the shared "middle JSON" intermediate
- `*_mkcontent.py` (`union_make`) — middle JSON → final Markdown/content-list

Office formats (`docx`/`pptx`/`xlsx`) have their own analyzers in `mineru/backend/office/` and model code in `mineru/model/{docx,pptx,xlsx}/`.

### Servers
- `mineru-api` (FastAPI): `/file_parse` (sync), `/tasks/{id}` (async), `/health`. When bound to `0.0.0.0`/`::` it **disables** `*-http-client` backends and `server_url` to prevent SSRF — re-enable with `--allow-public-http-client` (this deployment does).
- `mineru-gradio`: WebUI on :7860. `--enable-http-client` + `--api-url` makes it forward parsing to a separate `mineru-api` instead of embedding an engine.

## Deployment architecture (the local fork's main work)

The deployed stack solves one problem: **vLLM holds GPU memory forever, but the lab GPU (A4000 16GB) should be free when idle.** Read `scripts/systemd/README.md` (Chinese) for the full rationale. Key design:

- A zero-dependency Python proxy ([scripts/systemd/mineru_vllm_proxy.py](scripts/systemd/mineru_vllm_proxy.py)) listens on :30000 (forward) and :30001 (passive health), `docker start`s the vLLM server container on first **real** request, and `docker stop`s it after idle timeout (default 600s) to release VRAM. Despite the `systemd/` directory name, **the proxy is containerized and managed by docker compose** — the `.service` files are dead.
- **Wake is intentional, not accidental.** A bare TCP connect to the forward port :30000 still goes through `handle()` → `ensure_backend_up()` and wakes the server, so the proxy port is **not published to the host** (only api/gradio reach it by container name) — this keeps host port-scans/probes from waking the GPU. Idle activity (`touch()`) is recorded **only** by `pump()` on real byte flow, never by merely accepting a connection. The docker healthcheck hits the dedicated passive port :30001 (accept-and-close, never touches `handle()`/`touch()`/backend). **Regression to avoid:** if the healthcheck ever connects to :30000, or `touch()` moves back into `handle()`, the server gets pinned awake forever and never releases VRAM — that was the original bug.
- The proxy must run *as a container on the same docker network* (`docker_default`), because this host's docker bridge blocks containers from reaching host ports via the gateway. It mounts `/usr/bin/docker` + `/var/run/docker.sock` to control the server container.
- `mineru-openai-server` is set `restart: "no"` (so the proxy's `docker stop` sticks) and does **not** publish a host port — everything talks via container names. It runs with `--mm-processor-cache-gb 0`: vLLM 0.21.0's multimodal processor cache has a concurrency race (`mm_receiver_cache` loses an entry → `AssertionError: Expected a cached item for mm_hash=...` → HTTP 500) that a many-page document reliably triggers; disabling that cache trades a little recompute for stability.

#### Wake path vs. data path (important — they are SEPARATE)
The parse data path goes **direct to the vLLM server, bypassing the proxy**; the proxy is used **only** to wake/sleep the server. This split exists because the proxy is a dumb TCP relay and a raw relay in front of HTTP keep-alive connection pools has a disconnect race: uvicorn (vLLM) closes an idle keep-alive connection after ~5s, the relay keeps the client-side socket open, and when the client (httpx pool) reuses that connection it gets `RemoteProtocolError: Server disconnected without sending a response`. A whole book (hundreds of pages, heavy pool reuse) hits this almost every time → task fails → API returns **409** ("Task execution failed"). Routing parse traffic direct eliminates the race (verified: a 267-page book completes clean).
- `mineru-api` env: `MINERU_DEFAULT_SERVER_URL=http://mineru-openai-server:30000` (direct), `MINERU_WAKE_URL=http://mineru-vllm-proxy:30000` (proxy, wake only). [api_request.py](mineru/cli/api_request.py) `_ensure_server_awake()` pokes the wake URL (→ `docker start`) then polls the **direct** server's `/health` before parsing.
- Because parse traffic no longer flows through the proxy, the proxy's idle-stop can't rely on relayed bytes. `idle_watcher` calls `backend_busy()` which reads vLLM `/metrics` (`num_requests_running`/`num_requests_waiting`) and refuses to `docker stop` while a parse is in flight — otherwise it would kill a long book mid-run.
- `mineru-api` also runs `--max-concurrency 30` (the http-client fan-out to vLLM; default 100 over-drives the A4000's ~58x safe KV-cache concurrency).
- Data flow: `browser:7860 → mineru-gradio → mineru-api:8000 → (parse) mineru-openai-server:30000 (GPU0)`, with `mineru-api → mineru-vllm-proxy:30000` used only to wake. UI and API share the **same single** resident/suspended vLLM; nothing spins up a second engine.

All of this is in the `openai-server` profile of [docker/compose.yaml](docker/compose.yaml).

### The gradio_app.py and api_request.py patches (default to the resident server)
Both the UI and the API must **never** run an in-process engine backend (`vlm-engine`/`hybrid-engine`) — on this host the resident server already fills GPU0, so a second engine OOMs. Two bind-mounted patches force everything onto the resident server:
- [mineru/cli/gradio_app.py](mineru/cli/gradio_app.py): when `--enable-http-client` is set, the UI **defaults** to `hybrid-http-client` with `server_url` from `MINERU_DEFAULT_SERVER_URL`.
- [mineru/cli/api_request.py](mineru/cli/api_request.py): `_apply_default_server_url()` in `parse_request_form` transparently rewrites any `vlm-engine`/`hybrid-engine` request (incl. the legacy `vlm-auto-engine`/`hybrid-auto-engine` aliases lab users send) to the matching `*-http-client` + `MINERU_DEFAULT_SERVER_URL` when that env var is set, and then `_ensure_server_awake()` wakes the server (poke `MINERU_WAKE_URL` → poll the direct server `/health`) before the parse. Explicit `server_url` from the caller is respected (and not auto-woken). Runs **before** the SSRF policy check so the policy sees the final http-client backend (allowed because the API runs `--allow-public-http-client`).

The compose file bind-mounts both local files over the image's PyPI copies (versions must match — both 3.3.1). **If you bump the image version and line numbers/structure drift, remove these bind-mounts and fold the patches into the image.**

### Local config you should know about
- `docker/global/Dockerfile` is switched to the `cu129` (CUDA 12.9) base image for this host's driver.
- Several `*.bak.*` / `*.current-before-restore.*` compose snapshots and `GPU_MEMORY_LEAK_ANALYSIS.md` are local working files, not upstream.
- `MINERU_MODEL_SOURCE=local` is set everywhere; models are pre-downloaded into the image.

## Conventions

- Inline comments in the deployment files and `backend_options.py` are written in Chinese — match that when editing those files; the `mineru/` parsing code is English.
- When touching backend selection, route through `backend_options.py` helpers (`normalize_backend`, `validate_backend`, `validate_effort`, `get_backend_choices`) rather than duplicating the string lists.
