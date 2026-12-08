"""CRUD service — Django on gunicorn (WSGI). Single-file Django project."""
import os, sys, json, logging
from django.conf import settings
from django.http import JsonResponse, HttpResponse
from django.urls import path
from django.core.wsgi import get_wsgi_application
from django.views.decorators.csrf import csrf_exempt

logging.basicConfig(stream=sys.stdout, level=logging.INFO)
VARIANT = os.getenv("APP_VARIANT", "django-gunicorn")

settings.configure(
    DEBUG=False, SECRET_KEY="lab-only-not-a-secret", ALLOWED_HOSTS=["*"],
    ROOT_URLCONF=__name__, MIDDLEWARE=["django.middleware.common.CommonMiddleware"],
    INSTALLED_APPS=[], DATABASES={}, LOGGING_CONFIG=None,
)

DB, NEXT = {}, {"id": 1}

def root(r):    return JsonResponse({"service": VARIANT, "runtime": "python", "items": len(DB)})
def health(r):  return JsonResponse({"status": "ok", "variant": VARIANT})
def slow(r):
    import time; time.sleep(0.25); return JsonResponse({"slept": 0.25})
def boom(r):    return HttpResponse("deliberate error", status=500)

@csrf_exempt
def items(r):
    if r.method == "POST":
        b = json.loads(r.body or b"{}")
        i = NEXT["id"]; NEXT["id"] += 1
        DB[i] = {"id": i, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
        return JsonResponse(DB[i], status=201)
    return JsonResponse(list(DB.values()), safe=False)

@csrf_exempt
def item(r, iid):
    iid = int(iid)
    if iid not in DB: return JsonResponse({"error": "not found"}, status=404)
    if r.method == "DELETE":
        del DB[iid]; return HttpResponse(status=204)
    if r.method == "PUT":
        b = json.loads(r.body or b"{}")
        DB[iid] = {"id": iid, "name": b.get("name", "unnamed"), "qty": b.get("qty", 0)}
    return JsonResponse(DB[iid])

urlpatterns = [
    path("", root), path("health", health), path("slow", slow), path("boom", boom),
    path("items", items), path("items/<int:iid>", item),
]
application = get_wsgi_application()
