#!/bin/bash
set -u
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49
RG=dt-oneagent-fleet-demo
PLAN=dtfleet-ctr-plan
ACR=joshwoodacr
REG=joshwoodacr.azurecr.io
RU=$(az acr credential show -n $ACR --subscription $SUB --query username -o tsv)
RP=$(az acr credential show -n $ACR --subscription $SUB --query "passwords[0].value" -o tsv)

for v in fastapi-uvicorn fastapi-gunicorn flask-gunicorn; do
  APP="dtlab-py-${v}"
  echo "######## $APP ########"
  az webapp create -g $RG -p $PLAN -n "$APP" --subscription $SUB \
      --deployment-container-image-name "$REG/dtlab/$v:1" -o none 2>&1 | tail -3
  az webapp config appsettings set -g $RG -n "$APP" --subscription $SUB --settings \
      WEBSITES_PORT=8000 \
      DOCKER_REGISTRY_SERVER_URL="https://$REG" \
      DOCKER_REGISTRY_SERVER_USERNAME="$RU" \
      DOCKER_REGISTRY_SERVER_PASSWORD="$RP" \
      WEBSITES_CONTAINER_START_TIME_LIMIT=600 -o none 2>&1 | tail -3
  az webapp log config -g $RG -n "$APP" --subscription $SUB \
      --docker-container-logging filesystem -o none 2>&1 | tail -2
  echo "   created: https://${APP}.azurewebsites.net"
done
echo "######## restarting + settling ########"
for v in fastapi-uvicorn fastapi-gunicorn flask-gunicorn; do
  az webapp restart -g $RG -n "dtlab-py-${v}" --subscription $SUB -o none
done
sleep 90
echo "######## health ########"
for v in fastapi-uvicorn fastapi-gunicorn flask-gunicorn; do
  APP="dtlab-py-${v}"
  code=$(curl -s -o /tmp/b.$$ -w "%{http_code}" --max-time 60 "https://${APP}.azurewebsites.net/")
  echo "  $APP -> HTTP $code  $(head -c 120 /tmp/b.$$)"
done
echo "######## PROVISION DONE ########"
