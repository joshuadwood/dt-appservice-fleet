#!/bin/bash
set -u
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49
RG=dt-oneagent-fleet-demo
PLAN=dtfleet-ctr-plan
REG=joshwoodacr.azurecr.io
RU=$(az acr credential show -n joshwoodacr --subscription $SUB --query username -o tsv)
RP=$(az acr credential show -n joshwoodacr --subscription $SUB --query "passwords[0].value" -o tsv)

for v in django-gunicorn starlette-uvicorn fastapi-hypercorn dash-gunicorn streamlit; do
  APP="dtlab-py-${v}"
  echo "######## $APP ########"
  az webapp create -g $RG -p $PLAN -n "$APP" --subscription $SUB \
      --container-image-name "$REG/dtlab/$v:1" -o none 2>&1 | grep -v WARNING | tail -2
  az webapp config appsettings set -g $RG -n "$APP" --subscription $SUB --settings \
      WEBSITES_PORT=8000 \
      DOCKER_REGISTRY_SERVER_URL="https://$REG" \
      DOCKER_REGISTRY_SERVER_USERNAME="$RU" \
      DOCKER_REGISTRY_SERVER_PASSWORD="$RP" \
      WEBSITES_CONTAINER_START_TIME_LIMIT=600 -o none 2>&1 | tail -1
  az webapp log config -g $RG -n "$APP" --subscription $SUB --docker-container-logging filesystem -o none 2>&1 | tail -1
  # Always On: the lab proved an idle site never starts its containers on restart alone.
  az webapp config set -g $RG -n "$APP" --subscription $SUB --always-on true -o none 2>&1 | tail -1
  echo "   https://${APP}.azurewebsites.net"
done
echo "######## settling ########"; sleep 150
echo "######## health ########"
for v in django-gunicorn starlette-uvicorn fastapi-hypercorn dash-gunicorn streamlit; do
  APP="dtlab-py-${v}"
  c=$(curl -s -o /tmp/h.$$ -w "%{http_code}" --max-time 120 "https://${APP}.azurewebsites.net/")
  echo "  $APP -> HTTP $c  $(head -c 110 /tmp/h.$$ | tr -d '\n')"
done
echo "######## PROVISION-NEW DONE ########"
