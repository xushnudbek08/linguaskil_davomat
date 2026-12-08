import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from main.models import Filial
from main.sqlite_bridge import sync_payload_to_sqlite

TZ = ZoneInfo("Asia/Tashkent")


def get_snapshot_path() -> Path:
    data_dir = Path("/app/data")
    if data_dir.exists() and data_dir.is_dir():
        return data_dir / "kelajak_snapshot.json"
    return Path(settings.BASE_DIR) / "kelajak_snapshot.json"


def save_kelajak_snapshot(payload: dict) -> dict:
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    existing = load_kelajak_snapshot() or {}

    groups = payload.get("groups")
    if not isinstance(groups, list) or not groups:
        groups = existing.get("groups", [])

    attendances = payload.get("attendances")
    if not isinstance(attendances, list):
        attendances = existing.get("attendances", [])

    students = payload.get("students")
    if not isinstance(students, list):
        students = existing.get("students", [])

    snapshot = {
        "synced_at": now_str,
        "groups": groups,
        "attendances": attendances,
        "students": students,
    }
    path = get_snapshot_path()
    path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    return snapshot


def load_kelajak_snapshot() -> dict | None:
    path = get_snapshot_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _cors(response: JsonResponse) -> JsonResponse:
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return response


@csrf_exempt
def extension_sync_view(request):
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))

    if request.method == "GET":
        snap = load_kelajak_snapshot()
        if not snap:
            return _cors(JsonResponse({"ok": True, "synced": False, "message": "Hali ma'lumot kelmagan"}))
        return _cors(
            JsonResponse(
                {
                    "ok": True,
                    "synced": True,
                    "synced_at": snap.get("synced_at"),
                    "groups_count": len(snap.get("groups") or []),
                    "attendances_count": len(snap.get("attendances") or []),
                    "students_count": len(snap.get("students") or []),
                }
            )
        )

    if request.method != "POST":
        return _cors(JsonResponse({"ok": False, "error": "Method not allowed"}, status=405))

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return _cors(JsonResponse({"ok": False, "error": "Noto'g'ri JSON"}, status=400))

    token = str(body.get("token") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    if len(token) > 20:
        Filial.objects.filter(is_active=True).update(kelajak_token=token)

    snap = save_kelajak_snapshot(body)
    db_sync = sync_payload_to_sqlite({**snap, "token": token})

    return _cors(
        JsonResponse(
            {
                "ok": True,
                "synced_at": snap["synced_at"],
                "groups_count": len(snap["groups"]),
                "attendances_count": len(snap["attendances"]),
                "students_count": len(snap["students"]),
                "db_sync": db_sync,
            }
        )
    )