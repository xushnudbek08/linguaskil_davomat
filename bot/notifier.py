import html
import os
import re
import time
import zlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from django.apps import apps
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


def _parse_status_value(raw_status) -> int | None:
    if raw_status is None:
        return None
    if isinstance(raw_status, bool):
        return 2 if raw_status else 0
    try:
        return int(raw_status)
    except (ValueError, TypeError):
        s = str(raw_status).strip().lower()
        if s in ("2", "present", "kelgan", "passed", "true", "ha", "bor"):
            return 2
        if s in ("0", "1", "absent", "kelmagan", "missing", "false", "yoq", "yo'q"):
            return 0
    return None


def load_sqlite_dataset(filial, now: datetime) -> tuple[list, list, list]:
    """Django SQLite bazasidan o'quvchilar, guruhlar va bugungi davomatni dinamik o'qiydi."""
    today_date = now.date()
    today_str = now.strftime("%Y-%m-%d")
    day_keys = {str(now.day), f"{now.day:02d}", today_str}

    groups_out: list[dict] = []
    attendances_out: list[dict] = []
    students_out: list[dict] = []

    try:
        main_models = list(apps.get_app_config("main").get_models())
    except Exception:
        return [], [], []

    def _belongs_to_filial(obj) -> bool:
        if not filial:
            return True
        if getattr(obj, "filial_id", None) and obj.filial_id != filial.id:
            return False
        for f in obj._meta.concrete_fields:
            if f.is_relation and f.related_model is not None:
                rel = getattr(obj, f.name, None)
                if rel is not None and getattr(rel, "filial_id", None) and rel.filial_id != filial.id:
                    return False
        return True

    def _obj_name(obj) -> str:
        for attr in ("full_name", "fullName", "fio", "student_name", "name", "title"):
            val = getattr(obj, attr, None)
            if val:
                return norm_space(val)
        parts = [
            norm_space(getattr(obj, "last_name", "") or getattr(obj, "lastName", "")),
            norm_space(getattr(obj, "first_name", "") or getattr(obj, "firstName", "")),
            norm_space(getattr(obj, "middle_name", "") or getattr(obj, "middleName", "")),
        ]
        return norm_space(" ".join(p for p in parts if p))

    def _extract_meta(obj) -> tuple[int | None, str, str]:
        gid = None
        gname = ""
        aname = ""

        for f in obj._meta.concrete_fields:
            if not f.is_relation or f.related_model is None or f.related_model is Filial:
                continue
            rel = getattr(obj, f.name, None)
            if rel is None:
                continue
            rfields = {rf.name for rf in rel._meta.concrete_fields}
            # O'quvchi modelini guruh sifatida olmaslik
            if any(x in rfields for x in ("pinfl", "first_name", "last_name", "full_name")):
                continue
            if gid is None and getattr(rel, "id", None):
                gid = int(rel.id)
            rname = _obj_name(rel)
            if rname and not gname:
                gname = rname
            for act_attr in ("extra_activity_name", "activity_name", "fan", "subject_name", "direction"):
                val = getattr(rel, act_attr, None)
                if val and not aname:
                    aname = norm_space(val)

        for attr in ("group_name", "student_group_name", "guruh", "group"):
            val = getattr(obj, attr, None)
            if isinstance(val, str) and val.strip() and not gname:
                gname = norm_space(val)

        for attr in ("extra_activity_name", "activity_name", "fan", "fan_nomi", "subject_name", "subject", "togarak", "course"):
            val = getattr(obj, attr, None)
            if isinstance(val, str) and val.strip() and not aname:
                aname = norm_space(val)

        if not aname and gname:
            aname = gname
        return gid, gname, aname

    for model in main_models:
        if model in (Filial, NotificationLog):
            continue

        concrete_fields = list(model._meta.concrete_fields)
        field_names = {f.name for f in concrete_fields}

        student_fk = next(
            (
                f.name for f in concrete_fields
                if f.is_relation and f.related_model is not None and any(
                    k in {rf.name for rf in f.related_model._meta.concrete_fields}
                    for k in ("full_name", "fullName", "first_name", "pinfl")
                )
            ),
            None,
        )

        date_field = next(
            (f for f in ("date", "lesson_date", "attendance_date", "marked_at", "created_date", "kun_sana") if f in field_names),
            None,
        )
        has_dmy = ("day" in field_names or "kun" in field_names)
        status_field = next(
            (f for f in ("status", "attendance_status", "state", "holat", "is_present", "kelgan") if f in field_names),
            None,
        )

        # 1) Davomat jadvali (Attendance / DailyAttendance)
        if status_field and (date_field or has_dmy) and (student_fk or any(k in field_names for k in ("full_name", "fullName", "name"))):
            qs = model.objects.all()
            fk_names = [f.name for f in concrete_fields if f.is_relation and f.related_model is not None]
            if fk_names:
                qs = qs.select_related(*fk_names)

            rows = []
            if date_field:
                try:
                    rows = list(qs.filter(**{date_field: today_date}))
                except Exception:
                    rows = [r for r in qs if str(getattr(r, date_field, "")).startswith(today_str)]
            elif has_dmy:
                flt = {}
                if "day" in field_names:
                    flt["day"] = now.day
                elif "kun" in field_names:
                    flt["kun"] = now.day
                if "month" in field_names:
                    flt["month"] = now.month
                elif "oy" in field_names:
                    flt["oy"] = now.month
                if "year" in field_names:
                    flt["year"] = now.year
                elif "yil" in field_names:
                    flt["yil"] = now.year
                try:
                    rows = list(qs.filter(**flt))
                except Exception:
                    rows = []

            for row in rows:
                if not _belongs_to_filial(row):
                    continue
                st = getattr(row, student_fk, None) if student_fk else row
                if st is None:
                    continue
                full_name = _obj_name(st)
                if not full_name:
                    continue

                status_int = _parse_status_value(getattr(row, status_field, None))
                gid, gname, aname = _extract_meta(row)
                if not gname and not aname and st is not row:
                    gid, gname, aname = _extract_meta(st)

                pinfl = norm_space(getattr(st, "pinfl", "") or getattr(row, "pinfl", ""))
                sid = getattr(st, "kelajak_id", None) or getattr(st, "student_id", None) or getattr(st, "id", None)

                attendances_out.append({
                    "studentId": sid,
                    "pinfl": pinfl,
                    "fullName": full_name,
                    "studentGroupId": gid,
                    "studentGroupName": gname,
                    "extraActivityName": aname,
                    "dayAttendanceDTOs": (
                        [{"markedAt": today_str, "attendanceStatus": status_int}]
                        if status_int is not None else []
                    ),
                })

        # 2) O'quvchilar jadvali (Student)
        elif any(f in field_names for f in ("full_name", "fullName", "first_name")) and not date_field and not has_dmy:
            qs = model.objects.all()
            fk_names = [f.name for f in concrete_fields if f.is_relation and f.related_model is not None]
            if fk_names:
                qs = qs.select_related(*fk_names)

            for st in qs:
                if not _belongs_to_filial(st):
                    continue
                full_name = _obj_name(st)
                if not full_name:
                    continue
                gid, gname, aname = _extract_meta(st)
                pinfl = norm_space(getattr(st, "pinfl", ""))
                sid = getattr(st, "kelajak_id", None) or getattr(st, "student_id", None) or getattr(st, "id", None)

                day_status = None
                for jfield in ("days", "attendance", "attendances", "daily_statuses", "month_data", "data"):
                    jval = getattr(st, jfield, None)
                    if isinstance(jval, dict):
                        for dk in day_keys:
                            if dk in jval and jval[dk] is not None:
                                day_status = _parse_status_value(jval[dk])
                                break

                entry = {
                    "studentId": sid,
                    "pinfl": pinfl,
                    "fullName": full_name,
                    "studentGroupId": gid,
                    "studentGroupName": gname,
                    "extraActivityName": aname,
                    "dayAttendanceDTOs": (
                        [{"markedAt": today_str, "attendanceStatus": day_status}]
                        if day_status is not None else []
                    ),
                }
                students_out.append(entry)
                if day_status is not None:
                    attendances_out.append(entry)

        # 3) Guruh / Fan jadvali
        elif "name" in field_names and not status_field:
            for grp in model.objects.all():
                if not _belongs_to_filial(grp):
                    continue
                gname = _obj_name(grp)
                if not gname:
                    continue
                groups_out.append({
                    "id": getattr(grp, "kelajak_id", None) or grp.id,
                    "name": gname,
                    "teacherId": getattr(grp, "teacher_id", 0) or 0,
                    "studentCount": getattr(grp, "student_count", None) or 1,
                })

    return groups_out, attendances_out, students_out


def get_groups_from_api(token: str) -> list:
    snap = load_kelajak_snapshot()
    if snap and snap.get("groups") and not get_proxies():
        return snap["groups"]

    headers = kelajak_headers(token)
    groups = []
    page = 0
    try:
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
        return groups
    except PermissionError:
        raise
    except Exception:
        if snap and snap.get("groups"):
            return snap["groups"]
        raise ConnectionError(
            "🌐 Server kelajak.uzedu.uz saytiga ulana olmadi. "
            "Chrome extension orqali sinxronlang."
        )


def get_today_attendances(token: str, now: datetime, extra_filter: list | None = None) -> list:
    snap = load_kelajak_snapshot()
    if snap and snap.get("attendances") and not get_proxies() and not extra_filter:
        return snap["attendances"]

    headers = kelajak_headers(token)
    attendances = []
    page = 0
    base_filter = [
        {"key": "month", "value": str(now.month)},
        {"key": "year", "value": str(now.year)},
    ]
    if extra_filter:
        base_filter.extend(extra_filter)

    try:
        while True:
            res = post_api(
                f"{KELAJAK_API}/Attendance/GetAllStudentAttendances",
                headers,
                {"pageIndex": page, "pageSize": 500, "filter": base_filter},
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
        return attendances
    except PermissionError:
        raise
    except Exception:
        if snap and snap.get("attendances"):
            return snap["attendances"]
        raise ConnectionError(
            "🌐 Server kelajak.uzedu.uz saytiga ulana olmadi. "
            "Chrome extension orqali sinxronlang."
        )


def fetch_kelajak_dataset(token: str, now: datetime, filial=None) -> tuple[list, list, list, str]:
    db_groups, db_attendances, db_students = load_sqlite_dataset(filial, now)
    snap = load_kelajak_snapshot() or {}
    snap_att = snap.get("attendances") or []
    synced_at = snap.get("synced_at") or ""

    # SQLite davomatida fan/guruh nomi bo'sh bo'lsa, snapshotdan fan/guruh nomlarini to'ldirib olamiz
    if db_attendances and snap_att:
        act_by_pinfl = {}
        act_by_name = {}
        for item in snap_att:
            act = norm_space(item.get("extraActivityName"))
            grp = norm_space(item.get("studentGroupName"))
            if not act and not grp:
                continue
            p = norm_space(item.get("pinfl"))
            n = norm_key(extract_person_name(item))
            if p:
                act_by_pinfl[p] = (act, grp)
            if n:
                act_by_name[n] = (act, grp)

        for row in db_attendances:
            if not row.get("extraActivityName") and not row.get("studentGroupName"):
                p = norm_space(row.get("pinfl"))
                n = norm_key(row.get("fullName"))
                found = act_by_pinfl.get(p) or act_by_name.get(n)
                if found:
                    row["extraActivityName"] = found[0]
                    row["studentGroupName"] = found[1]

    has_mapped_db_att = any(
        (r.get("extraActivityName") or r.get("studentGroupName")) for r in db_attendances
    )

    if has_mapped_db_att:
        return (
            db_groups or snap.get("groups") or [],
            db_attendances,
            db_students or snap.get("students") or [],
            synced_at or "SQLite baza",
        )

    if snap_att:
        return (
            db_groups or snap.get("groups") or [],
            snap_att,
            db_students or snap.get("students") or [],
            synced_at,
        )

    if db_attendances:
        return db_groups, db_attendances, db_students, "SQLite baza"

    groups = get_groups_from_api(token)
    attendances = get_today_attendances(token, now)
    return groups, attendances, db_students, ""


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


def extract_group_ids(item: dict) -> list[int]:
    ids = []
    for key in ("studentGroupId", "groupId"):
        val = item.get(key)
        if val:
            ids.append(int(val))
    for nested_key in ("studentGroup", "group"):
        nested = item.get(nested_key)
        if isinstance(nested, dict) and nested.get("id"):
            ids.append(int(nested["id"]))
    for list_key in ("studentGroups", "groups"):
        for sg in item.get(list_key) or []:
            if isinstance(sg, dict):
                sg_id = sg.get("studentGroupId") or sg.get("groupId") or sg.get("id")
                if sg_id:
                    ids.append(int(sg_id))
    return ids


def extract_group_names(item: dict) -> list[str]:
    names = []
    for key in ("studentGroupName", "groupName"):
        val = norm_key(item.get(key))
        if val and val not in names:
            names.append(val)
    for nested_key in ("studentGroup", "group"):
        nested = item.get(nested_key)
        if isinstance(nested, dict):
            val = norm_key(nested.get("name"))
            if val and val not in names:
                names.append(val)
    for list_key in ("studentGroups", "groups"):
        for sg in item.get(list_key) or []:
            if isinstance(sg, dict):
                val = norm_key(sg.get("studentGroupName") or sg.get("groupName") or sg.get("name"))
                if val and val not in names:
                    names.append(val)
    return names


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
    passed_today_pinfl: set[str] = set()
    passed_today_sid: set[int] = set()
    passed_today_name: set[str] = set()

    by_activity_rows: dict[str, list[dict]] = {}
    by_group_id_att: dict[int, list[dict]] = {}
    by_group_name_att: dict[str, list[dict]] = {}
    by_teacher_group_att: dict[tuple[int, str], list[dict]] = {}

    def _merge_status(mapping: dict, key, new_status):
        if new_status == 2 or key not in mapping or mapping[key] is None:
            mapping[key] = new_status

    for st in attendances:
        st_obj = st.get("student") if isinstance(st.get("student"), dict) else st
        status = get_student_today_status(st, today_str)
        pinfl = norm_space(st_obj.get("pinfl") or st.get("pinfl"))
        sid = st_obj.get("studentId") or st.get("studentId") or st_obj.get("id") or st.get("id")
        full_name = extract_person_name(st)
        fname_k = norm_key(full_name)
        aname_k = norm_key(st.get("extraActivityName"))
        t_id = int(st.get("teacherId") or 0)

        if status == 2:
            if pinfl:
                passed_today_pinfl.add(pinfl)
            if sid:
                passed_today_sid.add(int(sid))
            if fname_k:
                passed_today_name.add(fname_k)

        if pinfl:
            _merge_status(by_pinfl, pinfl, status)
        if sid:
            _merge_status(by_sid, int(sid), status)
        if fname_k and aname_k:
            _merge_status(by_name_act, (fname_k, aname_k), status)
        if fname_k:
            _merge_status(by_name, fname_k, status)

        if aname_k:
            by_activity_rows.setdefault(aname_k, []).append(st)
        for gid in extract_group_ids(st):
            by_group_id_att.setdefault(gid, []).append(st)
        for gname_k in extract_group_names(st):
            by_group_name_att.setdefault(gname_k, []).append(st)
            if t_id:
                by_teacher_group_att.setdefault((t_id, gname_k), []).append(st)

    students_by_gid: dict[int, list[dict]] = {}
    students_by_gname: dict[str, list[dict]] = {}
    for st in students:
        for gid in extract_group_ids(st):
            students_by_gid.setdefault(gid, []).append(st)
        for gname_k in extract_group_names(st):
            students_by_gname.setdefault(gname_k, []).append(st)

    return {
        "by_teacher_name": by_teacher_name,
        "by_group_name": by_group_name,
        "by_pinfl": by_pinfl,
        "by_sid": by_sid,
        "by_name_act": by_name_act,
        "by_name": by_name,
        "passed_today_pinfl": passed_today_pinfl,
        "passed_today_sid": passed_today_sid,
        "passed_today_name": passed_today_name,
        "by_activity_rows": by_activity_rows,
        "by_group_id_att": by_group_id_att,
        "by_group_name_att": by_group_name_att,
        "by_teacher_group_att": by_teacher_group_att,
        "students_by_gid": students_by_gid,
        "students_by_gname": students_by_gname,
    }


def match_students_for_lesson(idx: dict, teacher_id: int, lesson: dict, today_str: str) -> dict:
    target_g = norm_key(lesson.get("studentGroupName"))
    target_a = norm_key(lesson.get("extraActivityName"))
    t_id = int(teacher_id)

    grp_meta = idx["by_teacher_name"].get((t_id, target_g)) or idx["by_group_name"].get(target_g)
    if grp_meta and int(grp_meta.get("studentCount") or 0) == 0:
        return {"passed": [], "missing": []}

    roster = []
    if target_g:
        roster = idx["by_teacher_group_att"].get((t_id, target_g)) or []
    if not roster and grp_meta:
        gid = int(grp_meta["id"])
        roster = idx["by_group_id_att"].get(gid) or idx["students_by_gid"].get(gid) or []
    if not roster and target_g:
        roster = idx["by_group_name_att"].get(target_g) or idx["students_by_gname"].get(target_g) or []
    if not roster and target_a:
        roster = idx["by_activity_rows"].get(target_a, [])

    passed = []
    missing = []
    seen_keys = set()

    for item in roster:
        st_obj = item.get("student") if isinstance(item.get("student"), dict) else item
        full_name = extract_person_name(item)
        if not full_name:
            continue

        pinfl = norm_space(st_obj.get("pinfl") or item.get("pinfl"))
        sid = st_obj.get("studentId") or item.get("studentId") or st_obj.get("id") or item.get("id")
        fname_k = norm_key(full_name)

        uniq_key = pinfl or (f"id:{sid}" if sid else fname_k)
        if uniq_key in seen_keys:
            continue
        seen_keys.add(uniq_key)

        status = get_student_today_status(item, today_str)
        if status is None:
            if pinfl and pinfl in idx["by_pinfl"]:
                status = idx["by_pinfl"][pinfl]
            elif sid and int(sid) in idx["by_sid"]:
                status = idx["by_sid"][int(sid)]
            elif (fname_k, target_a) in idx["by_name_act"]:
                status = idx["by_name_act"][(fname_k, target_a)]
            elif fname_k in idx["by_name"]:
                status = idx["by_name"][fname_k]

        already_passed_today = (
            status == 2
            or (pinfl and pinfl in idx["passed_today_pinfl"])
            or (sid and int(sid) in idx["passed_today_sid"])
            or (fname_k in idx["passed_today_name"])
        )

        if already_passed_today:
            passed.append(full_name)
        else:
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


def _lesson_matches_weekday(lesson: dict, weekday_int: int) -> bool:
    days = lesson.get("day") or []
    if not isinstance(days, (list, tuple, set)):
        days = [days]
    for d in days:
        try:
            if int(d) == weekday_int:
                return True
        except (ValueError, TypeError):
            pass
    return False


def build_all_report_sync(chat_id: int, mode: str = "missing"):
    filial = get_active_filial_for_chat(chat_id)
    if not filial:
        return None, None, "❌ Avval /start buyrug‘ini bosing."

    now = datetime.now(TZ)
    today_weekday = now.isoweekday()
    today_str = now.strftime("%Y-%m-%d")
    now_hhmm = now.strftime("%H:%M")

    groups, attendances, students, synced_at = fetch_kelajak_dataset(
        filial.kelajak_token or "", now, filial=filial
    )
    idx = build_indexes(groups, attendances, students, today_str)

    todays_lessons = []
    for teacher in STATIC_TEACHERS_SCHEDULE:
        t_id = teacher["id"]
        t_name = teacher["name"]
        for lesson in teacher.get("lessons") or []:
            if not _lesson_matches_weekday(lesson, today_weekday):
                continue
            s_hhmm = str(lesson.get("startTime") or "")[:5]
            todays_lessons.append((s_hhmm, t_id, t_name, lesson))

    todays_lessons.sort(key=lambda item: (item[0], norm_key(item[3].get("studentGroupName"))))

    started_lessons = [item for item in todays_lessons if not item[0] or item[0] <= now_hhmm]
    target_lessons = started_lessons if started_lessons else todays_lessons

    blocks = []
    total_passed = 0
    total_missing = 0

    for _, t_id, t_name, lesson in target_lessons:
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
        blocks[-1] += f"\n\n🔄 <i>Manba sinxron: {html.escape(synced_at)}</i>"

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

    groups, attendances, students, synced_at = fetch_kelajak_dataset(
        filial.kelajak_token or "", now, filial=filial
    )
    idx = build_indexes(groups, attendances, students, today_str)
    stats = match_students_for_lesson(idx, teacher["id"], lesson, today_str)

    text = render_static_lesson_text(teacher["name"], lesson, stats, mode=mode)
    if synced_at:
        text += f"\n\n🔄 <i>Manba sinxron: {html.escape(synced_at)}</i>"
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
            groups, attendances, students, _ = fetch_kelajak_dataset(
                filial.kelajak_token or "", now, filial=filial
            )
            idx = build_indexes(groups, attendances, students, today_str)
        except Exception:
            continue

        for teacher in STATIC_TEACHERS_SCHEDULE:
            t_id = int(teacher["id"])
            t_name = teacher["name"]

            for lesson_idx, lesson in enumerate(teacher.get("lessons") or []):
                if not _lesson_matches_weekday(lesson, today_weekday):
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