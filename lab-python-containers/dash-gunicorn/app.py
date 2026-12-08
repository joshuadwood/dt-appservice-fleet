"""Dash app on gunicorn. Dash is Flask-based, so it should instrument as Flask.
Exposes the same CRUD surface on the underlying Flask server plus a Dash UI."""
import os, sys, json, logging, time
from dash import Dash, html, dcc, Input, Output
from flask import jsonify, request

logging.basicConfig(stream=sys.stdout, level=logging.INFO)
VARIANT = os.getenv("APP_VARIANT", "dash-gunicorn")
dash_app = Dash(__name__)
server = dash_app.server          # the underlying Flask app -> gunicorn target
DB, NEXT = {}, {"id": 1}

dash_app.layout = html.Div([
    html.H3(f"CRUD ({VARIANT})"),
    dcc.Input(id="n", value="1", type="number"),
    html.Div(id="out"),
])

@dash_app.callback(Output("out", "children"), Input("n", "value"))
def _calc(n):
    try:    return f"value squared = {int(n) ** 2}"
    except Exception: return "enter a number"

# REST surface on the underlying Flask server (traced as Flask)
@server.get("/api")
def api_root():  return jsonify(service=VARIANT, runtime="python", items=len(DB))
@server.get("/health")
def health():    return jsonify(status="ok", variant=VARIANT)
@server.get("/slow")
def slow():      time.sleep(0.25); return jsonify(slept=0.25)
@server.get("/boom")
def boom():      return jsonify(error="deliberate"), 500

@server.route("/items", methods=["GET", "POST"])
def items():
    if request.method == "POST":
        b = request.get_json(force=True, silent=True) or {}
        i = NEXT["id"]; NEXT["id"] += 1
        DB[i] = {"id": i, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
        return jsonify(DB[i]), 201
    return jsonify(list(DB.values()))

@server.route("/items/<int:iid>", methods=["GET", "PUT", "DELETE"])
def item(iid):
    if iid not in DB: return jsonify(error="not found"), 404
    if request.method == "DELETE":
        del DB[iid]; return "", 204
    if request.method == "PUT":
        b = request.get_json(force=True, silent=True) or {}
        DB[iid] = {"id": iid, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
    return jsonify(DB[iid])
