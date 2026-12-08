#!/bin/bash
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49
ACR=joshwoodacr
for v in fastapi-uvicorn fastapi-gunicorn flask-gunicorn; do
  echo "######## BUILD $v ########"
  az acr build --registry $ACR --subscription $SUB \
    --image "dtlab/$v:1" --file "$v/Dockerfile" "$v" --platform linux 2>&1 \
    | grep -aE "^Step|Successfully built|Successfully tagged|Successfully pushed|error|Error|ERROR|denied|Run ID" | tail -12
  echo "   exit=$?"
done
echo "######## ALL BUILDS DONE ########"
