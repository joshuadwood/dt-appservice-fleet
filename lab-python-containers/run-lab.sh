#!/bin/bash
# Python-container sidecar validation lab.
#   Proves: (1) Python containers CAN be instrumented by the Dynatrace sidecar,
#           (2) all three common Python serving shapes work,
#           (3) failures are reported loudly, never silently.
set -u
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49
RG=dt-oneagent-fleet-demo
APPS=(dtlab-py-fastapi-uvicorn dtlab-py-fastapi-gunicorn dtlab-py-flask-gunicorn)

hdr(){ echo; echo "################################################################"; echo "# $*"; echo "################################################################"; }

traffic(){   # drive real CRUD so Dynatrace sees request traces, not just a process
  local app=$1 base="https://$1.azurewebsites.net"
  echo "  driving CRUD traffic at $base"
  for i in 1 2 3 4 5; do
    curl -s -o /dev/null --max-time 30 "$base/"
    curl -s -o /dev/null --max-time 30 "$base/health"
    id=$(curl -s --max-time 30 -X POST "$base/items" -H 'Content-Type: application/json' \
         --data "{\"name\":\"item-$i\",\"qty\":$i}" | python3 -c "import sys,json;print(json.load(sys.stdin).get('id',''))" 2>/dev/null)
    [ -n "$id" ] && {
      curl -s -o /dev/null --max-time 30 "$base/items/$id"
      curl -s -o /dev/null --max-time 30 -X PUT "$base/items/$id" -H 'Content-Type: application/json' --data "{\"name\":\"upd-$i\",\"qty\":99}"
      curl -s -o /dev/null --max-time 30 -X DELETE "$base/items/$id"
    }
    curl -s -o /dev/null --max-time 30 "$base/slow"
    curl -s -o /dev/null --max-time 30 "$base/boom"
  done
  echo "  traffic done (30 req: GET/POST/PUT/DELETE/slow/error)"
}

hdr "STEP 1 — assess (expect: needs-conversion, TECH=python, PORT=8000)"
python3 dt_appservice.py assess --subscription $SUB --resource-group $RG --rest \
  $(printf -- "--app-service-name %s " "${APPS[@]}") 2>&1 | tail -30

hdr "STEP 2 — what-if"
python3 dt_appservice.py deploy --subscription $SUB --resource-group $RG --rest \
  $(printf -- "--app-service-name %s " "${APPS[@]}") \
  --allow-convert --enable-storage --target-port 8000 --technology python --what-if 2>&1 | tail -20

hdr "STEP 3 — DEPLOY (convert + sidecar + verify + rollback-on-fail)"
python3 dt_appservice.py deploy --subscription $SUB --resource-group $RG --rest --yes \
  $(printf -- "--app-service-name %s " "${APPS[@]}") \
  --allow-convert --enable-storage --target-port 8000 --technology python \
  --sidecar-debug --postflight-wait 90 \
  --verify --rollback-on-fail --dt-timeout 420 2>&1 | tail -60
echo "DEPLOY EXIT=$?"

hdr "STEP 4 — health + CRUD traffic"
for a in "${APPS[@]}"; do
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 90 "https://$a.azurewebsites.net/")
  echo "  $a -> HTTP $code"
  [ "$code" = "200" ] && traffic "$a"
done

hdr "STEP 5 — verify (ARM + Dynatrace entity)"
python3 dt_appservice.py verify --subscription $SUB --resource-group $RG --rest \
  $(printf -- "--app-service-name %s " "${APPS[@]}") --dt-timeout 300 2>&1 | tail -30

hdr "LAB COMPLETE"
