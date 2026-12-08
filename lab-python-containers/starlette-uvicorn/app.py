"""CRUD service — Starlette on uvicorn (raw ASGI, no FastAPI layer)."""
import os, sys, logging, asyncio
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

logging.basicConfig(stream=sys.stdout, level=logging.INFO)
VARIANT = os.getenv("APP_VARIANT", "starlette-uvicorn")
DB, NEXT = {}, {"id": 1}

async def root(req):   return JSONResponse({"service": VARIANT, "runtime": "python", "items": len(DB)})
async def health(req): return JSONResponse({"status": "ok", "variant": VARIANT})
async def slow(req):
    await asyncio.sleep(0.25); return JSONResponse({"slept": 0.25})
async def boom(req):   return Response("deliberate error", status_code=500)

async def items(req):
    if req.method == "POST":
        b = await req.json()
        i = NEXT["id"]; NEXT["id"] += 1
        DB[i] = {"id": i, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
        return JSONResponse(DB[i], status_code=201)
    return JSONResponse(list(DB.values()))

async def item(req):
    iid = int(req.path_params["iid"])
    if iid not in DB: return JSONResponse({"error": "not found"}, status_code=404)
    if req.method == "DELETE":
        del DB[iid]; return Response(status_code=204)
    if req.method == "PUT":
        b = await req.json()
        DB[iid] = {"id": iid, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
    return JSONResponse(DB[iid])

app = Starlette(routes=[
    Route("/", root), Route("/health", health), Route("/slow", slow), Route("/boom", boom),
    Route("/items", items, methods=["GET", "POST"]),
    Route("/items/{iid:int}", item, methods=["GET", "PUT", "DELETE"]),
])
