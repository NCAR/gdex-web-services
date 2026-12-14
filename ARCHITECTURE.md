# Architecture

This document describes how a data curation request flows through `gdex-web-services`, and how the two Python packages in this repo — the API server (`app/`) and the HPC execution package (`gdexws/`) — are each organized by separation of concern.

See the [main README](README.md) for install/run/deploy instructions.

## 1. End-to-end workflow

A curation task (e.g. "add a global attribute to this NetCDF file") crosses three execution boundaries: the API server (Kubernetes), the GDEX job queue (`dscheck` / Postgres), and NCAR HPC (PBS/Casper). The API server never touches the data files directly — it only ever composes a payload + PBS script and hands off execution to HPC via `dscheck`.

```mermaid
flowchart TD
    U["User / client"] -->|"POST /compose/transform<br/>JSON: files + commands"| R
    U -->|"GET /files/metadata<br/>GET /files/format<br/>GET /datasets/list<br/>(metadata, info queries)"| META

    subgraph API["API server — app/ (Kubernetes pod)"]
        R["compose router<br/>routers/compose.py<br/>(FILE MANIPULATION)"]
        META["metadata/info routers<br/>routers/files.py<br/>routers/datasets.py<br/>(READ-ONLY, NO MANIPULATION)"]
        
        R --> PL["create_transform_payload()<br/>utils/payload.py"]
        R --> PB["create_pbs_script()<br/>utils/pbs.py"]
        R --> D1["dscheck record: curl<br/>(download the PBS script)"]
        R --> D2["dscheck record: qsub<br/>(submit the PBS job,<br/>as a background task)"]
        
        META --> GLADE_READ["Direct read<br/>to mounted /glade storage<br/>Extract metadata<br/>NetCDF headers, etc."]
    end

    PL --> BOREAS[("Boreas object store<br/>transform.payload.{request_id}.json<br/>transform.{request_id}.pbs")]
    PB --> BOREAS

    D1 --> Q[("dscheck queue<br/>Postgres, via PgDBI")]
    D2 --> Q

    Q ==>|"picked up by the<br/>dscheck daemon"| HPC

    GLADE_READ -->|"direct read<br/>(no PBS)"| GLADE[("Glade storage<br/>campaign data")]
    
    subgraph HPC["NCAR HPC — PBS / Casper"]
        C["curl downloads<br/>transform.{request_id}.pbs"] --> S["qsub submits the job"]
        S --> J["PBS job starts:<br/>activates the gdexws<br/>Python venv"]
        J --> T["gdexws transform -p PAYLOAD_URL<br/>gdexws/composers/transform.py"]
        T -->|"direct HTTPS read"| BOREAS
        T --> LOOP["for each file, for each command<br/>(strict serial order)"]
        LOOP --> TOOL["gdexws CLI tool<br/>e.g. add-global-meta<br/>gdexws/tools/*.py"]
        TOOL --> LOG[("{request_id}.gdexws.jsonl<br/>/glade campaign store")]
    end

    LOG -.->|"read by"| ST["GET /compose/log/{request_id}<br/>routers/compose.py"]
```

Walkthrough:

1. **Use    r submits a curation task** as a single JSON request — a list of `ChainTasks`, each holding a list of relative `Files` plus a list of `Commands` (each a `command` name and its parameters), and an optional `CallbackUrl` — validated against the `TransformRequest` schema. The whole chain is one job: one `request_id`, one PBS job, one log, and at most one callback when the chain finishes.
2. **API server receives the request** at `POST /compose/transform` and generates a `request_id` (UUID) used to name every artifact for this job and to name its log file.
3. **API composes the payload and PBS script**: the request is serialized to a JSON payload and a PBS script is templated around it; both are uploaded to the Boreas object store (S3-compatible), keyed by `request_id`, so the HPC side only ever needs a URL.
4. **API talks to `dscheck`** (the GDEX job queue, via `rda_python_common`) to schedule two steps on HPC: first a `curl` to download the PBS script, then — as a background task that polls until the script actually exists on disk (avoiding a race) — a `qsub` to submit it. Everything up to this point runs on the API server; the response returned to the user carries the `cindex`/`request_id` needed to poll status.
5. **HPC executes the job**: once `dscheck` runs the queued `qsub`, PBS starts the job, which activates the `gdexws` virtualenv already installed on HPC and runs `gdexws transform -p <payload_url>`, reading the payload directly from its Boreas URL — no shared filesystem hand-off is needed between the API server and HPC.
6. **`transform` runs the payload serially**: for each ChainTask (in order), for each of its commands (in the order given), for each of its files, it shells out to the corresponding `gdexws` CLI tool. Any non-zero exit aborts the job, so later ChainTasks do not run. Every step — including PBS shell start/end markers — is appended as one JSON line to `{request_id}.gdexws.jsonl` on the shared `/glade` campaign store, which `GET /compose/log/{request_id}` reads back to report job progress to the user. `GET /compose/status/{cindex}` reports the separate, queue-level `dscheck` record status (queued/running/etc.) and does not read this file.

## 2. API server (`app/`)

FastAPI application. Its job stops at *composing and dispatching* work — it never runs a curation command itself. It is organized as thin transport, isolated schemas, and single-purpose integration utilities:

```
app/
├── main.py                 # FastAPI app assembly — wires routers together
├── routers/                # HTTP layer: request/response only, no business logic
│   ├── compose.py          #   POST /compose/transform, GET /compose/status, /log, /health
│   ├── datasets.py         #   dataset listing/metadata endpoints
│   ├── files.py            #   file format sniffing, metadata preview, access checks
│   └── generators.py       #   NetCDF variable plot -> PNG, uploaded to object store
├── schemas/
│   └── models.py           #   Pydantic models (TransformRequest, Command) + input validation
└── utils/                  # integration/business logic, one concern per module
    ├── boreas.py            #   boto3 S3 client factory for the Boreas object store
    ├── payload.py           #   builds + uploads the transform JSON payload
    ├── pbs.py               #   templates + uploads the PBS job script
    ├── dscheck_json.py       #   reads dscheck records + tails job JSONL logs into a standard response shape
    └── file_validation.py    #   relative-path containment check (defense against path traversal)
```

**Separation of concerns:**

| Layer | Responsibility | Depends on |
|---|---|---|
| `routers/` | Parse HTTP requests, call `utils/`, shape HTTP responses. No file I/O, no PBS/S3 knowledge. | `schemas/`, `utils/` |
| `schemas/` | Define and validate the wire format (`TransformRequest`/`Command`). Rejects absolute paths and `..` traversal before any handler logic runs. | — |
| `utils/` | Each module owns exactly one external integration: Boreas/S3 (`boreas.py`), payload construction (`payload.py`), PBS script construction (`pbs.py`), or `dscheck`/log status (`dscheck_json.py`). | `schemas/` (payload only) |

`routers/compose.py` is the only place that talks to `dscheck` (via `rda_python_common`'s `PgDBI`/`PgLOG`) — that dependency is intentionally not pushed down into `utils/`, since submitting/tracking jobs is a routing-level concern (it decides *when* to enqueue), while `utils/` only knows how to *build* the artifacts a job needs.

`routers/files.py` and `routers/generators.py` are self-contained, read-only conveniences (format sniffing, plotting) that don't go through the `compose` → `dscheck` → HPC pipeline at all — they run entirely inside the API pod.

### Portal jobs (Celery) — e.g. `POST /files/check-compliance`

A second, lighter job path runs alongside `compose` → `dscheck` → HPC: read-only jobs that just need to look at files on the `/glade/campaign` NFS mount run as **Celery tasks** on the worker Deployment (same image as the API, different command; Redis is the broker and result backend). Nothing is queued to PBS.

1. The router validates the request (absolute path under `/glade/`, allowlisted `CallbackUrl`) and calls a `submit_<endpoint>` function in `app/tasks/portal/`, which builds a Celery chain and returns `{"external_job_id", "status": "SUBMITTED"}` immediately.
2. The worker runs the chain. Each step records its outcome in a shared *step report* (`app/tasks/portal/common.py`), and the worker re-validates the path rather than trusting the queued job.
3. The final report is returned by `GET /celery/task-status/{external_job_id}` and POSTed to the callback URL if one was given. A JSONL log of every step is uploaded to Boreas at `services_tmp/logs/<endpoint>.<external_job_id>.jsonl`. Nothing is written to `/glade`.

Current portal jobs: `GET /files/check-data` (readability + size) and `POST /files/check-compliance` (GDEX compliance scan). The compliance rules live in `app/tasks/portal/compliance_checks/`, one module per file format; NetCDF/netCDF-4 and Zarr (v2 and v3) are implemented, sharing one set of checks in `cf_checks.py`, and GRIB, BUFR, HDF4 and TIFF are placeholders that report "unsupported". See the docstring in `app/tasks/portal/__init__.py` for how to add a new portal job.

## 3. HPC execution package (`gdexws/`)

Installed as a Python package directly on HPC (`pip install .`) and executed there by the PBS job. It is organized as one orchestrator, many single-purpose tools, and shared low-level helpers:

```
gdexws/
├── composers/
│   └── transform.py        # orchestrator: loads the payload, drives the serial file x command loop
├── tools/
│   └── add_global_meta.py  # one curation operation per module; each is its own CLI
├── utils/
│   ├── parse_payload.py    #   load_payload (file/URL), build_command, execute_command (subprocess)
│   ├── file_validation.py  #   relative-path containment check (re-validated at execution time)
│   └── logging.py          #   service_log / log_format — the JSONL structured-log format
├── pbs/
│   └── transform.pbs       # reference PBS script template (superseded per-job by utils/pbs.py's generated version)
└── pyproject.toml          # registers the single `gdexws` CLI entry point
```

**Separation of concerns:**

| Layer | Responsibility | Depends on |
|---|---|---|
| `composers/` | Orchestration only: read `ChainTasks` (each with `Files`/`Commands`) from the payload, translate each command dict into a CLI invocation, run them in order, stop on first failure. Knows nothing about *what* any individual command does. | `utils/` |
| `tools/` | One curation operation per module (e.g. `add_global_meta.py`), each with its own `argparse` CLI and its own entry point in `pyproject.toml`. Adding a new curation capability means adding a new file here, not touching the composer. | `utils/` |
| `utils/` | Shared, low-level helpers with no orchestration or curation logic of their own: payload loading (`parse_payload.py`), path safety (`file_validation.py`), and the structured JSONL log format (`logging.py`) every command/composer writes through. | — |

`composers/transform.py` never imports a tool module directly — it calls tools the same way a human would, as subprocesses via `build_command`/`execute_command`, using `gdexws <tool>` subcommands, which `gdexws/cli.py` auto-discovers from `tools/` and `composers/`. This keeps the composer decoupled from any given tool's Python API and means the payload's `"command": "add_global_meta"` maps 1:1 onto a `gdexws` subcommand (`gdexws add-global-meta`), not a Python import path.

## 4. Cross-cutting notes

- **Path validation is duplicated on purpose.** `app/utils/file_validation.py` (API server) and `gdexws/utils/file_validation.py` (HPC) implement the same relative-path containment check independently, in two different processes/environments. The API layer validates early (fail fast, before any HPC resources are spent); `gdexws` re-validates at execution time because it is the component actually opening files, and it must not trust an upstream payload (e.g. a hand-crafted one, or a URL) it didn't itself construct.
- **`request_id` vs `cindex`.** The API server mints a `request_id` (UUID) to name payload/PBS/log artifacts before any `dscheck` record exists; `dscheck` then assigns its own integer `cindex` per queued step (download, submit). Both identifiers are threaded through so a client can poll either `GET /compose/status/{cindex}` (dscheck state) or `GET /compose/log/{request_id}` (job's own JSONL progress).
- **Two log formats, two purposes — kept fully separate.** `gdexws/utils/logging.py` (`service_log`/`log_format`) defines the *JSONL line format* written by the running job on HPC — `command`, `time_of_process`, `level`, `process_message`, plus free-form kwargs — one line per log call, appended to `{request_id}.gdexws.jsonl`. `app/utils/dscheck_json.py` (`get_dscheck_json`) defines the unrelated *API status envelope* — `cindex`, `time_of_status`, `command`, `argv`, `specialist`, `issuer`, `status_message` — built entirely from the `dscheck` DB record, with no read of the JSONL file. The two are queried through different endpoints for different questions: `GET /compose/status/{cindex}` answers "where is this job in the `dscheck` queue?"; `GET /compose/log/{request_id}` answers "what has the job itself reported?" by returning the raw JSONL entries.
