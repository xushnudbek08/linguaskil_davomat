import time
from datetime import datetime
import requests
from django.utils import timezone
from .models import Filial, Course, StudentGroup, Student, MonthlyAttendance, Application

KELAJAK_API = "https://kelajak.uzedu.uz/api"


def parse_date_safe(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def post_with_retry(url, headers, body, timeout=25):
    res = None
    for attempt in range(3):
        res = requests.post(url, headers=headers, json=body, timeout=timeout)
        if res.status_code == 429 and attempt < 2:
            time.sleep(2.5 * (attempt + 1))
            continue
        return res
    return res


def fetch_items(endpoint, headers):
    url = f"{KELAJAK_API}/{endpoint}"
    payloads = [
        {"pageIndex": 0, "pageSize": 300, "filter": []},
        {"first": 0, "rows": 300},
    ]
    for body in payloads:
        res = post_with_retry(url, headers, body, timeout=20)
        if res.status_code == 401:
            raise PermissionError("Token muddati tugagan. Kengaytma orqali qayta ulang.")
        if res.ok:
            data = res.json()
            if isinstance(data, list):
                return data
            return data.get("items") or data.get("data") or data.get("result") or []
        time.sleep(0.5)
    return []


def sync_filial_month(filial: Filial, year: int, month: int) -> int:
    if not filial.kelajak_token:
        raise ValueError("Avval Integratsiya bo'limidan Kelajak tizimini ulang.")

    headers = {
        "Authorization": f"Bearer {filial.kelajak_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # 1. To'garaklarni yuklash va bazaga saqlash
    activities = fetch_items("ExtraActivity/GetAllExtraActivities", headers)
    course_by_ext = {}
    course_by_name = {}

    for act in activities:
        name = (act.get("name") or act.get("extraActivityName") or "").strip()
        if not name:
            continue
        price = float(act.get("price") or act.get("monthlyPrice") or act.get("amount") or 0)
        category = (act.get("activityTypeName") or act.get("categoryName") or "").strip()
        expires = parse_date_safe(act.get("endDate") or act.get("expireDate"))
        status_text = act.get("statusName") or "Tasdiqlangan"

        course_obj, _ = Course.objects.update_or_create(
            filial=filial,
            name=name,
            defaults={
                "external_id": act.get("id"),
                "category": category,
                "monthly_price": price,
                "expires_at": expires,
                "status": status_text,
            },
        )
        if act.get("id"):
            course_by_ext[act["id"]] = course_obj
        course_by_name[name] = course_obj

    time.sleep(0.6)

    # 2. Guruhlarni yuklash va bazaga saqlash
    groups = fetch_items("StudentGroup/GetAllStudentGroups", headers)
    group_by_ext = {}
    group_by_course_id = {}

    for grp in groups:
        g_name = (grp.get("name") or "").strip()
        if not g_name:
            continue
        act_id = grp.get("extraActivityId")
        c_obj = course_by_ext.get(act_id)
        if not c_obj and grp.get("extraActivityName"):
            c_obj = course_by_name.get(grp["extraActivityName"].strip())

        grp_obj, _ = StudentGroup.objects.update_or_create(
            filial=filial,
            name=g_name,
            defaults={
                "external_id": grp.get("id"),
                "course": c_obj,
                "teacher_name": (grp.get("teacherName") or "").strip(),
                "days": grp.get("days") or [],
                "scheduled_at": (grp.get("scheduledAt") or "")[:5],
                "finishes_at": (grp.get("finishesAt") or "")[:5],
                "is_active": True,
            },
        )
        if grp.get("id"):
            group_by_ext[grp["id"]] = grp_obj
        if act_id and act_id not in group_by_course_id:
            group_by_course_id[act_id] = grp_obj

    time.sleep(0.6)

    # 3. Oylik davomatni sahifalab tortish
    page_index = 0
    page_size = 500
    all_rows = []

    while True:
        att_res = post_with_retry(
            f"{KELAJAK_API}/Attendance/GetAllStudentAttendances",
            headers,
            {
                "pageIndex": page_index,
                "pageSize": page_size,
                "filter": [
                    {"key": "month", "value": str(month)},
                    {"key": "year", "value": str(year)},
                ],
            },
            timeout=30,
        )
        if att_res.status_code == 401:
            raise PermissionError("Token muddati tugagan. Kengaytma orqali qayta ulang.")
        att_res.raise_for_status()

        payload = att_res.json()
        batch = payload.get("items", [])
        all_rows.extend(batch)
        total = payload.get("total", 0)
        page_index += 1
        if len(all_rows) >= total or not batch:
            break
        time.sleep(0.6)

    # 4. O'quvchilar va davomatni bazaga saqlash
    for row in all_rows:
        pinfl = str(row.get("pinfl") or row.get("studentId") or "").strip()
        full_name = (row.get("fullName") or "Noma'lum").strip()
        if not pinfl:
            pinfl = full_name[:30]

        student_obj, _ = Student.objects.update_or_create(
            filial=filial,
            pinfl=pinfl,
            defaults={
                "full_name": full_name,
                "birth_date": parse_date_safe(row.get("birthDate") or row.get("dateOfBirth")),
                "school_name": (row.get("schoolName") or row.get("eduInstitutionName") or "").strip(),
            },
        )

        act_id = row.get("extraActivityId")
        act_name = (row.get("extraActivityName") or "Noma'lum").strip()
        course_obj = course_by_ext.get(act_id) or course_by_name.get(act_name)
        if not course_obj:
            course_obj, _ = Course.objects.get_or_create(filial=filial, name=act_name)
            course_by_name[act_name] = course_obj

        grp_obj = group_by_ext.get(row.get("studentGroupId")) or group_by_course_id.get(act_id)

        days = row.get("dayAttendanceDTOs") or []
        present = sum(1 for d in days if d.get("attendanceStatus") == 2)
        absent = sum(1 for d in days if d.get("attendanceStatus") == 1)
        upcoming = sum(1 for d in days if d.get("attendanceStatus") == 3)
        uncounted = sum(1 for d in days if d.get("attendanceStatus") == 0)
        planned = present + absent + upcoming

        price = course_obj.monthly_price
        cur_sub = round((price * present) / planned, 2) if planned > 0 else 0.0
        for_sub = round((price * (present + upcoming)) / planned, 2) if planned > 0 else 0.0
        lost_sub = round((price * absent) / planned, 2) if planned > 0 else 0.0

        MonthlyAttendance.objects.update_or_create(
            filial=filial,
            student=student_obj,
            course=course_obj,
            year=int(year),
            month=int(month),
            defaults={
                "group": grp_obj,
                "monthly_price": price,
                "present_count": present,
                "absent_count": absent,
                "upcoming_count": upcoming,
                "uncounted_count": uncounted,
                "planned_count": planned,
                "current_subsidy": cur_sub,
                "forecast_subsidy": for_sub,
                "lost_subsidy": lost_sub,
                "days_data": days,
            },
        )

    # 5. Arizalarni yuklash (xato bersa ham asosiy sinxronni to'xtatmaydi)
    try:
        apps = fetch_items("Application/GetAllApplications", headers)
        for ap in apps:
            Application.objects.update_or_create(
                filial=filial,
                external_id=ap.get("id"),
                defaults={
                    "student_name": (ap.get("fullName") or ap.get("studentName") or "Noma'lum").strip(),
                    "pinfl": str(ap.get("pinfl") or ""),
                    "course_name": (ap.get("extraActivityName") or "").strip(),
                    "group_name": (ap.get("studentGroupName") or "").strip(),
                    "status": (ap.get("statusName") or "Jarayonda").strip(),
                    "created_date": str(ap.get("createdAt") or "")[:10],
                },
            )
    except Exception:
        pass

    if all_rows:
        first = all_rows[0]
        filial.name = first.get("institutionName") or filial.name
        filial.inn = first.get("inn") or filial.inn
    filial.last_synced_at = timezone.now()
    filial.save()

    return len(all_rows)