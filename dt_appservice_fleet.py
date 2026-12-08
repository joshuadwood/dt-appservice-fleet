#!/usr/bin/env python3
"""
dt_appservice_fleet.py — Dynatrace OneAgent fleet tool for Azure Linux App Services.

Two primary modes:

  assess  (a.k.a. "dry run", default)
      Non-mutating. Enumerates App Services across one or more subscriptions
      (optionally filtered), classifies each by runtime and by deployment model
      (code/"core" vs. standalone container via ACR/JFrog/other), lists the
      startup command, and reports whether Dynatrace instrumentation is already
      present. Emits a distribution table + per-app detail to the console or to a
      flat file (.txt/.md/.csv/.json chosen by extension).

  deploy
      Mutating. Instruments targeted *Linux code* Web Apps with the Dynatrace
      OneAgent using the built-in-image / startup-command path:
        * swaps the Startup Command to a self-contained installer wrapper that
          downloads the PaaS OneAgent, installs it, and execs the real app with
          LD_PRELOAD set INLINE (not as a container-wide app setting);
        * preserves the previous startup command as START_APP_CMD;
        * sets DT_ENDPOINT / DT_API_TOKEN / DT_INCLUDE / DT_FLAVOR and useful
          naming + logging app settings;
        * restarts twice (install, then instrument);
        * verifies injection.

  uninstall
      Reverts deploy: restores the original Startup Command and removes DT_* /
      START_APP_CMD settings.

Design notes / field gotchas honored (see dynatrace-appservice-linux-gotchas.md):
  * Function Apps (kind contains "functionapp") are NEVER deployed to — the
    Web-App startup/LD_PRELOAD path is inert there. They are reported and skipped.
  * Standalone-container apps (kind contains "container" / linuxFxVersion starts
    "DOCKER|") use the custom/sidecar path, not the built-in path — reported and
    skipped by deploy.
  * LD_PRELOAD is set INLINE by the startup command for the app process only,
    never as a container-wide app setting (which would error on oryx/wget/sh
    before /opt/dynatrace exists).
  * START_APP_CMD must be explicitly populated — an app that relied on the image's
    implicit default start will NOT start once a Startup Command is present.
  * The installer wrapper fails loud: if download/install fails the app does not
    start, rather than silently running un-instrumented.

Auth: relies on an already-authenticated `az` CLI. Dynatrace creds are read from
a JSON creds file (default ./creds.json) — dtApiEnvUrl + dtPaasToken.
"""

import argparse
import concurrent.futures
import csv
import fnmatch
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ----------------------------------------------------------------------------- helpers

# Verbosity: 0 = normal (timestamped progress), 1 = verbose (-v: echo every az
# call + timing + applied values). Set from args in main().
VERBOSE = False

# Mask tokens/secrets anywhere they might be echoed (verbose az lines, errors).
_SECRET_RE = re.compile(
    r"(dt0[a-z]\d{2}\.[A-Z0-9]+\.[A-Z0-9]+)"           # dt0c01.../dt0s16... tokens
    r"|((?:Api-Token=)\S+)"                              # installer URL token
    r"|((?:DT_API_TOKEN|DT_TENANTTOKEN)=\S+)")          # token app settings


def _ts():
    return datetime.now().strftime("%H:%M:%S")


def redact(s):
    return _SECRET_RE.sub("<redacted>", str(s))


def log(msg, *, err=False):
    stream = sys.stderr if err else sys.stdout
    print(f"{_ts()} {msg}", file=stream, flush=True)


def vlog(msg):
    """Verbose-only detail (enabled with -v/--verbose)."""
    if VERBOSE:
        print(f"{_ts()}   · {redact(msg)}", flush=True)


def sleep_with_heartbeat(seconds, label, interval=15):
    """Sleep, emitting a countdown line every `interval`s so it never looks frozen."""
    end = time.time() + seconds
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        rem = int(round(end - time.time()))
        if rem > 0:
            log(f"        {label} ... {rem}s remaining")


# Observed call latencies (for the deploy-time ETA in the assessment report).
_AZ_TIMES = []
_ARM_TIMES = []


def run_az(args, *, check=True, timeout=180):
    """Run an `az` command, returning parsed JSON (or raw text if not -o json).

    In verbose mode echoes the (redacted) command + elapsed time. In normal mode,
    any call slower than 20s is surfaced so a slow ARM/Graph request never looks
    like a hang.
    """
    cmd = ["az"] + args
    label = redact(" ".join(args[:6]))
    if VERBOSE:
        vlog(f"az {label} ...")
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if VERBOSE:
            vlog(f"az {label}  TIMED OUT after {timeout}s")
        if check:
            raise RuntimeError(f"az timed out: {redact(' '.join(args[:4]))}...")
        return None
    dt = time.time() - t0
    if proc.returncode == 0:
        _AZ_TIMES.append(dt)
    if VERBOSE:
        vlog(f"az {label}  ({dt:.1f}s, rc={proc.returncode})")
    elif dt > 20:
        log(f"    (slow: az {' '.join(args[:2])} took {dt:.0f}s)")
    if proc.returncode != 0:
        if check:
            raise RuntimeError(f"az failed ({proc.returncode}): {redact(' '.join(cmd))}\n{redact(proc.stderr.strip())}")
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return out


# ----------------------------------------------------------------------------- ARM REST fast path
#
# The `az` CLI pays a large per-invocation cost: each call is a fresh Python
# process that imports heavy command modules (the `appservice` module alone can
# take 60-200s on a resource-starved host — observed here). The *API* work is ~3s;
# the rest is module load. ARM REST bypasses that entirely: mint ONE bearer token
# via az, then hit management.azure.com directly over HTTPS (dependency-free urllib).
# Measured here: config read 4.5s vs az 113s; appsettings read 3.6s vs az 122s.
# Enabled with --rest.

USE_REST = False
NO_TOKEN_CACHE = False
AUTH_PREF = "auto"          # auto | az | managed-identity | service-principal (--auth)
AUTH_MODE = None            # resolved source once a token is minted
ARM = "https://management.azure.com"
ARM_RESOURCE = "https://management.azure.com/"
ARM_API = "2023-12-01"
# Delegated (az) tokens are keyed by subscription so az resolves the right tenant
# (incl. guest/Lighthouse). A managed identity / service principal is a SINGLE
# identity: one token for every subscription it can reach, cached under "default".
_arm_tokens = {}
_arm_token_lock = threading.Lock()
_TOKEN_DIR = tempfile.gettempdir()
_TOKEN_UID = getattr(os, "getuid", lambda: "u")()


def _token_cache_file(key):
    k = re.sub(r"[^A-Za-z0-9._-]", "_", key or "default")
    return os.path.join(_TOKEN_DIR, f"dt-fleet-arm-token-{_TOKEN_UID}-{k}.json")


def _token_via_sp():
    """Client-credentials token from AZURE_CLIENT_ID/SECRET/TENANT_ID env vars (fast, no az)."""
    cid, sec, tid = (os.environ.get("AZURE_CLIENT_ID"),
                     os.environ.get("AZURE_CLIENT_SECRET"),
                     os.environ.get("AZURE_TENANT_ID"))
    if not (cid and sec and tid):
        return None
    body = urllib.parse.urlencode({
        "client_id": cid, "client_secret": sec,
        "scope": ARM_RESOURCE + ".default", "grant_type": "client_credentials",
    }).encode()
    req = urllib.request.Request(
        f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/token",
        data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        d = json.loads(resp.read())
    return d["access_token"], time.time() + int(d.get("expires_in", 3000))


def _token_via_imds():
    """Managed-identity token from the Azure IMDS endpoint (fast; only present on Azure)."""
    url = ("http://169.254.169.254/metadata/identity/oauth2/token"
           f"?api-version=2018-02-01&resource={urllib.parse.quote(ARM_RESOURCE, safe='')}")
    cid = os.environ.get("AZURE_CLIENT_ID")
    if cid:
        url += f"&client_id={cid}"
    req = urllib.request.Request(url, headers={"Metadata": "true"})
    with urllib.request.urlopen(req, timeout=3) as resp:   # short: local or absent
        d = json.loads(resp.read())
    return d["access_token"], float(d.get("expires_on") or (time.time() + 3000))


def _load_disk_token(key):
    try:
        with open(_token_cache_file(key)) as f:
            d = json.load(f)
        if d.get("exp", 0) - 120 > time.time():
            return d["token"], d["exp"]
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_disk_token(key, token, exp):
    try:
        fd = os.open(_token_cache_file(key), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"token": token, "exp": exp}, f)
    except Exception:  # noqa: BLE001
        pass


def invalidate_token(subscription=None):
    key = subscription or "default"
    _arm_tokens.pop(key, None)
    try:
        os.remove(_token_cache_file(key))
    except OSError:
        pass


def auth_is_single_identity():
    """True once the resolved token source is a managed identity or service
    principal — a single identity whose token cannot be swapped per tenant."""
    return AUTH_MODE in ("managed-identity", "service-principal")


def arm_token(subscription=None):
    """Acquire an ARM bearer token, respecting --auth. Thread-safe.

    - Managed identity / service principal = ONE identity: a single token is used
      for every subscription it can reach (cached under "default"). It CANNOT be
      re-minted per tenant, so subscriptions outside its reach simply fail.
    - Delegated az = tokens keyed by subscription (`az account get-access-token
      --subscription <id>` resolves the right tenant, incl. guest/Lighthouse).
    """
    global AUTH_MODE
    with _arm_token_lock:
        now = time.time()
        single = auth_is_single_identity()
        key = "default" if single else (subscription or "default")
        cur = _arm_tokens.get(key)
        if cur and cur["exp"] - 120 > now:
            return cur["token"]
        if not NO_TOKEN_CACHE:
            disk = _load_disk_token(key)
            if disk:
                _arm_tokens[key] = {"token": disk[0], "exp": disk[1]}
                vlog(f"ARM token[{key}]: disk cache ({int((disk[1]-now)/60)}m left)")
                return disk[0]
        # SP / managed identity (single identity). Respect --auth.
        sources = []
        if AUTH_PREF in ("auto", "service-principal"):
            sources.append(("service-principal", _token_via_sp))
        if AUTH_PREF in ("auto", "managed-identity"):
            sources.append(("managed-identity", _token_via_imds))
        for label, fn in sources:
            try:
                got = fn()
            except Exception:  # noqa: BLE001
                got = None
            if got:
                if AUTH_MODE != label:
                    log(f"[auth] ARM token via {label} — single identity "
                        f"(only its accessible subscriptions are reachable)")
                AUTH_MODE = label
                _arm_tokens["default"] = {"token": got[0], "exp": got[1]}
                if not NO_TOKEN_CACHE:
                    _save_disk_token("default", *got)
                return got[0]
        # Delegated az (per-subscription so az resolves the right tenant).
        if AUTH_PREF not in ("auto", "az"):
            raise RuntimeError(f"--auth {AUTH_PREF}: no token available from that source")
        AUTH_MODE = "az"
        az_args = ["account", "get-access-token", "-o", "json"]
        if subscription:
            az_args += ["--subscription", subscription]
        log(f"[auth] ARM token[{subscription or 'default'}] via az CLI"
            + (" (set AZURE_CLIENT_ID/SECRET/TENANT_ID or use a managed identity to skip)"
               if not subscription else ""))
        data = run_az(az_args, check=True, timeout=180)
        tok = data["accessToken"]
        try:
            exp = float(data.get("expires_on") or 0) or (now + 3000)
        except (TypeError, ValueError):
            exp = now + 3000
        _arm_tokens[subscription or "default"] = {"token": tok, "exp": exp}
        if not NO_TOKEN_CACHE:
            _save_disk_token(subscription or "default", tok, exp)
        return tok


def _arm_call(method, url, body=None, timeout=60, subscription=None, _retry=True, _throttle=5):
    headers = {"Authorization": f"Bearer {arm_token(subscription)}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    elif method == "POST":
        headers["Content-Length"] = "0"   # ARM *list* endpoints are POST-empty-body
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        _ARM_TIMES.append(time.time() - t0)
        if VERBOSE:
            vlog(f"ARM {method} {url.split('?')[0].split('/providers/')[-1][:60]} ({time.time()-t0:.1f}s)")
        # Empty 200 (e.g. restart) -> {} (success); errors below -> None.
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body_txt = ""
        try:
            body_txt = e.read()[:400].decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            pass
        # 429 Too Many Requests (ARM throttling) — honor Retry-After and retry.
        # Likely under high --parallel; retrying keeps a large rollout correct.
        if e.code == 429 and _throttle > 0:
            ra = e.headers.get("Retry-After") if e.headers else None
            wait = int(ra) if (ra and str(ra).isdigit()) else 5
            if VERBOSE:
                vlog(f"ARM 429 throttled — waiting {wait}s then retrying ({_throttle} left)")
            time.sleep(min(wait, 60))
            return _arm_call(method, url, body, timeout, subscription, _retry, _throttle - 1)
        # Wrong-tenant / wrong-issuer 401 is NOT retryable: re-minting yields the
        # same identity token. This happens when the token's identity can't access
        # the subscription's tenant (common with a single managed identity / SP).
        non_retryable = ("InvalidAuthenticationTokenTenant" in body_txt
                         or "wrong issuer" in body_txt.lower())
        if e.code == 401 and _retry and not non_retryable:
            if VERBOSE:
                vlog(f"ARM 401 — invalidating token[{subscription or 'default'}] and retrying")
            invalidate_token(subscription)
            return _arm_call(method, url, body, timeout, subscription, _retry=False, _throttle=_throttle)
        if e.code in (401, 403) and non_retryable and subscription:
            log(f"    (skip subscription {subscription}: the {AUTH_MODE or 'current'} "
                f"identity cannot access it — wrong tenant)", err=True)
        if VERBOSE:
            vlog(f"ARM {method} -> HTTP {e.code} ({time.time()-t0:.1f}s) {redact(body_txt)}")
        return None
    except Exception as e:  # noqa: BLE001
        if VERBOSE:
            vlog(f"ARM {method} failed ({time.time()-t0:.1f}s): {redact(str(e))}")
        return None


def arm_resource(method, resource_id, sub_path="", body=None, timeout=60, subscription=None):
    return _arm_call(method, f"{ARM}{resource_id}{sub_path}?api-version={ARM_API}",
                     body, timeout, subscription)


def arm_graph(kql, subscription_ids, subscription=None):
    url = f"{ARM}/providers/Microsoft.ResourceGraph/resources?api-version=2021-03-01"
    rows, skip = [], 0
    while True:
        body = {"subscriptions": subscription_ids, "query": kql,
                "options": {"resultFormat": "objectArray", "$top": 1000, "$skip": skip}}
        out = _arm_call("POST", url, body, subscription=subscription)
        batch = (out or {}).get("data", []) if isinstance(out, dict) else []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        skip += len(batch)
    return rows


def _rg_from_id(resource_id):
    m = re.search(r"/resourceGroups/([^/]+)/", resource_id or "", re.IGNORECASE)
    return m.group(1) if m else ""


def arm_webapp_list(subscription_ids, resource_group=None):
    """List web sites via ARM REST (fast; the --rest fallback for Graph indexing lag).
    Each subscription's call uses a token scoped to that subscription."""
    rows = []
    for sid in subscription_ids:
        if resource_group:
            url = (f"{ARM}/subscriptions/{sid}/resourceGroups/{resource_group}"
                   f"/providers/Microsoft.Web/sites?api-version={ARM_API}")
        else:
            url = f"{ARM}/subscriptions/{sid}/providers/Microsoft.Web/sites?api-version={ARM_API}"
        try:
            out = _arm_call("GET", url, subscription=sid)
        except Exception as e:  # noqa: BLE001 — one unreachable subscription must not abort the rest
            log(f"[inventory] skipping subscription {sid} — not reachable "
                f"({redact(str(e)).splitlines()[-1][:120]})", err=True)
            continue
        for v in (out or {}).get("value", []) if isinstance(out, dict) else []:
            props = v.get("properties", {}) or {}
            sc = props.get("siteConfig", {}) or {}
            rows.append({
                "name": v.get("name", ""), "kind": v.get("kind", ""),
                "resourceGroup": props.get("resourceGroup") or _rg_from_id(v.get("id", "")),
                "subscriptionId": sid, "location": v.get("location", ""),
                "state": props.get("state", ""),
                "linuxFx": sc.get("linuxFxVersion"), "windowsFx": sc.get("windowsFxVersion"),
            })
    return rows


# ---- ARM REST write helpers (deploy/uninstall fast path) --------------------
# PUT config/appsettings REPLACES the whole set, so we read-merge-write to preserve
# the app's own settings. config/web is PATCHed (merge) for just appCommandLine.
# Each raises on failure so deploy_one/uninstall_one's try/except reports an error.

def arm_set_appsettings(app, new_settings):
    s = app.get("subscription_id")
    cur = arm_resource("POST", app["id"], "/config/appsettings/list", subscription=s)
    existing = dict(cur.get("properties", {})) if isinstance(cur, dict) else {}
    existing.update(new_settings)
    if arm_resource("PUT", app["id"], "/config/appsettings",
                    body={"properties": existing}, subscription=s) is None:
        raise RuntimeError("ARM appsettings PUT failed")


def arm_delete_appsettings(app, keys):
    s = app.get("subscription_id")
    cur = arm_resource("POST", app["id"], "/config/appsettings/list", subscription=s)
    existing = dict(cur.get("properties", {})) if isinstance(cur, dict) else {}
    for k in keys:
        existing.pop(k, None)
    if arm_resource("PUT", app["id"], "/config/appsettings",
                    body={"properties": existing}, subscription=s) is None:
        raise RuntimeError("ARM appsettings PUT (delete) failed")


def arm_set_startup(app, cmd):
    if arm_resource("PATCH", app["id"], "/config/web",
                    body={"properties": {"appCommandLine": cmd}},
                    subscription=app.get("subscription_id")) is None:
        raise RuntimeError("ARM config/web PATCH failed")


def arm_ensure_running(app):
    """Restart the app — but if Azure has STOPPED the site (it does this after repeated
    container startup failures: "Failed to start site. Revert by stopping site."), a
    restart is a no-op and the app stays down. Detect that and issue start instead."""
    state = ""
    site = arm_resource("GET", app["id"], subscription=app.get("subscription_id"))
    if isinstance(site, dict):
        state = (site.get("properties", {}) or {}).get("state", "") or ""
    if state.lower() == "stopped":
        log(f"    [{app['name']}] site is STOPPED — issuing start (restart would be a no-op)")
        if _arm_call("POST", f"{ARM}{app['id']}/start?api-version={ARM_API}",
                     subscription=app.get("subscription_id")) is None:
            raise RuntimeError("ARM start failed")
        return
    arm_restart(app)


def arm_restart(app):
    if _arm_call("POST", f"{ARM}{app['id']}/restart?api-version={ARM_API}",
                 subscription=app.get("subscription_id")) is None:
        raise RuntimeError("ARM restart failed")


def _matches_any(patterns, value):
    """True if `value` matches any of `patterns` (case-insensitive).

    A pattern containing a glob char (``*``, ``?`` or ``[``) is matched as a
    shell-style wildcard (anchored to the whole value); a plain pattern is matched
    as a substring (backward-compatible). Examples::

        "dtfleet"        -> substring  (matches ...dtfleet...)
        "dtfleet-node-*" -> glob       (matches dtfleet-node-express-8ab598)
        "*-prod-*"       -> glob
        "web?-01"        -> glob
    """
    if not patterns:
        return False
    v = (value or "").lower()
    for p in patterns:
        pl = (p or "").lower()
        if any(c in pl for c in "*?["):
            if fnmatch.fnmatchcase(v, pl):
                return True
        elif pl in v:
            return True
    return False


def load_state(path):
    """Read a JSONL checkpoint -> {app_id: last_status}. Last line per id wins."""
    state = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("id"):
                    state[d["id"]] = d.get("status", "")
    except FileNotFoundError:
        pass
    return state


_STATE_LOCK = threading.Lock()


def append_state(path, app, res):
    """Append one app's outcome to the JSONL checkpoint (flushed per app).
    Thread-safe so parallel workers don't interleave/corrupt lines."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "id": app["id"], "name": app["name"], "rg": app["resource_group"],
        "subscription": app.get("subscription_name", ""),
        "status": res.get("status", ""), "detail": res.get("detail", ""),
    }
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with _STATE_LOCK:
            with open(path, "a") as f:
                f.write(json.dumps(rec) + "\n")
                f.flush()
    except Exception as e:  # noqa: BLE001
        log(f"    (warning: could not write state file: {redact(str(e))})", err=True)


def load_creds(path, require_paas=False):
    with open(path) as fh:
        data = json.load(fh)
    c = data.get("credentials", data)
    env_url = c.get("dtApiEnvUrl", "").rstrip("/")
    paas = c.get("dtPaasToken")
    if not env_url:
        raise SystemExit(f"creds file {path} missing dtApiEnvUrl")
    if require_paas and not paas:
        raise SystemExit(f"creds file {path} missing dtPaasToken (needed for deploy)")
    return {
        "env_url": env_url,
        "paas_token": paas,
        "tenant": c.get("dtTenantId"),
        # optional read token for the Dynatrace-side entity check (entities.read)
        "api_token": c.get("dtApiToken") or c.get("dtReadToken"),
    }


# ----------------------------------------------------------------------------- classification

# Map Dynatrace DT_INCLUDE technology to the App Service runtime family.
RUNTIME_TO_DT_INCLUDE = {
    "NODE": "nodejs",
    "PYTHON": "python",
    "DOTNETCORE": "dotnet",
    "JAVA": "java",
    "TOMCAT": "java",
    "JBOSSEAP": "java",
    "PHP": "php",
    "GO": "go",
    "RUBY": "ruby",
}


def classify(site):
    """Classify a site dict (from Resource Graph) into normalized fields."""
    kind = (site.get("kind") or "").lower()
    linux_fx = site.get("linuxFx") or ""
    windows_fx = site.get("windowsFx") or ""

    is_function = "functionapp" in kind
    is_linux = "linux" in kind
    is_container = "container" in kind or linux_fx.upper().startswith("DOCKER|") \
        or bool(windows_fx)

    # Runtime family + version
    runtime_family, runtime_version, registry, registry_type = "", "", "", ""
    fx = linux_fx or windows_fx
    if fx.upper().startswith("DOCKER|"):
        image = fx.split("|", 1)[1]
        runtime_family = "CONTAINER"
        runtime_version = image
        # registry host is everything before the first '/'
        host = image.split("/", 1)[0] if "/" in image else ""
        registry = host
        hl = host.lower()
        if "azurecr.io" in hl:
            registry_type = "ACR"
        elif "jfrog" in hl or "artifactory" in hl:
            registry_type = "JFrog"
        elif hl.startswith("mcr.microsoft.com"):
            registry_type = "MCR"
        elif "ghcr.io" in hl:
            registry_type = "GHCR"
        elif host == "" or "docker.io" in hl or "index.docker" in hl:
            registry_type = "DockerHub"
        else:
            registry_type = "Other"
    elif fx and "|" in fx:
        runtime_family, runtime_version = fx.split("|", 1)
    elif fx:
        runtime_family = fx
    elif not is_linux and not is_function:
        # Windows code app with no linuxFx and no explicit stack string
        runtime_family = "WINDOWS"

    # Normalize family casing so e.g. Function Apps' "Python|3.11" and Web Apps'
    # "PYTHON|3.12" bucket together.
    runtime_family = runtime_family.upper()

    # Deployment model
    if is_function:
        deploy_model = "function"
    elif is_container:
        deploy_model = "container"
    else:
        deploy_model = "code"  # a.k.a. "core" / bring-your-own-code on built-in image

    dt_include = RUNTIME_TO_DT_INCLUDE.get(runtime_family.upper(), "")

    # OS: "linux" iff the kind says so; everything else is Windows. (functionapp,linux
    # and app,linux,container are Linux; bare functionapp / app are Windows.)
    os_name = "linux" if is_linux else "windows"

    # Deployable by THIS tool = a Linux "code/core" (built-in image) app with a
    # runtime OneAgent supports. Containers, Function Apps and Windows are out.
    deployable = bool(is_linux and deploy_model == "code" and dt_include)

    return {
        "kind": site.get("kind") or "",
        "os": os_name,
        "is_function": is_function,
        "is_container": is_container,
        "is_linux": is_linux,
        "deploy_model": deploy_model,
        "deployable": deployable,
        "runtime_family": runtime_family,
        "runtime_version": runtime_version,
        "runtime": f"{runtime_family}|{runtime_version}" if runtime_version else runtime_family,
        "registry": registry,
        "registry_type": registry_type,
        "dt_include": dt_include,
    }


# ----------------------------------------------------------------------------- inventory

def graph_inventory(subscription_ids, subscription=None):
    """Bulk-fetch all web sites across the given subscriptions via Resource Graph.
    Under --rest, pass `subscription` so the token is scoped correctly."""
    kql = (
        "resources "
        "| where type =~ 'microsoft.web/sites' "
        "| project name, kind, resourceGroup, subscriptionId, location, "
        "  linuxFx=properties.siteConfig.linuxFxVersion, "
        "  windowsFx=properties.siteConfig.windowsFxVersion, "
        "  state=properties.state "
        "| order by subscriptionId asc, name asc"
    )
    log(f"[inventory] querying Resource Graph across {len(subscription_ids)} subscription(s)"
        + (" via ARM REST" if USE_REST else "") + "...")
    if USE_REST:
        rows = arm_graph(kql, subscription_ids, subscription=subscription)
        log(f"[inventory] Resource Graph returned {len(rows)} site(s)")
        return rows
    rows, skip = [], 0
    while True:
        args = ["graph", "query", "-q", kql, "--first", "1000", "--skip", str(skip), "-o", "json"]
        for sid in subscription_ids:
            args += ["--subscriptions", sid]
        try:
            data = run_az(args)
        except RuntimeError as e:
            # `az graph query` can be pathologically slow (or the extension missing) on a
            # starved host. Don't crash the run: fall back to the ARM REST Graph call with
            # a bearer token, which is the same query ~30x faster.
            log(f"[inventory] az Resource Graph failed ({redact(str(e))[:90]}); "
                f"falling back to ARM REST (tip: pass --rest to use it directly)", err=True)
            rows = arm_graph(kql, subscription_ids, subscription=subscription)
            log(f"[inventory] Resource Graph returned {len(rows)} site(s) (via REST fallback)")
            return rows
        batch = data.get("data", []) if isinstance(data, dict) else (data or [])
        rows.extend(batch)
        if len(batch) >= 1000:
            log(f"[inventory] ...paged {len(rows)} so far")
        if len(batch) < 1000:
            break
        skip += len(batch)
    log(f"[inventory] Resource Graph returned {len(rows)} site(s)")
    return rows


def arm_inventory(subscription_ids, resource_group=None):
    """ARM-based inventory via `az webapp list` — immediate (no Resource Graph
    indexing lag), used as a fallback and for freshly-created resources."""
    rows = []
    n = len(subscription_ids)
    log(f"[inventory] querying ARM (az webapp list) across {n} subscription(s) "
        f"— this enriches siteConfig per site and can be slow...")
    for i, sid in enumerate(subscription_ids, 1):
        log(f"[inventory] ARM list {i}/{n} (subscription {sid[:8]}...)"
            + (f" rg={resource_group}" if resource_group else ""))
        args = ["webapp", "list", "--subscription", sid, "-o", "json",
                "--query", "[].{name:name, kind:kind, resourceGroup:resourceGroup, "
                "subscriptionId:'" + sid + "', location:location, state:state, "
                "linuxFx:siteConfig.linuxFxVersion, windowsFx:siteConfig.windowsFxVersion}"]
        if resource_group:
            args += ["-g", resource_group]
        # `az webapp list` enriches siteConfig per site and is slow (~20s/app),
        # so allow a generous timeout.
        data = run_az(args, check=False, timeout=600) or []
        log(f"[inventory] ARM list {i}/{n} -> {len(data)} site(s)")
        rows.extend(data)
    return rows


# Infer the OneAgent tech from the startup command when the runtime metadata is
# missing (some apps have no linuxFxVersion — the stack lives only in the command).
_STARTUP_TECH = [
    ("python", ("gunicorn", "uvicorn", "hypercorn", "waitress", "python3", "python ",
                "flask", "django", "manage.py", "streamlit", "fastapi")),
    ("nodejs", ("node ", "npm", "pm2", "yarn", "pnpm", "next ", "nuxt", "node_modules/.bin")),
    ("java", ("java ", "-jar", "catalina", "tomcat", "org.springframework")),
    ("dotnet", ("dotnet ",)),
    ("php", ("php ", "php-fpm", "artisan")),
    ("ruby", ("ruby ", "rails", "puma", "rackup", "bundle exec", "unicorn")),
]


def _infer_dt_include_from_startup(cmd):
    c = (cmd or "").lower()
    for inc, keys in _STARTUP_TECH:
        if any(k in c for k in keys):
            return inc
    return ""


def _backfill_runtime(app, linux_fx, windows_fx):
    """Resource Graph sometimes returns a null linuxFxVersion for a Linux code app,
    leaving the runtime empty. Re-derive it from the per-app config/web fx; if that's
    also empty, infer the tech from the startup command. Updates the record so the
    app is no longer wrongly 'no OneAgent mapping'."""
    if app.get("runtime_family"):
        return
    if linux_fx or windows_fx:
        recls = classify({"kind": app.get("kind", ""), "linuxFx": linux_fx, "windowsFx": windows_fx})
        for k in ("runtime_family", "runtime_version", "runtime", "registry", "registry_type",
                  "dt_include", "deploy_model", "is_container", "deployable"):
            if k in recls:
                app[k] = recls[k]
        if app.get("dt_include"):
            vlog(f"[{app['name']}] runtime backfilled from config: {app.get('runtime')}")
            return
    inc = _infer_dt_include_from_startup(app.get("startup_command") or "")
    if inc:
        app["dt_include"] = inc
        if not app.get("runtime"):
            app["runtime_family"] = inc.upper()
            app["runtime"] = inc.upper()
        app["deployable"] = bool(app.get("is_linux") and app.get("deploy_model") == "code")
        vlog(f"[{app['name']}] runtime inferred from startup command '{app.get('startup_command')}' "
             f"-> include={inc}")


def enrich_startup(app):
    """Fetch the startup command + DT instrumentation state for one app (per-app az call).

    Resilient: a slow/failed per-app ARM call degrades to unknown rather than
    aborting the whole fleet run.
    """
    try:
        return _enrich_startup(app)
    except Exception as e:  # noqa: BLE001
        app.setdefault("startup_command", None)
        app.setdefault("app_settings", {})
        app.setdefault("dt_instrumented", None)
        app["enrich_error"] = str(e)
        return app


def _enrich_startup(app):
    rg, name, sub = app["resource_group"], app["name"], app["subscription_id"]

    linux_fx = windows_fx = None
    if USE_REST:
        # ARM REST: ~30x faster than az here (no per-call CLI module load).
        s = app.get("subscription_id")
        cfg = arm_resource("GET", app["id"], "/config/web", subscription=s)
        cfg_ok = isinstance(cfg, dict) and "properties" in cfg
        props = cfg["properties"] if cfg_ok else {}
        startup = (props.get("appCommandLine") or "") if cfg_ok else ""
        linux_fx, windows_fx = props.get("linuxFxVersion"), props.get("windowsFxVersion")
        app["startup_command"] = startup if cfg_ok else None

        setres = arm_resource("POST", app["id"], "/config/appsettings/list", subscription=s)
        settings_ok = isinstance(setres, dict) and "properties" in setres
        names = dict(setres["properties"]) if settings_ok else {}
        app["app_settings"] = names
    else:
        # Startup command: `config show` accepts --ids.
        cfg = run_az([
            "webapp", "config", "show",
            "--ids", app["id"],
            "-o", "json",
        ], check=False, timeout=300)
        cfg_ok = isinstance(cfg, dict)
        startup = (cfg.get("appCommandLine") or "") if cfg_ok else ""
        if cfg_ok:
            linux_fx, windows_fx = cfg.get("linuxFxVersion"), cfg.get("windowsFxVersion")
        app["startup_command"] = startup if cfg_ok else None

        # App settings: NOTE `appsettings list` does NOT accept --ids — it requires
        # -g/-n (/--subscription). Using --ids here silently returns nothing.
        settings = run_az([
            "webapp", "config", "appsettings", "list",
            "-g", rg, "-n", name, "--subscription", sub, "-o", "json",
        ], check=False, timeout=300)
        settings_ok = isinstance(settings, list)
        names = {s.get("name"): s.get("value") for s in (settings or []) if isinstance(s, dict)}
        app["app_settings"] = names

    if not cfg_ok and not settings_ok:
        # Both reads failed (typically az timeout) — state is genuinely UNKNOWN.
        # Do NOT assert "not instrumented"; that would mislead and could drive a
        # wrong deploy decision.
        app["dt_instrumented"] = None
        app["enrich_error"] = "az config/appsettings reads failed (likely timeout)"
        return app

    # Graph sometimes omits linuxFxVersion -> empty runtime -> wrongly "no OneAgent
    # mapping". Backfill from the config we just fetched (and the startup command).
    _backfill_runtime(app, linux_fx, windows_fx)

    app["dt_instrumented"] = (
        any(k in names for k in ("DT_ENDPOINT", "DT_API_TOKEN", "DT_TENANT"))
        or _looks_instrumented(startup)
    )
    return app


# ----------------------------------------------------------------------------- scope

_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def list_subscriptions_rest():
    """Subscriptions via ARM REST — ONLY the token's home tenant (single-tenant)."""
    out = _arm_call("GET", f"{ARM}/subscriptions?api-version=2020-01-01")
    vals = (out or {}).get("value", []) if isinstance(out, dict) else []
    return [{"id": v.get("subscriptionId", ""), "name": v.get("displayName", ""),
             "state": v.get("state", ""), "tenant": v.get("tenantId", "")} for v in vals]


def list_subscriptions_az():
    """Subscriptions via `az account list --all` — CROSS-tenant (all logged-in tenants)."""
    subs = run_az(["account", "list", "--all", "-o", "json"], check=False) or []
    return [{"id": s.get("id", ""), "name": s.get("name", ""),
             "state": s.get("state", ""), "tenant": s.get("tenantId", "")} for s in subs]


def list_subscriptions():
    return list_subscriptions_rest() if USE_REST else list_subscriptions_az()


def _sub_matches(args, s):
    """Each --subscription value matches by exact GUID (id) or, if not a GUID, as a
    name substring/glob against the subscription's display name."""
    if args.all_subscriptions:
        return True
    if not args.subscription:
        return False
    sid, name = s.get("id", ""), s.get("name", "")
    for v in args.subscription:
        if _GUID_RE.match(v):
            if v.lower() == sid.lower():
                return True
        elif _matches_any([v], name):
            return True
    return False


def _pick_subs(subs, args):
    return [s for s in subs if s.get("state") == "Enabled" and _sub_matches(args, s)]


def resolve_subscriptions(args):
    subs = list_subscriptions()
    chosen = _pick_subs(subs, args)
    want_scope = bool(args.subscription or args.all_subscriptions)

    # ARM REST /subscriptions is SINGLE-tenant. If a scope didn't fully resolve,
    # enumerate across tenants via az and retry — BUT only when the TOKEN itself is
    # the delegated az user. A managed identity / service principal is a different,
    # single identity: pulling in az's cross-tenant subscriptions (which it can't
    # access) just produces wrong-tenant 401s. So gate on AUTH_MODE == "az".
    unmatched_ids = ([v for v in (args.subscription or [])
                      if _GUID_RE.match(v) and v not in {s["id"] for s in chosen}])
    if (USE_REST and AUTH_MODE == "az"
            and (args.all_subscriptions or unmatched_ids or (want_scope and not chosen))):
        az_subs = list_subscriptions_az()
        if az_subs:
            known = {s["id"] for s in subs}
            if any(s["id"] not in known for s in az_subs):
                log(f"[scope] REST list is single-tenant; az enumerates "
                    f"{len(az_subs)} subscription(s) across tenants — matching against those")
            merged = {s["id"]: s for s in subs}
            for s in az_subs:
                merged.setdefault(s["id"], s)
            subs = list(merged.values())
            chosen = _pick_subs(subs, args)

    # Per-value resolution: a GUID not yet matched is trusted (delegated az mints
    # its tenant on demand); a name/glob that matched nothing is reported.
    if args.subscription:
        by_id = {s.get("id"): s for s in subs}
        have = {s.get("id") for s in chosen}
        chosen_names = {s.get("name") for s in chosen}
        for val in args.subscription:
            if _GUID_RE.match(val):
                if val in have:
                    continue
                if auth_is_single_identity() and val not in by_id:
                    # A managed identity / SP can only reach subscriptions it was
                    # granted — trusting an unknown GUID would just 401.
                    log(f"[scope] subscription {val} is not accessible to the "
                        f"{AUTH_MODE}; grant it access or use --auth az", err=True)
                    continue
                s = by_id.get(val) or {"id": val, "name": val, "state": "Enabled", "tenant": None}
                log(f"[scope] trusting explicit subscription id {val}"
                    + (f" (tenant {s.get('tenant')})" if s.get("tenant") else ""))
                chosen.append(s)
                have.add(val)
            elif not any(_matches_any([val], n) for n in chosen_names):
                log(f"[scope] '{val}' matched no subscription id or name", err=True)

    # Managed identity / SP: if nothing matched, show what IS reachable so the user
    # can see whether it's an access grant or a naming issue (not a tool failure).
    if not chosen and want_scope and auth_is_single_identity():
        reachable = [s.get("name", s.get("id")) for s in subs if s.get("state") == "Enabled"]
        shown = ", ".join(reachable[:12]) + (" ..." if len(reachable) > 12 else "")
        log(f"[scope] the {AUTH_MODE} can reach {len(reachable)} subscription(s): "
            f"{shown or '(none)'}", err=True)
        log("[scope] your --subscription matched none of them. Grant the identity "
            "access to the target subscription, or run with --auth az.", err=True)

    # No scope given: REST -> all enabled (home tenant); az -> current subscription.
    if not chosen and not want_scope:
        if USE_REST:
            chosen = [s for s in subs if s.get("state") == "Enabled"]
        else:
            cur = run_az(["account", "show", "-o", "json"])
            if cur:
                chosen = [{"id": cur.get("id", ""), "name": cur.get("name", ""),
                           "state": cur.get("state", ""), "tenant": cur.get("tenantId", "")}]
    return chosen


def build_app_records(args, subs):
    sub_ids = [s["id"] for s in subs]
    sub_name = {s["id"]: s.get("name", s["id"]) for s in subs}
    sub_tenant = {s["id"]: s.get("tenant") for s in subs}
    want_arm = getattr(args, "use_arm", False) or bool(args.resource_group)

    def graph_matches(raw):
        return (not args.app_service_name) or any(_matches_any(args.app_service_name, s.get("name")) for s in raw)

    if USE_REST:
        raw = []
        if want_arm:
            raw = arm_webapp_list(sub_ids, resource_group=args.resource_group)
        elif auth_is_single_identity():
            # One identity/token -> a single Graph call across all its subscriptions.
            raw = graph_inventory(sub_ids)
            if not graph_matches(raw):
                log("[inventory] Graph returned no name-filter matches; "
                    "falling back to ARM REST site list (handles indexing lag)...")
                raw = arm_webapp_list(sub_ids)
        else:
            # Delegated az: tokens are per-subscription (cross-tenant guest/Lighthouse),
            # so inventory each subscription with its own token. A single subscription that
            # can't mint a token (disabled / stale in `az account list` / foreign tenant)
            # must not abort the whole fleet — skip it with a warning and continue.
            for sid in sub_ids:
                try:
                    raw += graph_inventory([sid], subscription=sid)
                except Exception as e:  # noqa: BLE001
                    log(f"[inventory] skipping subscription {sid} — not reachable "
                        f"({redact(str(e)).splitlines()[-1][:120]})", err=True)
            if not graph_matches(raw):
                log("[inventory] Graph returned no name-filter matches; "
                    "falling back to ARM REST site list (handles indexing lag)...")
                raw = arm_webapp_list(sub_ids)
    else:
        # az path handles cross-tenant natively.
        if want_arm:
            raw = arm_inventory(sub_ids, args.resource_group)
        else:
            raw = graph_inventory(sub_ids)
            if not graph_matches(raw):
                log("[inventory] Graph returned no name-filter matches; "
                    "falling back to ARM (handles indexing lag)...")
                raw = arm_inventory(sub_ids)

    records = []
    for site in raw:
        name = site.get("name", "")
        rg = site.get("resourceGroup", "")
        if args.app_service_name and not _matches_any(args.app_service_name, name):
            continue
        if args.resource_group and rg.lower() != args.resource_group.lower():
            continue
        cls = classify(site)
        sid = site.get("subscriptionId", "")
        rec = {
            "name": name,
            "resource_group": rg,
            "subscription_id": sid,
            "subscription_name": sub_name.get(sid, sid),
            "tenant": sub_tenant.get(sid),
            "location": site.get("location", ""),
            "state": site.get("state", ""),
            "id": f"/subscriptions/{sid}/resourceGroups/{rg}/providers/Microsoft.Web/sites/{name}",
            "startup_command": None,
            "dt_instrumented": None,
        }
        rec.update(cls)
        records.append(rec)
    return records


def enrich_parallel(records, workers=None):
    # az calls are slow + resource-heavy -> keep concurrency low; ARM REST is light
    # and fast -> parallelize hard.
    if workers is None:
        workers = 16 if USE_REST else 3
    total = len(records)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(enrich_startup, r): r for r in records}
        for fut in concurrent.futures.as_completed(futs):
            fut.result()  # enrich_startup swallows its own errors
            r = futs[fut]
            done += 1
            if r.get("enrich_error"):
                state = "enrich-error"
            elif r.get("dt_instrumented"):
                state = "already-instrumented"
            else:
                state = "not-instrumented"
            log(f"[enrich] ({done}/{total}) {r['name']}  [{state}]")
    return records


# ----------------------------------------------------------------------------- reporting

def distribution_table(records):
    """Build the runtime x deployment-model distribution as rows."""
    buckets = {}
    for r in records:
        fam = r["runtime_family"] or "(unknown)"
        if r["deploy_model"] == "container":
            model = f"container:{r['registry_type'] or 'Other'}"
        elif r["deploy_model"] == "function":
            model = "function"
        else:
            model = "code/core"
        key = (fam, model)
        buckets[key] = buckets.get(key, 0) + 1
    rows = [{"runtime": k[0], "deployment": k[1], "count": v}
            for k, v in sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0]))]
    return rows


def ascii_table(headers, rows):
    cols = list(headers)
    widths = [len(h) for h in cols]
    srows = []
    for r in rows:
        sr = [("" if r.get(c) is None else str(r.get(c))) for c in cols]
        srows.append(sr)
        widths = [max(w, len(c)) for w, c in zip(widths, sr)]
    line = "  ".join(h.ljust(w) for h, w in zip(cols, widths))
    sep = "  ".join("-" * w for w in widths)
    body = "\n".join("  ".join(c.ljust(w) for c, w in zip(sr, widths)) for sr in srows)
    return f"{line}\n{sep}\n{body}"


def _fmt_dur(seconds):
    if seconds < 90:
        return f"~{seconds:.0f}s"
    if seconds < 90 * 60:
        return f"~{seconds/60:.0f} min"
    return f"~{seconds/3600:.1f} hr"


def deploy_eta(records, restart_wait):
    """Rough sequential deploy-time estimate for the deployable apps, calibrated
    to this run's observed call latencies. Deploy does, per app: ~5 ARM ops (REST)
    or ~4 az ops, plus the --restart-wait sleep between the two restarts."""
    n = sum(1 for r in records if r.get("deployable"))
    if not n:
        return None
    arm = (sum(_ARM_TIMES) / len(_ARM_TIMES)) if _ARM_TIMES else 2.0
    az = (sum(_AZ_TIMES) / len(_AZ_TIMES)) if _AZ_TIMES else 15.0
    rest_app = restart_wait + 5 * arm
    az_app = restart_wait + 4 * az
    return {
        "n": n, "wait": restart_wait,
        "rest_app": rest_app, "rest_total": n * rest_app, "arm": arm, "arm_cal": bool(_ARM_TIMES),
        "az_app": az_app, "az_total": n * az_app, "az": az, "az_cal": bool(_AZ_TIMES),
        "current": "rest" if USE_REST else "az",
    }


def render_report(records, fmt, restart_wait=45):
    dist = distribution_table(records)
    total = len(records)
    n_linux = sum(1 for r in records if r["is_linux"])
    n_windows = total - n_linux
    n_linux_code = sum(1 for r in records if r["is_linux"] and r["deploy_model"] == "code")
    n_linux_cont = sum(1 for r in records if r["is_linux"] and r["deploy_model"] == "container")
    n_linux_func = sum(1 for r in records if r["is_linux"] and r["deploy_model"] == "function")
    n_deployable = sum(1 for r in records if r.get("deployable"))
    n_instr = sum(1 for r in records if r.get("dt_instrumented"))

    detail_cols = ["subscription_name", "resource_group", "name", "os",
                   "runtime", "deploy_model", "registry_type", "deployable",
                   "dt_instrumented", "startup_command"]

    eta = deploy_eta(records, restart_wait)

    if fmt == "json":
        return json.dumps({
            "generated": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total": total, "linux": n_linux, "windows": n_windows,
                "linux_code": n_linux_code, "linux_container": n_linux_cont,
                "linux_function": n_linux_func, "deployable": n_deployable,
                "already_instrumented": n_instr,
            },
            "estimated_deploy_seconds": (
                {"rest": round(eta["rest_total"]), "az": round(eta["az_total"]),
                 "per_app_rest": round(eta["rest_app"]), "per_app_az": round(eta["az_app"]),
                 "restart_wait": eta["wait"]} if eta else None),
            "distribution": dist,
            "apps": records,
        }, indent=2, default=str)

    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(detail_cols)
        for r in records:
            w.writerow([r.get(c) for c in detail_cols])
        return buf.getvalue()

    # txt / md
    md = fmt == "md"
    out = []
    h1 = "# " if md else ""
    out.append(f"{h1}Dynatrace OneAgent — Azure App Service Fleet Assessment")
    out.append(f"Generated: {datetime.now(timezone.utc).isoformat()}")
    out.append("")
    out.append(("## " if md else "") + "Summary")
    out.append(f"  Total App Services assessed   : {total}   (Linux {n_linux} / Windows {n_windows})")
    out.append("  Linux (relevant):")
    out.append(f"    code/core (built-in image)  : {n_linux_code}"
               f"   -> DEPLOYABLE by this tool: {n_deployable}  (code + OneAgent-supported runtime)")
    out.append(f"    standalone container        : {n_linux_cont}   (skipped — needs custom-image/sidecar path)")
    out.append(f"    Function App                : {n_linux_func}   (skipped — Web-App injection path is inert)")
    out.append(f"  Windows                       : {n_windows}   (skipped — this tool is Linux-only)")
    out.append(f"  Already DT-instrumented       : {n_instr}")
    out.append("")
    if eta:
        cal = "observed this run" if (eta["arm_cal"] or eta["az_cal"]) else "assumed"
        star_rest = "*" if eta["arm_cal"] else ""
        star_az = "*" if eta["az_cal"] else ""
        out.append(("## " if md else "") + f"Estimated deploy time for {eta['n']} deployable app(s)  (sequential)")
        out.append(f"  via --rest : {_fmt_dur(eta['rest_total'])}"
                   f"   ({_fmt_dur(eta['rest_app'])}/app = {eta['wait']}s restart-wait + ~5 ARM calls @ {eta['arm']:.1f}s{star_rest})")
        out.append(f"  via az     : {_fmt_dur(eta['az_total'])}"
                   f"   ({_fmt_dur(eta['az_app'])}/app = {eta['wait']}s restart-wait + ~4 az calls @ {eta['az']:.0f}s{star_az})")
        out.append(f"  [*] call latency {cal}; others assumed. Sequential; divide by --parallel N "
                   "(e.g. --parallel 10 -> ~1/10th). The --restart-wait sleep dominates the --rest "
                   "path, so --parallel and/or a lower --restart-wait are the levers.")
        out.append("")
    out.append(("## " if md else "") + "Distribution by runtime x deployment model")
    if md:
        out.append("| runtime | deployment | count |")
        out.append("|---|---|---|")
        for d in dist:
            out.append(f"| {d['runtime']} | {d['deployment']} | {d['count']} |")
    else:
        out.append(ascii_table(["runtime", "deployment", "count"], dist))
    out.append("")
    out.append(("## " if md else "") + "Per-app detail")
    if any(r.get("startup_command") is not None for r in records):
        if md:
            out.append("| " + " | ".join(detail_cols) + " |")
            out.append("|" + "|".join("---" for _ in detail_cols) + "|")
            for r in records:
                vals = [str(r.get(c) if r.get(c) is not None else "").replace("|", "\\|") for c in detail_cols]
                out.append("| " + " | ".join(vals) + " |")
        else:
            out.append(ascii_table(detail_cols, records))
    else:
        out.append("  (startup command not fetched — run with --detailed for per-app startup/DT state)")
        out.append(ascii_table(["subscription_name", "name", "os", "runtime",
                                "deploy_model", "registry_type", "deployable"], records))
    return "\n".join(out)


def emit(report, outfile):
    if outfile:
        parent = os.path.dirname(os.path.abspath(outfile))
        os.makedirs(parent, exist_ok=True)
        with open(outfile, "w") as fh:
            fh.write(report if report.endswith("\n") else report + "\n")
        log(f"[assess] report written to {outfile}")
    else:
        print(report)


# ----------------------------------------------------------------------------- deploy

# Self-contained startup wrapper. All $VARS resolve from app settings at container
# boot. Fails LOUD: if download or install fails, the app does not launch (so a
# missing agent can never silently run un-instrumented). LD_PRELOAD is inline for
# the app process only — never a container-wide app setting.
STARTUP_WRAPPER = (
    'wget --no-check-certificate -O /tmp/dt-oneagent-install.sh '
    '"$DT_ENDPOINT/api/v1/deployment/installer/agent/unix/paas-sh/latest'
    '?Api-Token=$DT_API_TOKEN&flavor=$DT_FLAVOR&include=$DT_INCLUDE&arch=x86" '
    '&& sh /tmp/dt-oneagent-install.sh '
    '&& LD_PRELOAD=/opt/dynatrace/oneagent/agent/lib64/liboneagentproc.so $START_APP_CMD'
)

# Resilient wrapper (--resilient): installs the agent to /home/dynatrace (the
# persistent Azure Files mount), so it survives restarts/scale and is downloaded
# ONCE instead of on every cold start; and is fail-OPEN — if the agent can't be
# obtained, the app still starts (without the preload) rather than failing to boot.
# The .so path is discovered (install nesting under a target dir differs from /opt).
STARTUP_WRAPPER_RESILIENT = (
    'DT_HOME=/home/dynatrace; '
    'DT_LIB=$(find "$DT_HOME" -name liboneagentproc.so 2>/dev/null | head -1); '
    'if [ -z "$DT_LIB" ]; then '
    'wget --no-check-certificate -O /tmp/dt-oneagent-install.sh '
    '"$DT_ENDPOINT/api/v1/deployment/installer/agent/unix/paas-sh/latest'
    '?Api-Token=$DT_API_TOKEN&flavor=$DT_FLAVOR&include=$DT_INCLUDE&arch=x86" '
    '&& sh /tmp/dt-oneagent-install.sh "$DT_HOME" '
    '&& DT_LIB=$(find "$DT_HOME" -name liboneagentproc.so 2>/dev/null | head -1); '
    'fi; '
    'if [ -n "$DT_LIB" ]; then echo "[dt-fleet] OneAgent: $DT_LIB"; export LD_PRELOAD="$DT_LIB"; '
    'else echo "[dt-fleet] WARNING: OneAgent unavailable; starting WITHOUT instrumentation (fail-open)"; fi; '
    'exec $START_APP_CMD'
)

# Oryx-preserving wrapper (--preserve-oryx). For Node/Python apps with NO startup
# command (platform Oryx auto-detect) whose SCM is locked down, so we can't read files
# to synthesise a launch command. Installs the agent to persistent /home, sets
# LD_PRELOAD, then invokes Oryx itself to regenerate the platform's own launch — no
# START_APP_CMD needed.
#
# The subtlety that broke the naive version: when the app is a COMPRESSED Oryx build
# (output.tar.zst in wwwroot), the platform extracts it to a deterministic /tmp/<hash>
# dir and runs OUR command from there. Calling `oryx create-script -appPath wwwroot`
# would re-extract to the SAME /tmp/<hash> and die ("directory not empty"). So here we
# detect the tarball and instead point Oryx at the platform's already-extracted dir
# (newest /tmp subdir), reusing the venv the platform already set up. For uncompressed
# deploys (no tarball — the common locked-down case) we use wwwroot directly.
# ALWAYS pair with --rollback-on-fail: if this still can't produce a working launch,
# the deploy auto-restores the app so it is never left crash-looping.
#   (Azure caps AppCommandLine at 1024 chars, so this is kept compact.)
STARTUP_WRAPPER_ORYX = (
    'D=/home/dynatrace; '
    'L=$(find $D -name liboneagentproc.so 2>/dev/null|head -1); '
    '[ -z "$L" ] && wget --no-check-certificate -O /tmp/dt-i.sh '
    '"$DT_ENDPOINT/api/v1/deployment/installer/agent/unix/paas-sh/latest'
    '?Api-Token=$DT_API_TOKEN&flavor=$DT_FLAVOR&include=$DT_INCLUDE&arch=x86" '
    '&& sh /tmp/dt-i.sh $D '
    '&& L=$(find $D -name liboneagentproc.so 2>/dev/null|head -1); '
    'A=/home/site/wwwroot; '
    '[ -f "$A/output.tar.zst" ] && A=$(ls -dt /tmp/*/ 2>/dev/null|grep -v dynatrace|head -1); '
    'A=${A:-/home/site/wwwroot}; '
    'G=/home/dt-oryx.sh; E=""; '
    '[ "$DT_INCLUDE" = python ] && E="-virtualEnvName antenv"; '
    'oryx create-script -appPath "$A" -output $G $E || '
    '{ echo "[dt-fleet] oryx gen failed ($A)"; '
    '[ -n "$START_APP_CMD" ] && { [ -n "$L" ] && export LD_PRELOAD="$L"; exec $START_APP_CMD; }; exit 1; }; '
    '[ -n "$L" ] && { echo "[dt-fleet] OneAgent $L app=$A"; export LD_PRELOAD="$L"; } '
    '|| echo "[dt-fleet] OneAgent unavailable; fail-open"; '
    'exec bash $G'
)

# Runtimes for which we trust the Oryx-preserving path. Node + Python are log-confirmed.
ORYX_PRESERVE_RUNTIMES = {"nodejs", "python"}

# One-shot wrapper used by `update` on the code path: deletes the pinned /home agent and
# re-installs the CURRENT one, then launches the app (explicit START_APP_CMD, else Oryx).
# Only set for the refresh boot; deploy/update restores the steady state afterwards.
# (Azure caps AppCommandLine at 1024 chars.)
STARTUP_WRAPPER_REFRESH = (
    'D=/home/dynatrace; rm -rf $D; '
    'wget --no-check-certificate -O /tmp/dt-i.sh '
    '"$DT_ENDPOINT/api/v1/deployment/installer/agent/unix/paas-sh/latest'
    '?Api-Token=$DT_API_TOKEN&flavor=$DT_FLAVOR&include=$DT_INCLUDE&arch=x86" '
    '&& sh /tmp/dt-i.sh $D; '
    'L=$(find $D -name liboneagentproc.so 2>/dev/null|head -1); '
    '[ -n "$L" ] && { echo "[dt-fleet] refreshed OneAgent $L"; export LD_PRELOAD="$L"; } '
    '|| echo "[dt-fleet] OneAgent refresh failed; fail-open"; '
    '[ -n "$START_APP_CMD" ] && exec $START_APP_CMD; '
    'G=/home/dt-oryx.sh; oryx create-script -appPath /home/site/wwwroot -output $G '
    '&& exec bash $G; exit 1'
)

DT_MARKER = "dt-oneagent-install.sh"

# Deterministic path of the PaaS-installed agent when the resilient wrapper installs to
# /home/dynatrace (installer nesting: target/dynatrace/oneagent/...). Used by the
# --leave-startup-command mode to set LD_PRELOAD as an app setting without needing Kudu.
PRELOAD_LIB_HOME = "/home/dynatrace/dynatrace/oneagent/agent/lib64/liboneagentproc.so"


def _looks_instrumented(startup):
    """True if a startup command already launches via a OneAgent installer wrapper
    (ours *or* a foreign one — e.g. the hand-rolled paas-sh snippet). Used so we
    never capture a wrapper as START_APP_CMD or stash it as the 'original'."""
    s = (startup or "").lower()
    return (DT_MARKER in s) or ("liboneagentproc" in s) or ("paas-sh/latest" in s)


def deployable_reason(app):
    """Return None if deployable, else a human reason why not."""
    if app["is_function"]:
        return "Function App (Web-App startup/LD_PRELOAD path is inert)"
    if not app["is_linux"]:
        return "Windows App Service (this tool targets Linux built-in image)"
    if app["is_container"]:
        return "standalone container (use custom-image/sidecar path, not built-in)"
    if not app["dt_include"]:
        return f"no OneAgent mapping for runtime '{app['runtime_family']}'"
    return None


def discover_start_cmd(app):
    """Best-effort: derive the launch command for an app that has NO startup command
    (relies on Oryx's implicit default), by inspecting its deployed files via Kudu —
    i.e. replicate what Oryx auto-detects. Returns (cmd, note); cmd='' if undetermined.
    Opt-in (--discover-start-cmd) because a wrong command would crash the app."""
    inc = app.get("dt_include")
    root = "site/wwwroot"
    unreachable = [False]

    def _ls():
        raw = kudu_get(app, f"{root}/")
        if raw is None:
            unreachable[0] = True
            return []
        try:
            return [x.get("name", "") for x in json.loads(raw) if isinstance(x, dict)]
        except Exception:  # noqa: BLE001
            return []

    def _read(path):
        return kudu_get(app, f"{root}/{path}")

    _UNREACH = "could not read app files (SCM/Kudu unreachable) — pass --start-app-cmd explicitly"

    if inc == "nodejs":
        names = _ls()
        if unreachable[0]:
            return "", _UNREACH
        pkg = _read("package.json")
        if pkg:
            try:
                d = json.loads(pkg)
                if (d.get("scripts") or {}).get("start"):
                    return "npm start", "package.json start script"
                if d.get("main"):
                    return f"node {d['main']}", "package.json main"
            except Exception:  # noqa: BLE001
                pass
        for f in ("server.js", "app.js", "index.js"):
            if f in names:
                return f"node {f}", f"found {f}"
        return "", "no Node entrypoint found (package.json / server.js / app.js)"

    if inc == "python":
        names = _ls()
        if unreachable[0]:
            return "", _UNREACH
        if "manage.py" in names:
            return "", "Django (manage.py) — pass --start-app-cmd 'gunicorn <project>.wsgi' explicitly"
        reqs = (_read("requirements.txt") or "").lower()
        asgi = any(k in reqs for k in ("fastapi", "uvicorn", "starlette", "quart"))
        for stem in ("application", "app", "main", "server", "run", "index", "wsgi"):
            if f"{stem}.py" in names:
                if asgi:
                    return (f"gunicorn -k uvicorn.workers.UvicornWorker --bind=0.0.0.0:8000 {stem}:app",
                            f"ASGI ({stem}.py + uvicorn/fastapi in requirements)")
                return f"gunicorn --bind=0.0.0.0:8000 {stem}:app", f"WSGI ({stem}.py)"
        return "", "no Python entrypoint found (app.py / application.py / main.py)"

    return "", f"no discovery for runtime '{inc}'"


def deploy_one(app, creds, args):
    name, rg = app["name"], app["resource_group"]
    sub = app["subscription_id"]
    reason = deployable_reason(app)
    result = {"name": name, "rg": rg, "status": "", "detail": ""}
    if reason:
        result["status"] = "skipped"
        result["detail"] = reason
        return result

    # Resolve START_APP_CMD. Priority:
    #   1. an existing *non-wrapper* startup command (the app's real launch line)
    #   2. an explicit --start-app-cmd override
    #   3. the START_APP_CMD we captured on a prior deploy (idempotent re-run)
    # If the only startup command present is itself an installer wrapper (ours or a
    # foreign one) and we have no captured START_APP_CMD, we refuse rather than
    # nest a wrapper inside a wrapper.
    existing = (app.get("startup_command") or "").strip()
    app_settings = app.get("app_settings", {}) or {}
    prior_start = app_settings.get("START_APP_CMD")
    use_oryx = False
    start_cmd = None
    tried_discovery = None          # (cmd, note) once --discover-start-cmd has run
    if existing and not _looks_instrumented(existing):
        start_cmd = existing
    elif args.start_app_cmd:
        start_cmd = args.start_app_cmd
    elif prior_start:
        start_cmd = prior_start
    elif getattr(args, "discover_start_cmd", False) and not _looks_instrumented(existing):
        cmd, note = discover_start_cmd(app)
        if cmd:
            start_cmd = cmd
            log(f"    [{name}] discovered START_APP_CMD: '{cmd}'  ({note}) — review with --what-if")
        else:
            # Fall through rather than returning here. The needs-input builder below is the
            # only place that mentions --preserve-oryx (the escape hatch that needs neither a
            # command nor SCM) and a runtime-specific example, so returning early made the
            # MORE specific flag produce the LESS useful message.
            tried_discovery = (cmd, note)
    # Oryx-preserving fallback: no command, app relies on the platform's auto-detect, and
    # the runtime is one we trust Oryx to regenerate. The wrapper calls Oryx at boot
    # instead of needing a command. STRONGLY pair with --rollback-on-fail (warned below).
    if start_cmd is None and getattr(args, "preserve_oryx", False) \
            and not _looks_instrumented(existing) \
            and app.get("dt_include") in ORYX_PRESERVE_RUNTIMES:
        use_oryx = True
    if start_cmd is None and not use_oryx:
        result["status"] = "needs-input"
        if _looks_instrumented(existing):
            result["detail"] = ("already has an installer wrapper as its startup command but no "
                                 "captured START_APP_CMD (foreign instrumentation); pass "
                                 "--start-app-cmd with the real launch command to adopt it safely")
        else:
            # Run discovery read-only so the message can show the detected command —
            # unless --discover-start-cmd already tried, in which case reuse its result
            # rather than paying a second (likely blocked) SCM round trip.
            if tried_discovery is not None:
                suggestion, note = tried_discovery
            else:
                suggestion, note = discover_start_cmd(app)
            example = {"python": "gunicorn --bind=0.0.0.0:8000 app:app",
                       "nodejs": "npm start   (or: node server.js)",
                       "java": "java -jar app.jar", "dotnet": "dotnet app.dll"}.get(app.get("dt_include"), "")
            eg = f" (e.g. '{example}')" if example else ""
            po = (" Or --preserve-oryx --rollback-on-fail to let the platform's Oryx "
                  "auto-detect run (no command/SCM needed; auto-reverts if it can't)."
                  if app.get("dt_include") in ORYX_PRESERVE_RUNTIMES else "")
            if suggestion:
                result["detail"] = (f"no Startup Command (Oryx default). Detected likely: '{suggestion}' "
                                     f"({note}) — re-run with --discover-start-cmd to apply, or "
                                     f"--start-app-cmd to set it explicitly.{po}")
            elif "unreachable" in (note or "").lower():
                result["detail"] = (f"no Startup Command (Oryx default) and SCM/Kudu is IP-restricted, "
                                     f"so auto-detect can't read the files. Pass --start-app-cmd{eg}, "
                                     f"or run from an SCM-allowed host for --discover-start-cmd.{po}")
            else:
                # Don't re-suggest --discover-start-cmd to someone who just passed it
                # and was told it cannot help this app.
                alt = "" if tried_discovery is not None else " or --discover-start-cmd"
                result["detail"] = (f"no Startup Command (Oryx default){'; ' + note if note else ''}. "
                                     f"Pass --start-app-cmd{eg}{alt}.{po}")
        return result

    include = args.dt_include or app["dt_include"]
    flavor = args.dt_flavor

    # Dynatrace SERVICE entity name. Default is the Azure site name; override with
    # --service-name (supports {name}/{rg}/{sub} placeholders). Per gotcha §7 a name
    # distinct from the site name keeps the service entity separable from the
    # process group (which already derives its identity from the site name).
    if args.service_name:
        service_name = args.service_name.format(name=name, rg=rg, sub=app["subscription_id"])
    else:
        service_name = name

    # Custom ENVIRONMENT tags via DT_TAGS. Tags sourced from the DT_TAGS env var
    # surface in Dynatrace as [Environment]<key>:<value> (OneAgent attribute
    # enrichment). We always stamp the real Azure site name as a reliable identity
    # tag — this does NOT depend on OTel-awareness and attaches to the process group,
    # which is the App Service's identity on the PaaS (application-only) path.
    #   DT_TAGS="azure.app_service_name=<site> managed-by=dt-fleet env=<tag> ..."
    tag_list = [
        f"azure.app_service_name={name}",
        "managed-by=dt-fleet",
        f"env={args.env_tag}",
    ]
    for t in (args.set_host_tag or []):
        tag_list.append(t.format(name=name, rg=rg, sub=app["subscription_id"]))
    dt_tags = " ".join(tag_list)
    vlog(f"[{name}] DT_TAGS = {dt_tags}")

    # Settings as a dict (ARM REST PUT needs a dict; az needs K=V strings).
    # Under --preserve-oryx start_cmd may be None (the wrapper regenerates it via Oryx);
    # START_APP_CMD is then written empty and used only as a fallback inside the wrapper.
    settings_dict = {
        "DT_ENDPOINT": creds["env_url"],
        "DT_API_TOKEN": creds["paas_token"],
        "DT_INCLUDE": include,
        "DT_FLAVOR": flavor,
        "START_APP_CMD": start_cmd or "",
        # push agent logs to the App Service log stream (container FS is ephemeral)
        "DT_LOGSTREAM": "stdout",
        "DT_LOGLEVELCON": "INFO",
        # naming: distinguish the service entity from the process group
        "OTEL_SERVICE_NAME": service_name,
        "DT_TAGS": dt_tags,
    }
    if args.otel_resource_attributes:
        settings_dict["OTEL_RESOURCE_ATTRIBUTES"] = args.otel_resource_attributes
    if args.host_name:
        settings_dict["DT_LOCALTOVIRTUALHOSTNAME"] = \
            args.host_name.format(name=name, rg=rg, sub=app["subscription_id"])

    # --leave-startup-command: the wrapper is only the one-boot installer; it must land the
    # agent on /home (so force the resilient install path), then deploy_one reverts the
    # startup command and injects via an LD_PRELOAD app setting instead.
    leave_startup = getattr(args, "leave_startup_command", False)

    # Wrapper selection:
    #   --preserve-oryx -> regenerate the platform's own launch via Oryx at boot
    #   --resilient     -> persist agent to /home + fail-open, exec START_APP_CMD
    #   default         -> install to /opt (ephemeral) + fail-loud, exec START_APP_CMD
    if use_oryx:
        wrapper = STARTUP_WRAPPER_ORYX
        settings_dict["WEBSITES_ENABLE_APP_SERVICE_STORAGE"] = "true"
    elif args.resilient or leave_startup:
        wrapper = STARTUP_WRAPPER_RESILIENT
        settings_dict["WEBSITES_ENABLE_APP_SERVICE_STORAGE"] = "true"
    else:
        wrapper = STARTUP_WRAPPER

    if use_oryx and not getattr(args, "rollback_on_fail", False):
        log(f"    [{name}] NOTE: --preserve-oryx without --rollback-on-fail — if Oryx can't "
            f"regenerate the launch (e.g. unusual build), the app may not start. Add "
            f"--rollback-on-fail (+ --verify) to auto-revert.", err=True)

    if args.what_if:
        result["status"] = "would-deploy"
        if leave_startup:
            tgt = "(Oryx auto-detect)" if use_oryx else f"'{start_cmd}'"
            result["detail"] = (f"leave-startup: install agent to /home, then KEEP startup {tgt} "
                                f"+ inject via LD_PRELOAD app setting  include={include}"
                                + (" via-REST" if USE_REST else ""))
            return result
        extra = ("".join([" preserve-oryx(auto-detect,/home,fail-open)" if use_oryx else
                          (" resilient(/home,fail-open)" if args.resilient else ""),
                          " via-REST" if USE_REST else ""]))
        cmd_desc = "(Oryx auto-detect at boot)" if use_oryx else f"START_APP_CMD='{start_cmd}'"
        result["detail"] = f"{cmd_desc} include={include}{extra}"
        return result

    # Stash the ORIGINAL startup command so uninstall can restore it. Idempotency:
    #   - if we already captured it on a prior deploy, preserve that value (never
    #     overwrite it with the wrapper on a re-run);
    #   - else, if the current startup command is a real (non-wrapper) command, save it;
    #   - else save empty (don't stash a wrapper as the "original").
    if "DT_FLEET_ORIG_STARTUP" in app_settings:
        orig_val = app_settings["DT_FLEET_ORIG_STARTUP"]
        vlog(f"[{name}] preserving existing DT_FLEET_ORIG_STARTUP='{orig_val}'")
    elif existing and not _looks_instrumented(existing):
        orig_val = existing
    else:
        orig_val = ""
    settings_dict["DT_FLEET_ORIG_STARTUP"] = orig_val

    vlog(f"[{name}] START_APP_CMD = {start_cmd}")
    vlog(f"[{name}] settings = {[redact(f'{k}={v}') for k, v in settings_dict.items()]}")
    vlog(f"[{name}] startup wrapper = {wrapper}")

    writer = "ARM REST" if USE_REST else "az"
    wlabel = ("Oryx-preserving wrapper (/home, auto-detect, fail-open)" if use_oryx else
              ("resilient wrapper (/home, fail-open)" if args.resilient else "installer wrapper"))
    try:
        log(f"    [{name}] 1/4 writing {len(settings_dict)} app settings (DT_*, START_APP_CMD) [{writer}]...")
        if USE_REST:
            arm_set_appsettings(app, settings_dict)
        else:
            run_az(["webapp", "config", "appsettings", "set", "--ids", app["id"],
                    "--settings", *[f"{k}={v}" for k, v in settings_dict.items()], "-o", "none"])
        log(f"    [{name}] 2/4 swapping startup command -> OneAgent {wlabel}...")
        if USE_REST:
            arm_set_startup(app, wrapper)
        else:
            run_az(["webapp", "config", "set", "--ids", app["id"],
                    "--startup-file", wrapper, "-o", "none"])
        # restart twice: once to install, once to instrument
        log(f"    [{name}] 3/4 restart #1 (triggers agent download + install)...")
        if USE_REST:
            arm_restart(app)
        else:
            run_az(["webapp", "restart", "--ids", app["id"], "-o", "none"])
        log(f"    [{name}] waiting {args.restart_wait}s for the agent to install before restart #2...")
        if getattr(args, "parallel", 1) > 1:
            time.sleep(args.restart_wait)   # no heartbeat under --parallel (avoids interleaved spam)
        else:
            sleep_with_heartbeat(args.restart_wait, f"[{name}] install wait")
        log(f"    [{name}] 4/4 restart #2 (instrument)...")
        if USE_REST:
            arm_restart(app)
        else:
            run_az(["webapp", "restart", "--ids", app["id"], "-o", "none"])

        if leave_startup:
            # The agent is now installed on /home via the wrapper. Confirm it landed, then
            # drop the wrapper: restore the app's ORIGINAL startup command and inject the
            # agent via an LD_PRELOAD app setting instead. Steady state = untouched command.
            orig_cmd = "" if use_oryx else (start_cmd or "")
            log(f"    [{name}] 5/6 confirming agent on /home, then restoring startup "
                f"command {'(Oryx auto-detect)' if not orig_cmd else repr(orig_cmd)}...")
            present = wait_agent_on_home(app, timeout=getattr(args, "restart_wait", 45) + 150)
            if present is False:
                raise RuntimeError("agent did not appear on /home within the wait — not "
                                   "dropping the install wrapper (re-run to retry)")
            if USE_REST:
                arm_set_startup(app, orig_cmd)
                arm_set_appsettings(app, {"LD_PRELOAD": PRELOAD_LIB_HOME, "DT_FLEET_PRELOAD": "1"})
            else:
                run_az(["webapp", "config", "set", "--ids", app["id"],
                        "--startup-file", orig_cmd, "-o", "none"])
                run_az(["webapp", "config", "appsettings", "set", "--ids", app["id"], "--settings",
                        f"LD_PRELOAD={PRELOAD_LIB_HOME}", "DT_FLEET_PRELOAD=1", "-o", "none"])
            log(f"    [{name}] 6/6 restart (run app under original command + LD_PRELOAD)...")
            arm_restart(app) if USE_REST else run_az(["webapp", "restart", "--ids", app["id"], "-o", "none"])
            result["status"] = "deployed"
            result["detail"] = (f"include={include} LD_PRELOAD app-setting; startup command "
                                + ("left as Oryx auto-detect" if not orig_cmd else f"restored to '{orig_cmd}'"))
        else:
            result["status"] = "deployed"
            result["detail"] = (f"include={include} startup=Oryx-auto-detect" if use_oryx
                                else f"include={include} START_APP_CMD='{start_cmd}'")
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


def agent_version_on_home(app):
    """Installed agent version from the PaaS install tree
    (/home/dynatrace/dynatrace/oneagent/agent/bin/<version>/). "" when unreadable."""
    raw = kudu_get(app, "dynatrace/dynatrace/oneagent/agent/bin/")
    if not raw:
        return ""
    try:
        vers = [x.get("name", "") for x in json.loads(raw)
                if re.match(r"^\d+\.\d+\.\d+\.\d{8}-\d{6}$", x.get("name", ""))]
        return sorted(vers)[-1] if vers else ""
    except Exception:  # noqa: BLE001
        return ""


def wait_agent_refreshed(app, timeout=240):
    """Wait for a refresh boot to actually replace the agent: first the existing .so must
    DISAPPEAR (the refresh wrapper's `rm -rf`), then the new one must APPEAR. Waiting only
    for "present" is wrong — the OLD agent is still on /home right after the restart is
    issued, so it returns instantly and the refresh gets cut short.
    True = refreshed, False = timed out, None = cannot observe (SCM blocked)."""
    if _agent_on_home(app) is None:
        log(f"    [{app['name']}] (SCM unreadable — waiting {timeout}s blind for the refresh)",
            err=True)
        time.sleep(timeout)
        return None
    half, waited = max(30, timeout // 3), 0
    gone = False
    while waited < half:                       # phase 1: old agent removed
        if _agent_on_home(app) is False:
            gone = True
            break
        time.sleep(10); waited += 10
    if not gone:
        vlog(f"[{app['name']}] refresh: never observed the old agent being removed")
    while waited < timeout:                    # phase 2: new agent installed
        if _agent_on_home(app) is True:
            return True
        time.sleep(10); waited += 10
    return False


def update_one(app, creds, args):
    """Refresh a PINNED /home agent on the code path. --resilient / --preserve-oryx /
    --leave-startup-command skip the download when an agent already exists, so the version
    never moves. This boots once under a refresh wrapper that deletes and re-installs the
    current agent, then restores the app's steady state."""
    name, rg = app["name"], app["resource_group"]
    result = {"name": name, "rg": rg, "status": "", "detail": ""}
    settings = app.get("app_settings", {}) or {}
    existing = (app.get("startup_command") or "").strip()
    preload_mode = bool(settings.get("DT_FLEET_PRELOAD"))
    if not (settings.get("DT_ENDPOINT") or preload_mode or _looks_instrumented(existing)):
        result["status"] = "skipped"
        result["detail"] = "not instrumented by this tool (nothing to update)"
        return result
    if args.what_if:
        result["status"] = "would-update"
        result["detail"] = ("refresh /home agent (delete + reinstall current), then restore "
                            + ("original startup command + LD_PRELOAD" if preload_mode
                               else "the installer wrapper"))
        return result
    # steady state to restore after the refresh boot
    orig_cmd = settings.get("DT_FLEET_ORIG_STARTUP", "") if preload_mode else existing
    before = agent_version_on_home(app)
    try:
        if preload_mode:
            # drop LD_PRELOAD first: it points at the .so we are about to delete, which
            # would otherwise spam "cannot be preloaded" on every spawn during the refresh.
            arm_delete_appsettings(app, ["LD_PRELOAD"])
        log(f"    [{name}] 1/4 refresh wrapper (delete + reinstall current agent)...")
        arm_set_startup(app, STARTUP_WRAPPER_REFRESH)
        log(f"    [{name}] 2/4 restart (downloads the current agent)...")
        arm_restart(app)
        present = wait_agent_refreshed(app, timeout=getattr(args, "restart_wait", 45) + 195)
        if present is False:
            raise RuntimeError("refreshed agent did not appear on /home — steady state NOT "
                               "restored yet; re-run update")
        log(f"    [{name}] 3/4 restoring steady state...")
        if preload_mode:
            arm_set_startup(app, orig_cmd)
            arm_set_appsettings(app, {"LD_PRELOAD": PRELOAD_LIB_HOME, "DT_FLEET_PRELOAD": "1"})
        else:
            arm_set_startup(app, STARTUP_WRAPPER_RESILIENT)
        log(f"    [{name}] 4/4 restart (run under the refreshed agent)...")
        arm_restart(app)
        after = agent_version_on_home(app)
        mode = "startup command preserved" if preload_mode else "resilient wrapper"
        if before and after and before != after:
            result["status"] = "updated"
            result["detail"] = f"agent {before} -> {after}; {mode}"
        elif before and after:
            result["status"] = "already-current"
            result["detail"] = f"agent already at {after} (re-installed, no version change); {mode}"
        else:
            result["status"] = "updated-unverified"
            result["detail"] = ("refresh ran but the agent version could not be read "
                                f"(SCM/Kudu blocked?) — verify with `verify`; {mode}")
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


def uninstall_one(app, args):
    name, rg = app["name"], app["resource_group"]
    result = {"name": name, "rg": rg, "status": "", "detail": ""}
    settings = app.get("app_settings", {})
    orig = settings.get("DT_FLEET_ORIG_STARTUP", "")
    if args.what_if:
        result["status"] = "would-uninstall"
        result["detail"] = f"restore startup='{orig}'"
        return result
    keys = ["DT_ENDPOINT", "DT_API_TOKEN", "DT_INCLUDE", "DT_FLAVOR",
            "START_APP_CMD", "DT_LOGSTREAM", "DT_LOGLEVELCON", "OTEL_SERVICE_NAME",
            "OTEL_RESOURCE_ATTRIBUTES", "DT_LOCALTOVIRTUALHOSTNAME",
            "DT_TAGS", "DT_FLEET_ORIG_STARTUP", "DT_FLEET_PRELOAD"]
    # --leave-startup-command mode injects via an LD_PRELOAD app setting; remove it too
    # (only if it's ours — never clobber a foreign LD_PRELOAD).
    if settings.get("LD_PRELOAD") == PRELOAD_LIB_HOME or settings.get("DT_FLEET_PRELOAD"):
        keys.append("LD_PRELOAD")
    try:
        log(f"    [{name}] 1/3 restoring original startup command ('{orig or '(empty)'}')...")
        if USE_REST:
            arm_set_startup(app, orig)
        else:
            run_az(["webapp", "config", "set", "--ids", app["id"],
                    "--startup-file", orig, "-o", "none"])
        log(f"    [{name}] 2/3 removing {len(keys)} DT_* app settings...")
        if USE_REST:
            arm_delete_appsettings(app, keys)
        else:
            run_az(["webapp", "config", "appsettings", "delete", "--ids", app["id"],
                    "--setting-names", *keys, "-o", "none"], check=False)
        if getattr(args, "purge_agent", False):
            purge_agent_home(app)
        log(f"    [{name}] 3/3 restarting...")
        if USE_REST:
            arm_restart(app)
        else:
            run_az(["webapp", "restart", "--ids", app["id"], "-o", "none"])
        result["status"] = "uninstalled"
        result["detail"] = f"restored startup='{orig}'"
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


# ----------------------------------------------------------------------------- verify

def _fetch_hosts(app):
    """Resolve the app's real SCM host AND public host from ARM (handles non-default
    domains / regional SCM names), caching both on the record."""
    if "_scm_host" in app:
        return
    scm = pub = None
    site = arm_resource("GET", app["id"], subscription=app.get("subscription_id"))
    if isinstance(site, dict):
        props = site.get("properties", {}) or {}
        names = props.get("enabledHostNames") or props.get("hostNames") or []
        scm = next((h for h in names if ".scm." in h), None)
        pub = props.get("defaultHostName") or next((h for h in names if ".scm." not in h), None)
    app["_scm_host"] = scm or f"{app['name']}.scm.azurewebsites.net"
    app["_app_host"] = pub or f"{app['name']}.azurewebsites.net"


def scm_host(app):
    _fetch_hosts(app)
    return app["_scm_host"]


def app_host(app):
    _fetch_hosts(app)
    return app["_app_host"]


def app_http_ok(app, tries=3, delay=10):
    """Best-effort health probe of the app's public URL. Returns True if the app is
    serving HTTP (any status < 500 — the app itself answered), False if it is down
    (platform 5xx 'Application Error' / container not up / connection fails). Used by
    --rollback-on-fail to tell 'our startup change broke the app' from a benign
    agent-not-yet-visible verdict. Retries to ride out cold starts."""
    host = app_host(app)
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(f"https://{host}/", method="GET",
                                         headers={"User-Agent": "dt-fleet-health"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status < 500          # app answered
        except urllib.error.HTTPError as e:
            last = e.code
            if e.code < 500:
                return True                    # app answered (401/403/404/...)
        except Exception as e:                 # noqa: BLE001 — timeout / conn refused / DNS
            last = repr(e)
        if i < tries - 1:
            time.sleep(delay)
    vlog(f"[{app['name']}] health probe: app appears DOWN (last={last})")
    return False


def kudu_command(app, command, cwd="/home"):
    """Run a shell command in the app container via the Kudu command API (ARM bearer)."""
    url = f"https://{scm_host(app)}/api/command"
    body = json.dumps({"command": command, "dir": cwd}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {arm_token(app.get('subscription_id'))}",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        return {"Error": str(e)}


def purge_agent_home(app):
    """Delete /home/dynatrace so an uninstall actually reclaims the agent files. Needs
    SCM/Kudu; when that is blocked we say so rather than pretend it worked."""
    name = app["name"]
    if _agent_on_home(app) is None:
        log(f"    [{name}] purge: SCM/Kudu unreachable — agent files REMAIN under "
            f"/home/dynatrace (delete them from the portal/SSH if required)", err=True)
        return False
    # Stop the app first. Files under /home/dynatrace are held open by the running app
    # (LD_PRELOAD keeps the .so mapped), so `rm -rf` fails PART WAY THROUGH and can leave
    # /home/dynatrace/oneagent/active as a DIRECTORY instead of a symlink. The bootstrapper
    # then refuses every future deployment with "OneAgent `active` is not a symlink".
    # Observed 2026-12-07. Stopping the app releases the handles and makes the purge atomic.
    stopped = False
    try:
        if _arm_call("POST", f"{ARM}{app['id']}/stop?api-version={ARM_API}",
                     subscription=app.get("subscription_id")) is not None:
            stopped = True
            log(f"    [{name}] purge: app stopped (releases the mapped agent .so)")
            time.sleep(10)
    except Exception as e:  # noqa: BLE001
        vlog(f"[{name}] purge: stop failed ({type(e).__name__}); purging anyway")

    res = kudu_command(app, "rm -rf /home/dynatrace && echo PURGED")
    ok = "PURGED" in str(res.get("Output", ""))
    if not ok:
        # Partial delete is worse than none: make sure a stale 'active' cannot poison
        # future deploys, even if some version dirs survive.
        kudu_command(app, "rm -rf /home/dynatrace/oneagent/active && echo CLEANED")
    log(f"    [{name}] purge /home/dynatrace: {'done' if ok else 'PARTIAL: ' + str(res)[:90]}",
        err=not ok)
    if not ok:
        log(f"    [{name}] purge: removed the 'active' symlink/dir so a later deploy is "
            f"not blocked by corrupt state", err=True)
    if stopped:
        arm_ensure_running(app)
        log(f"    [{name}] purge: app started again")
    return ok


def _agent_on_home(app):
    """True if the PaaS agent .so is present on /home (resilient install finished), False
    if not, None if the mount is unreadable (SCM IP-restricted). Light dir-listing check."""
    raw = kudu_get(app, "dynatrace/dynatrace/oneagent/agent/lib64/")
    if raw is None:
        return False if kudu_get(app, "") is not None else None
    try:
        return any(x.get("name") == "liboneagentproc.so" for x in json.loads(raw))
    except Exception:  # noqa: BLE001
        return False


def wait_agent_on_home(app, timeout=180):
    """Block until the agent .so is on /home (so --leave-startup-command can safely drop
    the install wrapper). Polls when SCM is reachable; otherwise waits blind and warns.
    Returns True (present) / False (timed out) / None (couldn't check)."""
    first = _agent_on_home(app)
    if first is None:
        log(f"    [{app['name']}] (SCM unreadable — can't confirm agent on /home; waiting "
            f"{timeout}s blind before dropping the install wrapper)", err=True)
        time.sleep(timeout)
        return None
    waited = 0
    while waited < timeout:
        if _agent_on_home(app) is True:
            return True
        step = min(15, timeout - waited)
        time.sleep(step)
        waited += step
    return False


def drive_traffic(app, n=5):
    """Hit the app's public URL a few times so the OneAgent has requests to trace
    (any status counts — a request is a traced request)."""
    host = app_host(app)
    for _ in range(n):
        try:
            with urllib.request.urlopen(f"https://{host}/", timeout=8) as r:
                r.read(1)
        except Exception:  # noqa: BLE001
            pass


def kudu_get(app, vfs_path):
    """GET a Kudu/SCM VFS path using the ARM bearer token (no basic auth needed)."""
    url = f"https://{scm_host(app)}/api/vfs/{vfs_path}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {arm_token(app.get('subscription_id'))}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        app["_scm_error"] = str(e)
        if VERBOSE:
            vlog(f"kudu GET {vfs_path} ({url.split('/api/')[0]}) failed: {redact(str(e))}")
        return None


# ---- Dynatrace-side confirmation (does the entity actually report?) ----------
# Needs a Dynatrace READ credential. Two options, preferred first:
#   1. creds.dtApiToken  — classic API token with `entities.read`  -> /api/v2/entities
#   2. dtctl             — a configured context for the tenant (user OAuth)  -> DQL
# Without either, the DT-side check is skipped (the Azure-side log check still runs).

_DT_TAG = "[Environment]azure.app_service_name:{name}"


def _dt_check_api(creds, name):
    """Query /api/v2/entities for the app's process group by our tag."""
    sel = (f'type("PROCESS_GROUP_INSTANCE"),'
           f'tag("azure.app_service_name:{name}")')
    url = (f"{creds['env_url']}/api/v2/entities?entitySelector={urllib.parse.quote(sel)}"
           f"&from=now-24h&pageSize=20&fields=tags")
    req = urllib.request.Request(url, headers={"Authorization": f"Api-Token {creds['api_token']}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
        ents = d.get("entities", [])
        if ents:
            return "present", f"{ents[0].get('displayName')} ({ents[0].get('entityId')})"
        return "absent", "no matching process group in Dynatrace (last 24h)"
    except urllib.error.HTTPError as e:
        return "skipped", f"entities API HTTP {e.code} — token needs the 'entities.read' scope"
    except Exception as e:  # noqa: BLE001
        return "skipped", f"entities API error: {redact(str(e))}"


def _dtctl_bin():
    return shutil.which("dtctl") or next(
        (p for p in [os.path.expanduser("~/.local/bin/dtctl"), "/usr/local/bin/dtctl"]
         if os.path.exists(p)), None)


def _dtctl_context(dtctl, tenant):
    try:
        out = subprocess.run([dtctl, "config", "get-contexts", "-o", "json", "--plain"],
                             capture_output=True, text=True, timeout=30)
        data = json.loads(out.stdout or "null")
        ctxs = data.get("result", data) if isinstance(data, dict) else data
        for c in ctxs or []:
            if tenant and tenant.lower() in (str(c.get("Environment", "")) + str(c.get("Name", ""))).lower():
                return c.get("Name")
    except Exception:  # noqa: BLE001
        pass
    return None


def _dt_check_dtctl(tenant, name):
    dtctl = _dtctl_bin()
    if not dtctl:
        return None
    ctx = _dtctl_context(dtctl, tenant)
    if not ctx:
        return None
    dql = (f'fetch dt.entity.process_group_instance, from:now()-24h | fieldsAdd tags '
           f'| filter in("{_DT_TAG.format(name=name)}", tags) '
           f'| fields name=entity.name, id | limit 5')
    try:
        out = subprocess.run([dtctl, "query", dql, "--context", ctx, "-o", "json", "--plain"],
                             capture_output=True, text=True, timeout=90)
        recs = (json.loads(out.stdout or "{}") or {}).get("records", [])
        if recs:
            return "present", f"{recs[0].get('name')} ({recs[0].get('id')}) via dtctl/{ctx}"
        return "absent", f"no matching process group in Dynatrace (dtctl/{ctx}, last 24h)"
    except Exception as e:  # noqa: BLE001
        return "skipped", f"dtctl query error: {redact(str(e))}"


def dt_entity_check(app, creds):
    """(state, detail) with state in {present, absent, skipped}."""
    if not creds:
        return "skipped", "no creds for Dynatrace-side check"
    name = app["name"]
    if creds.get("api_token"):
        return _dt_check_api(creds, name)
    res = _dt_check_dtctl(creds.get("tenant"), name)
    if res is not None:
        return res
    return ("skipped", "no Dynatrace read path (add creds.dtApiToken with 'entities.read', "
                       "or configure dtctl for this tenant)")


def dt_confirm(app, creds, timeout=180, traffic=True, interval=20):
    """Poll Dynatrace for the app's process group, generating traffic between
    checks, until it appears or `timeout` elapses. Entities take a few minutes to
    materialize and need traffic — so this actively drives the test."""
    state, detail = dt_entity_check(app, creds)
    if state in ("present", "skipped") or timeout <= 0:
        return state, detail
    deadline = time.time() + timeout
    checks = 1
    while time.time() < deadline:
        if traffic:
            drive_traffic(app, 5)
        time.sleep(max(1, min(interval, deadline - time.time())))
        checks += 1
        state, detail = dt_entity_check(app, creds)
        if state == "present":
            return state, f"{detail} (after {checks} checks{' + traffic' if traffic else ''})"
    return state, (f"{detail} — still absent after {checks} checks over {timeout}s"
                   + (" + traffic" if traffic else ""))


def _verify_azure(app):
    """Azure-side verdict from the container docker log (via Kudu). Returns
    (verdict, detail, instrumented_bool_or_None). instrumented is None when the
    log is unreachable (inconclusive), True/False otherwise."""
    listing = kudu_get(app, "LogFiles/")
    if listing is None:
        err = (app.get("_scm_error") or "").lower()
        host = app.get("_scm_host", f"{app['name']}.scm.azurewebsites.net")
        if "name or service not known" in err or "name resolution" in err or "nodename nor" in err:
            why = (f"SCM host {host} does not resolve from here — the app's SCM/public access is "
                   "network-restricted (private endpoint / public access disabled) or DNS is "
                   "overridden. Verify from inside the VNet, or rely on the Dynatrace-side check.")
        elif "403" in err or "forbidden" in err:
            why = (f"SCM {host} returned 403 (IP allowlist on the scm site). Run from an allowed "
                   "host, or add your IP: az webapp config access-restriction add -g <rg> "
                   f"-n {app['name']} --scm-site true --rule-name verify --priority 200 "
                   "--ip-address <your-ip>/32 --action Allow. Or rely on the Dynatrace check.")
        elif "timed out" in err or "timeout" in err:
            why = f"SCM {host} timed out (network path blocked)."
        else:
            why = f"could not read container logs via SCM ({host}); run -v for the exact error."
        return ("unreachable", why, None)
    try:
        files = [f.get("name", "") for f in json.loads(listing) if isinstance(f, dict)]
    except Exception:  # noqa: BLE001
        files = []
    docker = sorted(f for f in files if f.endswith("default_docker.log"))
    if not docker:
        return ("no-log", "no *_default_docker.log yet (enable App Service logging, or no recent boot)", None)
    chunks = [c for c in (kudu_get(app, f"LogFiles/{fn}") for fn in docker[-3:]) if c]
    t = "\n".join(chunks).lower()
    if not t:
        return ("unreachable", "container log fetched empty", None)

    # Both wrappers signal fail-open, with different wording:
    #   resilient:      "[dt-fleet] WARNING: OneAgent unavailable; starting WITHOUT ..."
    #   preserve-oryx:  "[dt-fleet] OneAgent unavailable; fail-open"
    # Match the common substring so neither case is missed.
    fail_open = "oneagent unavailable" in t
    boot = ("[dt-fleet] oneagent:" in t) or ("liboneagentproc" in t) or ("unpacking to" in t)
    connected = ("/communication" in t and "dynatrace.com" in t) or "connected to https://" in t
    inactivated = ("agent inactivated" in t) or ("active state to off" in t)
    launched = any(s in t for s in ("listening on", "server running", "application startup complete",
                                    "started server process", "booting worker", "serving"))

    if not (connected or boot) and fail_open:
        return ("FAIL-OPEN — NOT instrumented",
                "wrapper could not obtain the agent; app started WITHOUT it. "
                "Check DT_API_TOKEN scope + DT_ENDPOINT for this tenant, and egress to it.", False)
    if inactivated:
        return ("injected but AGENT INACTIVATED",
                "agent loaded but the tenant disabled this process group "
                "(monitored technologies / PG rule — see gotchas section 6)", True)
    if connected:
        return ("INSTRUMENTED (connected)",
                "agent loaded + connected to Dynatrace"
                + ("; app launched" if launched else "") + ("; install confirmed" if boot else ""), True)
    if boot:
        return ("injected, connection unconfirmed",
                "agent loaded; no 'Connected to ...' line yet (cold-starting, or egress blocked)", True)
    return ("no agent markers",
            "no OneAgent lines in recent logs (cold-starting? logging off? not instrumented?)", False)


def verify_one(app, creds=None, dt_timeout=0, traffic=True):
    """Confirm the OneAgent actually loaded — distinct from 'deploy succeeded'.
    Checks the Azure container log AND (independently) whether the entity reports
    in Dynatrace. With dt_timeout > 0 it actively drives traffic and polls Dynatrace
    until the entity materializes (so SCM lockdown doesn't block confirmation)."""
    az_verdict, az_detail, az_ok = _verify_azure(app)
    res = {"name": app["name"], "rg": app["resource_group"],
           "verdict": az_verdict, "detail": az_detail}

    dt_state = None
    if creds:
        dt_state, dt_detail = dt_confirm(app, creds, timeout=dt_timeout, traffic=traffic)
        res["dt_state"] = dt_state
        res["detail"] += f"  |  Dynatrace: {dt_state} — {dt_detail}"
        # Interpret "absent" using the Azure-side evidence:
        if dt_state == "absent":
            if az_ok:
                res["detail"] += (" (NB: the container log shows the agent loaded + connected, "
                                  "so this is materialization lag / an idle app — give it more "
                                  "time + traffic, or raise --dt-timeout)")
            elif az_ok is False:
                res["detail"] += (" (and the container log shows NO/failed agent — likely fail-open: "
                                  "check DT_API_TOKEN scope + DT_ENDPOINT for this tenant, and egress)")
            else:  # az unreachable
                res["detail"] += (" (container log unreachable, so this is the only signal — if it "
                                  "stays absent, suspect fail-open: token/endpoint/egress)")

    # Dynatrace "present" is authoritative — the process group IS reporting.
    if dt_state == "present":
        res["verdict"] = "CONFIRMED (Azure + Dynatrace)" if az_ok else "CONFIRMED (Dynatrace)"
    return res


# ----------------------------------------------------------------------------- ntfy

def notify(topic, title, message, tags="information_source"):
    if not topic:
        return
    try:
        subprocess.run(
            ["curl", "-s", "-m", "15",
             "-H", f"Title: {title}", "-H", f"Tags: {tags}",
             "-d", message, f"https://ntfy.sh/{topic}"],
            capture_output=True, timeout=20,
        )
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", nargs="?", default="assess",
                   choices=["assess", "deploy", "uninstall", "verify", "update"],
                   help="assess (dry run, default) | deploy | uninstall | verify (confirm injection from container logs)")
    # scope
    p.add_argument("--subscription", "--subscription-filter", dest="subscription",
                   action="append", metavar="GUID|NAME",
                   help="subscription GUID, or name — substring, or glob with */?/[ (repeatable). "
                        "A GUID not visible to enumeration is trusted. (--subscription-filter is an alias.)")
    p.add_argument("--all-subscriptions", action="store_true", help="every enabled subscription (cross-tenant via az)")
    p.add_argument("--resource-group", help="limit to a resource group")
    p.add_argument("--app-service-name", "--name-filter", dest="app_service_name",
                   action="append", metavar="NAME",
                   help="app service name — substring, or glob with */?/[ (repeatable). (--name-filter is an alias.)")
    # output
    p.add_argument("--output-file", help="write report to file (.txt/.md/.csv/.json by extension)")
    p.add_argument("--format", choices=["txt", "md", "csv", "json"], help="override output format")
    p.add_argument("--detailed", action="store_true", help="fetch startup command + DT state per app (slower)")
    p.add_argument("--deployable-only", action="store_true", help="limit to deployable apps: Linux code/core (built-in image) with a OneAgent-supported runtime (excludes Windows, containers, Function Apps)")
    p.add_argument("--use-arm", action="store_true", help="inventory via ARM instead of Resource Graph (immediate; avoids Graph indexing lag)")
    p.add_argument("-v", "--verbose", action="store_true", help="echo every az call with timing + applied values (tokens redacted)")
    p.add_argument("--rest", action="store_true", help="use ARM REST instead of the az CLI (~30x faster when az is slow)")
    p.add_argument("--no-token-cache", action="store_true", help="do not read/write the ARM bearer token disk cache (mint fresh each run)")
    p.add_argument("--auth", choices=["auto", "az", "managed-identity", "service-principal"],
                   default="auto",
                   help="token source: auto (SP/MI env/metadata, else az login), or force one. "
                        "Use 'az' for cross-tenant delegated access; 'managed-identity' on Azure compute.")
    # deploy knobs
    p.add_argument("--creds", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "creds.json"))
    p.add_argument("--dt-include", help="override DT_INCLUDE (else inferred per runtime)")
    p.add_argument("--dt-flavor", default="default", help="DT_FLAVOR (default=glibc, musl for Alpine)")
    p.add_argument("--start-app-cmd", help="explicit START_APP_CMD for apps with no existing startup command")
    p.add_argument("--discover-start-cmd", action="store_true",
                   help="for apps with no startup command (Oryx implicit default), auto-detect the launch "
                        "command from the app's files via Kudu (package.json / Python entrypoint). "
                        "Best-effort — review with --what-if first (a wrong command would crash the app).")
    p.add_argument("--preserve-oryx", action="store_true",
                   help="Node/Python apps with no startup command: inject the agent, then let the "
                        "platform's own Oryx auto-detect regenerate & run the app at boot — no launch "
                        "command or SCM/Kudu access needed. Persists agent to /home, fail-open. Handles "
                        "compressed Oryx builds. STRONGLY recommend pairing with --rollback-on-fail.")
    p.add_argument("--rollback-on-fail", action="store_true",
                   help="deploy --verify: if an app is NOT serving HTTP after the verify window "
                        "(our startup change broke it), automatically uninstall to restore its prior "
                        "state — so a deploy can never leave an app crash-looping. Use with --preserve-oryx.")
    p.add_argument("--leave-startup-command", action="store_true",
                   help="instrument WITHOUT owning the Startup Command: install the agent to /home (one "
                        "install boot), then restore the app's ORIGINAL startup command and inject via an "
                        "LD_PRELOAD app setting instead of a wrapper. Steady state = your exact command + "
                        "LD_PRELOAD + agent on /home. Implies /home persistence.")
    p.add_argument("--purge-agent", action="store_true",
                   help="uninstall: also delete /home/dynatrace (the staged agent files). "
                        "Needs SCM/Kudu; warns if unreachable.")
    p.add_argument("--env-tag", default="demo", help="value for DT_TAGS env=")
    p.add_argument("--service-name", help="OTEL_SERVICE_NAME for the Dynatrace service entity; supports {name}/{rg}/{sub} placeholders (default: the app's site name)")
    p.add_argument("--otel-resource-attributes", help="OTEL_RESOURCE_ATTRIBUTES, e.g. 'service.namespace=retail,deployment.environment=prod'")
    p.add_argument("--host-name", help="DT_LOCALTOVIRTUALHOSTNAME for the host entity; supports {name}/{rg}/{sub} placeholders")
    p.add_argument("--set-host-tag", action="append", metavar="KEY=VALUE",
                   help="extra DT_TAGS entry shown as [Environment]KEY:VALUE; supports {name}/{rg}/{sub} placeholders (repeatable). "
                        "azure.app_service_name=<site> is always added.")
    p.add_argument("--restart-wait", type=int, default=45, help="seconds between the two restarts")
    p.add_argument("--parallel", type=int, default=1, metavar="N",
                   help="deploy/uninstall N apps concurrently (default 1 = sequential). Overlaps the "
                        "per-app restart-wait; ~sequential-time/N. Keep low on the az path (subprocess "
                        "contention); --rest handles more. ARM 429 throttling is retried automatically.")
    p.add_argument("--resilient", action="store_true", help="persist agent to /home (survives restarts, no re-download) and launch fail-open (app still starts if OneAgent is unavailable)")
    p.add_argument("--what-if", action="store_true", help="deploy/uninstall: show actions without applying")
    p.add_argument("--force", action="store_true", help="deploy: re-apply to apps already instrumented (default skips them)")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt for mutating modes")
    p.add_argument("--state-file", help="JSONL checkpoint for resumable rollouts: completed apps are recorded and skipped on re-run (errors/unknowns are retried)")
    p.add_argument("--verify", action="store_true", help="deploy: after deploying, confirm injection (container log + Dynatrace entity) inline")
    p.add_argument("--no-dt-check", action="store_true", help="verify: skip the Dynatrace-side entity check (container log only)")
    p.add_argument("--verify-wait", type=int, default=60, help="deploy --verify: seconds to wait before verifying (cold start + agent connect)")
    p.add_argument("--dt-timeout", type=int, default=180, help="verify: poll Dynatrace up to N seconds for the entity, driving traffic (0 = single check)")
    p.add_argument("--no-traffic", action="store_true", help="verify: do not generate traffic to the app while polling Dynatrace")
    # notify
    p.add_argument("--ntfy-topic", help="ntfy.sh topic for progress notifications")
    args = p.parse_args()

    global VERBOSE, USE_REST, NO_TOKEN_CACHE, AUTH_PREF
    VERBOSE = args.verbose
    USE_REST = args.rest
    NO_TOKEN_CACHE = args.no_token_cache
    AUTH_PREF = args.auth

    # --rollback-on-fail only runs inside the post-deploy verify phase; without --verify it
    # is inert AND the run never confirms the agent actually loaded (a fail-open wrapper
    # still reports "deployed"). Warn loudly rather than let it look like a safety net.
    if getattr(args, "rollback_on_fail", False) and not args.verify:
        log("[warn] --rollback-on-fail has no effect without --verify (rollback runs in the "
            "verify phase). Add --verify, or the run only confirms config was applied — not "
            "that the OneAgent loaded.", err=True)

    # format resolution
    fmt = args.format
    if not fmt and args.output_file:
        ext = os.path.splitext(args.output_file)[1].lower().lstrip(".")
        fmt = {"md": "md", "markdown": "md", "csv": "csv", "json": "json"}.get(ext, "txt")
    fmt = fmt or "txt"

    subs = resolve_subscriptions(args)
    if not subs:
        raise SystemExit("no subscriptions resolved — check --subscription / --subscription-filter")
    log(f"[scope] {len(subs)} subscription(s): " + ", ".join(s['name'] for s in subs))

    records = build_app_records(args, subs)
    log(f"[inventory] {len(records)} App Service(s) in scope "
        f"(Linux {sum(1 for r in records if r['is_linux'])} / "
        f"Windows {sum(1 for r in records if not r['is_linux'])})")
    if getattr(args, "deployable_only", False):
        records = [r for r in records if r.get("deployable")]
        log(f"[inventory] {len(records)} deployable (Linux code/core + supported runtime) after --deployable-only")

    # Assess enriches all records (if --detailed) then reports. Mutating modes
    # enrich only the candidate set (and, when resuming, only the not-yet-done ones).
    if args.mode == "assess":
        if args.detailed and records:
            log(f"[enrich] fetching startup command + DT state for {len(records)} app(s)...")
            enrich_parallel(records)
        report = render_report(records, fmt, restart_wait=args.restart_wait)
        emit(report, args.output_file)
        if args.ntfy_topic:
            notify(args.ntfy_topic, "DT Fleet — assessment complete",
                   f"{len(records)} app services assessed across {len(subs)} subscription(s).")
        return

    if args.mode == "verify":
        if not records:
            raise SystemExit("no apps matched the scope to verify")
        vcreds = None
        if not args.no_dt_check:
            try:
                vcreds = load_creds(args.creds)
            except SystemExit:
                vcreds = None
        poll = args.dt_timeout if vcreds else 0
        log(f"[verify] container log{' + Dynatrace (poll ' + str(poll) + 's, traffic)' if poll else (' + Dynatrace' if vcreds else '')} "
            f"for {len(records)} app(s)...")
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(lambda a: verify_one(a, vcreds, poll, not args.no_traffic), records):
                results.append(r)
                log(f"    {r['verdict']:32}  {r['name']}: {r['detail']}")
        ok = sum(1 for r in results if r["verdict"].startswith(("INSTRUMENTED", "CONFIRMED")))
        bad = [r for r in results if "NOT instrumented" in r["verdict"] or "INACTIVATED" in r["verdict"]]
        log(f"\n[verify] {ok}/{len(results)} confirmed instrumented")
        for r in bad:
            log(f"    !! {r['name']}: {r['verdict']}", err=True)
        return

    # --- mutating modes ---
    # Candidate set from classification only (no enrich needed yet): Linux code apps.
    candidates = [r for r in records if (r["deploy_model"] == "code" and r["is_linux"])]
    n_class = len(candidates)                 # Linux-code apps found in scope
    state_removed = 0

    # Resumability: a prior run's checkpoint lets us skip finished apps BEFORE the
    # (potentially large) enrich, so an interrupted rollout resumes cheaply.
    done_terminal = {"deployed", "uninstalled"}
    if args.state_file:
        done = load_state(args.state_file)
        done_ok = {i for i, s in done.items() if s in done_terminal}
        before = len(candidates)
        candidates = [r for r in candidates if r["id"] not in done_ok]
        state_removed = before - len(candidates)
        log(f"[resume] state file '{args.state_file}': {len(done_ok)} already done, "
            f"{len(candidates)}/{before} remaining (errors/unknowns are retried)")

    if candidates:
        log(f"[enrich] fetching startup command + DT state for {len(candidates)} app(s)...")
        enrich_parallel(candidates)

    if args.mode == "deploy":
        if args.force:
            # --force still can't act on apps whose state we couldn't read.
            actionable = [r for r in candidates if r.get("dt_instrumented") is not None]
        else:
            # Idempotent default: only act on apps KNOWN to be clean (False).
            # Skip already-instrumented (True) and unknown/unreadable (None).
            actionable = [r for r in candidates if r.get("dt_instrumented") is False]
    else:
        actionable = [r for r in candidates if r.get("dt_instrumented")]

    log(f"[{args.mode}] {len(actionable)} candidate app(s):")
    for r in actionable:
        log(f"    - {r['subscription_name']}/{r['resource_group']}/{r['name']}  [{r['runtime']}]")
    for r in [c for c in candidates if c not in actionable]:
        if args.mode == "deploy":
            why = deployable_reason(r)
            if why is None:
                if r.get("dt_instrumented") is None:
                    why = (f"state UNKNOWN — {r.get('enrich_error', 'enrich incomplete')}; "
                           "re-run before deploying")
                elif r.get("dt_instrumented"):
                    why = "already instrumented (use --force to re-apply)"
        else:
            why = "not instrumented"
        log(f"    (skip) {r['name']}: {why}")

    if not actionable:
        if n_class == 0:
            reason = (f"no Linux code App Services matched the scope "
                      f"({len(records)} app(s) in scope, none are Linux-code/deployable)")
        elif state_removed and not candidates:
            reason = f"all {state_removed} remaining app(s) already completed per state file"
        elif args.mode == "deploy":
            reason = ("nothing actionable — candidates are already instrumented "
                      "(use --force) or their state is unknown (re-run)")
        else:
            reason = f"no instrumented apps found to {args.mode}"
        raise SystemExit(f"no apps to {args.mode} — {reason}")

    if not args.yes and not args.what_if:
        resp = input(f"\nProceed to {args.mode} {len(actionable)} app(s)? [y/N] ").strip().lower()
        if resp != "y":
            raise SystemExit("aborted")

    creds = load_creds(args.creds, require_paas=True) if args.mode == "deploy" else None
    if args.ntfy_topic:
        notify(args.ntfy_topic, f"DT Fleet — {args.mode} starting",
               f"{args.mode} on {len(actionable)} app(s).", tags="gear")

    def _run_one(r):
        if args.mode == "deploy":
            res = deploy_one(r, creds, args)
        elif args.mode == "update":
            res = update_one(r, creds, args)
        else:
            res = uninstall_one(r, args)
        # Checkpoint each app immediately so an interruption loses at most one app.
        if args.state_file and not args.what_if:
            append_state(args.state_file, r, res)
        return res

    results = []
    workers = max(1, args.parallel)
    if workers == 1:
        for i, r in enumerate(actionable, 1):
            log(f"[{args.mode}] ({i}/{len(actionable)}) {r['name']} ...")
            res = _run_one(r)
            log(f"    -> {res['status']}: {res['detail']}")
            results.append(res)
    else:
        if not USE_REST and workers > 4:
            log(f"[{args.mode}] WARNING: --parallel {workers} on the az path spawns many az "
                "subprocesses and can hit 'Module load timeout' — prefer --rest, or lower --parallel.",
                err=True)
        total_n = len(actionable)
        log(f"[{args.mode}] running {total_n} app(s) across {workers} threads "
            f"(per-app step logs are prefixed with the app name)...")
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_one, r) for r in actionable]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                done += 1
                log(f"[{args.mode}] ({done}/{total_n}) {res['name']} -> {res['status']}: {res['detail']}")
                results.append(res)

    ok = sum(1 for x in results if x["status"] in ("deployed", "uninstalled", "updated",
             "already-current", "updated-unverified",
             "would-deploy", "would-uninstall", "would-update"))
    log(f"\n[{args.mode}] done: {ok}/{len(results)} succeeded")
    for x in results:
        if x["status"] in ("error", "needs-input"):
            log(f"    !! {x['name']}: {x['status']} — {x['detail']}", err=True)

    # Inline verification after a real deploy (container log + Dynatrace entity).
    if args.mode == "deploy" and args.verify and not args.what_if:
        deployed = [r for r in actionable
                    if any(x["name"] == r["name"] and x["status"] == "deployed" for x in results)]
        if deployed:
            vcreds = creds if not args.no_dt_check else None
            poll = args.dt_timeout if vcreds else 0
            log(f"\n[verify] waiting {args.verify_wait}s for cold start + agent connect"
                + (f", then polling Dynatrace up to {poll}s (driving traffic)" if poll else "") + "...")
            sleep_with_heartbeat(args.verify_wait, "verify wait")
            verdicts = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                for a, v in zip(deployed, ex.map(
                        lambda a: verify_one(a, vcreds, poll, not args.no_traffic), deployed)):
                    log(f"    {v['verdict']:32}  {v['name']}: {v['detail']}")
                    verdicts[a["name"]] = (a, v)

            # Auto-rollback: if our startup change left an app not serving HTTP, restore
            # it so it is never left down. Probe health of EVERY deployed app independent
            # of the agent verdict — the OneAgent can load + connect (so the Azure check
            # says "INSTRUMENTED") while the actual app command is broken and the app is
            # down. "Agent loaded" is NOT "app running"; only an HTTP probe tells us the
            # app is actually serving.
            if args.rollback_on_fail:
                log(f"\n[rollback] health-probing deployed app(s) not already Dynatrace-confirmed...")
                rolled = 0
                for name, (a, v) in verdicts.items():
                    # Trust a CONFIRMED (Dynatrace) verdict — the app served traced traffic, so
                    # a transient cold-start HTTP timeout is not a reason to revert. Probe the rest
                    # (e.g. INSTRUMENTED = agent loaded but app liveness unverified).
                    if v["verdict"].startswith("CONFIRMED") or app_http_ok(a):
                        continue   # confirmed up, or serving HTTP — not a reason to revert
                    log(f"    [{name}] NOT serving HTTP after deploy "
                        f"(verdict was '{v['verdict']}') — rolling back...", err=True)
                    rb = uninstall_one(a, args)
                    rolled += 1
                    log(f"    [{name}] rollback -> {rb['status']}: {rb['detail']}", err=True)
                    for x in results:
                        if x["name"] == name:
                            x["status"] = "rolled-back"
                            x["detail"] = f"app did not come up; restored ({rb['detail']})"
                log(f"[rollback] {rolled}/{len(verdicts)} app(s) restored (were not serving HTTP); "
                    f"the rest are healthy.")

    if args.ntfy_topic:
        notify(args.ntfy_topic, f"DT Fleet — {args.mode} complete",
               f"{ok}/{len(results)} {args.mode} ok.", tags="white_check_mark")


if __name__ == "__main__":
    main()
