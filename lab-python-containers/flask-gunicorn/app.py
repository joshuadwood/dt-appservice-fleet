"""CRUD service — Flask on gunicorn (sync WSGI, forked workers)."""
import os, logging, sys, time
from flask import Flask, jsonify, request, abort

logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("crud")
VARIANT = os.getenv("APP_VARIANT", "flask-gunicorn")
app = Flask(__name__)
DB, NEXT = {}, {"id": 1}

@app.get("/")
def root():
    return jsonify(service=VARIANT, runtime="python", items=len(DB))

@app.get("/health")
def health():
    return jsonify(status="ok", variant=VARIANT)

@app.get("/items")
def list_items():
    return jsonify(list(DB.values()))

@app.post("/items")
def create():
    body = request.get_json(force=True, silent=True) or {}
    i = NEXT["id"]; NEXT["id"] += 1
    DB[i] = {"id": i, "name": body.get("name", "unnamed"), "qty": body.get("qty", 0)}
    log.info("created item %s", i)
    return jsonify(DB[i]), 201

@app.get("/items/<int:iid>")
def read(iid):
    if iid not in DB: abort(404)
    return jsonify(DB[iid])

@app.put("/items/<int:iid>")
def update(iid):
    if iid not in DB: abort(404)
    body = request.get_json(force=True, silent=True) or {}
    DB[iid] = {"id": iid, "name": body.get("name", "unnamed"), "qty": body.get("qty", 0)}
    return jsonify(DB[iid])

@app.delete("/items/<int:iid>")
def delete(iid):
    if iid not in DB: abort(404)
    del DB[iid]
    return "", 204

@app.get("/slow")
def slow():
    time.sleep(0.25)
    return jsonify(slept=0.25)

@app.get("/boom")
def boom():
    abort(500, "deliberate error for trace testing")
