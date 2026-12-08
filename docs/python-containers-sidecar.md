# Python containers + the Dynatrace bootstrapper sidecar

Ground truth established by running `dynatrace-bootstrapper` **v1.4.3** (from
`dynatrace/dynatrace-codemodules:1.337.92.20261123-122547`) directly, in an isolated
build sandbox, on 2026-12-07. Everything below is observed output, not documentation.

> ⚠️ **Disclaimer:** Field-developed community notes. Not official Dynatrace or
> Microsoft guidance. Validate in your own environment.

---

## 0. Headline: Python **is** supported

Earlier versions of this toolkit reported Python containers as `unsupported-runtime`
and skipped them. **That was wrong** — it came from an initial scoping assumption, not
from a platform limitation. Evidence:

- The codemodules image publishes a `-python` tag variant, in the same numbers as
  `-java`, `-dotnet`, `-go`, `-nodejs`, `-php`.
- `serverless --technology=python` copies **298 files** and logs
  `"OneAgent has been successfully deployed"`.
- `liboneagentproc.so` lands at the exact path the toolkit sets as `LD_PRELOAD`.

The hard block has been removed. Python containers now route to the sidecar path.

---

## 1. The real CLI contract

`serverless` is a **subcommand** of `dynatrace-bootstrapper` (the image entrypoint), not
a binary. The binary lives at
`/opt/dynatrace/oneagent/agent/lib64/dynatrace-bootstrapper`.

```
dynatrace-bootstrapper serverless [flags]
  --keep-alive          REQUIRED. Omit it and the command errors out immediately.
  --target string       Where to copy the CodeModule to.
  --technology string   Comma-separated FILTER. **Not an enum.**
  --work string         Temp dir; default /home/dynatrace/oneagent/work.
                        Must be on the SAME DISK as --target.
  --debug               Verbose logging.
  --source string       Default /opt/dynatrace/oneagent.
```

Note `--suppress-error` exists on the *root* command but **not** on `serverless`.

### Resulting on-disk layout (target `/home/dynatrace/`)

```
/home/dynatrace/oneagent/1.337.92.20261123-122547/...
/home/dynatrace/oneagent/active -> 1.337.92.20261123-122547      <-- symlink
/home/dynatrace/oneagent/work/
```

So the correct preload path — the one this toolkit sets — is:

```
LD_PRELOAD=/home/dynatrace/oneagent/active/agent/lib64/liboneagentproc.so
```

(The `active` symlink is what makes an agent upgrade atomic for the app.)

---

## 2. ⚠️ `--technology` is a filter, not an enum — the silent-failure trap

An unknown technology is **not rejected**. Observed with `--technology=bogusvalue`:

```json
{"level":"info","msg":"technology not found","tech":"bogusvalue"}
{"level":"info","msg":"successfully copied (filtered)"}          <-- says SUCCESS
{"level":"error","msg":"error copying folder","error":"...installer.version: no such file"}
{"level":"error","msg":"OneAgent deployment has failed","error":"..."}
{"level":"info","msg":"Running in keep-alive mode..."}           <-- STAYS UP
```

**0 files copied. The sidecar stays running. The site comes up perfectly healthy and
entirely uninstrumented.** A typo like `pyhton` or a guess like `py` produces a green
deployment and no data.

Valid values (verified from published tag suffixes):

```
java   dotnet   go   nodejs   php   python
```

The toolkit now validates `--technology` up front and warns loudly on anything else, and
`diagnose`/postflight parse `technology not found` out of the container log.

---

## 3. ⚠️ The bootstrapper **never self-exits on failure**

Every failure path tested ended with `Running in keep-alive mode...`:

| Scenario | Deploy result | Process |
|---|---|---|
| `--technology=python` | success, 298 files | keep-alive |
| no `--technology` (all) | success, **1455 files** | keep-alive |
| `--technology=bogusvalue` | **failed**, 0 files | keep-alive |
| `--work` on a different disk than `--target` | **failed** (`no space left on device`) | keep-alive |

Two consequences:

1. **A failed agent deployment does not take the site down** — it produces a healthy,
   uninstrumented app. Silent. This is the failure mode to engineer against.
2. **If Azure reports the sidecar "terminated during site startup", the sidecar is not
   the cause.** It does not exit on its own. Azure cancelled the site startup because
   another container failed — almost always `main` failing its warm-up probe. Look at
   the main container, its `targetPort`, and `WEBSITES_CONTAINER_START_TIME_LIMIT`.

---

## 4. Pin `--technology`: `all` copies 5× the data

| Filter | Files copied |
|---|---|
| `python` | 298 |
| none (all) | 1455 |

Onto the SMB-mounted `/home` of an App Service that difference is minutes, and a restart
that races the copy leaves the app uninstrumented. **Always pass `--technology`.**

---

## 5. ⚠️ `alwaysOn=false` — a restart does **not** start the containers

This is the single biggest trap for fleet rollout, and it is silent.

`alwaysOn` defaults to **false** on new App Services and is very common on Basic and
Standard plans. With it off, Azure unloads an idle site, and **`az webapp restart` does
not bring the containers up** — they start on the **first incoming HTTP request**.

Measured 2026-12-07 on four live Python container apps:

```
23:10:44   restart issued after attaching the sidecar
23:10:45   begin waiting for the agent on /home
23:16:20   gave up after 300s — nothing had happened at all
23:22:27   first curl of the test traffic arrives
23:22:27   bootstrapper runs: "OneAgent has been successfully deployed"
```

The bootstrapper had never started. Nothing was broken; **nothing had asked the site to
run**. An earlier observation of a "~3 minute lazy recycle" was the same effect — a
health probe happened to arrive three minutes later.

Consequences if you do not handle this:

- The wait for the agent times out on **every** Always-On-off app.
- Older logic then set `LD_PRELOAD` anyway and restarted, so the app came up
  **healthy and uninstrumented** — with no error anywhere. This is the most likely
  explanation for a batch of converted apps that never appear in Dynatrace.

The toolkit now sends a **warm-up HTTP request** after the restart, and keeps the site
awake during the wait:

```
3/6 restart to START the new sidecar
    alwaysOn=false — sending a warm-up request so the containers actually start
4/6 waiting for bootstrapper to lay down the agent ...
```

**Recommendation:** for any app you intend to keep instrumented, enable Always On —
otherwise the site (and the agent) unloads again whenever traffic stops.

```bash
az webapp config set -g <rg> -n <app> --always-on true
```

### Related: the per-container log command follows/tails
`az webapp sitecontainers log ...` is a **streaming** command, not a one-shot fetch — it
never returns on its own. Wrap it in a timeout, or read the ARM `containerlogs` endpoint.

### Related: an ordinary restart looks alarming in the log
Every restart logs `Action: CancellingStartup, LastError: SiteStartupCancelled,
LastErrorDetails: Site stopped manually or container terminated, DetailsLevel: WARN`.
That is **not** a failure. A real failure carries `ContainerStartupFailure` and
`DetailsLevel: ERR`. The toolkit's detector ignores the former (it produced a
false "SITE-DOWN" before this was understood).

---

---

## 6. How the toolkit reports failures now


Two distinct, loudly-reported classes:

| Class | Meaning | Reported as |
|---|---|---|
| **SITE-DOWN** | Azure cancelled the site startup; the app is offline | `sidecar-failed` + recovery commands |
| **UNINSTRUMENTED** | Agent never deployed, but the site is healthy | `sidecar-failed` + the bootstrapper's own error line |

Both print a banner, the matching platform/bootstrapper log lines, and a ready-to-paste
recovery command; the run exits **non-zero** so CI cannot mistake it for success.

Useful flags:

- `--sidecar-debug` — adds `--debug` to the bootstrapper's startup command.
- `--postflight-wait N` — settle time before the post-deploy health check.
- `--ignore-missing-agent` — escape hatch; not recommended.

---

## 7. Validation results (2026-12-07)

Four Python container App Services on Linux, Basic (B2) plan, private ACR, all starting
as legacy `DOCKER|` and converted to `sitecontainers` by the tool.

| App | Serving shape | Result |
|---|---|---|
| `dtlab-py-fastapi-uvicorn` | FastAPI + uvicorn (pure ASGI, 1 proc) | ✅ CONFIRMED |
| `dtlab-py-fastapi-gunicorn` | FastAPI + gunicorn, 2 × `UvicornWorker` | ✅ CONFIRMED |
| `dtlab-py-flask-gunicorn` | Flask + gunicorn (sync WSGI, 2 workers) | ✅ CONFIRMED |
| `dtfleet-ctr-py-8ab598` | `tiangolo/uvicorn-gunicorn-fastapi:python3.11` | ✅ CONFIRMED |

`CONFIRMED` = sidecar present + `LD_PRELOAD` set + app serving **and** a Dynatrace
process-group instance found by `azure.app_service_name` tag.

### Request-level tracing works, with route templates

45 minutes of CRUD traffic (`GET/POST/PUT/DELETE /items`, `/health`, `/slow`, `/boom`):

| Service | Requests | Endpoints | Failed requests |
|---|---|---|---|
| `dtlab-py-fastapi-gunicorn` | 147 | 9 | 16 |
| `dtlab-py-fastapi-uvicorn` | 103 | 9 | 10 |
| `dtlab-py-flask-gunicorn` | 103 | 9 | 10 |
| `dtfleet-ctr-py-8ab598` | 78 | 3 | 0 |

Endpoints are captured as **parameterized routes**, not raw paths:

```
GET /        GET /health      GET /items/{iid}
GET /slow    DELETE /items/{iid}
```

Errors (`/boom` → HTTP 500) are detected as failed requests.

**Conclusion: gunicorn's forked workers are instrumented, not just the master process,
and both ASGI (uvicorn) and sync WSGI (Flask) are traced.**

### Watch for service-entity merging

Spans carry a distinct `service.name` per app, but Dynatrace may still merge several
Python apps into **one service entity** when their process detection looks identical
(all `gunicorn`, same image family). Set a per-app service name to keep them separate:

```bash
--service-name '{name}'      # writes OTEL_SERVICE_NAME per app
```

Do this **before** first instrumentation — adding it later renames the entity and
history starts fresh on the new one.

---

## 8. ⚠️ A half-completed purge permanently blocks future deploys

Observed 2026-12-07 after `uninstall --purge-agent` on a *running* app.

`LD_PRELOAD` keeps `liboneagentproc.so` mapped into the live process, so `rm -rf
/home/dynatrace` fails part way:

```
rm: cannot remove '/home/dynatrace/oneagent/1.337.92.20261123-122547': Directory not empty
```

That partial delete can leave `/home/dynatrace/oneagent/active` as an ordinary
**directory** where a **symlink** belongs. Every later bootstrapper run then refuses:

```json
{"level":"error","msg":"failed to check OneAgent deployment status. Skipping deployment.",
 "status":"Unknown","error":"OneAgent `active` is not a symlink: drwxrwxrwx"}
```

The app keeps serving happily and can **never** be instrumented again until the
directory is removed. Nothing in Azure reports a problem.

**Fix / prevention**

- `uninstall --purge-agent` now **stops the app first** (releasing the mapped `.so`),
  purges, and starts it again — and if the delete is still partial, it removes the
  `active` entry on its own so later deploys are not poisoned.
- The failure detector recognises `is not a symlink` and prints the exact remedy.

Manual repair:

```bash
az webapp stop  -g <rg> -n <app>
#   delete /home/dynatrace via Kudu/SSH:  rm -rf /home/dynatrace
az webapp start -g <rg> -n <app>
```

---

## 9. Recommended fleet recipe for Python containers

```bash
python3 dt_appservice.py assess --subscription <sub> --rest          # check TECH + PORT + alwaysOn

python3 dt_appservice.py deploy --subscription <sub> --rest --yes \
    --allow-convert --enable-storage \
    --technology python \
    --service-name '{name}' \
    --sidecar-debug \
    --verify --rollback-on-fail --dt-timeout 420
```

Why each flag:

| Flag | Reason |
|---|---|
| `--technology python` | never let it fall back to `all` (1455 files vs 298 onto SMB) |
| `--service-name '{name}'` | stops several Python apps merging into one service entity. Set it **before** first instrumentation |
| `--sidecar-debug` | the bootstrapper's own log is the only record of why a deploy failed |
| `--verify --rollback-on-fail` | the only proof the agent reported; reverts the conversion on failure |
| `--enable-storage` | `/home` must be shared for the main container to see the agent |

And for anything you intend to keep instrumented:

```bash
az webapp config set -g <rg> -n <app> --always-on true
```

---

## 10. What OneAgent actually instruments in Python

Two independent sources, which agree.

### A. Dynatrace technology-support page (official)

| Framework | Minimum version |
|---|---|
| Bottle | 0.11+ |
| Django | 1.8+ (incl. Django REST framework) |
| Falcon | 4.0+ |
| FastAPI | 0.44+ |
| Flask | 1.1.2+ |
| Sanic | 22.12+ |
| Starlette | 0.12+ |
| Tornado | 6.0+ |
| aiohttp Server | 3.6.1+ |
| Azure Functions | 1.21+ |

Not listed: Streamlit, Dash, Pyramid, **gunicorn, uvicorn, hypercorn**.

### B. The shipped code module (authoritative)

`--technology=python` lays down `.../any/python/_oneagentpython/sensors/libs/`, one
directory per instrumented library. Verified on 1.337.92:

```
aiohttp_client  aiohttp_server  azure  azure_eventhub  azure_functions  botocore
bottle  celery  confluent_kafka  django  falcon  fastapi  flask  gevent_greenlet
grpcio  httpx  kafka_python  kombu  langchain  mysqlclient  oneagentsdk  openai
opentelemetry  oracledb  pika  psycopg2  pymongo  redis  requests  sanic
sqlalchemy  starlette  structlog  tornado  urllib3
```

plus protocol-level sensors one directory up: **`wsgi.py`** and **`asgi.py`**.

### What this means

> **The application server is irrelevant to instrumentation.**
> `gunicorn`, `uvicorn` and `hypercorn` appear **nowhere** in the module — there is no
> sensor for them and none is needed. OneAgent hooks the **framework** (and, failing
> that, the WSGI/ASGI callable). The server only determines *process shape* — whether
> the agent reaches forked or async workers — which is what the lab below measures.

Practical consequences:

- Choosing gunicorn vs uvicorn vs hypercorn does **not** change whether you get traces.
- A framework with no named sensor can still be traced through `wsgi.py` / `asgi.py`,
  usually with coarser endpoint names.
- **Dash** has no sensor of its own but is Flask-based, so the `flask` sensor applies.
- **Streamlit** has no sensor of its own but runs on Tornado, so the `tornado` sensor
  may apply — though Streamlit drives most interaction over websockets rather than
  HTTP requests, so expect page loads rather than meaningful per-action traces.

---

## 11. Framework × server matrix — measured, not predicted

Nine container App Services, Linux B2, private ACR, each converted from legacy `DOCKER|`
to `sitecontainers` and instrumented with `--technology=python`. Traffic: ~10 rounds of
`GET /`, `/health`, `POST/GET/PUT/DELETE /items`, `/slow`, `/boom`.

| # | Framework | Server | Verdict | Reqs | Endpoints | Errors |
|---|---|---|---|---|---|---|
| 1 | FastAPI | uvicorn (standalone) | ✅ CONFIRMED | 103 | 9 | 10 |
| 2 | FastAPI | gunicorn + 2 × UvicornWorker | ✅ CONFIRMED | 147 | 9 | 16 |
| 3 | FastAPI | hypercorn (2 workers) | ✅ CONFIRMED | 179 | 9 | 22 |
| 4 | Flask | gunicorn (sync, 2 workers) | ✅ CONFIRMED | 103 | 9 | 10 |
| 5 | Django | gunicorn (sync, 2 workers) | ✅ CONFIRMED | 71 | 9 | 8 |
| 6 | Starlette | uvicorn | ✅ CONFIRMED | 70 | 9 | 8 |
| 7 | Dash | gunicorn | ✅ CONFIRMED | 81 | 10 | 8 |
| 8 | Streamlit | own Tornado server | ⚠️ partial | 36 | 2 | 0 |
| 9 | FastAPI (`tiangolo/uvicorn-gunicorn-fastapi`) | gunicorn+uvicorn | ✅ CONFIRMED | 78 | 3 | 0 |

### Which sensor fired — proved by endpoint syntax

Each framework's **native route syntax** appears in the endpoint name, which identifies
the sensor beyond doubt:

```
Dash        DELETE /items/<int:iid>                      -> flask sensor   (Flask converters)
Django      DELETE items/<int:iid>                       -> django sensor  (Django URL pattern)
Starlette   DELETE /items/{iid:int}                      -> starlette      (Starlette routing)
FastAPI     DELETE /items/{iid}                          -> fastapi        (FastAPI/OpenAPI path)
            ... identical under uvicorn, gunicorn+UvicornWorker AND hypercorn
Streamlit   GET ^/(?:healthz|_stcore/health)/?$          -> tornado        (Tornado regex routes)
```

### Conclusions

- **The server does not matter.** gunicorn (sync), gunicorn + uvicorn workers, uvicorn
  standalone and hypercorn all produce identical tracing for the same framework. There is
  no sensor for any of them and none is needed.
- **Forked workers are instrumented**, not just the master — gunicorn with `-w 2`
  traces normally in both sync and uvicorn-worker modes.
- **Dash needs nothing special.** It is Flask underneath and traces as Flask, including
  its own `GET /<path:path>` asset route.
- **Streamlit is only partially useful.** It is picked up via Tornado and gets its own
  process group, but Streamlit drives interaction over **websockets**, so you see page
  loads and health checks — not per-action traces. Treat it as "process + availability
  monitored", not "request traced".
- Django's root endpoint shows as `GET ` (empty path) — a cosmetic artifact of Django's
  empty root route, not a failure.
