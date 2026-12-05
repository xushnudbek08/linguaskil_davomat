import html
import re
import time
import zlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from main.models import Filial, NotificationLog, GroupSchedule
from bot.buttons import all_report_inline_kb, group_alert_inline_kb
from bot.schedule_data import STATIC_TEACHERS_SCHEDULE

KELAJAK_API = "https://kelajak.uzedu.uz/api"
TZ = ZoneInfo("Asia/Tashkent")

_GROUP_INDEX_CACHE: dict[str, tuple[float, dict]] = {}
_ROSTER_CACHE: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_BULK_STUDENTS_CACHE: dict[str, tuple[float, dict[int, list[dict]]]] = {}
_CACHE_TTL = 900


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
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }


def post_api(url: str, headers: dict, body: dict, timeout: int = 20):
    res = None
    for attempt in range(2):
        res = requests.post(url, headers=headers, json=body, timeout=timeout)
        if res.status_code == 429 and attempt == 0:
            time.sleep(2.0)
            continue
        return res
    return res


def get_active_filial_for_chat(chat_id: int):
    qs = Filial.objects.filter(telegram_chat_id=chat_id, is_active=True)
    with_token = qs.exclude(kelajak_token__isnull=True).exclude(kelajak_token="").first()
    return with_token or qs.first()


def get_groups_from_api(token: str) -> list:
    headers = kelajak_headers(token)
    all_groups = []
    page_index = 0
    page_size = 200

    while True:
        res = post_api(
            f"{KELAJAK_API}/StudentGroup/GetAllStudentGroups",
            headers,
            {"pageIndex": page_index, "pageSize": page_size, "filter": []},
            timeout=20,
        )
        if res.status_code in (401, 403):
            raise PermissionError("⚠️ Kelajak tokeni muddati tugagan yoki noto‘g‘ri. 🔑 Tokenni ulash orqali yangilang.")
        if not res.ok:
            break

        payload = res.json()
        if isinstance(payload, list):
            return payload

        batch = payload.get("items") or payload.get("data") or payload.get("result") or []
        all_groups.extend(batch)
        total = payload.get("totalItems") or payload.get("total") or len(all_groups)
        page_index += 1
        if len(all_groups) >= total or not batch:
            break

    return all_groups


def get_group_lookup_index(token: str) -> dict:
    clean = extract_jwt_token(token)
    key = clean[-24:]
    cached = _GROUP_INDEX_CACHE.get(key)
    if cached and (time.time() - cached[0]) < _CACHE_TTL:
        return cached[1]

    by_teacher_and_name: dict[tuple[int, str], dict] = {}
    by_name: dict[str, dict] = {}
    try:
        groups = get_groups_from_api(clean)
        for g in groups:
            t_id = int(g.get("teacherId") or 0)
            g_k = norm_key(g.get("name"))
            if t_id and g_k:
                by_teacher_and_name[(t_id, g_k)] = g
            if g_k and g_k not in by_name:
                by_name[g_k] = g
    except Exception as e:
        print(f"[Kelajak] Guruhlar ro'yxatini olishda xato: {e}")

    pack = {"by_teacher_name": by_teacher_and_name, "by_name": by_name}
    _GROUP_INDEX_CACHE[key] = (time.time(), pack)
    return pack


def get_today_attendances(token: str, now: datetime, extra_filter: list | None = None) -> list:
    headers = kelajak_headers(token)
    page_index = 0
    page_size = 500
    all_items = []

    base_filter = [
        {"key": "month", "value": str(now.month)},
        {"key": "year", "value": str(now.year)},
    ]
    if extra_filter:
        base_filter.extend(extra_filter)

    while True:
        res = post_api(
            f"{KELAJAK_API}/Attendance/GetAllStudentAttendances",
            headers,
            {
                "pageIndex": page_index,
                "pageSize": page_size,
                "filter": base_filter,
            },
            timeout=25,
        )
        if res.status_code in (401, 403):
            raise PermissionError("⚠️ Kelajak tokeni muddati tugagan yoki noto‘g‘ri. 🔑 Tokenni ulash orqali yangilang.")
        res.raise_for_status()

        payload = res.json()
        batch = payload.get("items", [])
        all_items.extend(batch)
        total = payload.get("totalItems") or payload.get("total") or len(all_items)
        page_index += 1
        if len(all_items) >= total or not batch:
            break
    return all_items


def get_bulk_students_by_group(token: str) -> dict[int, list[dict]]:
    clean = extract_jwt_token(token)
    key = clean[-24:]
    cached = _BULK_STUDENTS_CACHE.get(key)
    if cached and (time.time() - cached[0]) < _CACHE_TTL:
        return cached[1]

    headers = kelajak_headers(clean)
    grouped: dict[int, list[dict]] = {}
    try:
        res = post_api(
            f"{KELAJAK_API}/Student/GetAllStudents",
            headers,
            {"pageIndex": 0, "pageSize": 1000, "filter": []},
            timeout=15,
        )
        if res.ok:
            data = res.json()
            items = data if isinstance(data, list) else (data.get("items") or data.get("data") or [])
            for st in items:
                gid = st.get("studentGroupId") or st.get("groupId")
                if gid:
                    grouped.setdefault(int(gid), []).append(st)
                for sg in st.get("studentGroups") or st.get("groups") or []:
                    sg_id = sg.get("studentGroupId") or sg.get("groupId") or sg.get("id")
                    if sg_id:
                        grouped.setdefault(int(sg_id), []).append(st)
    except Exception:
        pass

    _BULK_STUDENTS_CACHE[key] = (time.time(), grouped)
    return grouped


def fetch_roster_for_group_id(
    token: str,
    group_id: int,
    now: datetime,
    total_all_count: int,
    expected_count: int = 0,
) -> list[dict]:
    clean = extract_jwt_token(token)
    cache_key = (clean[-24:], int(group_id))
    cached = _ROSTER_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _CACHE_TTL:
        return cached[1]

    bulk_map = get_bulk_students_by_group(clean)
    if int(group_id) in bulk_map and bulk_map[int(group_id)]:
        roster = bulk_map[int(group_id)]
        _ROSTER_CACHE[cache_key] = (time.time(), roster)
        return roster

    headers = kelajak_headers(clean)
    roster: list[dict] = []

    for f_key in ("studentGroupId", "groupId"):
        try:
            items = get_today_attendances(clean, now, extra_filter=[{"key": f_key, "value": str(group_id)}])
            if items and len(items) < total_all_count:
                roster = items
                break
        except Exception:
            continue

    if not roster:
        post_candidates = [
            (
                f"{KELAJAK_API}/Student/GetAllStudents",
                {"pageIndex": 0, "pageSize": 200, "filter": [{"key": "studentGroupId", "value": str(group_id)}]},
            ),
            (
                f"{KELAJAK_API}/Student/GetAllStudents",
                {"pageIndex": 0, "pageSize": 200, "filter": [{"key": "groupId", "value": str(group_id)}]},
            ),
            (
                f"{KELAJAK_API}/StudentGroup/GetAllStudentGroupStudents",
                {"pageIndex": 0, "pageSize": 200, "filter": [{"key": "studentGroupId", "value": str(group_id)}]},
            ),
        ]
        for url, body in post_candidates:
            try:
                res = post_api(url, headers, body, timeout=12)
                if res.ok:
                    data = res.json()
                    items = data if isinstance(data, list) else (data.get("items") or data.get("data") or [])
                    if items and (expected_count == 0 or len(items) <= expected_count + 10):
                        roster = items
                        break
            except Exception:
                continue

    if not roster:
        for get_url in (
            f"{KELAJAK_API}/StudentGroup/Get?id={group_id}",
            f"{KELAJAK_API}/StudentGroup/GetById?id={group_id}",
            f"{KELAJAK_API}/StudentGroup/GetStudentGroupById?id={group_id}",
        ):
            try:
                res = requests.get(get_url, headers=headers, timeout=12)
                if res.ok:
                    data = res.json()
                    if isinstance(data, dict):
                        items = (
                            data.get("students")
                            or data.get("studentGroupStudents")
                            or data.get("studentList")
                            or data.get("items")
                            or []
                        )
                        if items:
                            roster = items
                            break
            except Exception:
                continue

    _ROSTER_CACHE[cache_key] = (time.time(), roster)
    return roster


def verify_and_fetch_groups(token: str) -> list:
    clean = extract_jwt_token(token)
    if not clean or len(clean) < 20:
        raise ValueError("Token juda qisqa yoki noto‘g‘ri nusxalangan.")
    get_today_attendances(clean, datetime.now(TZ))
    return STATIC_TEACHERS_SCHEDULE


def get_student_today_status(st: dict, today_str: str):
    for d in st.get("dayAttendanceDTOs") or []:
        if str(d.get("markedAt", "")).startswith(today_str):
            return d.get("attendanceStatus")
    return None


def stable_lesson_log_id(teacher_id: int, group_name: str, start_hhmm: str) -> int:
    raw = f"{teacher_id}:{norm_key(group_name)}:{start_hhmm}".encode("utf-8")
    return 10_000_000 + (zlib.crc32(raw) % 89_000_000)


def build_attendance_index(attendances: list, today_str: str):
    by_pinfl = {}
    by_sid = {}
    by_name_act = {}
    by_name = {}
    by_activity_rows: dict[str, list[dict]] = {}

    for st in attendances:
        status = get_student_today_status(st, today_str)
        pinfl = norm_space(st.get("pinfl"))
        sid = st.get("studentId") or st.get("id")
        full_name = norm_space(st.get("fullName") or "Noma'lum o‘quvchi")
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

    return by_pinfl, by_sid, by_name_act, by_name, by_activity_rows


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


def match_students_for_lesson(
    token: str,
    attendances: list,
    att_index: tuple,
    group_index: dict,
    teacher_id: int,
    lesson: dict,
    now: datetime,
) -> dict:
    today_str = now.strftime("%Y-%m-%d")
    by_pinfl, by_sid, by_name_act, by_name, by_activity_rows = att_index

    target_g = norm_key(lesson.get("studentGroupName"))
    target_a = norm_key(lesson.get("extraActivityName"))

    grp_meta = group_index["by_teacher_name"].get((int(teacher_id), target_g)) or group_index["by_name"].get(target_g)
    passed = []
    missing = []

    if grp_meta:
        gid = int(grp_meta["id"])
        exp_count = int(grp_meta.get("studentCount") or 0)
        if exp_count == 0:
            return {"passed": [], "missing": []}

        roster = fetch_roster_for_group_id(token, gid, now, len(attendances), expected_count=exp_count)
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
                    if pinfl and pinfl in by_pinfl:
                        status = by_pinfl[pinfl]
                    elif sid and int(sid) in by_sid:
                        status = by_sid[int(sid)]
                    elif (fname_k, target_a) in by_name_act:
                        status = by_name_act[(fname_k, target_a)]
                    elif fname_k in by_name:
                        status = by_name[fname_k]

                if status == 2:
                    if full_name not in passed:
                        passed.append(full_name)
                else:
                    if full_name not in missing:
                        missing.append(full_name)
            return {"passed": passed, "missing": missing}

    fallback_rows = by_activity_rows.get(target_a, [])
    for st in fallback_rows:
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
    if not filial.kelajak_token:
        return None, None, "⚠️ Kelajak tokeni ulanmagan. 🔑 Tokenni ulash tugmasini bosing."

    now = datetime.now(TZ)
    today_weekday = now.isoweekday()
    today_str = now.strftime("%Y-%m-%d")

    attendances = get_today_attendances(filial.kelajak_token, now)
    att_index = build_attendance_index(attendances, today_str)
    group_index = get_group_lookup_index(filial.kelajak_token)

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
        stats = match_students_for_lesson(
            filial.kelajak_token, attendances, att_index, group_index, t_id, lesson, now
        )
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

    chunks = pack_blocks_into_messages(blocks)
    return chunks, all_report_inline_kb(mode, total_missing, total_passed), None


def refresh_single_lesson_sync(filial_id: int, teacher_id: int, lesson_idx: int, mode: str = "missing"):
    filial = Filial.objects.filter(id=filial_id, is_active=True).first()
    if not filial or not filial.kelajak_token:
        return None, None, "⚠️ Markaz yoki token topilmadi."

    teacher = next((t for t in STATIC_TEACHERS_SCHEDULE if int(t["id"]) == int(teacher_id)), None)
    if not teacher or lesson_idx < 0 or lesson_idx >= len(teacher.get("lessons") or []):
        return None, None, "❌ Dars jadvali topilmadi."

    lesson = teacher["lessons"][lesson_idx]
    now = datetime.now(TZ)
    today_str = now.strftime("%Y-%m-%d")

    attendances = get_today_attendances(filial.kelajak_token, now)
    att_index = build_attendance_index(attendances, today_str)
    group_index = get_group_lookup_index(filial.kelajak_token)
    stats = match_students_for_lesson(
        filial.kelajak_token, attendances, att_index, group_index, teacher["id"], lesson, now
    )

    text = render_static_lesson_text(teacher["name"], lesson, stats, mode=mode)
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

    filials = (
        Filial.objects.filter(is_active=True, telegram_chat_id__isnull=False)
        .exclude(kelajak_token__isnull=True)
        .exclude(kelajak_token="")
    )

    for filial in filials:
        try:
            attendances = get_today_attendances(filial.kelajak_token, now)
        except Exception:
            continue

        att_index = build_attendance_index(attendances, today_str)
        group_index = get_group_lookup_index(filial.kelajak_token)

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

                    stats = match_students_for_lesson(
                        filial.kelajak_token, attendances, att_index, group_index, t_id, lesson, now
                    )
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