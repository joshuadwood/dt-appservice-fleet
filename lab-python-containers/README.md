# Python container lab — framework × server matrix

Eight containerized Python web apps, each exposing the **same CRUD surface**, used to
prove what Dynatrace OneAgent does and does not instrument when injected by the
`dynatrace-bootstrapper` sidecar on Azure Linux App Service.

Every app is deployed the way a customer's really is: a **private registry**, published
as a legacy **`DOCKER|` single container**, then converted to `sitecontainers` by the
toolkit. So the lab exercises the conversion path too, not just the sidecar.

## The variants

| Directory | Framework | Server | Why it's in the matrix |
|---|---|---|---|
| `fastapi-uvicorn/` | FastAPI | uvicorn (standalone) | baseline pure-ASGI |
| `fastapi-gunicorn/` | FastAPI | gunicorn + 2 × `UvicornWorker` | does injection reach **forked** workers? |
| `fastapi-hypercorn/` | FastAPI | hypercorn, 2 workers | a third server — does the server matter at all? |
| `flask-gunicorn/` | Flask | gunicorn (sync, 2 workers) | classic blocking WSGI |
| `django-gunicorn/` | Django | gunicorn (sync, 2 workers) | the other big WSGI framework |
| `starlette-uvicorn/` | Starlette | uvicorn | ASGI without the FastAPI layer |
| `dash-gunicorn/` | Dash | gunicorn | no Dash sensor exists — does the Flask one apply? |
| `streamlit/` | Streamlit | its own Tornado server | no Streamlit sensor — does the Tornado one apply? |

## The CRUD surface

Identical across every variant, so request counts and endpoint names are comparable:

```
GET    /            service identity + item count
GET    /health      liveness
GET    /items       list
POST   /items       create          -> 201
GET    /items/{id}  read            -> 404 when absent
PUT    /items/{id}  update
DELETE /items/{id}  delete          -> 204
GET    /slow        250 ms sleep    (response-time signal)
GET    /boom        HTTP 500        (failed-request signal)
```

Streamlit has no REST surface (its UI is websocket-driven), so it is driven with page
loads and `/_stcore/health`. Dash serves the CRUD surface on its underlying Flask app
under `/api` plus the standard paths.

## Running it

```bash
./build-all.sh        # build + push the first three images (ACR server-side build)
./build-new.sh        # build + push the other five
./provision.sh        # create App Services for the first three
./provision-new.sh    # create App Services for the other five (sets Always On)
./run-lab.sh          # convert + instrument + drive traffic
./run-lab-new.sh      # same, for the newer five
```

Prerequisites: `az` logged in, an ACR you can push to, an App Service plan, and a
`creds.json` with a Dynatrace PaaS token. Edit the subscription/RG/plan/registry
constants at the top of the scripts.

The provisioning scripts read registry credentials at run time via
`az acr credential show` — no secrets are stored in this directory.

## Results

See **§11 of [`../docs/python-containers-sidecar.md`](../docs/python-containers-sidecar.md)**
for the measured matrix, and §10 for the sensor inventory that explains it.

The short version: **the server never mattered; the framework always did.** Streamlit is
the only partial — instrumented, but websocket-driven, so you get process health and page
loads rather than per-action traces.
