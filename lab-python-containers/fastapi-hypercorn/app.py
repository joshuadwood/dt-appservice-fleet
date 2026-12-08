"""CRUD service — FastAPI on pure uvicorn (ASGI, single process)."""
import os, logging, sys
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("crud")
VARIANT = os.getenv("APP_VARIANT", "fastapi-hypercorn")
app = FastAPI(title=f"CRUD ({VARIANT})")
DB, NEXT = {}, {"id": 1}

class Item(BaseModel):
    name: str
    qty: int = 0

@app.get("/")
def root():
    return {"service": VARIANT, "runtime": "python", "items": len(DB)}

@app.get("/health")
def health():
    return {"status": "ok", "variant": VARIANT}

@app.get("/items")
def list_items():
    return list(DB.values())

@app.post("/items", status_code=201)
def create(item: Item):
    i = NEXT["id"]; NEXT["id"] += 1
    DB[i] = {"id": i, **item.model_dump()}
    log.info("created item %s", i)
    return DB[i]

@app.get("/items/{iid}")
def read(iid: int):
    if iid not in DB: raise HTTPException(404, "not found")
    return DB[iid]

@app.put("/items/{iid}")
def update(iid: int, item: Item):
    if iid not in DB: raise HTTPException(404, "not found")
    DB[iid] = {"id": iid, **item.model_dump()}
    return DB[iid]

@app.delete("/items/{iid}", status_code=204)
def delete(iid: int):
    if iid not in DB: raise HTTPException(404, "not found")
    del DB[iid]

@app.get("/slow")
def slow():
    import time; time.sleep(0.25)
    return {"slept": 0.25}

@app.get("/boom")
def boom():
    raise HTTPException(500, "deliberate error for trace testing")
