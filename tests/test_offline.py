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

print(f"\n{'='*52}\n  {PASS} passed, {FAIL} failed\n{'='*52}")
sys.exit(1 if FAIL else 0)
