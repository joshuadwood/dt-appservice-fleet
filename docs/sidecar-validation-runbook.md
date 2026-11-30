# Dynatrace OneAgent on Azure Container App Services — Validation Runbook

A step-by-step procedure to deploy and **validate** Dynatrace OneAgent on containerized
(Publish: Container) Azure Linux App Services via the bootstrapper **sidecar**, and to
diagnose the common case where a deploy reports success but the app does not appear in
Dynatrace.

> **Disclaimer:** Field-developed community scripts. Not an official Dynatrace tool and not
> supported by Dynatrace. Use at your own discretion.

**Guiding principle:** pilot **one** app end-to-end with eyes on the agent log, rather than
trusting "deploy succeeded" across many apps. A successful deploy means the sidecar and
settings were applied — **not** that the agent loaded, connected, and reported.

---

## 0. Prerequisites (once, together)

- `git pull` to get the latest toolkit.
- `az login` as a user (or managed identity) with access to the target subscription. Add
  `--rest` to every command (fast ARM path).
- In `creds.json`, for the **customer's** Dynatrace tenant:
  - `dtApiEnvUrl` — e.g. `https://<env-id>.live.dynatrace.com`
  - `dtPaasToken` — PaaS token (scope: **InstallerDownload**)
  - `dtApiToken` — API token (scope: **entities.read**) — required for the Dynatrace-side
    confirmation in `verify`. Without it you only get the Azure-side check.
- Establish two environment facts up front (these drive the likely root cause):
  1. Are the apps **VNet-integrated**? (restricted egress is the #1 cause of silent agents)
  2. Is the Dynatrace tenant **SaaS (public endpoints)** or **managed / behind an
     ActiveGate**? (affects whether the container can reach `DT_CONNECTION_POINT`)

---

## 1. Assess one app (read-only — changes nothing)

```
python3 dt_appservice.py assess --subscription <sub> --app-service-name "<one-app>" --rest
```

Read the output:

- **MODE** — `legacy-single` (DOCKER|) needs conversion; `multi` is already sitecontainers.
- **TECH** — the runtime. If it is an **unsupported** stack (e.g. a very new .NET), stop:
  the agent will attach but decline to instrument it.
- **SKU** — Free/Shared are unsupported; Basic works but shares CPU/RAM with the sidecar.
- **Conversion-risk flags** — in particular a `✗ BLOCK [port]` means the app has no
  `WEBSITES_PORT`, so you must pass `--target-port` (otherwise routing would default to 80).

---

## 2. Convert + instrument that ONE app, watching `verify`

```
python3 dt_appservice.py deploy --subscription <sub> --app-service-name "<one-app>" --rest --yes \
    --allow-convert --enable-storage --target-port <app-port> \
    --technology <java|nodejs|dotnet|php|go> \
    --verify --rollback-on-fail --dt-timeout 300 -v
```

- `--target-port` = the app's real listening port (assess tells you if it is required).
- `--allow-convert` converts legacy `DOCKER|` → `sitecontainers`; `--enable-storage` turns
  on the shared `/home` mount the bootstrapper needs.
- `--rollback-on-fail` auto-reverts any app left not serving HTTP — a deploy cannot leave
  an app down.

Interpret the final verdict:

| Verdict | Meaning | Next |
|---|---|---|
| **CONFIRMED (Azure + Dynatrace)** | Working — reporting to the tenant | Step 4 (it was a view/query issue) |
| **INSTRUMENTED (sidecar up)**, not confirmed | Agent attached but **not reporting** | Step 3 (egress / tenant / connection) |
| **sidecar set but app NOT serving HTTP** | App broke post-conversion | Step 3, row "app down" |

---

## 3. The definitive diagnostic — the agent log

This is the step that answers *why*. Open **Portal → the app → Advanced Tools (Kudu) →
Debug console** (or SSH), and read the OneAgent log:

```
/home/dynatrace/oneagent/active/log/<tech>/ruxitagent_*.log
```

Match what you see to the root cause:

| Log line | Root cause | Fix |
|---|---|---|
| `Connected to https://<env>.live.dynatrace.com:443/communication` | It **is** reporting | Query/view issue — go to Step 4 |
| `Unsupported … runtime … Disabling OneAgent … module` | Runtime not supported | Use the OpenTelemetry path for that app |
| connection timeout / `unable to connect` / proxy error | **Egress blocked** (VNet / ActiveGate) | Open egress to `DT_CONNECTION_POINT`, or target an ActiveGate |
| **No `ruxitagent_*` log at all** | Agent never loaded | Check the **bootstrapper sidecar** log for `OneAgent has been successfully deployed`; if missing, the sidecar did not run |

Also sanity-check the **bootstrapper sidecar** actually ran (the sitecontainers resource
existing is not proof it executed).

---

## 4. Confirm in Dynatrace (use the correct query)

Query by the **app name** — not the resource group or subscription. The tag holds the app
name and carries an `[Environment]` prefix.

```
fetch dt.entity.process_group_instance
| fieldsAdd tagsStr = toString(tags)
| filter contains(tagsStr, "azure.app_service_name:<app-name>", caseSensitive:false)
| fields entity.name, tagsStr
```

Find **all** apps this toolkit instrumented (code + container):

```
fetch dt.entity.process_group_instance
| fieldsAdd tagsStr = toString(tags)
| filter contains(tagsStr, "managed-by:dt-fleet")
| fields entity.name, tagsStr
```

Tags applied (same scheme as code apps, plus a path discriminator):
`azure.app_service_name:<app>`, `managed-by:dt-fleet`, `env:<env-tag>`, and
`dt-path:sidecar` (container apps only).

---

## 5. Only after one app is CONFIRMED → widen to the fleet

```
python3 dt_appservice.py deploy --subscription <sub> --rest --yes \
    --allow-convert --enable-storage --verify --rollback-on-fail \
    --state-file rollout.jsonl
```

- `--state-file` makes the rollout resumable (completed apps are skipped on re-run).
- `--rollback-on-fail` keeps the whole fleet safe.
- Add `--disable-app-insights` if any apps have App Insights (it conflicts with OneAgent).

---

## Quick reference — what each result tells you

- **Deploy succeeds but nothing in Dynatrace after hours** → almost always egress
  (VNet/ActiveGate) or the agent declined an unsupported runtime. The agent log in Step 3
  distinguishes them in seconds.
- **"No tags on the processes"** → you are querying by RG/subscription; query by the
  **app name** (Step 4).
- **Port BLOCK on convert** → expected safety check; pass `--target-port`.
- **App down after convert** → check the registry-auth carry-over and the target port.
