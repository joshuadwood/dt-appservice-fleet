#!/bin/bash
set -u
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49; RG=dt-oneagent-fleet-demo
VARIANTS="django-gunicorn starlette-uvicorn fastapi-hypercorn dash-gunicorn streamlit"
APPARGS=""; for v in $VARIANTS; do APPARGS="$APPARGS --app-service-name dtlab-py-$v"; done

echo "######## DEPLOY (convert + sidecar, technology=python) ########"
python3 ../dt_appservice.py deploy --subscription $SUB --resource-group $RG --rest --yes $APPARGS \
  --allow-convert --enable-storage --target-port 8000 --technology python \
  --service-name '{name}' --sidecar-debug --sidecar-wait 300 --postflight-wait 60 \
  --verify --rollback-on-fail --dt-timeout 420 2>&1 | tail -55
echo "DEPLOY-RC=$?"

echo; echo "######## TRAFFIC (surface differs per framework) ########"
crud(){ # $1=base url
  local b=$1
  for i in $(seq 1 8); do
    curl -s -o /dev/null --max-time 30 "$b/"
    curl -s -o /dev/null --max-time 30 "$b/health"
    id=$(curl -s --max-time 30 -X POST "$b/items" -H 'Content-Type: application/json' \
         --data "{\"name\":\"i$i\",\"qty\":$i}" | python3 -c "import sys,json;print(json.load(sys.stdin).get('id',''))" 2>/dev/null)
    [ -n "$id" ] && { curl -s -o /dev/null --max-time 30 "$b/items/$id"
                      curl -s -o /dev/null --max-time 30 -X PUT "$b/items/$id" -H 'Content-Type: application/json' --data '{"name":"u","qty":9}'
                      curl -s -o /dev/null --max-time 30 -X DELETE "$b/items/$id"; }
    curl -s -o /dev/null --max-time 30 "$b/slow"
    curl -s -o /dev/null --max-time 30 "$b/boom"
  done
}
for v in $VARIANTS; do
  A="dtlab-py-$v"; B="https://$A.azurewebsites.net"
  c=$(curl -s -o /dev/null -w "%{http_code}" --max-time 120 "$B/")
  echo "  $A -> HTTP $c"
  case "$v" in
    streamlit)   for i in $(seq 1 15); do curl -s -o /dev/null --max-time 30 "$B/"
                   curl -s -o /dev/null --max-time 30 "$B/_stcore/health"; done
                 echo "     streamlit page + health traffic driven" ;;
    dash-gunicorn) crud "$B"; for i in $(seq 1 6); do curl -s -o /dev/null --max-time 30 "$B/"
                     curl -s -o /dev/null --max-time 30 "$B/api"; done
                 echo "     dash UI + flask REST traffic driven" ;;
    *)           crud "$B"; echo "     CRUD traffic driven" ;;
  esac
done
echo "######## LAB-NEW DONE ########"
