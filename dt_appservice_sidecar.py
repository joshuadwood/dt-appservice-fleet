#!/usr/bin/env python3
"""
DT Fleet — SIDECAR path (containerized Linux App Services / BYOC).

A fork of dt_appservice_fleet.py that instruments **container** Web Apps (the apps the
code/core tool inventories and skips) with the Dynatrace OneAgent via the
`dynatrace/dynatrace-codemodules` bootstrapper sidecar — per
https://docs.dynatrace.com/docs/ingest-from/microsoft-azure-services/integrations/azure-appservice/integrate-oneagent-on-web-app-for-containers

Design: the two paths stay INDEPENDENT. This script never touches the code/core deploy
logic; it reuses only the stable scaffolding (subscription enumeration, the ARM REST
client + token cache, inventory/classification, tagging, report plumbing) by importing
dt_appservice_fleet as a library. A given app is either startup-command-instrumented
(the other tool) or sidecar-instrumented (this one), never both.

Scope (this build = Phase 1, DISCOVERY): `assess` reports per-container-app sidecar
readiness. deploy/verify/uninstall/update are defined but gated as not-yet-implemented
(Phases 2-3). Python containers ARE supported (verified against bootstrapper v1.4.3)
(they belong on the OTel path, which this tool does not implement). Function Apps,
Windows, and code/core apps are out of scope and ignored.
"""
import argparse
import base64
import concurrent.futures
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import dt_appservice_fleet as core
from dt_appservice_fleet import log, vlog, redact

# sitecontainers ARM schema is richest at 2024-11-01 (GA); core.ARM_API (2023-12-01)
# also supports the resource but we pin the newer version for writes in Phase 2.
SITECONTAINER_API = "2024-11-01"

# The fixed contract from the Dynatrace doc (see sidecar-arm-facts memory).
DT_LIB_PATH = "/home/dynatrace/oneagent/active/agent/lib64/liboneagentproc.so"
SIDECAR_IMAGE_BASE = "index.docker.io/dynatrace/dynatrace-codemodules"
SIDECAR_SUCCESS_LOG = "OneAgent has been successfully deployed"
DEFAULT_SIDECAR_NAME = "dynatrace-bootstrapper"
# Dynatrace --technology identifiers (reduce bootstrapper footprint).
DT_TECHNOLOGIES = {"java", "dotnet", "nodejs", "php", "apache", "nginx", "go", "sdk", "all"}


# ----------------------------------------------------------------- credentials / DT API

_CONN_INFO = {}


def dt_connection_info(creds, network_zone=None):
    """Fetch tenant token + communication endpoints from the connectioninfo API using
    the PaaS token creds.json already holds. The sidecar path needs the TENANT token
    (not the PaaS token) and the connection endpoints. Cached per run."""
    key = network_zone or "_"
    if key in _CONN_INFO:
        return _CONN_INFO[key]
    base = creds["env_url"].rstrip("/")
    url = f"{base}/api/v1/deployment/installer/agent/connectioninfo"
    if network_zone:
        url += "?" + urllib.parse.urlencode({"networkZone": network_zone})
    req = urllib.request.Request(url, headers={"Authorization": f"Api-Token {creds['paas_token']}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SystemExit("connectioninfo API rejected the PaaS token — it needs the "
                             "InstallerDownload scope. (HTTP %d)" % e.code)
        raise SystemExit(f"connectioninfo API error: HTTP {e.code}")
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"connectioninfo API unreachable: {e}")
    endpoints = data.get("communicationEndpoints") or []
    info = {
        "tenant": data.get("tenantUUID") or "",
        "tenant_token": data.get("tenantToken") or "",
        "connection_point": ";".join(endpoints),
        "network_zone": network_zone or "",
    }
    if not info["tenant"] or not info["tenant_token"] or not info["connection_point"]:
        raise SystemExit("connectioninfo API response missing tenantUUID/tenantToken/"
                         "communicationEndpoints — check the environment URL + token.")
    vlog(f"[dt] connectioninfo: tenant={info['tenant']} "
         f"token={redact('DT_TENANTTOKEN=' + info['tenant_token'])} "
         f"endpoints={len(endpoints)}")
    _CONN_INFO[key] = info
    return info


# -------------------------------------------------------------------- ARM: sitecontainers

def _sc_call(method, app, sub_path="", body=None, api=SITECONTAINER_API):
    """ARM call against the site (or a sitecontainers sub-path) with the sitecontainers
    api-version. Returns parsed JSON or None."""
    url = f"{core.ARM}{app['id']}{sub_path}?api-version={api}"
    return core._arm_call(method, url, body, 60, app.get("subscription_id"))


def list_sitecontainers(app):
    out = _sc_call("GET", app, "/sitecontainers")
    if isinstance(out, dict):
        return out.get("value", []) or []
    return []


# --------------------------------------------------------------------------- discovery

# image-name heuristics -> Dynatrace --technology
_TECH_PATTERNS = [
    ("python", ("python", "fastapi", "flask", "django", "gunicorn", "uvicorn")),
    ("java", ("openjdk", "temurin", "eclipse-temurin", "jre", "jdk", "jetty", "tomcat", "spring")),
    ("dotnet", ("dotnet", "aspnet", "/dotnet/")),
    ("nodejs", ("node", "nodejs")),
    ("php", ("php", "wordpress")),
    ("go", ("golang", "/go:")),
    ("nginx", ("nginx",)),
    ("apache", ("httpd", "apache")),
]


def technology_hint(image, app_settings, tech_map=None, name=""):
    """Best-effort runtime guess from the image name/tag (+ optional --technology-map).
    Returns a Dynatrace technology id or "" if unsure. 'python' here is meaningful: it
    marks the app unsupported on this path."""
    if tech_map:
        for pat, tech in tech_map.items():
            if core._matches_any([pat], name):
                return tech
    img = (image or "").lower()
    for tech, needles in _TECH_PATTERNS:
        if any(n in img for n in needles):
            return tech
    return ""


def _is_container_candidate(r):
    """True for Linux (non-Function) apps the sidecar path targets. core.classify()
    predates sitecontainers mode: it marks legacy DOCKER| apps as deploy_model=container,
    but a converted `linuxFxVersion=sitecontainers` app comes back kind 'app,linux'
    family 'SITECONTAINERS' (and Compose as 'COMPOSE') — so catch those explicitly."""
    if not r.get("is_linux") or r.get("is_function"):
        return False
    return (r.get("deploy_model") == "container"
            or r.get("runtime_family") in ("SITECONTAINERS", "COMPOSE", "CONTAINER"))


def _container_mode(linux_fx):
    fx = (linux_fx or "")
    up = fx.upper()
    if up == "SITECONTAINERS":
        return "multi"
    if up.startswith("DOCKER|"):
        return "legacy-single"
    if up.startswith("COMPOSE|"):
        return "compose"
    return "none"


def sidecar_readiness(app, sidecar_name=DEFAULT_SIDECAR_NAME, tech_map=None):
    """Populate app['sidecar'] with the readiness block (plan §3). Independent ARM reads;
    ~5 calls per app. Also sets app['dt_instrumented'] / app['sidecar_status']."""
    s = app.get("subscription_id")
    r = {
        "container_mode": "none", "main_image": "", "app_service_storage": "absent",
        "existing_sitecontainers": [], "dt_instrumented": False, "dt_version": "",
        "dt_settings_present": False, "foreign_ld_preload": "", "app_insights": False,
        "vnet": {}, "egress_review": False, "slots": [], "technology_hint": "",
        "alpine_hint": False, "always_on": None, "sku_tier": "", "sku_capacity": None,
        "sku_unsupported": False,
    }

    # 1) full site GET: siteConfig (linuxFxVersion, vnet, alwaysOn), serverFarmId
    site = core.arm_resource("GET", app["id"], subscription=s)
    props = site.get("properties", {}) if isinstance(site, dict) else {}
    cfg = props.get("siteConfig", {}) or {}
    linux_fx = cfg.get("linuxFxVersion") or app.get("linuxFx") or ""
    r["container_mode"] = _container_mode(linux_fx)
    r["always_on"] = cfg.get("alwaysOn")
    r["vnet"] = {
        "route_all": cfg.get("vnetRouteAllEnabled"),
        "subnet": props.get("virtualNetworkSubnetId") or "",
        "public_access": props.get("publicNetworkAccess") or "",
    }
    r["egress_review"] = bool(r["vnet"]["route_all"] or r["vnet"]["subnet"])
    server_farm_id = props.get("serverFarmId") or ""

    # legacy single image comes straight from linuxFxVersion
    if r["container_mode"] == "legacy-single":
        r["main_image"] = linux_fx.split("|", 1)[1] if "|" in linux_fx else ""

    # 2) app settings: storage, DT_*, App Insights, foreign LD_PRELOAD
    setres = core.arm_resource("POST", app["id"], "/config/appsettings/list", subscription=s)
    settings = setres.get("properties", {}) if isinstance(setres, dict) else {}
    app["app_settings"] = settings
    r["app_service_storage"] = (settings.get("WEBSITES_ENABLE_APP_SERVICE_STORAGE")
                                or "absent").lower() if "WEBSITES_ENABLE_APP_SERVICE_STORAGE" in settings else "absent"
    dt_keys = ("DT_CONNECTION_POINT", "DT_TENANT", "DT_TENANTTOKEN")
    r["dt_settings_present"] = any(k in settings for k in dt_keys) or ("LD_PRELOAD" in settings)
    ldp = settings.get("LD_PRELOAD", "")
    if ldp and ldp.strip() != DT_LIB_PATH:
        r["foreign_ld_preload"] = ldp
    r["app_insights"] = any(k in settings for k in (
        "APPLICATIONINSIGHTS_CONNECTION_STRING", "APPINSIGHTS_INSTRUMENTATIONKEY",
        "ApplicationInsightsAgent_EXTENSION_VERSION"))

    # 3) existing sitecontainers (multi mode): main image + prior DT sidecar
    if r["container_mode"] == "multi":
        for sc in list_sitecontainers(app):
            scp = sc.get("properties", {}) or {}
            img = scp.get("image", "")
            nm = sc.get("name", "")
            r["existing_sitecontainers"].append({"name": nm, "image": img,
                                                 "is_main": scp.get("isMain")})
            if scp.get("isMain"):
                r["main_image"] = img
            if "dynatrace-codemodules" in img.lower() or nm == sidecar_name:
                r["dt_instrumented"] = True
                r["dt_version"] = img.rsplit(":", 1)[-1] if ":" in img else ""

    # 4) slots
    slotres = core.arm_resource("GET", app["id"], "/slots", subscription=s)
    if isinstance(slotres, dict):
        r["slots"] = [v.get("name", "").split("/")[-1] for v in slotres.get("value", [])]

    # 5) serverfarm SKU
    if server_farm_id:
        farm = core.arm_resource("GET", server_farm_id, subscription=s)
        sku = (farm.get("sku", {}) if isinstance(farm, dict) else {}) or {}
        r["sku_tier"] = sku.get("tier", "") or sku.get("name", "")
        r["sku_capacity"] = sku.get("capacity")
        r["sku_unsupported"] = r["sku_tier"].lower() in ("free", "shared", "dynamic")

    # derived: technology + alpine
    r["technology_hint"] = technology_hint(r["main_image"], settings, tech_map, app["name"])
    r["alpine_hint"] = any(t in (r["main_image"] or "").lower() for t in ("alpine", "musl"))

    # conversion-risk inputs (used by _conversion_risks / the convert preflight)
    r["websites_port"] = settings.get("WEBSITES_PORT") or ""
    # Auto-detect the container port so a fleet doesn't need per-app log archaeology.
    r["target_port"], r["target_port_source"] = detect_target_port(
        app, settings, image=r.get("main_image", ""),
        reg_user=settings.get("DOCKER_REGISTRY_SERVER_USERNAME") or "",
        reg_pwd=settings.get("DOCKER_REGISTRY_SERVER_PASSWORD") or "")
    _ru = settings.get("DOCKER_REGISTRY_SERVER_URL") or ""
    _un = settings.get("DOCKER_REGISTRY_SERVER_USERNAME") or ""
    _pw = settings.get("DOCKER_REGISTRY_SERVER_PASSWORD") or ""
    _mi = str(cfg.get("acrUseManagedIdentityCreds", "")).lower() == "true"
    r["registry_private"] = bool(_ru or _un or _mi)
    r["registry_mi"] = _mi
    # Credentials we can actually carry onto the main sitecontainer. A Key Vault reference
    # is NOT usable here: the sitecontainer takes a literal secret, so passing the
    # "@Microsoft.KeyVault(...)" string through yields an unauthorized image pull.
    r["registry_cred_kv_ref"] = bool(_KV_REF.search(_pw))
    r["registry_cred_kv_vault"], r["registry_cred_kv_secret"] = parse_kv_ref(_pw)
    r["registry_creds_usable"] = bool(_un and _pw and not r["registry_cred_kv_ref"]) or _mi
    r["sku_small"] = r["sku_tier"].lower() in ("basic",)
    r["conversion_risks"] = _conversion_risks(r, settings)

    app["sidecar"] = r
    app["dt_instrumented"] = r["dt_instrumented"]
    app["sidecar_status"], app["sidecar_reason"], app["deployable_sidecar"] = \
        classify_sidecar_status(app, r)
    return r


_PORT_LOG_PATTERNS = [
    # App Service logs its OWN port detection when it starts a legacy DOCKER| container:
    #   "docker run -d -p 4567:8080 --name ..."      -> container port is the 2nd number
    re.compile(r"docker run\b[^\n]*?-p\s+\d+:(\d{2,5})\b"),
    #   "docker run -d --expose=8080 ..."
    re.compile(r"--expose=(\d{2,5})\b"),
    #   "Initiating warmup request to container ... on port 8080"
    re.compile(r"warmup request[^\n]*?\bport\s+(\d{2,5})\b", re.IGNORECASE),
    #   "Container ... is listening on port 8080"
    re.compile(r"listening (?:on|at)[^\n]*?port\s+(\d{2,5})\b", re.IGNORECASE),
]


def arm_container_logs(app, timeout=90):
    """Fetch the app's container log over the ARM control plane
    (POST .../sites/{name}/containerlogs). Unlike Kudu/SCM this is served by
    management.azure.com, so it still works when the SCM site is IP-restricted — which is
    exactly when file-based diagnosis is impossible. Returns text, or "" on failure."""
    url = f"{core.ARM}{app['id']}/containerlogs?api-version={SITECONTAINER_API}"
    req = urllib.request.Request(url, data=b"", method="POST", headers={
        "Authorization": f"Bearer {core.arm_token(app.get('subscription_id'))}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode(errors="replace")
    except Exception as e:  # noqa: BLE001 — best effort
        vlog(f"[{app.get('name')}] ARM containerlogs unavailable: {type(e).__name__}")
        return ""


_KV_REF = re.compile(r"@Microsoft\.KeyVault\((.*?)\)", re.IGNORECASE)


def parse_kv_ref(value):
    """('vault', 'secret') from either Key Vault reference syntax, else ('', '').
      @Microsoft.KeyVault(SecretUri=https://<vault>.vault.azure.net/secrets/<secret>/<ver>)
      @Microsoft.KeyVault(VaultName=<vault>;SecretName=<secret>;SecretVersion=<ver>)
    Used to tell the operator exactly which secret to materialize."""
    m = _KV_REF.search(value or "")
    if not m:
        return "", ""
    inner = m.group(1)
    u = re.search(r"SecretUri\s*=\s*https://([^.]+)\.vault\.azure\.net/secrets/([^/\s;)]+)",
                  inner, re.IGNORECASE)
    if u:
        return u.group(1), u.group(2)
    v = re.search(r"VaultName\s*=\s*([^;\s)]+)", inner, re.IGNORECASE)
    n = re.search(r"SecretName\s*=\s*([^;\s)]+)", inner, re.IGNORECASE)
    return (v.group(1) if v else ""), (n.group(1) if n else "")


_SCM_SECTION = re.compile(r"(?im)^[^\n]*_scm_docker\.log\s*:")
_ANY_SECTION = re.compile(r"(?im)^[^\n]*_docker\.log\s*:")


def _app_log_sections(text):
    """Keep only the APP container's log sections from a concatenated container-log dump.
    The ARM containerlogs response joins several files (`..._default_docker.log`,
    `..._default_scm_docker.log`, ...). The SCM/Kudu container runs its own web server on
    its own port, so including it would yield a wrong targetPort."""
    if not text:
        return ""
    marks = [(m.start(), m.group(0)) for m in _ANY_SECTION.finditer(text)]
    if not marks:
        return text                      # single/unlabelled dump — use as-is
    out, bounds = [], marks + [(len(text), "")]
    for i, (pos, header) in enumerate(marks):
        if _SCM_SECTION.match(header):   # skip the SCM container's log
            continue
        out.append(text[pos:bounds[i + 1][0]])
    return "\n".join(out)


# ----------------------------------------------------------------- diagnose
# Classify what actually happened to the agent, read from the container log over ARM
# (works when SCM/Kudu is IP-restricted). Answers the "deploy said success but nothing in
# Dynatrace" question at fleet scale without touching a single app.

_DIAG_RULES = [
    # (verdict, severity, needles, hint)
    ("UNSUPPORTED-RUNTIME", "bad",
     ("unsupported .net", "disabling oneagent", "unsupported runtime version"),
     "agent injected but DECLINED this runtime version — use OTel for this app"),
    ("FAIL-OPEN (agent not obtained)", "bad",
     ("oneagent unavailable",),
     "the wrapper/bootstrapper could not download the agent — check PaaS token scope "
     "(InstallerDownload), DT_ENDPOINT, and egress from the app to Dynatrace"),
    ("ORYX-GEN-FAILED", "bad",
     ("oryx gen failed",),
     "the Oryx-preserving wrapper could not regenerate the launch command"),
    ("PRELOAD-MISSING", "bad",
     ("cannot be preloaded",),
     "LD_PRELOAD points at an agent that is not on disk (agent never landed, or /home was wiped)"),
    ("CONNECTED", "ok",
     ("connected to https://", "/communication"),
     "agent loaded and connected to Dynatrace"),
    ("AGENT-LOADED (connection unconfirmed)", "warn",
     ("[dt-fleet] oneagent", "oneagent has been successfully deployed", "unpacking to",
      "liboneagentproc"),
     "agent present but no connection line yet — cold app, or egress to Dynatrace blocked"),
]


# Evidence that the log window actually covers a container start. Without one of these we
# cannot conclude anything from the ABSENCE of Dynatrace markers — the ARM endpoint often
# returns a stale or partial log (observed: a weeks-old file, or only the SCM heartbeat).
_BOOT_MARKERS = ("starting container", "docker run", "pulling image", "app service on linux",
                 "initiating warmup", "initialized successfully", "oryx")


def diagnose_from_log(text):
    """(verdict, severity, hint, evidence) from a container log. Conservative by design:
    only reports a failure when the log proves one; otherwise says so."""
    app_text = _app_log_sections(text)          # drop the SCM/Kudu container's own log
    t = (app_text or "").lower()
    if not t.strip():
        return ("NO-APP-LOG", "warn",
                "ARM returned no APP container log (only SCM/heartbeat, or logging is off) "
                "— cannot diagnose from logs; use `verify` for the authoritative check", "")
    for verdict, sev, needles, hint in _DIAG_RULES:
        for n in needles:
            if n in t:
                line = next((l.strip() for l in (app_text or "").splitlines()
                             if n in l.lower()), "")
                return verdict, sev, hint, line[:160]
    # No Dynatrace markers. That only means something if this log actually covers a boot.
    if any(b in t for b in _BOOT_MARKERS):
        # Deliberately a WARN, not a failure: on the sidecar path the bootstrapper writes to
        # the SIDECAR container's stream (and the agent only logs to stdout when
        # DT_LOGSTREAM is set), so the main container's log can legitimately be silent on a
        # perfectly instrumented app. Confirmed live on an app that verify reports CONFIRMED.
        return ("NO-DT-MARKERS-IN-APP-LOG", "warn",
                "this boot shows no Dynatrace markers in the APP container log. For code "
                "apps that means the wrapper did not run; for SIDECAR (container) apps the "
                "bootstrapper logs to the sidecar's own stream, so this may be normal — "
                "`verify` is authoritative", "")
    return ("INCONCLUSIVE (no boot in log window)", "warn",
            "the returned log does not cover a container start (stale or partial window), "
            "so the absence of Dynatrace markers proves nothing — restart the app and re-run, "
            "or use `verify` for the authoritative check", "")


def diagnose_one(app):
    txt = arm_container_logs(app)
    verdict, sev, hint, evidence = diagnose_from_log(txt)
    return {"name": app["name"], "verdict": verdict, "severity": sev,
            "hint": hint, "evidence": evidence, "log_chars": len(txt or "")}


# --- image-manifest port detection -------------------------------------------------
# Reading the image's own ExposedPorts is the only non-invasive port source: unlike the
# container log it needs no logging enabled, no restart and no SCM/Kudu access. It is a
# *hint* though -- EXPOSE records the image author's intent, and an app that honours
# $PORT may bind elsewhere -- so WEBSITES_PORT still wins and --target-port overrides.
_IMG_PORT_CACHE = {}          # image ref -> port str ("" = known-unavailable)
_REGISTRY_DEAD = set()        # hosts that timed out once; don't retry across a fleet
_MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def _parse_image_ref(image):
    """Split a container image reference into (registry_host, repository, reference).
    Handles Docker Hub shorthand and digest refs. Returns (None, None, None) if unusable."""
    if not image:
        return None, None, None
    ref = image.strip()
    name, sep, tail = ref.partition("@")
    if sep:
        reference = "@" + tail                      # digest ref
    else:
        name, sep, tag = ref.rpartition(":")
        # a ':' inside the host:port part is not a tag
        if not sep or "/" in tag:
            name, reference = ref, "latest"
        else:
            reference = tag
    parts = name.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        host, repo = parts[0], "/".join(parts[1:])
    else:                                            # Docker Hub
        host = "index.docker.io"
        repo = name if len(parts) > 1 else f"library/{name}"
    if reference.startswith("@"):
        reference = reference[1:]
    return host, repo, reference


def _registry_get(host, path, user, pwd, accept=None, timeout=8):
    """GET a Docker Registry v2 path, handling both Basic and Bearer token auth.
    Returns the response body as bytes, or None."""
    url = f"https://{host}{path}"

    def _attempt(hdrs):
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    base = {"User-Agent": "dt-appservice-fleet"}
    if accept:
        base["Accept"] = accept
    basic = ""
    if user and pwd:
        basic = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    try:
        hdrs = dict(base)
        if basic:
            hdrs["Authorization"] = "Basic " + basic
        return _attempt(hdrs)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            return None
        # Bearer token flow: the challenge names the realm/service/scope to ask for.
        chal = e.headers.get("WWW-Authenticate", "") if e.headers else ""
        if not chal.lower().startswith("bearer"):
            return None
        kv = dict(re.findall(r'(\w+)="([^"]*)"', chal))
        realm = kv.get("realm")
        if not realm:
            return None
        q = {k: v for k, v in (("service", kv.get("service")), ("scope", kv.get("scope"))) if v}
        turl = realm + ("?" + urllib.parse.urlencode(q) if q else "")
        treq = urllib.request.Request(turl, headers={"User-Agent": "dt-appservice-fleet"})
        if basic:
            treq.add_header("Authorization", "Basic " + basic)
        try:
            with urllib.request.urlopen(treq, timeout=timeout) as tr:
                tj = json.loads(tr.read())          # read ONCE: a second read returns b""
            tok = tj.get("token") or tj.get("access_token")
        except Exception:  # noqa: BLE001
            return None
        if not tok:
            return None
        try:
            hdrs = dict(base)
            hdrs["Authorization"] = "Bearer " + tok
            return _attempt(hdrs)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 -- unreachable registry (VNet-internal, DNS, TLS)
        _REGISTRY_DEAD.add(host)
        return None


def _image_exposed_port(image, user, pwd):
    """Lowest exposed port from the image config's ExposedPorts, or "".

    Deliberately cheap and fail-fast: a VNet-internal registry is unreachable from an
    operator shell, and a fleet scan must not pay that timeout once per app -- the first
    failure marks the host dead for the rest of the run."""
    if not image:
        return ""
    if image in _IMG_PORT_CACHE:
        return _IMG_PORT_CACHE[image]
    host, repo, reference = _parse_image_ref(image)
    if not host or host in _REGISTRY_DEAD:
        return ""
    port = ""
    try:
        raw = _registry_get(host, f"/v2/{repo}/manifests/{reference}", user, pwd,
                            accept=_MANIFEST_ACCEPT)
        man = json.loads(raw) if raw else None
        # multi-arch index -> pick the linux/amd64 child manifest
        if isinstance(man, dict) and man.get("manifests"):
            pick = next((m for m in man["manifests"]
                         if (m.get("platform") or {}).get("os") == "linux"
                         and (m.get("platform") or {}).get("architecture") == "amd64"),
                        man["manifests"][0])
            raw = _registry_get(host, f"/v2/{repo}/manifests/{pick['digest']}", user, pwd,
                                accept=_MANIFEST_ACCEPT)
            man = json.loads(raw) if raw else None
        digest = ((man or {}).get("config") or {}).get("digest")
        if digest:
            blob = _registry_get(host, f"/v2/{repo}/blobs/{digest}", user, pwd)
            cfg = (json.loads(blob).get("config") or {}) if blob else {}
            exposed = cfg.get("ExposedPorts") or {}
            ports = sorted({int(k.split("/")[0]) for k in exposed
                            if k.split("/")[0].isdigit()})
            if ports:
                port = str(ports[0])
    except Exception:  # noqa: BLE001 -- best-effort hint, never fatal
        port = ""
    _IMG_PORT_CACHE[image] = port
    return port


def detect_target_port(app, settings, image="", reg_user="", reg_pwd=""):
    """Determine the container's listening port without asking the operator.
    Returns (port_str, source) — source in
    {websites_port, image_manifest, arm_log, container_log, ""}.

    Order:
      1. WEBSITES_PORT app setting (authoritative when the owner set it)
      2. The image's ExposedPorts, read from the registry — non-invasive (no restart,
         no logging, no SCM), but a hint: EXPOSE is the author's intent, and an app
         honouring $PORT may bind elsewhere. Hence it ranks below WEBSITES_PORT.
      3. The platform's own detection parsed out of the container log — the
         `docker run -p <host>:<container>` line is what App Service itself resolved for
         the legacy DOCKER| app, so it is ground truth. Read over ARM first (works when
         SCM/Kudu is IP-restricted), then via Kudu.
    Returns ("", "") when none are available (the caller then blocks or uses a default).
    """
    wp = (settings or {}).get("WEBSITES_PORT")
    if wp and str(wp).strip().isdigit():
        return str(wp).strip(), "websites_port"
    # The image's own ExposedPorts. Tried before the log because it is completely
    # non-invasive: no logging to enable, no restart, no SCM. Unreachable (VNet-internal)
    # registries fail fast and are not retried for the rest of the run.
    if image:
        ep = _image_exposed_port(image, reg_user, reg_pwd)
        if ep:
            return ep, "image_manifest"
    # ARM-plane container logs: goes through management.azure.com, NOT the SCM site, so it
    # still works when Kudu/SCM is IP-restricted (the common enterprise case).
    # IMPORTANT: the response concatenates several log files, including the SCM/Kudu
    # container's own log, whose ports are NOT the app's. Strip those sections first — a
    # wrong port silently mis-routes the app, which is worse than reporting "unknown".
    txt = _app_log_sections(arm_container_logs(app))
    if txt:
        for pat in _PORT_LOG_PATTERNS:
            hits = pat.findall(txt)
            if hits:
                return hits[-1], "arm_log"
    # container log via Kudu (fallback; unavailable when SCM is IP-restricted)
    try:
        listing = core.kudu_get(app, "LogFiles/")
        if not listing:
            return "", ""
        names = [x.get("name", "") for x in json.loads(listing)
                 if isinstance(x, dict) and "docker" in x.get("name", "").lower()]
        for fn in sorted(names)[-3:][::-1]:          # newest few
            raw = core.kudu_get(app, f"LogFiles/{fn}")
            if not raw:
                continue
            for pat in _PORT_LOG_PATTERNS:
                hits = pat.findall(raw)
                if hits:
                    return hits[-1], "container_log"   # most recent occurrence
    except Exception:  # noqa: BLE001 — detection is best-effort, never fatal
        pass
    return "", ""


def _conversion_risks(r, settings):
    """Preflight for the 6 application-level risks of a legacy DOCKER| -> sitecontainers
    conversion. Returns a list of (code, severity, message). severity:
      'block' — must be resolved before converting (e.g. pass --target-port);
      'warn'  — proceed, but verify;  'info' — inherent to conversion, FYI."""
    risks = []
    legacy = r["container_mode"] == "legacy-single"
    if legacy:
        # R2 — port: sitecontainers needs an explicit targetPort. Legacy mode auto-detects
        # the port; guessing 80 would mis-route a non-80 app. We auto-detect from
        # WEBSITES_PORT or the platform's own container-log detection; only block when
        # neither yields a port.
        if not r.get("target_port"):
            risks.append(("port", "block",
                          "container port UNKNOWN — all three sources came up empty: no "
                          "WEBSITES_PORT app setting, the image manifest was unreadable "
                          "(private/VNet-internal registry, or no EXPOSE), and the platform "
                          "container log has no port line (logging off, or no recent "
                          "container start). Converting anyway would default to 80 and "
                          "mis-route a non-80 app, so this app is skipped.\n"
                          "         Resolve with ONE of:\n"
                          "           (a) ask the app team which port the process binds, then "
                          "pass --target-port <n>  [recommended];\n"
                          "           (b) set WEBSITES_PORT=<n> on the app — it is read "
                          "directly and is the authoritative source;\n"
                          "           (c) --default-target-port <n> to apply one port across "
                          "a fleet of same-shaped apps.\n"
                          "         Deliberately NOT automated: discovering the port from logs "
                          "needs container logging enabled plus a restart of a healthy app, "
                          "which can take minutes and is a worse trade than one question."))
        elif r.get("target_port_source") == "image_manifest":
            risks.append(("port", "warn",
                          f"container port {r['target_port']} taken from the image's EXPOSE "
                          f"(no WEBSITES_PORT set). EXPOSE is the image author's intent — if "
                          f"the app honours $PORT it may bind elsewhere. Confirm, or override "
                          f"with --target-port."))
        elif r.get("target_port_source") in ("arm_log", "container_log"):
            risks.append(("port", "info",
                          f"container port {r['target_port']} auto-detected from the platform's "
                          f"own container log (no WEBSITES_PORT set) — this is what App Service "
                          f"itself resolved for the running app, so it is ground truth."))
        # R3 — private-registry pull credentials carried onto the main container. If we
        # cannot carry usable credentials the converted app CANNOT PULL ITS IMAGE and goes
        # down, so this blocks rather than warns.
        if r.get("registry_private") and not r.get("registry_creds_usable"):
            if r.get("registry_cred_kv_ref"):
                _v, _n = r.get("registry_cred_kv_vault", ""), r.get("registry_cred_kv_secret", "")
                _where = (f" (vault '{_v}', secret '{_n}' — materialize with: az keyvault "
                          f"secret show --vault-name {_v} --name {_n} --query value -o tsv)"
                          if _v and _n else "")
                why = ("the password app setting is a Key Vault reference, which a "
                       f"sitecontainer cannot resolve{_where}")
            else:
                why = "DOCKER_REGISTRY_SERVER_USERNAME/PASSWORD are not both readable"
            risks.append(("registry", "block",
                          f"private registry but pull credentials cannot be carried: {why}. "
                          f"Converting would make the main container fail to pull "
                          f"(forbidden/unauthorized) and take the app down.\n"
                          f"         Resolve with ONE of:\n"
                          f"           (a) --resolve-kv-creds  [recommended] — reads this app's OWN "
                          f"DOCKER_REGISTRY_SERVER_* settings and resolves each Key Vault reference "
                          f"with your az identity, so a fleet whose apps use different vaults needs "
                          f"no per-app flags;\n"
                          f"           (b) --registry-creds-file FILE (JSON: registryUser / "
                          f"registryPassword) when your identity cannot read the vault;\n"
                          f"           (c) --registry-user/--registry-password for a single app;\n"
                          f"           (d) switch the app to managed-identity pull "
                          f"(acrUseManagedIdentityCreds), which a sitecontainer resolves natively."))
        elif r.get("registry_private"):
            risks.append(("registry", "warn",
                          "private registry — pull credentials are carried to the main "
                          "container; verify they still resolve after conversion."))
        # R1 — restart / image re-pull
        risks.append(("restart", "info",
                      "conversion restarts the app (brief downtime + image re-pull)."))
        # R4 — legacy app settings become inert
        if r.get("websites_port") or settings.get("DOCKER_REGISTRY_SERVER_URL"):
            risks.append(("inert", "info",
                          "WEBSITES_PORT / DOCKER_REGISTRY_SERVER_* become inert (their values "
                          "move into the sitecontainer resource)."))
        # R6 — IaC drift (can't be detected programmatically; always advise)
        risks.append(("iac", "info",
                      "if ARM/Bicep/Terraform manages this app, re-applying its template "
                      "reverts it to DOCKER| mode."))
    # Shared storage: /home must be shared or the main container cannot see the agent the
    # bootstrapper wrote. Reported as a risk (not only as the needs-storage status) because
    # for a legacy app the needs-conversion status wins and would otherwise hide this.
    if r.get("app_service_storage") != "true":
        risks.append(("storage", "warn",
                      f"WEBSITES_ENABLE_APP_SERVICE_STORAGE={r.get('app_service_storage')} — /home "
                      f"is NOT shared between containers, so the main container cannot see the "
                      f"agent the bootstrapper writes. The deploy must set it: pass "
                      f"--enable-storage (it is restored on uninstall)."))
    # Technology fallback: an opaque image name means no runtime hint, so the bootstrapper
    # pulls ALL code modules — slower and more restart-race-prone.
    if not r.get("technology_hint"):
        risks.append(("tech", "warn",
                      "no runtime inferred from the image name — bootstrapper would download "
                      "ALL code modules (slow); pass --technology or --technology-map"))
    # Always On off: Azure unloads an idle site, and a restart does NOT start its
    # containers — they start on the first HTTP request. The bootstrapper therefore does
    # not run until traffic arrives, and an unattended deploy can leave the app healthy
    # but uninstrumented. The tool sends a warm-up request, but the agent also unloads
    # again whenever traffic stops, so Always On is the durable fix.
    if r.get("always_on") is False:
        risks.append(("alwayson", "warn",
                      "alwaysOn=false — an idle site does not start on restart (only on an "
                      "HTTP request), so the agent unloads whenever traffic stops. The deploy "
                      "sends a warm-up request; for durable instrumentation set "
                      "`az webapp config set --always-on true`."))
    # R5 — SKU headroom: conversion adds a sidecar alongside the main on the same plan
    if r.get("sku_small"):
        risks.append(("sku", "warn",
                      f"small plan ({r['sku_tier']}) — main + sidecar share limited CPU/RAM; "
                      f"watch for memory pressure."))
    return risks


def classify_sidecar_status(app, r):
    """Single primary status + reason + deployable_sidecar bool. Precedence matters:
    report the most important blocker first."""
    if r["dt_instrumented"]:
        return "instrumented", f"Dynatrace sidecar present ({r['dt_version'] or 'unknown tag'})", False
    if r["container_mode"] == "none":
        return "not-container", "not a container app (out of scope for the sidecar path)", False
    if r["container_mode"] == "compose":
        return "unsupported-compose", "Docker Compose multi-container — unsupported by sidecars", False
    if r["sku_unsupported"]:
        return "unsupported-sku", f"SKU '{r['sku_tier']}' does not support sidecars (needs Basic+)", False
    if r["foreign_ld_preload"]:
        return "needs-input", f"foreign LD_PRELOAD set ({r['foreign_ld_preload']}) — resolve manually", False
    # From here the app is fundamentally eligible; remaining items are approved config changes.
    deployable = True
    if r["container_mode"] == "legacy-single":
        status, reason = "needs-conversion", "legacy single-container (DOCKER|) — needs --allow-convert to sitecontainers"
    elif r["app_service_storage"] != "true":
        status, reason = "needs-storage", f"WEBSITES_ENABLE_APP_SERVICE_STORAGE={r['app_service_storage']} — needs --enable-storage"
    elif r["alpine_hint"]:
        status, reason = "needs-review", "Alpine/musl image — sidecar musl support unverified (use --allow-alpine)"
    else:
        status, reason = "sidecar-ready", "multi-container, storage on, supported runtime"
    extra = []
    if r["app_insights"]:
        extra.append("App Insights present (conflict — use --disable-app-insights)")
    if r["egress_review"]:
        extra.append("VNet egress — verify reachability of Docker Hub + DT_CONNECTION_POINT")
    if r["slots"]:
        extra.append(f"{len(r['slots'])} slot(s): {','.join(r['slots'])}")
    if extra:
        reason += "  [" + "; ".join(extra) + "]"
    return status, reason, deployable


# ------------------------------------------------------------------------------ report

_STATUS_BUCKET = {
    "sidecar-ready": "sidecar-ready",
    "needs-conversion": "needs-conversion",
    "needs-storage": "needs-conversion",
    "needs-review": "needs-review",
    "instrumented": "instrumented",
    "unsupported-runtime": "unsupported",
    "unsupported-compose": "unsupported",
    "unsupported-sku": "unsupported",
    "needs-input": "needs-review",
}


def render_sidecar_report(records, fmt="txt"):
    containers = [r for r in records if r.get("sidecar_status") not in (None, "not-container")]
    if fmt == "json":
        return json.dumps([{
            "name": r["name"], "subscription": r.get("subscription_name"),
            "resource_group": r["resource_group"], "status": r["sidecar_status"],
            "deployable_sidecar": r.get("deployable_sidecar"),
            "reason": r.get("sidecar_reason"), "readiness": r.get("sidecar"),
        } for r in containers], indent=2)

    buckets = {}
    for r in containers:
        buckets.setdefault(_STATUS_BUCKET.get(r["sidecar_status"], "other"), []).append(r)
    lines = []
    lines.append("DT Fleet — Sidecar (container) readiness")
    lines.append("=" * 72)
    total = len(containers)
    lines.append(f"{total} container Linux App Service(s) in scope")
    order = ["sidecar-ready", "needs-conversion", "needs-review", "instrumented", "unsupported", "other"]
    for b in order:
        if buckets.get(b):
            lines.append(f"  {b:16} {len(buckets[b])}")
    lines.append("")
    hdr = f"{'STATUS':17} {'MODE':13} {'TECH':8} {'PORT':11} {'SKU':10} {'APP'}"
    lines.append(hdr)
    lines.append("-" * len(hdr))
    for r in sorted(containers, key=lambda x: (x["sidecar_status"], x["name"])):
        sc = r.get("sidecar", {})
        _p = sc.get('target_port') or '?'
        _ps = {'websites_port': 'cfg', 'image_manifest': 'img',
           'arm_log': 'log', 'container_log': 'log'}.get(sc.get('target_port_source'), '')
        lines.append(f"{r['sidecar_status']:17} {sc.get('container_mode',''):13} "
                     f"{sc.get('technology_hint','') or '?':8} {(_p + ('(' + _ps + ')' if _ps else '')):11} "
                     f"{sc.get('sku_tier','') or '?':10} {r['subscription_name']}/{r['name']}")
        lines.append(f"{'':17} -> {r.get('sidecar_reason','')}")
        for code, sev, msg in sc.get("conversion_risks", []):
            mark = {"block": "✗ BLOCK", "warn": "! warn", "info": "· info"}.get(sev, sev)
            lines.append(f"{'':17}    {mark} [{code}] {msg}")
    return "\n".join(lines)


# -------------------------------------------------------------------------------- main

# =========================================================================== Phase 2
# Write path for sitecontainers-mode apps: connectioninfo -> DT_* settings -> sidecar
# PUT -> wait -> LD_PRELOAD + restart -> verify. Ordered so a kill between any two steps
# leaves the app recoverable by re-run. Conversion of legacy DOCKER| apps and slot
# fan-out remain Phase 3 (gated).

AI_KEYS = ["APPLICATIONINSIGHTS_CONNECTION_STRING", "APPINSIGHTS_INSTRUMENTATIONKEY",
           "ApplicationInsightsAgent_EXTENSION_VERSION",
           "XDT_MicrosoftApplicationInsights_Mode", "XDT_MicrosoftApplicationInsights_Java",
           "XDT_MicrosoftApplicationInsights_NodeJS"]

# settings this path writes; removed on uninstall
DT_SETTING_KEYS = ["DT_CONNECTION_POINT", "DT_TENANT", "DT_TENANTTOKEN", "DT_NETWORK_ZONE",
                   "DT_TAGS", "DT_LOGSTREAM", "DT_LOGLEVELCON", "DT_FLEET_SIDECAR_VERSION",
                   "DT_FLEET_PATH", "OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES",
                   "DT_LOCALTOVIRTUALHOSTNAME"]


def resolve_oneagent_version(explicit=None):
    """Full image tag. Refuse 'latest'. Default: highest concrete tag from Docker Hub."""
    if explicit == "latest":
        raise SystemExit("refusing 'latest' — pass a concrete --oneagent-version or omit to auto-resolve")
    if explicit:
        return explicit
    url = ("https://hub.docker.com/v2/repositories/dynatrace/dynatrace-codemodules/"
           "tags?page_size=100")
    pat = re.compile(r"^\d+\.\d+\.\d+\.\d{8}-\d{6}$")
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
            data = json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"could not resolve latest codemodules tag ({e}); pass --oneagent-version")
    tags = [t["name"] for t in data.get("results", []) if pat.match(t.get("name", ""))]
    if not tags:
        raise SystemExit("no concrete codemodules version tags found; pass --oneagent-version")

    def tk(t):
        head, tail = t.rsplit(".", 1)
        a, b, c = head.split(".")
        d, e = tail.split("-")
        return (int(a), int(b), int(c), int(d), int(e))
    return max(tags, key=tk)


def _sidecar_image(version, registry):
    return f"{registry or SIDECAR_IMAGE_BASE}:{version}"


# Technologies the codemodules image actually ships, verified from the published tag
# suffixes on docker.io/dynatrace/dynatrace-codemodules (…-python, …-java, …).
# This matters because --technology is a FREE-FORM FILTER, not an enum: an unknown value
# is NOT rejected. The bootstrapper logs "technology not found", copies nothing, reports
# "OneAgent deployment has failed" -- and then STAYS ALIVE because of --keep-alive. The
# site comes up perfectly healthy and completely uninstrumented. Verified 2026-12-07
# against bootstrapper v1.4.3 / codemodules 1.337.92.
KNOWN_TECHNOLOGIES = {"java", "dotnet", "go", "nodejs", "php", "python"}


def validate_technology(tech):
    """Return a list of unknown technology tokens in a --technology value."""
    if not tech or tech == "all":
        return []
    return [t for t in (x.strip() for x in tech.split(",")) if t and t not in KNOWN_TECHNOLOGIES]


def _sidecar_startup(tech, debug=False):
    """Build the bootstrapper's startUpCommand.

    Verified against dynatrace-bootstrapper 1.337.92 (`serverless --help`):
      --keep-alive  REQUIRED; without it the process exits after deploying and Azure
                    treats the sidecar as crashed, cancelling the whole site startup.
      --technology  free-form comma-separated FILTER, not an enum. An unknown value is
                    not rejected -- it simply matches no files, so the agent never lands
                    and the app comes up silently uninstrumented.
      --debug       verbose logging; the only way to see why a deploy failed."""
    cmd = "serverless --keep-alive --target /home/dynatrace/"
    if tech and tech != "all":
        cmd += f" --technology={tech}"
    if debug:
        cmd += " --debug"
    return cmd


def _effective_tech(app, args, warn=False):
    """Dynatrace --technology for the bootstrapper: explicit flag > image-name hint > 'all'.
    'all' works but downloads EVERY code module, which is markedly slower onto the SMB
    /home mount — slow enough that a restart can race it and leave the app uninstrumented.
    Warn when we land on it so the operator can pin the runtime."""
    if args.technology:
        bad = validate_technology(args.technology)
        if bad and warn:
            log(f"    [{app['name']}] !! --technology='{args.technology}' contains unknown "
                f"token(s) {bad}. The bootstrapper does NOT reject these: it copies nothing, "
                f"logs 'technology not found', and KEEPS RUNNING — the app starts healthy and "
                f"completely UNINSTRUMENTED. Valid: "
                f"{', '.join(sorted(KNOWN_TECHNOLOGIES))}.", err=True)
        return args.technology
    hint = app.get("sidecar", {}).get("technology_hint")
    if hint:
        return hint
    if warn:
        img = app.get("sidecar", {}).get("main_image", "") or "(unknown image)"
        log(f"    [{app['name']}] no runtime inferred from image '{img}' -> using "
            f"--technology=all (downloads ALL code modules; slower bootstrap, and a restart "
            f"can race it). Pass --technology <java|nodejs|dotnet|php|go> or --technology-map.",
            err=True)
    return "all"


_REG_CREDS_CACHE = {}


def _password_from_stdin(args):
    """Read the registry password from stdin so it never lands in argv (visible in `ps`)
    or shell history. Used with --registry-password-stdin."""
    if not getattr(args, "registry_password_stdin", False):
        return ""
    if getattr(args, "_stdin_pw", None) is not None:
        return args._stdin_pw
    import getpass
    try:
        pw = (getpass.getpass("Registry password (input hidden): ") if sys.stdin.isatty()
              else sys.stdin.readline().rstrip("\n"))
    except Exception:  # noqa: BLE001
        pw = ""
    args._stdin_pw = pw
    return pw


def load_registry_creds(args):
    """Registry pull credentials for a converted MAIN container, in priority order:
      1. --registry-user / --registry-password (explicit, e.g. materialized inline)
      2. --registry-creds-file  (JSON: {"registryUser": "...", "registryPassword": "..."})
      3. creds.json keys registryUser / registryPassword
    Returns (user, password) or ("", ""). The file is intended to be populated from Key
    Vault at deploy time and kept OUT of git (see .gitignore); the value is never logged.
    Typical fleet use: one shared JFrog user/password covers every app."""
    u = getattr(args, "registry_user", None)
    p = getattr(args, "registry_password", None) or _password_from_stdin(args)
    if u and p:
        return u, p
    path = getattr(args, "registry_creds_file", None)
    if not path:
        cj = getattr(args, "creds", None)
        if cj and os.path.exists(cj):
            path = cj
    if not path:
        return "", ""
    if path in _REG_CREDS_CACHE:
        return _REG_CREDS_CACHE[path]
    try:
        with open(path) as fh:
            d = json.load(fh)
        c = d.get("credentials", d)
        u = c.get("registryUser") or c.get("registry_user") or ""
        p = c.get("registryPassword") or c.get("registry_password") or ""
        if u and p:
            mode = os.stat(path).st_mode & 0o077
            if mode:
                log(f"[warn] {path} is group/other-readable — it holds a registry password; "
                    f"chmod 600 it.", err=True)
            vlog(f"[registry] credentials loaded from {path} (user={u}, password=<redacted>)")
    except Exception as e:  # noqa: BLE001
        log(f"[warn] could not read registry creds from {path}: {redact(str(e))[:100]}", err=True)
        u = p = ""
    _REG_CREDS_CACHE[path] = (u, p)
    return u, p


_KV_SECRET_CACHE = {}


def _az_error_summary(exc, limit=220):
    """The INFORMATIVE part of an az failure. Taking the last line is wrong — az prints a
    JSON error body whose last line is just '}', which hides the actual reason."""
    txt = redact(str(exc))
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    # prefer a line that actually states the problem
    for needle in ("ERROR:", "not authorized", "does not have", "AccessDenied",
                   "denied", "\"message\"", "message", "Forbidden", "forbidden",
                   "Unauthorized", "not found", "NotFound", "Caller"):
        for l in lines:
            if needle in l and len(l) > 12:
                return l[:limit]
    meaningful = [l for l in lines if l not in ("{", "}", "[", "]") and len(l) > 3]
    return (meaningful[-1] if meaningful else (lines[0] if lines else "unknown error"))[:limit]


def resolve_kv_secret(vault, name):
    """Fetch a secret value with the caller's own az identity. Cached per (vault, secret)
    so a fleet run hits Key Vault once, not once per app. Value is never logged."""
    key = (vault, name)
    if key in _KV_SECRET_CACHE:
        return _KV_SECRET_CACHE[key]
    try:
        out = core.run_az(["keyvault", "secret", "show", "--vault-name", vault,
                           "--name", name, "--query", "value", "-o", "tsv"], timeout=60)
        val = (out if isinstance(out, str) else str(out or "")).strip()
    except Exception as e:  # noqa: BLE001
        log(f"[warn] could not read secret '{name}' from vault '{vault}': "
            f"{_az_error_summary(e)}", err=True)
        log(f"         common causes: the vault uses RBAC and your identity lacks "
            f"'Key Vault Secrets User'; an access-policy vault without a 'get' policy for "
            f"you; the vault's firewall/private endpoint blocks this host; or you are "
            f"logged into a different tenant. Check: "
            f"az keyvault secret show --vault-name {vault} --name {name}", err=True)
        val = ""
    _KV_SECRET_CACHE[key] = val
    return val


def registry_creds_for(app, args):
    """Registry pull credentials for this app, in priority order:
      1. --registry-user / --registry-password
      2. --registry-creds-file  /  creds.json registryUser+registryPassword
      3. --resolve-kv-creds: read the app's OWN DOCKER_REGISTRY_SERVER_* settings and, when
         a value is an @Microsoft.KeyVault(...) reference, fetch it from Key Vault with the
         caller's az identity. Literal values are used as-is.
    Returns (user, password) or ("", "")."""
    u, p = load_registry_creds(args)
    if u and p:
        return u, p
    if not getattr(args, "resolve_kv_creds", False):
        return "", ""
    st = app.get("app_settings", {}) or {}
    raw_u = st.get("DOCKER_REGISTRY_SERVER_USERNAME", "") or ""
    raw_p = st.get("DOCKER_REGISTRY_SERVER_PASSWORD", "") or ""

    def _val(raw, what):
        if not raw:
            return ""
        v, n = parse_kv_ref(raw)
        if v and n:
            vlog(f"[{app['name']}] resolving registry {what} from Key Vault "
                 f"(vault={v}, secret={n})")
            return resolve_kv_secret(v, n)
        if _KV_REF.search(raw):              # a reference we could not parse
            log(f"[warn] [{app['name']}] registry {what} is a Key Vault reference that "
                f"could not be parsed; pass --registry-{what} explicitly", err=True)
            return ""
        return raw                            # literal value
    return _val(raw_u, "user"), _val(raw_p, "password")


def _registry_auth_props(args):
    """Map --registry-auth to sitecontainer authType + identity fields."""
    ra = (args.registry_auth or "anonymous")
    if ra == "anonymous":
        return {"authType": "Anonymous"}
    if ra == "system-identity":
        return {"authType": "SystemIdentity"}
    if ra.startswith("user-assigned:"):
        return {"authType": "UserAssigned", "userManagedIdentityClientId": ra.split(":", 1)[1]}
    raise SystemExit(f"--registry-auth must be anonymous | system-identity | user-assigned:<clientId> (got {ra})")


def _dt_settings(app, conn, args, version, tenant_token=None):
    name = app["name"]
    tags = [f"azure.app_service_name={name}", "managed-by=dt-fleet",
            f"env={args.env_tag}", "dt-path=sidecar"]
    for t in (args.set_host_tag or []):
        tags.append(t.format(name=name, rg=app["resource_group"], sub=app["subscription_id"]))
    s = {
        "DT_CONNECTION_POINT": conn["connection_point"],
        "DT_TENANT": conn["tenant"],
        "DT_TENANTTOKEN": tenant_token or conn["tenant_token"],
        "DT_TAGS": " ".join(tags),
        "DT_LOGSTREAM": "stdout",
        "DT_LOGLEVELCON": "INFO",
        "DT_FLEET_SIDECAR_VERSION": version,
        "DT_FLEET_PATH": "sidecar",
    }
    if conn.get("network_zone"):
        s["DT_NETWORK_ZONE"] = conn["network_zone"]
    # Naming / enrichment — parity with the code path: the Dynatrace SERVICE entity is
    # named after the App Service site by default (override with --service-name), so code
    # and container apps are named consistently. NOTE: applying this to an already-reporting
    # container app renames its service entity (new entity, history starts fresh) — deploy
    # warns per app when that will happen.
    fmt = dict(name=name, rg=app["resource_group"], sub=app["subscription_id"])
    s["OTEL_SERVICE_NAME"] = (args.service_name.format(**fmt)
                              if getattr(args, "service_name", None) else name)
    if getattr(args, "otel_resource_attributes", None):
        s["OTEL_RESOURCE_ATTRIBUTES"] = args.otel_resource_attributes
    if getattr(args, "host_name", None):
        s["DT_LOCALTOVIRTUALHOSTNAME"] = args.host_name.format(**fmt)
    return s


def _gate(app, args):
    """Return (blocked_status, detail) if the app should not proceed, else (None, None)."""
    status = app.get("sidecar_status")
    reason = app.get("sidecar_reason", "")
    if status in ("unsupported-runtime", "unsupported-compose", "unsupported-sku", "not-container"):
        return "skipped", reason
    if status == "needs-input":
        return "needs-input", reason
    if status == "instrumented" and not args.force:
        return "skipped", "already has a Dynatrace sidecar (use --force to re-apply)"
    if status == "needs-conversion" and not getattr(args, "allow_convert", False):
        return "needs-conversion", "legacy DOCKER| container — pass --allow-convert to convert to sitecontainers"
    if status == "needs-storage" and not args.enable_storage:
        return "needs-storage", "WEBSITES_ENABLE_APP_SERVICE_STORAGE is not true — pass --enable-storage"
    if status == "needs-review" and not args.allow_alpine:
        return "needs-review", "Alpine/musl image — sidecar musl support unverified; pass --allow-alpine to proceed"
    return None, None


def _agent_laid_down(app):
    """True if the bootstrapper has written liboneagentproc.so to the shared mount, False
    if not yet, None if the mount is unreadable (SCM IP-restricted). Checks the lib64 dir
    listing (light) rather than downloading the .so."""
    raw = core.kudu_get(app, "dynatrace/oneagent/active/agent/lib64/")
    if raw is None:
        return False if core.kudu_get(app, "") is not None else None
    try:
        return any(x.get("name") == "liboneagentproc.so" for x in json.loads(raw))
    except Exception:  # noqa: BLE001
        return False


def _agent_deployed_per_log(app):
    """Second, independent signal that the agent landed: the bootstrapper's own success
    line in the platform container log, read over ARM.

    Why this matters:
      * It works when SCM/Kudu is IP-restricted -- exactly the environments where the
        filesystem check returns None and we would otherwise sleep blind.
      * It closes a race: the Kudu poll runs every 15s, so the agent can land moments
        after the last poll and before the deadline, which previously failed a deploy
        that had in fact succeeded (observed 01:25:25 deploy vs 01:25:36 give-up).

    Returns True (deployed), False (log readable, no success line), None (no log)."""
    txt = arm_container_logs(app)
    if not txt:
        return None
    tail = txt.splitlines()[-500:]
    ok = bad = -1
    for i, ln in enumerate(tail):
        if "OneAgent has been successfully deployed" in ln:
            ok = i
        elif "OneAgent deployment has failed" in ln:
            bad = i
    return ok > bad if ok >= 0 else False


def _warm_up(app, tries=2):
    """Send a request to the app's public URL to FORCE its containers to start.

    With `alwaysOn=false` -- the default on new App Services, and very common on
    Basic/Standard plans -- Azure unloads an idle site and `az webapp restart` does NOT
    bring the containers up. They start on the first incoming HTTP request. Verified
    2026-12-07: a restart at 23:10:44 left the bootstrapper unstarted; it ran at 23:22:27,
    the moment traffic first arrived.

    Without this, the wait for the agent times out on every Always-On-off app and the
    deploy either fails or (previously) silently proceeded uninstrumented."""
    try:
        core.app_http_ok(app, tries=tries, delay=5)
    except Exception as e:  # noqa: BLE001 — warm-up is best effort, never fatal
        vlog(f"[{app.get('name')}] warm-up request failed: {type(e).__name__}")


def _wait_sidecar(app, args):
    """Wait until the bootstrapper has actually laid down the agent on /home (not a blind
    sleep — the download to SMB-mounted /home can far exceed a fixed guess, and restarting
    before it finishes leaves the app un-instrumented). Polls the shared mount up to
    --sidecar-wait; falls back to a blind sleep only when SCM/Kudu is unreachable.
    Returns True (agent present), False (timed out), or None (couldn't check)."""
    name = app["name"]
    fs_readable = _agent_laid_down(app) is not None
    if not fs_readable:
        log(f"    [{name}] (SCM unreadable — polling the bootstrapper's log over ARM instead)")
    always_on = bool(app.get("sidecar", {}).get("always_on"))
    if not always_on:
        log(f"    [{name}] alwaysOn=false — sending a warm-up request so the containers "
            f"actually start (a restart alone will not start an idle site)")
    _warm_up(app)
    deadline = args.sidecar_wait
    waited = 0
    while waited < deadline:
        if fs_readable and _agent_laid_down(app) is True:
            log(f"    [{name}] agent laid down after ~{waited}s")
            return True
        if _agent_deployed_per_log(app) is True:
            log(f"    [{name}] bootstrapper reports the agent deployed (after ~{waited}s, via ARM log)")
            return True
        step = min(15, deadline - waited)
        time.sleep(step)
        waited += step
        if not always_on and waited % 60 < 15:
            _warm_up(app, tries=1)   # keep an Always-On-off site awake while we wait
    # Final check before failing: the agent may have landed between the last poll and
    # the deadline. Re-read both signals once rather than fail a deploy that worked.
    if (fs_readable and _agent_laid_down(app) is True) or _agent_deployed_per_log(app) is True:
        log(f"    [{name}] agent confirmed on the final check (landed near the deadline)")
        return True
    if not fs_readable and _agent_deployed_per_log(app) is None:
        log(f"    [{name}] neither /home nor the container log is readable — cannot confirm; "
            f"verify will tell the truth", err=True)
        return None
    log(f"    [{name}] WARNING: agent not yet on /home after {deadline}s "
        f"(bootstrapper slow — try a larger --sidecar-wait or a specific --technology); "
        f"verify will tell the truth", err=True)
    return False


# Platform-log markers that mean the sidecar (or the site) failed to start. These are
# emitted by Azure's container host, so they are visible over ARM even when SCM is blocked.
_FAIL_MARKERS = [
    ("ContainerStartupFailure",            "container did not complete startup"),
    ("terminated during site startup",     "a site container exited during startup"),
    # NOTE: "CancellingStartup"/"SiteStartupCancelled" alone is NOT a failure -- Azure
    # logs it on every ordinary restart ("Site stopped manually or container terminated",
    # DetailsLevel: WARN). Only treat it as a failure when it carries a real error.
    ("CancellingStartup",                  "Azure cancelled the site startup"),
    ("Failed to pull image",               "image pull failed"),
    ("Image pull failed",                  "image pull failed"),
    ("ImagePullFailure",                   "image pull failed"),
    ("did not respond to startup probe",   "startup probe timed out"),
    ("SiteStartupProbeFailure",            "startup probe failed"),
]


def sidecar_failure_report(app, args, since_marker=None):
    """Inspect the platform container log for evidence the sidecar failed.

    There are TWO distinct failure classes and they need different handling:

    A. SITE DOWN -- the bootstrapper exited, so Azure cancelled the whole site startup
       and killed the main container too (sitecontainers is all-or-nothing). Loud and
       obvious: the app is offline.

    B. SILENT -- the bootstrapper FAILED to deploy the agent but stayed running because
       of --keep-alive. The site comes up perfectly healthy and entirely uninstrumented.
       Nothing in Azure's own signals shows a problem. This is the dangerous one, and the
       only evidence is the bootstrapper's own stdout, e.g. a bad --technology value:
           {"level":"info", "msg":"technology not found","tech":"pyhton"}
           {"level":"error","msg":"OneAgent deployment has failed", ...}

    Returns (failed, reason, evidence). `reason` is prefixed SITE-DOWN / UNINSTRUMENTED."""
    txt = arm_container_logs(app)
    if not txt:
        return False, "", []

    sc = (getattr(args, "sidecar_name", "") or "dynatrace-bootstrapper")
    tail = [ln.strip() for ln in txt.splitlines() if ln.strip()][-500:]

    site_down, silent, evidence = "", "", []

    # VERIFIED 2026-12-07 (bootstrapper v1.4.3): the bootstrapper NEVER self-exits on a
    # deployment failure -- every failure path still ends in "Running in keep-alive mode".
    # Therefore "sidecar terminated during site startup" does NOT mean the sidecar is at
    # fault: Azure tore it down because ANOTHER container (usually main, failing its
    # warm-up probe) cancelled the site startup. Say so, instead of blaming the sidecar.
    bootstrapper_alive = any("keep-alive mode" in ln for ln in tail)

    # ---- Class A: Azure platform events ----
    for ln in tail:
        low = ln.lower()
        if ("site stopped manually" in low or "detailslevel: warn" in low) \
                and "containerstartupfailure" not in low:
            continue        # ordinary restart chatter, not a failure
        for marker, human in _FAIL_MARKERS:
            if marker.lower() in low:
                evidence.append(ln[:400])
                if not site_down:
                    site_down = f"{human} (sidecar '{sc}')" if sc.lower() in low else human
                break

    # ---- Class B: the bootstrapper's own structured log ----
    deployed_ok = False
    for ln in tail:
        if "OneAgent has been successfully deployed" in ln:
            deployed_ok = True
        if "OneAgent deployment has failed" in ln:
            # Keep a more specific diagnosis (e.g. a bad --technology) if we already have one.
            if not silent:
                silent = "bootstrapper could not deploy the agent (app will run UNINSTRUMENTED)"
            evidence.append(ln[:400])
        if "is not a symlink" in ln:
            # A half-completed purge (rm cannot delete files held open by the running
            # app) can leave /home/dynatrace/oneagent/active as a DIRECTORY. The
            # bootstrapper then refuses to deploy on every subsequent run, permanently.
            silent = ("/home/dynatrace/oneagent/active is a DIRECTORY, not a symlink — "
                      "a previous purge/copy left corrupt state and the bootstrapper will "
                      "refuse to deploy until it is removed. Fix: stop the app, delete "
                      "/home/dynatrace, start it, then redeploy "
                      "(uninstall --purge-agent now does this automatically)")
            evidence.append(ln[:400])
        if "technology not found" in ln:
            m = re.search(r'"tech"\s*:\s*"([^"]*)"', ln)
            bad = m.group(1) if m else "?"
            silent = (f"--technology='{bad}' matched no code module "
                      f"(valid: {', '.join(sorted(KNOWN_TECHNOLOGIES))}) — agent NOT deployed")
            evidence.append(ln[:400])
        if '"level":"error"' in ln and ("bootstrapper" in ln or "OneAgent" in ln or "codemodule" in ln.lower()):
            evidence.append(ln[:400])
            if not silent:
                silent = "bootstrapper logged an error"

    # A successful deploy later in the log supersedes an earlier failure (retry/restart).
    if deployed_ok and silent and not site_down:
        last_ok = max(i for i, ln in enumerate(tail) if "successfully deployed" in ln)
        last_bad = max((i for i, ln in enumerate(tail)
                        if "deployment has failed" in ln or "technology not found" in ln),
                       default=-1)
        if last_ok > last_bad:
            silent, evidence = "", [e for e in evidence if "technology not found" not in e
                                    and "deployment has failed" not in e]

    reason = ""
    if site_down:
        reason = f"SITE-DOWN: {site_down}"
        if bootstrapper_alive and "terminated during site startup" in " ".join(tail).lower():
            reason += ("  [NOTE: the bootstrapper reached keep-alive, so it did not fail on "
                       "its own — Azure cancelled the site startup, most likely because the "
                       "MAIN container failed its warm-up probe. Check the main container, "
                       "its target port, and WEBSITES_CONTAINER_START_TIME_LIMIT.]")
    elif silent:
        reason = f"UNINSTRUMENTED: {silent}"

    seen, ev = set(), []
    for h in evidence:
        k = h[26:]
        if k not in seen:
            seen.add(k); ev.append(h)
    return bool(reason), reason, ev[:12]


def sidecar_site_state(app):
    """'Running' / 'Stopped' / '' — Azure STOPS a site after repeated startup failures."""
    site = core.arm_resource("GET", app["id"], subscription=app.get("subscription_id"))
    if isinstance(site, dict):
        return (site.get("properties", {}) or {}).get("state", "") or ""
    return ""


def sidecar_deploy_one(app, creds, conn, args):
    name, rg = app["name"], app["resource_group"]
    r = app.get("sidecar", {})
    result = {"name": name, "rg": rg, "status": "", "detail": ""}

    # Legacy DOCKER| conversion (Phase 3): with --allow-convert, convert to sitecontainers
    # first, then re-read readiness so the normal flow continues. Without it, _gate blocks.
    if app.get("sidecar_status") == "needs-conversion" and getattr(args, "allow_convert", False) \
            and not args.what_if:
        # Conversion-risk preflight: hard-stop on any unresolved 'block' risk (e.g. unknown
        # port), log 'warn'/'info' so the operator sees them before the app is mutated.
        _have_port = (getattr(args, "target_port", None)
                      or getattr(args, "default_target_port", None))
        _have_creds = all(registry_creds_for(app, args))
        blocks = [m for code, sev, m in r.get("conversion_risks", [])
                  if sev == "block"
                  and not (code == "port" and _have_port)
                  and not (code == "registry" and _have_creds)]
        if blocks:
            result["status"] = "needs-input"
            result["detail"] = "conversion blocked — " + "; ".join(blocks)
            return result
        for code, sev, m in r.get("conversion_risks", []):
            if not (code == "port" and _have_port) and not (code == "registry" and _have_creds):
                log(f"    [{name}] convert-risk [{sev}] {code}: {m}",
                    err=(sev in ("block", "warn")))
        try:
            convert_legacy_to_sitecontainers(app, args)
            sidecar_readiness(app, args.sidecar_name)   # re-classify post-conversion
            r = app.get("sidecar", {})
        except Exception as e:  # noqa: BLE001
            result["status"] = "error"
            result["detail"] = f"conversion failed: {redact(str(e))}"
            return result

    blocked, detail = _gate(app, args)
    if blocked:
        result["status"], result["detail"] = blocked, detail
        return result

    version = args._resolved_version
    tech = _effective_tech(app, args, warn=True)
    image = _sidecar_image(version, args.image_registry)
    startup = _sidecar_startup(tech, getattr(args, 'sidecar_debug', False))
    status = app.get("sidecar_status")

    if args.what_if:
        acts = []
        if status == "needs-conversion" and getattr(args, "allow_convert", False):
            acts.append(f"CONVERT legacy DOCKER| -> sitecontainers (main={r.get('main_image','?')})")
        if status == "needs-storage":
            acts.append("set WEBSITES_ENABLE_APP_SERVICE_STORAGE=true")
        if args.disable_app_insights and r.get("app_insights"):
            acts.append("remove App Insights settings")
        acts.append(f"write DT_* (tenant {conn['tenant']})")
        acts.append(f"PUT sidecar '{args.sidecar_name}' <- {image}  startup='{startup}'")
        acts.append("set LD_PRELOAD + restart")
        result["status"] = "would-deploy"
        result["detail"] = f"tech={tech} | " + " | ".join(acts)
        return result

    try:
        extra = {}
        if status == "needs-storage" and args.enable_storage:
            orig = r.get("app_service_storage")
            extra["DT_FLEET_ORIG_STORAGE"] = "" if orig == "absent" else orig
            extra["WEBSITES_ENABLE_APP_SERVICE_STORAGE"] = "true"
        if args.disable_app_insights and r.get("app_insights"):
            stash = {k: app["app_settings"][k] for k in AI_KEYS if k in app.get("app_settings", {})}
            if stash:
                extra["DT_FLEET_ORIG_APPINSIGHTS"] = json.dumps(stash)
                log(f"    [{name}] removing {len(stash)} App Insights setting(s)...")
                core.arm_delete_appsettings(app, list(stash.keys()))

        # Renaming guard: an already-instrumented app that has no OTEL_SERVICE_NAME yet is
        # currently reporting under Dynatrace's derived name; writing one renames it.
        if r.get("dt_instrumented") and not (app.get("app_settings") or {}).get("OTEL_SERVICE_NAME"):
            _svc = (args.service_name.format(name=name, rg=rg, sub=app["subscription_id"])
                    if getattr(args, "service_name", None) else name)
            log(f"    [{name}] NOTE: setting OTEL_SERVICE_NAME='{_svc}' renames this app's "
                f"Dynatrace service entity (history starts fresh on the new entity).", err=True)
        token = None
        if args.keyvault_ref:
            log(f"    [{name}] storing tenant token in Key Vault '{args.keyvault_ref}'...")
            token = kv_secret_ref(args.keyvault_ref, name, conn["tenant_token"])
        settings = _dt_settings(app, conn, args, version, tenant_token=token)
        settings.update(extra)
        log(f"    [{name}] 1/6 writing {len(settings)} DT_* app setting(s) (no LD_PRELOAD yet)...")
        core.arm_set_appsettings(app, settings)

        log(f"    [{name}] 2/6 PUT sidecar '{args.sidecar_name}' <- {image}...")
        props = {"image": image, "isMain": False, "startUpCommand": startup}
        props.update(_registry_auth_props(args))
        if _sc_call("PUT", app, f"/sitecontainers/{args.sidecar_name}",
                    {"properties": props}) is None:
            raise RuntimeError("sitecontainers PUT failed")

        # A newly-PUT sitecontainer is NOT started by Azure until the site recycles, and
        # Azure's own lazy recycle takes ~3 minutes. Waiting for the agent before that
        # restart means waiting for something that cannot happen yet. Measured
        # 2026-12-07: PUT 23:01:12 -> Azure began pulling the sidecar image at 23:04:28.
        # Restart explicitly so the bootstrapper starts now, not in three minutes.
        log(f"    [{name}] 3/6 restart to START the new sidecar (Azure will not run it until the site recycles)...")
        core.arm_restart(app)

        log(f"    [{name}] 4/6 waiting for bootstrapper to lay down the agent (up to {args.sidecar_wait}s)...")
        laid = _wait_sidecar(app, args)
        if laid is False and not getattr(args, "ignore_missing_agent", False):
            # We COULD read the mount and the agent is not there. Setting LD_PRELOAD now
            # would point at a file that does not exist: the app would start healthy and
            # silently uninstrumented. Fail loudly instead of papering over it.
            failed, reason, evidence = sidecar_failure_report(app, args)
            raise RuntimeError(
                f"agent never appeared at /home/dynatrace after {args.sidecar_wait}s"
                + (f" — {reason}" if reason else
                   " — no bootstrapper error found in the container log; try --sidecar-debug")
                + (" | " + " | ".join(evidence[:3]) if evidence else ""))

        log(f"    [{name}] 5/6 set LD_PRELOAD...")
        core.arm_set_appsettings(app, {"LD_PRELOAD": DT_LIB_PATH})
        # Two restarts (per the Dynatrace doc). The agent is written to the SMB-mounted
        # /home by the bootstrapper, which can lag; restart #1 may race it. Restart #2,
        # after a settle window, guarantees the app process preloads the now-present .so.
        log(f"    [{name}] 6/6 restart to run the app under the agent + settle {args.restart_wait}s...")
        core.arm_restart(app)
        if args.parallel > 1:
            time.sleep(args.restart_wait)
        else:
            core.sleep_with_heartbeat(args.restart_wait, f"[{name}] instrument restart")

        # --- POSTFLIGHT: never report success for an app we may have just taken down. ---
        # A sitecontainers app is all-or-nothing: if the bootstrapper exits, Azure cancels
        # the whole site startup and kills the main container too. Check before claiming
        # success, and shout if it failed.
        settle = max(30, int(getattr(args, "postflight_wait", 60)))
        log(f"    [{name}] postflight: checking the site actually came back (~{settle}s)...")
        time.sleep(settle)
        failed, reason, evidence = sidecar_failure_report(app, args)
        state = sidecar_site_state(app)
        if state.lower() == "stopped":
            failed = True
            reason = reason or "Azure STOPPED the site after repeated startup failures"
        elif failed and reason.startswith("SITE-DOWN"):
            # A startup cancellation during our own restart churn is often transient and
            # self-heals on the next cold start. The log alone cannot tell "it died" from
            # "it died once and recovered" -- so ask the app. If it is serving, this was
            # noise, and reporting a failure here would trigger a needless rollback.
            if core.app_http_ok(app, tries=3, delay=15):
                log(f"    [{name}] postflight: saw a startup cancellation in the log, but the "
                    f"app IS serving — treating as transient, not a failure", err=True)
                for ln in evidence[:3]:
                    log(f"    [{name}]   | {ln[:160]}", err=True)
                failed, reason, evidence = False, "", []
        if failed:
            result["status"] = "sidecar-failed"
            result["detail"] = reason
            result["evidence"] = evidence
            result["site_state"] = state
            log("", err=True)
            log("  " + "!" * 72, err=True)
            log(f"  !! SIDECAR FAILURE on {name}", err=True)
            log(f"  !! {reason}", err=True)
            log(f"  !! site state: {state or 'unknown'}", err=True)
            if evidence:
                log("  !! platform log evidence:", err=True)
                for ln in evidence:
                    log(f"  !!    {ln}", err=True)
            if not getattr(args, "sidecar_debug", False):
                log("  !! re-run with --sidecar-debug for the bootstrapper's own output", err=True)
            log(f"  !! RECOVER:  python3 dt_appservice_sidecar.py uninstall "
                f"--subscription {app['subscription_id']} --app-service-name {name} "
                f"--rest --yes --revert-conversion", err=True)
            log("  " + "!" * 72, err=True)
            log("", err=True)
            return result

        result["status"] = "deployed"
        result["detail"] = f"sidecar {version} tech={tech}"
        if state:
            result["site_state"] = state
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


def sidecar_verify_one(app, creds, args):
    """ARM-side (sidecar present + LD_PRELOAD + tenant) AND Dynatrace-side (process group
    by azure.app_service_name tag) + HTTP health."""
    name = app["name"]
    res = {"name": name, "verdict": "", "detail": ""}
    # re-read current state
    sidecar_readiness(app, args.sidecar_name)
    r = app["sidecar"]
    settings = app.get("app_settings", {})
    az_ok = r.get("dt_instrumented") and settings.get("LD_PRELOAD") == DT_LIB_PATH
    healthy = core.app_http_ok(app)
    az_part = ("sidecar present + LD_PRELOAD set" if az_ok else
               "sidecar/LD_PRELOAD NOT fully set")
    # Dynatrace side
    dt_state, dt_detail = "skipped", "no dtApiToken/dtctl"
    if not args.no_dt_check and creds:
        dt_state, dt_detail = core.dt_confirm(app, creds, args.dt_timeout, not args.no_traffic)
    if dt_state == "present":
        res["verdict"] = "CONFIRMED (Azure + Dynatrace)" if az_ok else "CONFIRMED (Dynatrace)"
    elif az_ok and healthy:
        res["verdict"] = "INSTRUMENTED (sidecar up)"
    elif az_ok and not healthy:
        res["verdict"] = "sidecar set but app NOT serving HTTP"
    else:
        res["verdict"] = "NOT instrumented"
    res["detail"] = f"{az_part}; app {'up' if healthy else 'DOWN'} | Dynatrace: {dt_detail}"
    return res


def sidecar_uninstall_one(app, args, force_revert=False):
    """Remove the Dynatrace sidecar + settings. `force_revert` additionally undoes a
    legacy->sitecontainers conversion WE performed (stashed DT_FLEET_ORIG_LINUXFX) even
    without --revert-conversion: used by auto-rollback, where leaving a broken app in
    converted mode (e.g. a wrong targetPort) would defeat the purpose of rolling back."""
    name, rg = app["name"], app["resource_group"]
    result = {"name": name, "rg": rg, "status": "", "detail": ""}
    sidecar_readiness(app, args.sidecar_name)
    settings = app.get("app_settings", {})
    if args.what_if:
        result["status"] = "would-uninstall"
        result["detail"] = f"delete sidecar '{args.sidecar_name}', remove DT_* + LD_PRELOAD"
        return result
    try:
        # 1. delete the sidecar container
        log(f"    [{name}] 1/4 deleting sidecar '{args.sidecar_name}'...")
        _sc_call("DELETE", app, f"/sitecontainers/{args.sidecar_name}")
        # 2. settings to remove: DT_* + LD_PRELOAD (only if it's ours)
        remove = list(DT_SETTING_KEYS)
        if settings.get("LD_PRELOAD") == DT_LIB_PATH:
            remove.append("LD_PRELOAD")
        # 3. restore stashed originals
        restore = {}
        if "DT_FLEET_ORIG_STORAGE" in settings:
            if settings["DT_FLEET_ORIG_STORAGE"]:
                restore["WEBSITES_ENABLE_APP_SERVICE_STORAGE"] = settings["DT_FLEET_ORIG_STORAGE"]
            else:
                remove.append("WEBSITES_ENABLE_APP_SERVICE_STORAGE")
            remove.append("DT_FLEET_ORIG_STORAGE")
        if "DT_FLEET_ORIG_APPINSIGHTS" in settings:
            try:
                restore.update(json.loads(settings["DT_FLEET_ORIG_APPINSIGHTS"]))
            except Exception:  # noqa: BLE001
                pass
            remove.append("DT_FLEET_ORIG_APPINSIGHTS")
        # optional: revert a sitecontainers conversion back to the original DOCKER| mode
        reverted = ""
        _want_revert = force_revert or getattr(args, "revert_conversion", False)
        if _want_revert and not settings.get("DT_FLEET_ORIG_LINUXFX"):
            # Asked to revert but we have no stashed original: the app was converted by a
            # run whose stash is gone (or converted outside this tool). Silently skipping
            # leaves the app in sitecontainers mode — say so and give the manual fallback.
            cur_fx = ""
            cfg = core.arm_resource("GET", app["id"], "/config/web",
                                    subscription=app["subscription_id"])
            if isinstance(cfg, dict):
                cur_fx = (cfg.get("properties", {}) or {}).get("linuxFxVersion", "")
            if str(cur_fx).lower() == "sitecontainers":
                log(f"    [{name}] WARNING: --revert-conversion requested but no "
                    f"DT_FLEET_ORIG_LINUXFX stash exists, so the app is STILL in "
                    f"sitecontainers mode. Revert it with: az webapp sitecontainers convert "
                    f"--mode docker -g {rg} -n {name}", err=True)
        if _want_revert and settings.get("DT_FLEET_ORIG_LINUXFX"):
            orig_fx = settings["DT_FLEET_ORIG_LINUXFX"]
            log(f"    [{name}] reverting conversion -> linuxFxVersion='{orig_fx}'...")
            core.arm_resource("PATCH", app["id"], "/config/web",
                              body={"properties": {"linuxFxVersion": orig_fx,
                                                   "appCommandLine": settings.get("DT_FLEET_ORIG_STARTUP", "")}},
                              subscription=app["subscription_id"])
            remove += ["DT_FLEET_ORIG_LINUXFX", "DT_FLEET_ORIG_STARTUP"]
            # Microsoft's own `sitecontainers convert --mode docker` removes the container
            # resources; leave none behind so the app matches its pre-conversion shape.
            _sc_call("DELETE", app, "/sitecontainers/main")
            reverted = f"; reverted to {orig_fx} (main sitecontainer removed)"
        log(f"    [{name}] 2/4 removing {len(remove)} setting(s)"
            + (f", restoring {len(restore)}" if restore else "") + "...")
        core.arm_delete_appsettings(app, remove)
        if restore:
            core.arm_set_appsettings(app, restore)
        app["_revert_note"] = reverted
        log(f"    [{name}] 3/4 restart...")
        if getattr(args, "purge_agent", False):
            core.purge_agent_home(app)
        core.arm_ensure_running(app)
        pruned = prune_old_versions(app, keep=None) if getattr(args, "prune_old_versions", False) else 0
        tail = (f"; pruned {pruned} version dir(s)" if pruned
                else " (note: /home/dynatrace agent files remain on shared storage)")
        log(f"    [{name}] 4/4 done{tail}")
        result["status"] = "uninstalled"
        result["detail"] = f"removed sidecar + {len(remove)} setting(s){app.get('_revert_note','')}{(' + pruned ' + str(pruned)) if pruned else ''}"
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


# =========================================================================== Phase 3
# Legacy DOCKER| -> sitecontainers conversion, and the `update` action. Conversion is the
# riskiest operation here: require --allow-convert AND --yes, force --parallel 1, and
# stash originals so --revert-conversion can restore the DOCKER| app.

def _wait_app_healthy(app, timeout=120):
    for _ in range(max(1, timeout // 10)):
        if core.app_http_ok(app, tries=1, delay=0):
            return True
        time.sleep(10)
    return core.app_http_ok(app, tries=1, delay=0)


def convert_legacy_to_sitecontainers(app, args):
    """Turn a legacy `linuxFxVersion=DOCKER|<img>` app into sitecontainers mode (main
    container PUT + linuxFxVersion flip) so a sidecar can attach. Stashes the original
    linuxFxVersion + appCommandLine for --revert-conversion. Raises on failure."""
    s = app["subscription_id"]
    name = app["name"]
    settings = app.get("app_settings", {}) or {}
    cfg = core.arm_resource("GET", app["id"], "/config/web", subscription=s)
    cp = cfg.get("properties", {}) if isinstance(cfg, dict) else {}
    linux_fx = cp.get("linuxFxVersion", "") or ""
    startup = cp.get("appCommandLine", "") or ""
    image = linux_fx.split("|", 1)[1] if "|" in linux_fx else app.get("sidecar", {}).get("main_image", "")
    if not image:
        raise RuntimeError("could not determine the container image to convert")
    # Port precedence: explicit --target-port > auto-detected (WEBSITES_PORT, else the
    # platform's own container-log detection) > --default-target-port. The deploy preflight
    # blocks when none of these yield a port, so we never silently guess 80 and mis-route.
    port = (getattr(args, "target_port", None)
            or app.get("sidecar", {}).get("target_port")
            or settings.get("WEBSITES_PORT")
            or getattr(args, "default_target_port", None))
    if not port:
        raise RuntimeError("no container port (none detected; pass --target-port or "
                           "--default-target-port)")

    props = {"image": image, "isMain": True, "targetPort": str(port)}
    if startup:
        props["startUpCommand"] = startup
    user = settings.get("DOCKER_REGISTRY_SERVER_USERNAME")
    pwd = settings.get("DOCKER_REGISTRY_SERVER_PASSWORD")
    acr_mi = str(cp.get("acrUseManagedIdentityCreds", "")).lower() == "true"
    acr_id = cp.get("acrUserManagedIdentityId") or ""
    ov_u, ov_p = registry_creds_for(app, args)
    if ov_u and ov_p:                       # explicit override wins
        props.update(authType="UserCredentials", userName=ov_u, passwordSecret=ov_p)
    elif user and pwd and not str(pwd).strip().lower().startswith("@microsoft.keyvault"):
        props.update(authType="UserCredentials", userName=user, passwordSecret=pwd)
    elif acr_mi and acr_id:
        props.update(authType="UserAssigned", userManagedIdentityClientId=acr_id)
    elif acr_mi:
        props["authType"] = "SystemIdentity"
    else:
        props["authType"] = "Anonymous"

    stash = {}
    if "DT_FLEET_ORIG_LINUXFX" not in settings:
        stash["DT_FLEET_ORIG_LINUXFX"] = linux_fx
    if "DT_FLEET_ORIG_STARTUP" not in settings:
        stash["DT_FLEET_ORIG_STARTUP"] = startup
    if stash:
        core.arm_set_appsettings(app, stash)
    log(f"    [{name}] convert: PUT main sitecontainer ({image} :{port} auth={props['authType']})...")
    if _sc_call("PUT", app, "/sitecontainers/main", {"properties": props}) is None:
        raise RuntimeError("main sitecontainer PUT failed")
    log(f"    [{name}] convert: flip linuxFxVersion DOCKER| -> sitecontainers...")
    if core.arm_resource("PATCH", app["id"], "/config/web",
                         body={"properties": {"linuxFxVersion": "sitecontainers"}},
                         subscription=s) is None:
        raise RuntimeError("linuxFxVersion flip failed")
    log(f"    [{name}] convert: waiting for the app to come back healthy...")
    _wait_app_healthy(app, 120)


def sidecar_update_one(app, args):
    name, rg = app["name"], app["resource_group"]
    result = {"name": name, "rg": rg, "status": "", "detail": ""}
    sidecar_readiness(app, args.sidecar_name)
    r = app["sidecar"]
    if not r.get("dt_instrumented"):
        result["status"] = "skipped"
        result["detail"] = "no Dynatrace sidecar present (nothing to update)"
        return result
    old = r.get("dt_version", "")
    new = args._resolved_version
    if old == new and not args.force:
        result["status"] = "skipped"
        result["detail"] = f"already at {new}"
        return result
    if args.what_if:
        result["status"] = "would-update"
        result["detail"] = f"{old} -> {new}"
        return result
    try:
        tech = _effective_tech(app, args)
        props = {"image": _sidecar_image(new, args.image_registry), "isMain": False,
                 "startUpCommand": _sidecar_startup(tech)}
        props.update(_registry_auth_props(args))
        log(f"    [{name}] update sidecar {old} -> {new}...")
        if _sc_call("PUT", app, f"/sitecontainers/{args.sidecar_name}", {"properties": props}) is None:
            raise RuntimeError("sitecontainers PUT failed")
        log(f"    [{name}] waiting for the new agent to land (up to {args.sidecar_wait}s)...")
        _wait_sidecar(app, args)
        core.arm_restart(app)
        core.arm_set_appsettings(app, {"DT_FLEET_SIDECAR_VERSION": new})
        pruned = prune_old_versions(app, keep=new) if args.prune_old_versions else 0
        result["status"] = "updated"
        result["detail"] = (f"{old} -> {new}"
                            + (f"; pruned {pruned} old version(s)" if pruned
                               else " (old versions remain under /home/dynatrace)"))
    except Exception as e:  # noqa: BLE001
        result["status"] = "error"
        result["detail"] = redact(str(e))
    return result


# ---- Phase 3 extras: slots, Key Vault refs, version pruning -------------------

def _expand_slots(containers):
    """Return extra pseudo-records for each app's deployment slots. A slot's resource id
    is {app_id}/slots/{slot}; all the ARM calls (sitecontainers/appsettings/restart) and
    the health probe work against that id unchanged, so the normal deploy/verify/uninstall
    flow applies to slots as-is."""
    extra = []
    for app in containers:
        if app.get("_slot"):
            continue
        res = core.arm_resource("GET", app["id"], "/slots", subscription=app["subscription_id"])
        for v in (res.get("value", []) if isinstance(res, dict) else []):
            slot = (v.get("name", "") or "").split("/")[-1]
            if not slot:
                continue
            rec = dict(app)
            rec["id"] = f"{app['id']}/slots/{slot}"
            rec["name"] = f"{app['name']}[{slot}]"
            rec["_slot"] = slot
            for k in ("sidecar", "app_settings", "_scm_host", "_app_host",
                      "sidecar_status", "deployable_sidecar"):
                rec.pop(k, None)
            extra.append(rec)
    return extra


def kv_secret_ref(vault, app_name, token):
    """Ensure a Key Vault secret holds the tenant token; return an app-setting Key Vault
    reference (@Microsoft.KeyVault(SecretUri=...)). The data plane isn't on
    management.azure.com, so this uses `az keyvault secret set` with the running identity;
    the APP's managed identity still needs secret `get` on the vault for the reference to
    resolve at runtime (the tool does not grant that — surface it to the operator)."""
    secret = ("dt-tenanttoken-" + app_name).replace("_", "-").replace("[", "-").replace("]", "")[:120]
    out = core.run_az(["keyvault", "secret", "set", "--vault-name", vault,
                       "--name", secret, "--value", token, "-o", "json"])
    sid = out.get("id", "") if isinstance(out, dict) else ""
    base = sid.rsplit("/", 1)[0] if sid else f"https://{vault}.vault.azure.net/secrets/{secret}"
    return f"@Microsoft.KeyVault(SecretUri={base}/)"


def kudu_command(app, command, cwd="/home"):
    """Run a shell command in the app container via the Kudu command API (ARM bearer)."""
    url = f"https://{core.scm_host(app)}/api/command"
    body = json.dumps({"command": command, "dir": cwd}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {core.arm_token(app.get('subscription_id'))}",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        return {"Error": str(e)}


def prune_old_versions(app, keep=None):
    """Remove stale OneAgent version dirs under /home/dynatrace/oneagent (keeps 'active',
    'work', and `keep`). Demo-grade, via Kudu (needs SCM reachable). Returns count removed."""
    raw = core.kudu_get(app, "dynatrace/oneagent/")
    if raw is None:
        log(f"    [{app['name']}] prune: SCM/Kudu unreachable — skipped", err=True)
        return 0
    try:
        dirs = [x.get("name", "") for x in json.loads(raw)]
    except Exception:  # noqa: BLE001
        return 0
    verpat = re.compile(r"^\d+\.\d+\.\d+\.\d{8}-\d{6}$")
    stale = [d for d in dirs if verpat.match(d) and d != keep]
    for d in stale:
        kudu_command(app, f"rm -rf /home/dynatrace/oneagent/{d}")
    if stale:
        log(f"    [{app['name']}] pruned {len(stale)} old version(s): {', '.join(stale)}")
    return len(stale)


def build_parser():
    p = argparse.ArgumentParser(
        prog="dt_appservice_sidecar.py",
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", nargs="?", default="assess",
                   choices=["assess", "deploy", "verify", "uninstall", "update", "diagnose"],
                   help="assess (container sidecar-readiness, DEFAULT) | deploy/verify/uninstall/update (Phase 2/3)")
    # scope (reused from the core tool's semantics)
    p.add_argument("--subscription", "--subscription-filter", dest="subscription",
                   action="append", metavar="GUID|NAME",
                   help="subscription GUID or name (substring/glob), repeatable")
    p.add_argument("--all-subscriptions", action="store_true")
    p.add_argument("--resource-group")
    p.add_argument("--app-service-name", "--name-filter", dest="app_service_name",
                   action="append", metavar="NAME", help="app name (substring/glob), repeatable")
    # output / client
    p.add_argument("--output-file")
    p.add_argument("--format", choices=["txt", "md", "csv", "json"])
    p.add_argument("--detailed", action="store_true", help="(reserved) deeper per-app probing")
    p.add_argument("--use-arm", action="store_true", help="inventory via ARM instead of Resource Graph")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--rest", action="store_true", help="ARM REST instead of az CLI (recommended)")
    p.add_argument("--no-token-cache", action="store_true")
    p.add_argument("--auth", choices=["auto", "az", "managed-identity", "service-principal"], default="auto")
    p.add_argument("--creds", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "creds.json"))
    # sidecar knobs (most consumed in Phase 2; parsed now so the CLI is stable)
    p.add_argument("--sidecar-name", default=DEFAULT_SIDECAR_NAME)
    p.add_argument("--technology", help="override the Dynatrace --technology for the bootstrapper")
    p.add_argument("--technology-map", help="file of 'name-glob: tech' lines overriding the hint")
    p.add_argument("--network-zone", help="Dynatrace network zone (connectioninfo + DT_NETWORK_ZONE)")
    p.add_argument("--oneagent-version", help="full codemodules image tag (default: resolve latest from Docker Hub; 'latest' refused)")
    p.add_argument("--image-registry", help="override index.docker.io/dynatrace/dynatrace-codemodules with a mirror (e.g. your ACR path)")
    p.add_argument("--registry-auth", default="anonymous",
                   help="anonymous | system-identity | user-assigned:<clientId> for the sidecar image pull")
    p.add_argument("--ignore-missing-agent", action="store_true", help="proceed even if the agent never appeared on /home (NOT recommended: the app starts healthy but uninstrumented)")
    p.add_argument("--sidecar-debug", action="store_true", help="add --debug to the bootstrapper startUpCommand so its own errors reach the container log")
    p.add_argument("--postflight-wait", type=int, default=60, help="seconds after the final restart before checking whether the sidecar killed the site (default 60)")
    p.add_argument("--sidecar-wait", type=int, default=360, help="seconds to wait for the bootstrapper before LD_PRELOAD+restart")
    p.add_argument("--no-sidecar-wait", action="store_true", help="skip the bootstrap wait and rely on verify")
    p.add_argument("--restart-wait", type=int, default=45, help="seconds to wait after the instrument restart")
    # approved config changes (behavioral — off by default)
    p.add_argument("--enable-storage", action="store_true", help="permit flipping WEBSITES_ENABLE_APP_SERVICE_STORAGE=true")
    p.add_argument("--allow-alpine", action="store_true", help="proceed on Alpine/musl images (musl support unverified)")
    p.add_argument("--disable-app-insights", action="store_true", help="remove conflicting App Insights settings (stashed for uninstall)")
    p.add_argument("--allow-convert", action="store_true", help="permit converting legacy DOCKER| apps to sitecontainers (forces --parallel 1)")
    p.add_argument("--target-port", help="container port for the converted main site-container (overrides auto-detection)")
    p.add_argument("--registry-user", help="registry username for the converted MAIN container (when the app's DOCKER_REGISTRY_SERVER_* creds can't be carried, e.g. a Key Vault reference)")
    p.add_argument("--registry-password", help="registry password for the converted MAIN container (pairs with --registry-user)")
    p.add_argument("--registry-password-stdin", action="store_true",
                   help="read the registry password from stdin (prompt or pipe) instead of "
                        "argv — keeps it out of `ps` output and shell history. Pairs with "
                        "--registry-user.")
    p.add_argument("--resolve-kv-creds", action="store_true",
                   help="read the app's own DOCKER_REGISTRY_SERVER_* settings and auto-resolve "
                        "any @Microsoft.KeyVault(...) reference from Key Vault using your az "
                        "identity (needs secret 'get'). Avoids passing credentials by hand.")
    p.add_argument("--registry-creds-file", metavar="FILE", help='JSON file with {"registryUser": "...", "registryPassword": "..."} — populate it from Key Vault at deploy time; keep it out of git (gitignored). One shared credential can cover the whole fleet.')
    p.add_argument("--default-target-port", help="fleet fallback: port to use for apps where the container port cannot be auto-detected")
    p.add_argument("--revert-conversion", action="store_true", help="uninstall: also restore a converted app back to its original DOCKER| mode")
    p.add_argument("--include-slots", action="store_true", help="also apply to every deployment slot (default: production only)")
    p.add_argument("--keyvault-ref", metavar="VAULT", help="store DT_TENANTTOKEN as a Key Vault reference: creates/updates a secret in <VAULT> and writes @Microsoft.KeyVault(...). The app's managed identity must have secret get access.")
    p.add_argument("--purge-agent", action="store_true", help="uninstall: also delete /home/dynatrace (all staged agent files). Needs SCM/Kudu.")
    p.add_argument("--prune-old-versions", action="store_true", help="update/uninstall: remove stale OneAgent version dirs under /home/dynatrace (keeps active; via Kudu — needs SCM reachable)")
    # deploy/verify controls
    p.add_argument("--force", action="store_true", help="re-apply to apps already carrying a Dynatrace sidecar")
    p.add_argument("--verify", action="store_true", help="deploy: confirm injection inline after deploying")
    p.add_argument("--rollback-on-fail", action="store_true", help="deploy --verify: uninstall any app not serving HTTP after deploy")
    p.add_argument("--dt-timeout", type=int, default=180, help="verify: seconds to poll Dynatrace (driving traffic)")
    p.add_argument("--no-dt-check", action="store_true", help="verify: skip the Dynatrace-side entity check")
    p.add_argument("--no-traffic", action="store_true", help="verify: do not generate traffic while polling")
    p.add_argument("--env-tag", default="demo", help="value for DT_TAGS env=")
    p.add_argument("--service-name", help="OTEL_SERVICE_NAME for the Dynatrace service entity; supports {name}/{rg}/{sub} placeholders. NOTE: setting this on an already-reporting app renames its service entity.")
    p.add_argument("--otel-resource-attributes", help="OTEL_RESOURCE_ATTRIBUTES, e.g. 'service.namespace=retail,deployment.environment=prod'")
    p.add_argument("--host-name", help="DT_LOCALTOVIRTUALHOSTNAME for the host entity; supports {name}/{rg}/{sub} placeholders")
    p.add_argument("--set-host-tag", action="append", metavar="KEY=VALUE", help="extra DT_TAGS entry (repeatable)")
    p.add_argument("--state-file", help="JSONL checkpoint for resumable rollouts")
    p.add_argument("--ntfy-topic", help="ntfy.sh topic for progress notifications")
    p.add_argument("--parallel", type=int, default=1, metavar="N")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--what-if", action="store_true")
    return p


def _run_diagnose(args):
    """Fleet-wide: pull each app's container log over ARM and report what happened to the
    agent. Read-only, no SCM/Kudu needed, and it covers code AND container apps."""
    subs = core.resolve_subscriptions(args)
    records = core.build_app_records(args, subs)
    apps = [r for r in records if r.get("is_linux") and not r.get("is_function")]
    log(f"[diagnose] {len(apps)} Linux app(s) — reading container logs over ARM...")
    if not apps:
        return
    workers = max(1, args.parallel) if core.USE_REST else 1
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(diagnose_one, apps):
            rows.append(res)
    order = {"bad": 0, "warn": 1, "ok": 2}
    rows.sort(key=lambda r: (order.get(r["severity"], 3), r["name"]))
    mark = {"ok": "OK  ", "warn": "WARN", "bad": "FAIL"}
    print("\nDT Fleet — agent diagnosis (from container logs via ARM)")
    print("=" * 78)
    for r in rows:
        print(f"  [{mark.get(r['severity'],'?')}] {r['verdict']:38} {r['name']}")
        if r["severity"] != "ok":
            print(f"         -> {r['hint']}")
            if r["evidence"]:
                print(f"         |  {r['evidence']}")
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print("\n  summary: " + ", ".join(f"{v}={n}" for v, n in sorted(counts.items())))
    bad = [r for r in rows if r["severity"] == "bad"]
    if bad:
        print(f"  {len(bad)} app(s) need attention — see the hints above.")


def _load_tech_map(path):
    if not path:
        return None
    m = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            m[k.strip()] = v.strip()
    return m


def main():
    args = build_parser().parse_args()
    core.VERBOSE = args.verbose
    core.USE_REST = args.rest
    core.NO_TOKEN_CACHE = args.no_token_cache
    core.AUTH_PREF = args.auth

    # --rollback-on-fail runs inside the verify phase; without --verify it is inert and the
    # run never confirms the agent actually loaded.
    if args.rollback_on_fail and not args.verify:
        log("[warn] --rollback-on-fail has no effect without --verify (rollback runs in the "
            "verify phase). Add --verify, or the run only confirms config was applied — not "
            "that the OneAgent loaded.", err=True)

    if args.technology and args.technology not in DT_TECHNOLOGIES:
        raise SystemExit(f"--technology must be one of: {', '.join(sorted(DT_TECHNOLOGIES))}")
    tech_map = _load_tech_map(args.technology_map)
    mutate = args.action in ("deploy", "uninstall", "update")

    fmt = args.format
    if not fmt and args.output_file:
        ext = os.path.splitext(args.output_file)[1].lower().lstrip(".")
        fmt = {"md": "md", "csv": "csv", "json": "json"}.get(ext, "txt")
    fmt = fmt or "txt"

    # creds + connection info only for the write/verify paths
    creds = conn = None
    if args.action in ("deploy", "verify"):
        creds = core.load_creds(args.creds, require_paas=(args.action == "deploy"))
    if args.action in ("deploy", "update"):
        args._resolved_version = resolve_oneagent_version(args.oneagent_version)
        log(f"[sidecar] OneAgent codemodules tag: {args._resolved_version}")
    if args.action == "deploy":
        conn = dt_connection_info(creds, args.network_zone)
    # Conversion is risky — force serial so a bad convert can't fan out.
    if args.action == "deploy" and args.allow_convert and args.parallel > 1:
        log("[sidecar] --allow-convert forces --parallel 1 (conversion is serialized)", err=True)
        args.parallel = 1

    subs = core.resolve_subscriptions(args)
    records = core.build_app_records(args, subs)
    containers = [r for r in records if _is_container_candidate(r)]
    log(f"[sidecar] {len(records)} app(s) in scope; {len(containers)} container Linux Web App(s)")
    if not containers:
        log("[sidecar] no container apps matched — nothing to do.")
        return
    if args.include_slots:
        slots = _expand_slots(containers)
        if slots:
            log(f"[sidecar] --include-slots: +{len(slots)} deployment slot(s)")
            containers += slots

    workers = max(1, args.parallel) if core.USE_REST else 1
    log(f"[sidecar] probing readiness for {len(containers)} app(s)"
        + (f" across {workers} threads..." if workers > 1 else "..."))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(lambda a: sidecar_readiness(a, args.sidecar_name, tech_map), containers))

    # ---- assess: report and stop
    if args.action == "assess":
        report = render_sidecar_report(containers, fmt)
        if args.output_file:
            with open(args.output_file, "w") as f:
                f.write(report + "\n")
            log(f"[sidecar] wrote {args.output_file}")
        else:
            print("\n" + report)
        return

    # ---- verify: confirm existing instrumentation
    if args.action == "verify":
        targets = [a for a in containers if a.get("dt_instrumented")] or containers
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, workers if workers > 1 else 8)) as ex:
            for v in ex.map(lambda a: sidecar_verify_one(a, creds, args), targets):
                log(f"    {v['verdict']:34}  {v['name']}: {v['detail']}")
        return

    # ---- deploy / uninstall / update
    state = core.load_state(args.state_file) if args.state_file else {}
    done_statuses = {"deployed", "uninstalled", "updated"}
    actionable = [a for a in containers if state.get(a["id"]) not in done_statuses]
    skipped_state = len(containers) - len(actionable)
    if skipped_state:
        log(f"[sidecar] {skipped_state} app(s) already completed per state file — skipped")

    # Preview what each app will do (gating reasons) before confirming.
    log(f"[sidecar] {args.action} targets ({len(actionable)}):")
    for a in actionable:
        log(f"    - {a['subscription_name']}/{a['name']}  [{a['sidecar_status']}]  {a.get('sidecar_reason','')}")

    if mutate and not args.yes and not args.what_if:
        if input(f"\nProceed to {args.action} {len(actionable)} app(s)? [y/N] ").strip().lower() != "y":
            raise SystemExit("aborted")

    def run_one(a):
        if args.action == "deploy":
            res = sidecar_deploy_one(a, creds, conn, args)
        elif args.action == "update":
            res = sidecar_update_one(a, args)
        else:
            res = sidecar_uninstall_one(a, args)
        if args.state_file:
            core.append_state(args.state_file, a, res)
        return a, res

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for a, res in ex.map(run_one, actionable):
            log(f"[sidecar] {res['name']} -> {res['status']}: {res['detail']}")
            results.append((a, res))

    ok = sum(1 for _, x in results if x["status"] in ("deployed", "uninstalled", "updated",
             "would-deploy", "would-uninstall", "would-update"))
    log(f"\n[sidecar] {args.action} done: {ok}/{len(results)} ok")
    for _, x in results:
        if x["status"] in ("error", "needs-input", "needs-conversion", "needs-storage", "needs-review"):
            log(f"    !! {x['name']}: {x['status']} — {x['detail']}", err=True)

    # inline verify (+ optional rollback) after a real deploy
    if args.action == "deploy" and args.verify and not args.what_if:
        deployed = [a for a, x in results if x["status"] == "deployed"]
        if deployed:
            log(f"\n[verify] confirming {len(deployed)} app(s) (ARM + Dynatrace + HTTP)...")
            verdicts = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(deployed))) as ex:
                for a, v in zip(deployed, ex.map(lambda a: sidecar_verify_one(a, creds, args), deployed)):
                    log(f"    {v['verdict']:34}  {v['name']}: {v['detail']}")
                    verdicts[a["name"]] = (a, v)
            if args.rollback_on_fail:
                log(f"\n[rollback] health-probing apps not already Dynatrace-confirmed...")
                rolled = 0
                for nm, (a, v) in verdicts.items():
                    # Trust a CONFIRMED (Dynatrace) verdict — app served traced traffic; don't
                    # revert on a transient cold-start HTTP timeout. Probe the rest.
                    if v["verdict"].startswith("CONFIRMED") or core.app_http_ok(a):
                        continue
                    log(f"    [{nm}] NOT serving HTTP (verdict '{v['verdict']}') — rolling back...", err=True)
                    rb = sidecar_uninstall_one(a, args, force_revert=True)
                    rolled += 1
                    log(f"    [{nm}] rollback -> {rb['status']}: {rb['detail']}", err=True)
                log(f"[rollback] {rolled}/{len(verdicts)} restored (were not serving HTTP); rest healthy.")

    if args.ntfy_topic:
        core.notify(args.ntfy_topic, f"DT Fleet sidecar — {args.action} complete",
                    f"{ok}/{len(results)} ok.", tags="white_check_mark")


if __name__ == "__main__":
    main()
