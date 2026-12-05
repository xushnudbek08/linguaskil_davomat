import json
import time
import secrets
from datetime import datetime
import requests
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.utils import timezone
from .models import (
    Filial,
    StaffProfile,
    Course,
    StudentGroup,
    Student,
    MonthlyAttendance,
    normalize_phone,
)

KELAJAK_API = "https://kelajak.uzedu.uz/api"
DEFAULT_MONTHLY_RATE = 848000.0

UZ_MONTHS = {
    1: "Yanvar",
    2: "Fevral",
    3: "Mart",
    4: "Aprel",
    5: "May",
    6: "Iyun",
    7: "Iyul",
    8: "Avgust",
    9: "Sentabr",
    10: "Oktabr",
    11: "Noyabr",
    12: "Dekabr",
}


def fmt_uzs(amount):
    val = round(float(amount or 0), 2)
    if val.is_integer():
        return f"{int(val):,}".replace(",", " ")
    whole, frac = f"{val:.2f}".split(".")
    frac = frac.rstrip("0")
    whole_fmt = f"{int(whole):,}".replace(",", " ")
    return f"{whole_fmt},{frac}" if frac else whole_fmt


def get_active_filial(user):
    if user.is_authenticated:
        owned = Filial.objects.filter(owner_user=user).first()
        if owned:
            return owned
        staff = getattr(user, "staff", None)
        if staff and staff.filial:
            return staff.filial
    filial = Filial.objects.first()
    if not filial:
        filial = Filial.objects.create(
            name="Lingua Skill",
            owner_user=user if user.is_authenticated else None,
        )
    return filial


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
            raise PermissionError("Token muddati tugagan. Integratsiya bo‘limidan qayta ulang.")
        if res.ok:
            data = res.json()
            if isinstance(data, list):
                return data
            return data.get("items") or data.get("data") or data.get("result") or []
        time.sleep(0.4)
    return []


def parse_date_safe(val):
    if not val:
        return None
    s = str(val)[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            pass
    return None


def sync_filial_to_db(filial: Filial, year: int, month: int):
    headers = {
        "Authorization": f"Bearer {filial.kelajak_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # 1. To'garaklar (har biri 848 000 so'm/oy tarif bilan)
    raw_activities = fetch_items("ExtraActivity/GetAllExtraActivities", headers)
    time.sleep(0.5)

    course_by_ext_id = {}
    course_by_name = {}

    for act in raw_activities:
        name = (act.get("name") or act.get("extraActivityName") or "").strip()
        if not name:
            continue
        api_price = float(act.get("price") or act.get("monthlyPrice") or act.get("amount") or 0)
        price = api_price if api_price > 0 else DEFAULT_MONTHLY_RATE
        category = (act.get("directionName") or act.get("categoryName") or "").strip()
        expires_at = parse_date_safe(act.get("endDate") or act.get("expireDate") or act.get("validUntil"))

        course_obj, _ = Course.objects.update_or_create(
            filial=filial,
            name=name,
            defaults={
                "external_id": act.get("id"),
                "category": category,
                "monthly_price": price,
                "expires_at": expires_at,
                "status": act.get("statusName") or "Tasdiqlangan",
            },
        )
        if act.get("id"):
            course_by_ext_id[act["id"]] = course_obj
        course_by_name[name] = course_obj

    # 2. Guruhlar
    raw_groups = fetch_items("StudentGroup/GetAllStudentGroups", headers)
    time.sleep(0.5)

    group_by_course_id = {}
    group_by_name = {}

    for grp in raw_groups:
        g_name = (grp.get("name") or "").strip()
        if not g_name:
            continue
        act_id = grp.get("extraActivityId")
        act_name = (grp.get("extraActivityName") or "").strip()
        course_obj = course_by_ext_id.get(act_id) or course_by_name.get(act_name)

        group_obj, _ = StudentGroup.objects.update_or_create(
            filial=filial,
            name=g_name,
            defaults={
                "external_id": grp.get("id"),
                "course": course_obj,
                "teacher_name": (grp.get("teacherName") or "").strip(),
                "days": grp.get("days") or [],
                "scheduled_at": str(grp.get("scheduledAt") or ""),
                "finishes_at": str(grp.get("finishesAt") or ""),
                "is_active": True,
            },
        )
        if act_id and act_id not in group_by_course_id:
            group_by_course_id[act_id] = group_obj
        group_by_name[g_name] = group_obj

    # 3. Davomat va O'quvchilar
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
            timeout=25,
        )
        if att_res.status_code == 401:
            raise PermissionError("Token muddati tugagan. Integratsiya bo‘limidan qayta ulang.")
        att_res.raise_for_status()

        payload = att_res.json()
        batch = payload.get("items", [])
        all_rows.extend(batch)
        total = payload.get("total", 0)
        page_index += 1
        if len(all_rows) >= total or not batch:
            break
        time.sleep(0.5)

    for row in all_rows:
        pinfl = str(row.get("pinfl") or row.get("studentId") or "").strip()
        full_name = (row.get("fullName") or "Noma'lum o'quvchi").strip()
        if not pinfl:
            pinfl = f"NO-PINFL-{full_name[:20]}"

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
        act_name = (row.get("extraActivityName") or "Noma'lum to'garak").strip()
        course_obj = course_by_ext_id.get(act_id) or course_by_name.get(act_name)
        if not course_obj:
            course_obj, _ = Course.objects.get_or_create(
                filial=filial,
                name=act_name,
                defaults={"external_id": act_id, "monthly_price": DEFAULT_MONTHLY_RATE},
            )
            course_by_name[act_name] = course_obj
        elif course_obj.monthly_price <= 0:
            course_obj.monthly_price = DEFAULT_MONTHLY_RATE
            course_obj.save(update_fields=["monthly_price"])

        grp_name = (row.get("studentGroupName") or row.get("groupName") or "").strip()
        group_obj = group_by_name.get(grp_name) or group_by_course_id.get(act_id)

        monthly_price = course_obj.monthly_price if course_obj.monthly_price > 0 else DEFAULT_MONTHLY_RATE
        days = row.get("dayAttendanceDTOs") or []

        present = sum(1 for d in days if d.get("attendanceStatus") == 2)
        absent = sum(1 for d in days if d.get("attendanceStatus") == 1)
        upcoming = sum(1 for d in days if d.get("attendanceStatus") == 3)
        uncounted = sum(1 for d in days if d.get("attendanceStatus") == 0)
        planned = present + absent + upcoming

        if planned > 0:
            lesson_price = monthly_price / planned
            cur_sub = round(lesson_price * present, 2)
            for_sub = round(lesson_price * (present + upcoming), 2)
            lost_sub = round(lesson_price * absent, 2)
        else:
            cur_sub = 0.0
            for_sub = 0.0
            lost_sub = 0.0

        MonthlyAttendance.objects.update_or_create(
            filial=filial,
            student=student_obj,
            course=course_obj,
            year=int(year),
            month=int(month),
            defaults={
                "group": group_obj,
                "monthly_price": monthly_price,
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

    if all_rows:
        first = all_rows[0]
        if first.get("inn"):
            filial.inn = first["inn"]
        if first.get("institutionName") and filial.name in ("Asosiy filial", "O'quv markazi"):
            filial.name = first["institutionName"]

    filial.last_synced_at = timezone.now()
    filial.save()


def calc_row_money(rec):
    rate = rec.monthly_price if rec.monthly_price and rec.monthly_price > 0 else DEFAULT_MONTHLY_RATE
    planned = rec.planned_count or (rec.present_count + rec.absent_count + rec.upcoming_count)
    if planned > 0:
        lesson_price = rate / planned
        cur_100 = round(lesson_price * rec.present_count, 2)
        for_100 = round(lesson_price * (rec.present_count + rec.upcoming_count), 2)
        lost_100 = round(lesson_price * rec.absent_count, 2)
    else:
        cur_100 = for_100 = lost_100 = 0.0
    return rate, planned, cur_100, for_100, lost_100


def build_db_context_data(filial: Filial, year: int, month: int):
    qs = (
        MonthlyAttendance.objects.filter(filial=filial, year=year, month=month)
        .select_related("student", "course", "group")
        .order_by("student__full_name")
    )
    if not qs.exists():
        latest = (
            MonthlyAttendance.objects.filter(filial=filial)
            .order_by("-year", "-month")
            .first()
        )
        if not latest:
            return None
        year, month = latest.year, latest.month
        qs = (
            MonthlyAttendance.objects.filter(filial=filial, year=year, month=month)
            .select_related("student", "course", "group")
            .order_by("student__full_name")
        )

    total_current = 0.0
    total_forecast = 0.0
    total_lost = 0.0
    total_full_potential = 0.0
    total_present = 0
    total_absent = 0
    total_upcoming = 0
    club_stats = {}
    items = []

    for rec in qs:
        act_name = rec.course.name
        rate, planned, cur_100, for_100, lost_100 = calc_row_money(rec)
        gov_80 = round(cur_100 * 0.80, 2)
        parent_20 = round(cur_100 * 0.20, 2)

        total_current += cur_100
        total_forecast += for_100
        total_lost += lost_100
        total_full_potential += rate
        total_present += rec.present_count
        total_absent += rec.absent_count
        total_upcoming += rec.upcoming_count

        if act_name not in club_stats:
            club_stats[act_name] = {
                "name": act_name,
                "students_count": 0,
                "present": 0,
                "absent": 0,
                "upcoming": 0,
                "current_sub": 0.0,
                "forecast_sub": 0.0,
                "lost_sub": 0.0,
                "full_tariff": 0.0,
            }
        cs = club_stats[act_name]
        cs["students_count"] += 1
        cs["present"] += rec.present_count
        cs["absent"] += rec.absent_count
        cs["upcoming"] += rec.upcoming_count
        cs["current_sub"] += cur_100
        cs["forecast_sub"] += for_100
        cs["lost_sub"] += lost_100
        cs["full_tariff"] += rate

        items.append({
            "full_name": rec.student.full_name,
            "pinfl": rec.student.pinfl,
            "club": act_name,
            "price_fmt": fmt_uzs(rate),
            "present": rec.present_count,
            "absent": rec.absent_count,
            "upcoming": rec.upcoming_count,
            "uncounted": rec.uncounted_count,
            "planned": planned,
            "current_fmt": fmt_uzs(cur_100),
            "gov_80_fmt": fmt_uzs(gov_80),
            "parent_20_fmt": fmt_uzs(parent_20),
            "lost_fmt": fmt_uzs(lost_100),
            "forecast_fmt": fmt_uzs(for_100),
            "days": rec.days_data,
        })

    total_planned_all = total_present + total_absent + total_upcoming
    attendance_rate = round((total_present / total_planned_all) * 100, 2) if total_planned_all else 0

    clubs_list = []
    for cs in sorted(club_stats.values(), key=lambda x: x["students_count"], reverse=True):
        c_planned = cs["present"] + cs["absent"] + cs["upcoming"]
        c_rate = round((cs["present"] / c_planned) * 100, 1) if c_planned else 0
        clubs_list.append({
            "name": cs["name"],
            "students_count": cs["students_count"],
            "rate": c_rate,
            "full_tariff_fmt": fmt_uzs(cs["full_tariff"]),
            "current_fmt": fmt_uzs(cs["current_sub"]),
            "gov_80_fmt": fmt_uzs(cs["current_sub"] * 0.80),
            "parent_20_fmt": fmt_uzs(cs["current_sub"] * 0.20),
            "lost_fmt": fmt_uzs(cs["lost_sub"]),
            "amount_fmt": fmt_uzs(cs["forecast_sub"]),
        })

    # 12 oylik "Oyni yopish bo'limi" jadvali (bazada mavjud barcha oylar)
    year_records = (
        MonthlyAttendance.objects.filter(filial=filial, year=year)
        .select_related("student", "course", "group")
    )
    by_month = {}
    for rec in year_records:
        m = rec.month
        if m not in by_month:
            by_month[m] = {
                "courses": set(),
                "groups": set(),
                "students": set(),
                "lessons": 0,
                "present": 0,
                "planned": 0,
                "total_100": 0.0,
                "lost": 0.0,
            }
        _, planned, cur_100, _, lost_100 = calc_row_money(rec)
        bm = by_month[m]
        bm["courses"].add(rec.course_id)
        if rec.group_id:
            bm["groups"].add(rec.group_id)
        bm["students"].add(rec.student_id)
        bm["lessons"] += planned
        bm["present"] += rec.present_count
        bm["planned"] += planned
        bm["total_100"] += cur_100
        bm["lost"] += lost_100

    now_month = timezone.now().month
    months_table = []
    for m_num in range(1, 13):
        bm = by_month.get(m_num)
        if bm:
            m_rate = round((bm["present"] / bm["planned"]) * 100, 2) if bm["planned"] else 0
            t100 = bm["total_100"]
            months_table.append({
                "month_num": m_num,
                "month_name": UZ_MONTHS[m_num],
                "is_synced": True,
                "is_selected": (m_num == month),
                "is_in_progress": (m_num >= now_month),
                "courses_count": len(bm["courses"]),
                "groups_count": len(bm["groups"]) or len(bm["courses"]),
                "students_count": len(bm["students"]),
                "lessons_count": bm["lessons"],
                "attendance_rate": m_rate,
                "total_100_fmt": fmt_uzs(t100),
                "gov_80_fmt": fmt_uzs(t100 * 0.80),
                "withheld_fmt": fmt_uzs(bm["lost"]) if bm["lost"] > 0 else "—",
                "parent_20_fmt": fmt_uzs(t100 * 0.20),
            })

    return {
        "year": str(year),
        "month": str(month),
        "month_name": UZ_MONTHS.get(month, str(month)),
        "summary": {
            "records_count": len(items),
            "groups_count": StudentGroup.objects.filter(filial=filial).count(),
            "activities_count": len(clubs_list),
            "present": total_present,
            "absent": total_absent,
            "upcoming": total_upcoming,
            "attendance_rate": attendance_rate,
            "full_potential_fmt": fmt_uzs(total_full_potential),
            "current_fmt": fmt_uzs(total_current),
            "gov_80_fmt": fmt_uzs(total_current * 0.80),
            "parent_20_fmt": fmt_uzs(total_current * 0.20),
            "lost_fmt": fmt_uzs(total_lost),
            "forecast_fmt": fmt_uzs(total_forecast),
            "forecast_gov_80_fmt": fmt_uzs(total_forecast * 0.80),
            "forecast_parent_20_fmt": fmt_uzs(total_forecast * 0.20),
        },
        "months_table": months_table,
        "clubs": clubs_list,
        "items": items,
    }


# --- KIRISH / RO'YXATDAN O'TISH / CHIQISH ---
def register_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    error = None
    form_data = {}

    if request.method == "POST":
        full_name = request.POST.get("full_name", "").strip()
        center_name = request.POST.get("center_name", "").strip()
        raw_phone = request.POST.get("phone", "").strip()
        password = request.POST.get("password", "")

        form_data = {"full_name": full_name, "center_name": center_name, "phone": raw_phone}
        phone = normalize_phone(raw_phone)

        if not full_name or not center_name or not phone or not password:
            error = "Barcha maydonlarni to‘ldiring!"
        elif len(phone) < 13:
            error = "Telefon raqamni to‘liq kiriting (masalan: +998 90 123 45 67)."
        elif len(password) < 8:
            error = "Parol kamida 8 ta belgidan iborat bo‘lishi kerak!"
        elif User.objects.filter(username=phone).exists() or StaffProfile.objects.filter(phone=phone).exists():
            error = "Bu telefon raqam allaqachon ro‘yxatdan o‘tgan."
        else:
            user = User.objects.create_user(username=phone, password=password, first_name=full_name)
            filial = Filial.objects.create(name=center_name, owner_user=user)
            StaffProfile.objects.create(user=user, phone=phone, role="owner", filial=filial)
            login(request, user)
            return redirect("integration")

    return render(request, "uzdavomat/register.html", {"error": error, "form": form_data})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    error = None
    if request.method == "POST":
        raw_phone = request.POST.get("phone", "")
        password = request.POST.get("password", "")
        phone = normalize_phone(raw_phone)

        staff = StaffProfile.objects.filter(phone=phone).select_related("user").first()
        username = staff.user.username if staff else phone

        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            return redirect(request.GET.get("next") or "dashboard")
        error = "Telefon raqam yoki parol noto‘g‘ri!"

    return render(request, "uzdavomat/login.html", {"error": error})


def logout_view(request):
    logout(request)
    return redirect("login")


# --- CHROME EXTENSION API ---
@csrf_exempt
def pair_connect(request):
    if request.method == "OPTIONS":
        res = JsonResponse({})
        res["Access-Control-Allow-Origin"] = "*"
        res["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        res["Access-Control-Allow-Headers"] = "Content-Type"
        return res

    if request.method == "POST":
        try:
            body = json.loads(request.body)
            code = body.get("code", "").strip().upper()
            token = body.get("token", "").strip()

            filial = Filial.objects.filter(pair_code=code).first()
            if not filial:
                res = JsonResponse({"error": "Ulash kodi topilmadi!"}, status=400)
            elif not token:
                res = JsonResponse({"error": "Token bo'sh keldi!"}, status=400)
            else:
                filial.kelajak_token = token
                filial.save(update_fields=["kelajak_token"])
                res = JsonResponse({"success": True})
        except Exception as e:
            res = JsonResponse({"error": str(e)}, status=500)

        res["Access-Control-Allow-Origin"] = "*"
        return res

    return JsonResponse({"error": "Faqat POST so'rov"}, status=405)


# --- SINXRONIZATSIYA ---
@login_required
def sync_action(request):
    filial = get_active_filial(request.user)
    now = timezone.now()
    year = int(request.POST.get("year") or request.GET.get("year") or now.year)
    month = int(request.POST.get("month") or request.GET.get("month") or now.month)

    if filial.kelajak_token:
        try:
            sync_filial_to_db(filial, year, month)
            request.session.pop("sync_error", None)
        except Exception as e:
            request.session["sync_error"] = str(e)
    else:
        request.session["sync_error"] = "Avval Integratsiya bo‘limidan Kelajak tizimini ulang."

    return redirect(request.META.get("HTTP_REFERER", "dashboard"))


# --- SAHIFALAR ---
def base_context(request, active_tab):
    filial = get_active_filial(request.user)
    now = timezone.now()
    year = int(request.GET.get("year") or now.year)
    month = int(request.GET.get("month") or now.month)
    return {
        "filial": filial,
        "is_connected": bool(filial.kelajak_token),
        "active_tab": active_tab,
        "data": build_db_context_data(filial, year, month),
        "sync_error": request.session.pop("sync_error", None),
    }


@login_required
def dashboard(request):
    ctx = base_context(request, "dashboard")
    return render(request, "uzdavomat/dashboard.html", ctx)


@login_required
def fanlar_view(request):
    ctx = base_context(request, "fanlar")
    return render(request, "uzdavomat/fanlar.html", ctx)


@login_required
def davomat_view(request):
    ctx = base_context(request, "davomat")
    data = ctx.get("data")
    selected_fan = request.GET.get("fan", "").strip()
    ctx["selected_fan"] = selected_fan
    ctx["day_numbers"] = [f"{i:02d}" for i in range(1, 32)]
    ctx["filtered_items"] = []

    if data and data.get("items"):
        first_days = data["items"][0].get("days", [])
        if first_days:
            ctx["day_numbers"] = [d["markedAt"][8:10] for d in first_days]
        if selected_fan:
            ctx["filtered_items"] = [r for r in data["items"] if r.get("club") == selected_fan]
        else:
            ctx["filtered_items"] = data["items"]

    return render(request, "uzdavomat/davomat.html", ctx)


@login_required
def oyni_yopish_view(request):
    ctx = base_context(request, "oyni_yopish")
    return render(request, "uzdavomat/oyni_yopish.html", ctx)


@login_required
def integration_view(request):
    ctx = base_context(request, "integration")
    if request.method == "POST" and "new_code" in request.POST:
        filial = ctx["filial"]
        raw = secrets.token_hex(4).upper()
        filial.pair_code = f"{raw[:4]}-{raw[4:]}"
        filial.save(update_fields=["pair_code"])
        return redirect("integration")
    return render(request, "uzdavomat/integration.html", ctx)