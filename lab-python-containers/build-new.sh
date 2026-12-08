#!/bin/bash
SUB=8ab59822-f4d2-4576-b34f-58a6d4cdac49
for v in django-gunicorn starlette-uvicorn fastapi-hypercorn dash-gunicorn streamlit; do
  echo "######## BUILD $v ########"
  az acr build --registry joshwoodacr --subscription $SUB \
    --image "dtlab/$v:1" --file "$v/Dockerfile" "$v" --platform linux 2>&1 \
    | grep -aE "Successfully pushed|Run ID|^ERROR|error:|failed" | tail -4
done
echo "######## BUILDS DONE ########"
