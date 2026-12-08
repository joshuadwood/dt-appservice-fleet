#!/usr/bin/env python3
"""Offline checks for the DT fleet toolkit — no Azure, no Dynatrace, no network.

Covers the pure decision logic where a silent wrong answer would mis-instrument a
fleet: technology validation, sidecar status classification, failure classification
(SITE-DOWN vs UNINSTRUMENTED), and the two independent agent-landed signals.

Run: python3 tests/test_offline.py
"""
import importlib.util, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)   # the toolkit modules import each other by bare name

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

side = _load("side", "dt_appservice_sidecar.py")

PASS = FAIL = 0
def check(label, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1; print(f"  ok   {label}")
    else:
        FAIL += 1; print(f"  FAIL {label}\n         got  {got!r}\n         want {want!r}")

print("\n--- validate_technology (a typo here silently instruments nothing) ---")
check("python accepted",        side.validate_technology("python"), [])
check("multi accepted",         side.validate_technology("python,java"), [])
check("'all' accepted",         side.validate_technology("all"), [])
check("empty accepted",        side.validate_technology(""), [])
check("typo rejected",          side.validate_technology("pyhton"), ["pyhton"])
check("mixed: only bad listed", side.validate_technology("python,jaba"), ["jaba"])
check("whitespace tolerated",   side.validate_technology(" python , java "), [])
check("every documented value", side.validate_technology("java,dotnet,go,nodejs,php,python"), [])

print("\n--- _agent_deployed_per_log (ARM log is the only signal when SCM is blocked) ---")
CASES = [
    ("success line",        '{"msg":"OneAgent has been successfully deployed"}', True),
    ("failure then success", '{"msg":"OneAgent deployment has failed"}\n'
                             '{"msg":"OneAgent has been successfully deployed"}', True),
    ("success then failure", '{"msg":"OneAgent has been successfully deployed"}\n'
                             '{"msg":"OneAgent deployment has failed"}', False),
    ("nothing yet",         'Pulling image ...\nContainer created', False),
    ("no log available",    '', None),
]
for lbl, text, want in CASES:
    side.arm_container_logs = lambda app, timeout=90, _t=text: _t
    check(lbl, side._agent_deployed_per_log({"name": "a"}), want)

print("\n--- sidecar_failure_report classification ---")
def _report(logtext, http_ok=True, agent=True):
    side.arm_container_logs = lambda app, timeout=90, _t=logtext: _t
    side.core.app_http_ok = lambda app, tries=1, delay=0: http_ok
    side._agent_laid_down = lambda app: agent
    side.sidecar_site_state = lambda app: "Running"
    return side.sidecar_failure_report({"name": "a", "rg": "r", "sub": "s"},
                                       type("A", (), {"rest": True})())

failed, reason, _ = _report('{"msg":"technology not found","tech":"pyhton"}\n'
                            '{"level":"error","msg":"OneAgent deployment has failed"}')
check("bad technology -> UNINSTRUMENTED", (failed, reason.startswith("UNINSTRUMENTED")), (True, True))

failed, reason, _ = _report("State: Stopping, Action: CancellingStartup, "
                            "LastError: ContainerStartupFailure, DetailsLevel: ERR",
                            http_ok=False)
check("container startup failure -> SITE-DOWN", (failed, reason.startswith("SITE-DOWN")), (True, True))

failed, reason, _ = _report("State: Stopping, Action: CancellingStartup, "
                            "LastError: SiteStartupCancelled, LastErrorDetails: Site stopped "
                            "manually or container terminated, DetailsLevel: WARN")
check("ordinary restart chatter is NOT a failure", failed, False)

failed, reason, _ = _report('{"msg":"OneAgent `active` is not a symlink: drwxrwxrwx"}')
check("corrupt active dir -> failure", failed, True)

failed, reason, _ = _report('{"msg":"OneAgent has been successfully deployed"}\n'
                            '{"msg":"Running in keep-alive mode..."}')
check("healthy deploy -> no failure", failed, False)


print("\n--- _parse_image_ref (a mis-parse points port detection at the wrong repo) ---")
for ref, want in [
    ("joshwoodacr.azurecr.io/dtlab/streamlit:1", ("joshwoodacr.azurecr.io", "dtlab/streamlit", "1")),
    ("reg.example.com/team/sub/app:20261110.1", ("reg.example.com", "team/sub/app", "20261110.1")),
    ("nginx",                        ("index.docker.io", "library/nginx", "latest")),
    ("nginx:1.27",                   ("index.docker.io", "library/nginx", "1.27")),
    ("tiangolo/uvicorn-gunicorn-fastapi:python3.11",
     ("index.docker.io", "tiangolo/uvicorn-gunicorn-fastapi", "python3.11")),
    ("localhost:5000/foo:2",         ("localhost:5000", "foo", "2")),
    ("myreg.example.com:8443/team/app:v3", ("myreg.example.com:8443", "team/app", "v3")),
    ("reg.io/a/b@sha256:abc123",     ("reg.io", "a/b", "sha256:abc123")),
    ("",                             (None, None, None)),
]:
    check(f"parse {ref or '(empty)'}", side._parse_image_ref(ref), want)

print("\n--- detect_target_port precedence (wrong order -> silently mis-routed app) ---")
def _detect(settings, img_port, log_port, image="reg.io/a/b:1"):
    side._image_exposed_port = lambda i, u, p, _r=img_port: _r
    side.arm_container_logs = lambda app, timeout=90, _l=log_port: (
        f"docker run -d -p 4567:{_l} --name x" if _l else "")
    side._app_log_sections = lambda t: t
    side.core.kudu_get = lambda app, path: None
    return side.detect_target_port({"name": "a"}, settings, image=image)

check("WEBSITES_PORT wins over image and log",
      _detect({"WEBSITES_PORT": "8000"}, "80", "9000"), ("8000", "websites_port"))
check("image EXPOSE used when no WEBSITES_PORT",
      _detect({}, "80", "9000"), ("80", "image_manifest"))
check("log used when image has no EXPOSE",
      _detect({}, "", "9000"), ("9000", "arm_log"))
check("all three empty -> unknown (never a guess)",
      _detect({}, "", ""), ("", ""))
check("non-numeric WEBSITES_PORT falls through",
      _detect({"WEBSITES_PORT": "notaport"}, "80", ""), ("80", "image_manifest"))
check("no image -> skips manifest source entirely",
      _detect({}, "80", "9000", image=""), ("9000", "arm_log"))

print("\n--- unknown port must raise a BLOCK risk, not a warn ---")
risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "", "target_port_source": "",
     "registry_private": False, "main_image": "reg.io/a/b:1", "vnet": {}}, {})
port_risk = [(c, sev) for c, sev, _ in risks if c == "port"]
check("port risk severity when unknown", port_risk, [("port", "block")])

risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "80",
     "target_port_source": "image_manifest",
     "registry_private": False, "main_image": "reg.io/a/b:1", "vnet": {}}, {})
port_risk = [(c, sev) for c, sev, _ in risks if c == "port"]
check("image-derived port is a warn (hint, not ground truth)", port_risk, [("port", "warn")])

risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "8000",
     "target_port_source": "websites_port",
     "registry_private": False, "main_image": "reg.io/a/b:1", "vnet": {}}, {})
check("WEBSITES_PORT port raises no port risk at all",
      [c for c, sev, _ in risks if c == "port"], [])

print("\n--- storage state must be visible even when needs-conversion wins ---")
# Regression: the needs-storage STATUS is shadowed by needs-conversion for a legacy app
# (elif chain), so shared storage has to surface as a risk or it is invisible pre-convert.
risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "8000",
     "target_port_source": "websites_port", "registry_private": False,
     "main_image": "reg.io/a/b:1", "vnet": {}, "app_service_storage": "absent"}, {})
check("storage absent -> warn risk on a legacy app",
      [(c, sev) for c, sev, _ in risks if c == "storage"], [("storage", "warn")])
check("storage risk names --enable-storage",
      any("--enable-storage" in m for c, _, m in risks if c == "storage"), True)

risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "8000",
     "target_port_source": "websites_port", "registry_private": False,
     "main_image": "reg.io/a/b:1", "vnet": {}, "app_service_storage": "true"}, {})
check("storage true -> no storage risk", [c for c, _, _ in risks if c == "storage"], [])

print("\n--- the Key Vault registry block must name --resolve-kv-creds ---")
kvref = "@Microsoft.KeyVault(VaultName=v1;SecretName=s1)"
risks = side._conversion_risks(
    {"container_mode": "legacy-single", "target_port": "8000",
     "target_port_source": "websites_port", "registry_private": True,
     "registry_kv_ref": True, "main_image": "reg.io/a/b:1", "vnet": {},
     "app_service_storage": "true"},
    {"DOCKER_REGISTRY_SERVER_USERNAME": "u", "DOCKER_REGISTRY_SERVER_PASSWORD": kvref})
reg = [m for c, sev, m in risks if c == "registry" and sev == "block"]
check("KV-ref registry raises a block", len(reg), 1)
check("block names --resolve-kv-creds", any("--resolve-kv-creds" in m for m in reg), True)
check("block still offers the manual fallbacks",
      all(f in reg[0] for f in ("--registry-creds-file", "--registry-user")), True)

print("\n--- assess report: skipped apps, dedup, severity keying ---")
import io, contextlib
uni = importlib.util.spec_from_file_location("dt_unified", ROOT + "/dt_appservice.py")
U = importlib.util.module_from_spec(uni); uni.loader.exec_module(U)
U.core.enrich_parallel = lambda apps: None
U.side.sidecar_readiness = lambda a, n=None: None
U.core.USE_REST = False

PORTM = "container port UNKNOWN — every source came up empty."
REGW = "private registry — pull credentials are carried; verify."
def _regb(v):
    return f"cannot be carried: vault '{v}'. Use --resolve-kv-creds."
_base = [("tech", "warn", "no runtime inferred"), ("alwayson", "warn", "alwaysOn=false"),
         ("restart", "info", "conversion restarts the app")]
def _ctr(name, port, src, risks, deployable):
    return {"name": name, "subscription_name": "s", "deployable_sidecar": deployable,
            "sidecar_status": "needs-conversion",
            "sidecar_reason": "legacy single-container (DOCKER|)  [VNet egress]",
            "sidecar": {"container_mode": "legacy-single", "technology_hint": "",
                        "target_port": port, "target_port_source": src, "sku_tier": "P1V3",
                        "conversion_risks": risks}}
ctrs = [_ctr("ok-app", "8000", "websites_port", [("registry", "warn", REGW)] + _base, True),
        _ctr("noport-app", "", "", [("port", "block", PORTM),
                                    ("registry", "block", _regb("v2"))] + _base, False),
        _ctr("nocreds-app", "80", "websites_port",
             [("registry", "block", _regb("v3"))] + _base, False)]
skipped = [{"name": "winapp", "subscription_name": "s",
            "_route_reason": "Windows App Service (this tool targets Linux built-in image)"}]

class _A: parallel = 2; sidecar_name = "dynatrace-bootstrapper"
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    U._assess([], ctrs, skipped, _A())
rep = buf.getvalue()

check("skipped app is listed (was silently dropped)", "winapp" in rep, True)
check("skipped app shows WHY", "Windows App Service" in rep, True)
check("long port message printed exactly once", rep.count(PORTM), 1)
check("benign registry warn not filed under BLOCK",
      rep.index("! warn [registry]") > rep.index("✗ BLOCK [registry]"), True)
check("healthy app not listed under the registry block",
      "ok-app" not in rep.split("✗ BLOCK [registry]")[1].split("! warn")[0], True)
check("universal note collapses instead of listing every app",
      "all 3 container app(s)" in rep, True)
check("summary names the unblocking flags",
      all(f in rep for f in ("--allow-convert", "--target-port", "--resolve-kv-creds")), True)
check("summary counts deployable / blocked / done / skipped",
      "1 deployable · 2 blocked · 0 already instrumented · 1 skipped" in rep, True)

print("\n--- a failed --discover-start-cmd must still name --preserve-oryx ---")
# Regression: the discover branch returned early, so passing the MORE specific flag
# produced a LESS useful message than passing no flag at all (the --preserve-oryx
# escape hatch needs neither a command nor SCM, and is the only way out when Kudu 403s).
fleet = importlib.util.spec_from_file_location("dt_fleet_t", ROOT + "/dt_appservice_fleet.py")
F = importlib.util.module_from_spec(fleet); fleet.loader.exec_module(F)
F.discover_start_cmd = lambda app: ("", "could not read app files (SCM/Kudu unreachable) "
                                        "— pass --start-app-cmd explicitly")

class _Args:
    start_app_cmd = None; discover_start_cmd = True; preserve_oryx = False
    dt_include = None; dt_flavor = None; service_name = None
_app = {"name": "scm-blocked-app", "resource_group": "rg", "subscription_id": "s",
        "is_function": False, "is_linux": True, "is_container": False,
        "dt_include": "python", "runtime_family": "PYTHON",
        "startup_command": "", "app_settings": {}}
res = F.deploy_one(_app, None, _Args())
check("still needs-input", res["status"], "needs-input")
check("names --preserve-oryx (was missing)", "--preserve-oryx" in res["detail"], True)
check("names --rollback-on-fail alongside it", "--rollback-on-fail" in res["detail"], True)
check("gives a runtime-specific example", "gunicorn" in res["detail"], True)
check("still says SCM is the cause", "SCM" in res["detail"], True)

# A runtime Oryx-preserve does NOT cover must not be offered the escape hatch.
_app2 = dict(_app, dt_include="dotnet", runtime_family="DOTNETCORE")
res2 = F.deploy_one(_app2, None, _Args())
check("dotnet is not offered --preserve-oryx", "--preserve-oryx" in res2["detail"], False)
check("dotnet still gets an example", "dotnet app.dll" in res2["detail"], True)

# With --preserve-oryx the deploy must proceed past resolution, not refuse.
class _Args2(_Args): preserve_oryx = True
F.install_agent_and_wrap = lambda *a, **k: {"status": "ok", "detail": "stubbed"}
try:
    res3 = F.deploy_one(_app, None, _Args2())
    check("--preserve-oryx gets past startup-command resolution",
          res3.get("status") != "needs-input", True)
except Exception as e:  # noqa: BLE001  (past resolution = reached real work)
    check("--preserve-oryx gets past startup-command resolution",
          "needs-input" not in str(e), True)

# Don't suggest a flag the operator just used and was told cannot help.
F.discover_start_cmd = lambda app: ("", "no discovery for runtime 'dotnet'")
res4 = F.deploy_one(dict(_app, dt_include="dotnet", runtime_family="DOTNETCORE"), None, _Args())
check("already-tried flag is not re-suggested", "--discover-start-cmd" in res4["detail"], False)

class _ArgsNo(_Args): discover_start_cmd = False
res5 = F.deploy_one(dict(_app, dt_include="dotnet", runtime_family="DOTNETCORE"), None, _ArgsNo())
check("but it IS offered when not yet tried", "--discover-start-cmd" in res5["detail"], True)

print(f"\n{'='*52}\n  {PASS} passed, {FAIL} failed\n{'='*52}")
sys.exit(1 if FAIL else 0)
