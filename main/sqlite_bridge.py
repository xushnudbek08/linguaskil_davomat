import json
import requests
from django.contrib.auth import get_user_model
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import RequestFactory
from django.urls import resolve, reverse
from main.models import Filial


def sync_payload_to_sqlite(payload: dict) -> dict:
    if not payload or not payload.get("attendances"):
        return {"db_synced": False, "reason": "attendances bo'sh"}

    token = (payload.get("token") or "").strip()
    if token:
        Filial.objects.filter(is_active=True).update(kelajak_token=token)

    try:
        sync_path = reverse("sync")
    except Exception:
        sync_path = "/sync/"

    match = resolve(sync_path)
    rf = RequestFactory()
    fake_req = rf.post(sync_path)

    User = get_user_model()
    user = User.objects.filter(is_superuser=True).first() or User.objects.first()
    if user is None:
        user = User(username="extension_sync", is_staff=True, is_superuser=True)
    fake_req.user = user

    SessionMiddleware(lambda r: None).process_request(fake_req)
    fake_req.session.save()
    MessageMiddleware(lambda r: None).process_request(fake_req)

    orig_send = requests.sessions.Session.send

    def patched_send(self, prepared_request, **kwargs):
        url = str(prepared_request.url or "")
        if "kelajak.uzedu.uz" in url:
            body_str = ""
            if prepared_request.body:
                body_str = (
                    prepared_request.body.decode("utf-8", errors="ignore")
                    if isinstance(prepared_request.body, bytes)
                    else str(prepared_request.body)
                )
            page_idx = 0
            try:
                parsed_body = json.loads(body_str) if body_str else {}
                page_idx = int(parsed_body.get("pageIndex") or 0)
            except Exception:
                page_idx = 0

            if "GetAllStudentAttendances" in url:
                all_items = payload.get("attendances") or []
                items = all_items if page_idx == 0 else []
                resp_data = {"items": items, "totalItems": len(all_items)}
            elif "GetAllStudentGroups" in url:
                all_items = payload.get("groups") or []
                items = all_items if page_idx == 0 else []
                resp_data = {"items": items, "totalItems": len(all_items)}
            elif "GetAllStudents" in url:
                all_items = payload.get("students") or []
                items = all_items if page_idx == 0 else []
                resp_data = {"items": items, "totalItems": len(all_items)}
            else:
                resp_data = {"items": [], "totalItems": 0}

            resp = requests.Response()
            resp.status_code = 200
            resp.url = url
            resp._content = json.dumps(resp_data).encode("utf-8")
            resp.headers["Content-Type"] = "application/json"
            return resp
        return orig_send(self, prepared_request, **kwargs)

    requests.sessions.Session.send = patched_send
    try:
        match.func(fake_req, *match.args, **match.kwargs)
        return {"db_synced": True}
    except Exception as exc:
        return {"db_synced": False, "error": str(exc)}
    finally:
        requests.sessions.Session.send = orig_send