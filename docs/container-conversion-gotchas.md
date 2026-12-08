# Container conversion & instrumentation — field gotchas

Hard-won notes from converting a locked-down enterprise Linux App Service
(private JFrog registry, Key Vault with private endpoint only, SCM IP-restricted)
from classic `DOCKER|` mode to `sitecontainers` so the Dynatrace bootstrapper
sidecar could attach.

> ⚠️ **Disclaimer:** Field-developed community notes. Not official Dynatrace or
> Microsoft guidance. Validate in your own environment.

---

> **See also:** [Python containers + the Dynatrace bootstrapper sidecar](python-containers-sidecar.md)
> — verified bootstrapper behaviour, the `--technology` silent-failure trap, and why a
> "sidecar terminated" message usually means the *main* container failed.

## 0. Read the first error literally

The outage in this case was caused by **Azure's container startup probe timing out**:

```
Container did not respond to startup probe on port 8080 within the expected time
limit of 230s. No listening ports were detected in the container.
```

"No listening ports were detected" **reads like a port problem but is a timeout**. The
container was still booting when Azure killed it. The fix was one app setting:

```bash
az webapp config appsettings set -g <rg> -n <app> --settings WEBSITES_CONTAINER_START_TIME_LIMIT=600
```

Hours were lost chasing ports, registry credentials, Key Vault and the image instead.
**When you see that message on a slow-starting app, raise the limit first.**

Corollary: a container that emits **zero application output** before being killed is
ambiguous — it may be crashing *or* still booting. You cannot tell them apart without
app stdout (see §4).

---

## 1. Conversion: `DOCKER|` → `sitecontainers`

### Key Vault references do not survive the conversion
In classic mode `DOCKER_REGISTRY_SERVER_PASSWORD` may be
`@Microsoft.KeyVault(SecretUri=...)` — App Service resolves Key Vault references for
**app settings**. A **sitecontainer's `passwordSecret` is not an app setting**, so the
reference is passed to the registry verbatim:

```
Failed to pull image ... Image pull failed with forbidden or unauthorized.
```

…and the app goes down. The toolkit now **blocks** this conversion and names the vault +
secret to materialize. Supply the credential instead with `--resolve-kv-creds`,
`--registry-creds-file`, or `--registry-user/--registry-password-stdin`.

### `targetPort` becomes mandatory
Classic mode auto-detects the port from the image's `EXPOSE`. `sitecontainers` requires
an explicit `targetPort`; guessing (e.g. 80) mis-routes the startup probe. Let the tool
auto-detect (`WEBSITES_PORT` → ARM container log) or pass `--target-port`.

### `WEBSITES_PORT` is a new constraint, not a safe default
Adding it **pins** the port. If the app previously relied on auto-detection, setting the
wrong value breaks it — and the setting survives an uninstall. Remove it if the app never
had it.

### Never raw-`PUT` a sitecontainer to change one field
`GET` does not return `passwordSecret`, so a GET → modify → PUT round-trip **silently
wipes the registry credentials**. Use the targeted command:

```bash
az webapp sitecontainers update -g <rg> -n <app> --container-name main --target-port 8080
```

### A failing sidecar takes the **whole site** down
In `sitecontainers` mode **every** container must start. If the bootstrapper exits,
Azure cancels the entire site startup — the main container is killed too:

```
Site container: <app>_dynatrace-bootstrapper terminated during site startup.
LastError: ContainerStartupFailure
State: Stopping, Action: CancellingStartup
```

This is a real availability trade-off versus the code path, where a failed agent
install leaves the app running (fail-open). **Converting adds a dependency that can
take a healthy app offline.** Always pair with `--verify --rollback-on-fail`.

Note what the platform log *does* prove: lines like `Pulling image: index.docker.io/
dynatrace/dynatrace-codemodules:<tag>` followed by `successfully created and is running`
mean egress and the image pull are **fine** — the exit happened afterwards, in the
bootstrapper itself.

### "Repair instance" / "Replace instance" is never the fix
It cold-starts **every app on that instance** and re-runs the same failing probe.

### Reverting
`az webapp sitecontainers convert --mode docker` refuses with *"not a SITECONTAINERS
app"* when the app is already classic — that error **confirms** a revert worked.

---

## 2. Key Vault

| Gotcha | Detail |
|---|---|
| `publicNetworkAccess: Disabled` **ignores IP rules** | Allow-listing a Cloud Shell IP has *zero* effect (`ForbiddenByConnection`). Private-endpoint-only means PE-only. |
| Control plane vs data plane | `az keyvault show` / `network-rule` are **subscription-scoped**; `az keyvault secret show` goes to the vault's DNS name and crosses subscriptions fine. A "not found" from `show` is often just CLI context drift — pass `--subscription`. |
| Portal access ≠ CLI access | RBAC role (`Key Vault Secrets User`), access policy, and network path are three independent gates. |
| Verify app-side resolution over ARM | `GET .../sites/<app>/config/configreferences/appsettings?api-version=2024-11-01` returns `Resolved` or a specific failure per reference — works with SCM blocked. |

---

## 3. Locked-down environments (SCM / Kudu IP-restricted)

These all return **403 Ip Forbidden**: `az webapp log tail`, `az webapp log download`,
Kudu VFS reads (agent files, `package.json` discovery), Kudu command API, and
**`az webapp sitecontainers log`** (it calls `<app>.scm.azurewebsites.net/api/
sitecontainers/<name>/logs`).

> ⚠️ That last one matters: the bootstrapper's **own stdout — the only place that says
> *why* it exited — is unreachable**. In an SCM-restricted tenant, sidecar
> troubleshooting is effectively blind. Validate the conversion recipe in an
> environment where you can read that log *before* rolling out here.

**Workaround — read container logs over ARM** (goes via `management.azure.com`, not SCM):

```bash
az rest --method post \
  --url "https://management.azure.com/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.Web/sites/$APP/containerlogs?api-version=2024-11-01" \
  --output tsv | tail -80
```

Two caveats:

1. **That is the platform log.** Application stdout appears only after
   `az webapp log config --docker-container-logging filesystem` + restart.
2. **It concatenates several log files**, including the **SCM/Kudu container's own log**,
   whose ports are *not* your app's. Filter out `*_scm_docker.log` sections before parsing
   anything (the toolkit does this).

---

## 4. Diagnosing "deployed but nothing in Dynatrace"

Order of evidence, cheapest first:

1. `dt_appservice.py diagnose` — classifies each app from the ARM container log
   (`FAIL-OPEN` / `UNSUPPORTED-RUNTIME` / `CONNECTED` / inconclusive).
2. `dt_appservice.py verify` — **authoritative**: ARM state *plus* a Dynatrace entity
   lookup by `azure.app_service_name` tag.
3. The agent's own log: `/home/dynatrace/oneagent/active/log/<tech>/ruxitagent_*.log` —
   distinguishes "agent declined this runtime" from "agent never loaded".

Known false signals:
- A **silent app log is normal on the sidecar path** — the bootstrapper writes to the
  *sidecar's* stream, not the main container's.
- A **stale or partial log window** proves nothing; absence of markers is only meaningful
  if the log covers a container start.
- The agent can **load and connect yet decline an unsupported runtime** (e.g. .NET 11),
  which looks like success at the ARM layer.
- Query Dynatrace by **app name**: `azure.app_service_name:<app>` — not resource group or
  subscription.
- **HTTP 403 is not a health signal.** On an IP-restricted app the platform rejects you
  before routing to a container, so `curl` returns 403 whether the app is healthy or
  dead. (503 *does* mean no healthy container.) Use the container log, or metrics —
  which work regardless of the allowlist:
  ```bash
  az monitor metrics list --resource "$(az webapp show -g $RG -n $APP --query id -o tsv)" \
    --metric Http2xx Http5xx --aggregation Total --interval PT5M --offset 30m -o table
  ```
- **The ARM container log lags**, sometimes by weeks. *Absence* of a recent start event
  does **not** mean the app did not start — cross-check `state` and metrics.

---

## 5. Recovering a site Azure has stopped

After repeated container startup failures Azure **stops the site**
(*"Failed to start site. Revert by stopping site."*). Critically:

> **`az webapp restart` is a no-op on a stopped site.** You must `az webapp start`.

A rollback can therefore restore a perfectly good config and still leave the app down.
(The toolkit had this bug; `uninstall` now checks state and issues `start` when stopped.)

Recovery order:

```bash
az webapp config show -g $RG -n $APP --query linuxFxVersion -o tsv   # back to DOCKER|… ?
az webapp sitecontainers list -g $RG -n $APP -o table                # bootstrapper gone?
az webapp config appsettings list -g $RG -n $APP \
  --query "[?name=='LD_PRELOAD'||starts_with(name,'DT_')].{n:name,v:value}" -o table
az webapp start -g $RG -n $APP
```

A **leftover `LD_PRELOAD`** pointing at a now-deleted `.so` will stop every process in
the container — check for it before concluding the image or platform is at fault.

Expect recovery to be **slow**: a cold image pull after the churn can take minutes even
on an app that normally boots in ~3s. Don't judge too early (see §0).

---

## 6. Process

- **Line continuations.** A missing `\` silently splits the command and drops trailing
  flags — twice this cost us `--verify --rollback-on-fail`, i.e. the safety net. PowerShell
  uses a backtick (`` ` ``); when in doubt put it on one line.
- **Stale "Last error" text** in the portal's Repair blade referenced an old image tag and
  sent us down a wrong path. Cross-check timestamps.
- **Image pushes don't appear in the Azure activity log** — only the App Service config
  change pointing at a new tag does. "No deployments" doesn't rule out a new image.
- **Always** `--verify --rollback-on-fail`, and confirm the flags actually reached the
  command (`--rollback-on-fail` without `--verify` is inert; the tool now warns).
- **Pilot on a fast, predictable app.** A known-slow starter is the worst place to prove a
  new conversion flow.
