import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from main.models import Filial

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
    return _cors(
        JsonResponse(
            {
                "ok": True,
                "synced_at": snap["synced_at"],
                "groups_count": len(snap["groups"]),
                "attendances_count": len(snap["attendances"]),
                "students_count": len(snap["students"]),
            }
        )
    )
EOF

python3 - << 'EOF'
from pathlib import Path

urls_files = sorted(Path(".").glob("*/urls.py"))
for uf in urls_files:
    txt = uf.read_text(encoding="utf-8")
    if "urlpatterns" in txt and "extension_sync_view" not in txt:
        addition = (
            "\nfrom django.urls import path\n"
            "from main.extension_sync import extension_sync_view\n"
            "urlpatterns += [path('api/extension-sync/', extension_sync_view)]\n"
        )
        uf.write_text(txt + addition, encoding="utf-8")
        print("URL qo'shildi:", uf)
        break
EOF

cat << 'EOF' > bot/notifier.py
import html
import os
import re
import time
import zlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from main.models import Filial, NotificationLog
from main.extension_sync import load_kelajak_snapshot
from bot.buttons import all_report_inline_kb, group_alert_inline_kb
from bot.schedule_data import STATIC_TEACHERS_SCHEDULE

KELAJAK_API = "https://kelajak.uzedu.uz/api"
TZ = ZoneInfo("Asia/Tashkent")


def get_proxies() -> dict | None:
    proxy_url = (os.getenv("KELAJAK_PROXY") or os.getenv("HTTPS_PROXY") or "").strip()
    return {"http": proxy_url, "https": proxy_url} if proxy_url else None


def norm_space(val: str) -> str:
    return " ".join(str(val or "").split()).strip()


def norm_key(val: str) -> str:
    return norm_space(val).lower()


def extract_jwt_token(raw: str) -> str:
    txt = (raw or "").strip().strip('"').strip("'")
    if txt.lower().startswith("bearer "):
        txt = txt[7:].strip().strip('"').strip("'")
    m = re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", txt)
    return m.group(0) if m else txt


def kelajak_headers(token: str) -> dict:
    clean = extract_jwt_token(token)
    return {
        "Authorization": f"Bearer {clean}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://kelajak.uzedu.uz",
        "Referer": "https://kelajak.uzedu.uz/",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    }


def post_api(url: str, headers: dict, body: dict, timeout: tuple = (6, 15)):
    proxies = get_proxies()
    res = requests.post(url, headers=headers, json=body, timeout=timeout, proxies=proxies)
    if res.status_code == 429:
        time.sleep(1.5)
        res = requests.post(url, headers=headers, json=body, timeout=timeout, proxies=proxies)
    return res


def get_active_filial_for_chat(chat_id: int):
    qs = Filial.objects.filter(telegram_chat_id=chat_id, is_active=True)
    with_token = qs.exclude(kelajak_token__isnull=True).exclude(kelajak_token="").first()
    return with_token or qs.first()


def fetch_kelajak_dataset(token: str, now: datetime) -> tuple[list, list, list, str]:
    """Avval proxy/to'g'ridan-to'g'ri API orqali urinadi, bo'lmasa Chrome Extension bazasidan oladi"""
    snap = load_kelajak_snapshot()

    if get_proxies() or not snap:
        try:
            headers = kelajak_headers(token)
            groups = []
            page = 0
            while True:
                res = post_api(
                    f"{KELAJAK_API}/StudentGroup/GetAllStudentGroups",
                    headers,
                    {"pageIndex": page, "pageSize": 200, "filter": []},
                )
                if res.status_code in (401, 403):
                    raise PermissionError("⚠️ Kelajak tokeni muddati tugagan.")
                if not res.ok:
                    break
                data = res.json()
                batch = data if isinstance(data, list) else (data.get("items") or [])
                groups.extend(batch)
                total = 0 if isinstance(data, list) else (data.get("totalItems") or data.get("total") or 0)
                page += 1
                if len(groups) >= total or not batch:
                    break

            attendances = []
            page = 0
            while True:
                res = post_api(
                    f"{KELAJAK_API}/Attendance/GetAllStudentAttendances",
                    headers,
                    {
                        "pageIndex": page,
                        "pageSize": 500,
                        "filter": [
                            {"key": "month", "value": str(now.month)},
                            {"key": "year", "value": str(now.year)},
                        ],
                    },
                )
                if res.status_code in (401, 403):
                    raise PermissionError("⚠️ Kelajak tokeni muddati tugagan.")
                res.raise_for_status()
                data = res.json()
                batch = data.get("items") or []
                attendances.extend(batch)
                total = data.get("totalItems") or data.get("total") or 0
                page += 1
                if len(attendances) >= total or not batch:
                    break

            students = []
            try:
                res = post_api(
                    f"{KELAJAK_API}/Student/GetAllStudents",
                    headers,
                    {"pageIndex": 0, "pageSize": 1000, "filter": []},
                )
                if res.ok:
                    data = res.json()
                    students = data if isinstance(data, list) else (data.get("items") or [])
            except Exception:
                pass

            return groups, attendances, students, ""
        except PermissionError:
            raise
        except Exception:
            if not snap:
                raise ConnectionError(
                    "🌐 Server kelajak.uzedu.uz saytiga to‘g‘ridan-to‘g‘ri ulana olmadi.\n"
                    "Kompyuterdagi Chrome brauzerda kelajak.uzedu.uz sahifasini ochib extension orqali sinxronlang."
                )

    return (
        snap.get("groups") or [],
        snap.get("attendances") or [],
        snap.get("students") or [],
        snap.get("synced_at") or "",
    )


def verify_and_fetch_groups(token: str) -> list:
    clean = extract_jwt_token(token)
    if not clean or len(clean) < 20:
        raise ValueError("Token juda qisqa yoki noto‘g‘ri nusxalangan.")
    return STATIC_TEACHERS_SCHEDULE


def get_student_today_status(st: dict, today_str: str):
    for d in st.get("dayAttendanceDTOs") or []:
        if str(d.get("markedAt", "")).startswith(today_str):
            return d.get("attendanceStatus")
    return None


def stable_lesson_log_id(teacher_id: int, group_name: str, start_hhmm: str) -> int:
    raw = f"{teacher_id}:{norm_key(group_name)}:{start_hhmm}".encode("utf-8")
    return 10_000_000 + (zlib.crc32(raw) % 89_000_000)


def extract_person_name(item: dict) -> str:
    st_obj = item.get("student") if isinstance(item.get("student"), dict) else item
    full = norm_space(st_obj.get("fullName"))
    if full:
        return full
    parts = [
        norm_space(st_obj.get("lastName")),
        norm_space(st_obj.get("firstName")),
        norm_space(st_obj.get("middleName")),
    ]
    return norm_space(" ".join(p for p in parts if p))


def build_indexes(groups: list, attendances: list, students: list, today_str: str):
    by_teacher_name: dict[tuple[int, str], dict] = {}
    by_group_name: dict[str, dict] = {}
    for g in groups:
        t_id = int(g.get("teacherId") or 0)
        g_k = norm_key(g.get("name"))
        if t_id and g_k:
            by_teacher_name[(t_id, g_k)] = g
        if g_k and g_k not in by_group_name:
            by_group_name[g_k] = g

    by_pinfl = {}
    by_sid = {}
    by_name_act = {}
    by_name = {}
    by_activity_rows: dict[str, list[dict]] = {}
    by_group_id_att: dict[int, list[dict]] = {}

    for st in attendances:
        status = get_student_today_status(st, today_str)
        pinfl = norm_space(st.get("pinfl"))
        sid = st.get("studentId") or st.get("id")
        gid = st.get("studentGroupId") or st.get("groupId")
        full_name = extract_person_name(st)
        fname_k = norm_key(full_name)
        aname_k = norm_key(st.get("extraActivityName"))

        if pinfl:
            by_pinfl[pinfl] = status
        if sid:
            by_sid[int(sid)] = status
        if fname_k and aname_k:
            by_name_act[(fname_k, aname_k)] = status
        if fname_k:
            by_name[fname_k] = status
        if aname_k:
            by_activity_rows.setdefault(aname_k, []).append(st)
        if gid:
            by_group_id_att.setdefault(int(gid), []).append(st)

    students_by_gid: dict[int, list[dict]] = {}
    for st in students:
        gid = st.get("studentGroupId") or st.get("groupId")
        if gid:
            students_by_gid.setdefault(int(gid), []).append(st)
        for sg in st.get("studentGroups") or st.get("groups") or []:
            sg_id = sg.get("studentGroupId") or sg.get("groupId") or sg.get("id")
            if sg_id:
                students_by_gid.setdefault(int(sg_id), []).append(st)

    return {
        "by_teacher_name": by_teacher_name,
        "by_group_name": by_group_name,
        "by_pinfl": by_pinfl,
        "by_sid": by_sid,
        "by_name_act": by_name_act,
        "by_name": by_name,
        "by_activity_rows": by_activity_rows,
        "by_group_id_att": by_group_id_att,
        "students_by_gid": students_by_gid,
    }


def match_students_for_lesson(idx: dict, teacher_id: int, lesson: dict, today_str: str) -> dict:
    target_g = norm_key(lesson.get("studentGroupName"))
    target_a = norm_key(lesson.get("extraActivityName"))

    grp_meta = idx["by_teacher_name"].get((int(teacher_id), target_g)) or idx["by_group_name"].get(target_g)
    passed = []
    missing = []

    if grp_meta:
        gid = int(grp_meta["id"])
        exp_count = int(grp_meta.get("studentCount") or 0)
        if exp_count == 0:
            return {"passed": [], "missing": []}

        roster = idx["by_group_id_att"].get(gid) or idx["students_by_gid"].get(gid) or []
        if roster:
            for item in roster:
                st_obj = item.get("student") if isinstance(item.get("student"), dict) else item
                full_name = extract_person_name(item)
                if not full_name:
                    continue

                status = get_student_today_status(item, today_str)
                if status is None:
                    pinfl = norm_space(st_obj.get("pinfl"))
                    sid = st_obj.get("studentId") or st_obj.get("id")
                    fname_k = norm_key(full_name)
                    if pinfl and pinfl in idx["by_pinfl"]:
                        status = idx["by_pinfl"][pinfl]
                    elif sid and int(sid) in idx["by_sid"]:
                        status = idx["by_sid"][int(sid)]
                    elif (fname_k, target_a) in idx["by_name_act"]:
                        status = idx["by_name_act"][(fname_k, target_a)]
                    elif fname_k in idx["by_name"]:
                        status = idx["by_name"][fname_k]

                if status == 2:
                    if full_name not in passed:
                        passed.append(full_name)
                else:
                    if full_name not in missing:
                        missing.append(full_name)
            return {"passed": passed, "missing": missing}

    for st in idx["by_activity_rows"].get(target_a, []):
        full_name = extract_person_name(st)
        if not full_name:
            continue
        status = get_student_today_status(st, today_str)
        if status == 2:
            if full_name not in passed:
                passed.append(full_name)
        else:
            if full_name not in missing:
                missing.append(full_name)

    return {"passed": passed, "missing": missing}


def format_lesson_title(lesson: dict) -> str:
    act = norm_space(lesson.get("extraActivityName"))
    grp = norm_space(lesson.get("studentGroupName"))
    if act and grp and act.lower() != grp.lower():
        return f"{act} — {grp}"
    return act or grp or "Noma'lum to‘garak"


def format_lesson_time(lesson: dict) -> str:
    s = str(lesson.get("startTime") or "").strip()[:5]
    e = str(lesson.get("endTime") or "").strip()[:5]
    return f"{s} – {e}" if (s and e) else (s or "Vaqt belgilanmagan")


def render_static_lesson_text(
    teacher_name: str,
    lesson: dict,
    stats: dict,
    mode: str = "missing",
    status_badge: str = "",
) -> str:
    title = html.escape(format_lesson_title(lesson))
    teacher_clean = html.escape(norm_space(teacher_name))
    time_window = html.escape(format_lesson_time(lesson))

    passed = stats.get("passed") or []
    missing = stats.get("missing") or []

    passed_lines = [f"✅ <b>O‘tganlar ({len(passed)} ta):</b>"]
    if passed:
        for i, name in enumerate(passed, 1):
            passed_lines.append(f"{i}. {html.escape(name)}")
    else:
        passed_lines.append("— Yo‘q")

    missing_lines = [f"❌ <b>O‘tmaganlar ({len(missing)} ta):</b>"]
    if missing:
        for i, name in enumerate(missing, 1):
            missing_lines.append(f"{i}. {html.escape(name)}")
    else:
        missing_lines.append("— Yo‘q")

    header = []
    if status_badge:
        header.append(status_badge)
    header.extend([
        f"📚 <b>To‘garak:</b> {title}",
        f"👨‍🏫 <b>O‘qituvchi:</b> {teacher_clean}",
        f"🕒 <b>Vaqti:</b> {time_window}",
    ])

    body = (passed_lines + missing_lines) if mode == "passed" else (missing_lines + passed_lines)
    return "\n".join(header + body)[:4000]


def pack_blocks_into_messages(blocks: list[str], max_len: int = 3850) -> list[str]:
    chunks = []
    current = ""
    sep = "\n\n━━━━━━━━━━━━━━\n\n"

    for blk in blocks:
        if len(blk) > max_len:
            blk = blk[: max_len - 10] + "\n..."
        if not current:
            current = blk
        elif len(current) + len(sep) + len(blk) <= max_len:
            current += sep + blk
        else:
            chunks.append(current)
            current = blk

    if current:
        chunks.append(current)
    return chunks


def build_all_report_sync(chat_id: int, mode: str = "missing"):
    filial = get_active_filial_for_chat(chat_id)
    if not filial:
        return None, None, "❌ Avval /start buyrug‘ini bosing."

    now = datetime.now(TZ)
    today_weekday = now.isoweekday()
    today_str = now.strftime("%Y-%m-%d")

    groups, attendances, students, synced_at = fetch_kelajak_dataset(filial.kelajak_token or "", now)
    idx = build_indexes(groups, attendances, students, today_str)

    todays_lessons = []
    for teacher in STATIC_TEACHERS_SCHEDULE:
        t_id = teacher["id"]
        t_name = teacher["name"]
        for lesson in teacher.get("lessons") or []:
            if today_weekday not in (lesson.get("day") or []):
                continue
            todays_lessons.append((str(lesson.get("startTime") or "")[:5], t_id, t_name, lesson))

    todays_lessons.sort(key=lambda item: (item[0], norm_key(item[3].get("studentGroupName"))))

    blocks = []
    total_passed = 0
    total_missing = 0

    for _, t_id, t_name, lesson in todays_lessons:
        stats = match_students_for_lesson(idx, t_id, lesson, today_str)
        passed = stats["passed"]
        missing = stats["missing"]
        if not passed and not missing:
            continue

        total_passed += len(passed)
        total_missing += len(missing)
        blocks.append(render_static_lesson_text(t_name, lesson, stats, mode=mode))

    if not blocks:
        return (
            ["📅 Bugungi jadval bo‘yicha o‘quvchisi bor faol darslar topilmadi."],
            all_report_inline_kb(mode, 0, 0),
            None,
        )

    if synced_at:
        blocks[-1] += f"\n\n🔄 <i>Extension sinxron: {html.escape(synced_at)}</i>"

    chunks = pack_blocks_into_messages(blocks)
    return chunks, all_report_inline_kb(mode, total_missing, total_passed), None


def refresh_single_lesson_sync(filial_id: int, teacher_id: int, lesson_idx: int, mode: str = "missing"):
    filial = Filial.objects.filter(id=filial_id, is_active=True).first()
    if not filial:
        return None, None, "⚠️ Markaz topilmadi."

    teacher = next((t for t in STATIC_TEACHERS_SCHEDULE if int(t["id"]) == int(teacher_id)), None)
    if not teacher or lesson_idx < 0 or lesson_idx >= len(teacher.get("lessons") or []):
        return None, None, "❌ Dars jadvali topilmadi."

    lesson = teacher["lessons"][lesson_idx]
    now = datetime.now(TZ)
    today_str = now.strftime("%Y-%m-%d")

    groups, attendances, students, synced_at = fetch_kelajak_dataset(filial.kelajak_token or "", now)
    idx = build_indexes(groups, attendances, students, today_str)
    stats = match_students_for_lesson(idx, teacher["id"], lesson, today_str)

    text = render_static_lesson_text(teacher["name"], lesson, stats, mode=mode)
    if synced_at:
        text += f"\n\n🔄 <i>Extension sinxron: {html.escape(synced_at)}</i>"
    kb = group_alert_inline_kb(
        mode,
        filial.id,
        int(teacher_id),
        int(lesson_idx),
        len(stats["missing"]),
        len(stats["passed"]),
    )
    return text, kb, None


def refresh_single_group_sync(
    filial_id: int,
    group_id: int,
    activity_id: int,
    mode: str = "missing",
    sched_id: int = 0,
):
    return refresh_single_lesson_sync(filial_id, group_id, activity_id, mode=mode)


def check_due_lessons_sync():
    now = datetime.now(TZ)
    today_weekday = now.isoweekday()
    today_str = now.strftime("%Y-%m-%d")
    messages_to_send = []

    filials = Filial.objects.filter(is_active=True, telegram_chat_id__isnull=False)

    for filial in filials:
        try:
            groups, attendances, students, _ = fetch_kelajak_dataset(filial.kelajak_token or "", now)
            idx = build_indexes(groups, attendances, students, today_str)
        except Exception:
            continue

        for teacher in STATIC_TEACHERS_SCHEDULE:
            t_id = int(teacher["id"])
            t_name = teacher["name"]

            for lesson_idx, lesson in enumerate(teacher.get("lessons") or []):
                if today_weekday not in (lesson.get("day") or []):
                    continue

                s_raw = str(lesson.get("startTime") or "").strip()[:5]
                e_raw = str(lesson.get("endTime") or "").strip()[:5]
                if len(s_raw) < 5 or len(e_raw) < 5:
                    continue

                try:
                    start_t = datetime.strptime(s_raw, "%H:%M").time()
                    end_t = datetime.strptime(e_raw, "%H:%M").time()
                except ValueError:
                    continue

                log_gid = stable_lesson_log_id(t_id, lesson.get("studentGroupName", ""), s_raw)
                events = [
                    ("start", datetime.combine(now.date(), start_t, tzinfo=TZ), "🟢 <b>Dars va Face-ID boshlandi</b>"),
                    ("end", datetime.combine(now.date(), end_t, tzinfo=TZ), "🔴 <b>Dars va Face-ID tugadi</b>"),
                ]

                for ev_type, target_dt, badge in events:
                    if not (target_dt <= now <= target_dt + timedelta(minutes=15)):
                        continue

                    if NotificationLog.objects.filter(
                        filial=filial,
                        group_id=log_gid,
                        lesson_date=now.date(),
                        event_type=ev_type,
                    ).exists():
                        continue

                    stats = match_students_for_lesson(idx, t_id, lesson, today_str)
                    if not stats["passed"] and not stats["missing"]:
                        continue

                    text = render_static_lesson_text(t_name, lesson, stats, mode="missing", status_badge=badge)
                    kb = group_alert_inline_kb(
                        "missing",
                        filial.id,
                        t_id,
                        lesson_idx,
                        len(stats["missing"]),
                        len(stats["passed"]),
                    )
                    messages_to_send.append((filial.telegram_chat_id, text, kb))

                    NotificationLog.objects.create(
                        filial=filial,
                        group_id=log_gid,
                        lesson_date=now.date(),
                        event_type=ev_type,
                    )

    return messages_to_send