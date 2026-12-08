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
