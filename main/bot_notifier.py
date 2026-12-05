from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from main.models import Filial, NotificationLog

KELAJAK_API = "https://kelajak.uzedu.uz/api"
TZ = ZoneInfo("Asia/Tashkent")


def build_refresh_keyboard(filial_id: int, group_id: int, activity_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Yangilash (Qayta tekshirish)",
                    callback_data=f"att_refresh:{filial_id}:{group_id}:{activity_id}",
                )
            ]
        ]
    )


def fetch_missing_for_group(token: str, group_id: int, activity_id: int, now: datetime):
    """Kelajak API dan guruh ma'lumoti va bugun Face-ID dan o'tmagan o'quvchilarni oladi"""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # 1. Guruh ma'lumotini olamiz
    grp_res = requests.post(
        f"{KELAJAK_API}/StudentGroup/GetAllStudentGroups",
        headers=headers,
        json={"pageIndex": 0, "pageSize": 200, "filter": []},
        timeout=15,
    )
    if grp_res.status_code == 401:
        return None, None, "⚠️ Kelajak tokeni muddati tugagan. Saytda kengaytma orqali qayta ulang."
    grp_res.raise_for_status()

    grp_payload = grp_res.json()
    groups = grp_payload if isinstance(grp_payload, list) else grp_payload.get("items", [])
    group_info = next((g for g in groups if g.get("id") == group_id), None)

    # 2. Bugungi davomatni tortamiz
    att_res = requests.post(
        f"{KELAJAK_API}/Attendance/GetAllStudentAttendances",
        headers=headers,
        json={
            "pageIndex": 0,
            "pageSize": 500,
            "filter": [
                {"key": "month", "value": str(now.month)},
                {"key": "year", "value": str(now.year)},
            ],
        },
        timeout=20,
    )
    if att_res.status_code == 401:
        return group_info, None, "⚠️ Kelajak tokeni muddati tugagan. Saytda qayta ulang."
    att_res.raise_for_status()

    attendances = att_res.json().get("items", [])
    today_str = now.strftime("%Y-%m-%d")

    missing = []
    passed_count = 0

    for st in attendances:
        st_group_id = st.get("studentGroupId")
        st_act_id = st.get("extraActivityId")

        # Avval guruh ID bo'yicha, agar API bermasa to'garak ID bo'yicha tekshiramiz
        if st_group_id is not None:
            if st_group_id != group_id:
                continue
        elif st_act_id != activity_id:
            continue

        for d in st.get("dayAttendanceDTOs") or []:
            if str(d.get("markedAt", "")).startswith(today_str):
                if d.get("attendanceStatus") == 2:
                    passed_count += 1
                else:
                    missing.append(st.get("fullName", "Noma'lum o‘quvchi"))

    return group_info, {"missing": missing, "passed": passed_count}, None


def format_notification_text(filial_name: str, group_info: dict, stats: dict, now: datetime) -> str:
    g_name = (group_info or {}).get("name") or "Guruh"
    c_name = (group_info or {}).get("extraActivityName") or "To‘garak"
    teacher = (group_info or {}).get("teacherName") or "—"
    start_t = str((group_info or {}).get("scheduledAt") or "")[:5]
    end_t = str((group_info or {}).get("finishesAt") or "")[:5]
    time_range = f"{start_t}–{end_t}" if start_t and end_t else start_t

    missing = stats["missing"]
    passed = stats["passed"]
    checked_at = now.strftime("%H:%M:%S")

    if not missing:
        return (
            f"✅ <b>Barcha o‘quvchilar Face-ID dan o‘tdi!</b>\n\n"
            f"🏢 <b>Markaz:</b> {filial_name}\n"
            f"👥 <b>Guruh:</b> {g_name} ({c_name})\n"
            f"👨‍🏫 <b>O‘qituvchi:</b> {teacher}\n"
            f"⏰ <b>Dars vaqti:</b> {time_range}\n"
            f"📸 <b>Face-ID o‘tganlar:</b> {passed} nafar\n"
            f"🕒 <i>Tekshirildi: {checked_at}</i>"
        )

    students_lines = "\n".join(f"{idx}. {name}" for idx, name in enumerate(missing, start=1))
    return (
        f"⚠️ <b>Face-ID eslatma — Dars boshlandi!</b>\n\n"
        f"🏢 <b>Markaz:</b> {filial_name}\n"
        f"👥 <b>Guruh:</b> {g_name} ({c_name})\n"
        f"👨‍🏫 <b>O‘qituvchi:</b> {teacher}\n"
        f"⏰ <b>Dars vaqti:</b> {time_range}\n"
        f"✅ <b>O‘tganlar:</b> {passed} nafar\n\n"
        f"❌ <b>Face-ID dan o‘tmaganlar ({len(missing)} nafar):</b>\n"
        f"{students_lines}\n\n"
        f"🕒 <i>Oxirgi tekshiruv: {checked_at}</i>"
    )


def check_due_lessons_sync():
    """Hozir darsi boshlangan (0..25 daqiqa) guruhlarni topib, xabarlar ro'yxatini qaytaradi"""
    now = datetime.now(TZ)
    today_weekday = now.isoweekday()  # 1=Du ... 7=Yak
    messages_to_send = []

    filials = Filial.objects.filter(
        is_active=True,
        kelajak_token__isnull=False,
        telegram_chat_id__isnull=False,
    ).exclude(kelajak_token="")

    for filial in filials:
        headers = {
            "Authorization": f"Bearer {filial.kelajak_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            grp_res = requests.post(
                f"{KELAJAK_API}/StudentGroup/GetAllStudentGroups",
                headers=headers,
                json={"pageIndex": 0, "pageSize": 200, "filter": []},
                timeout=15,
            )
            if grp_res.status_code != 200:
                continue
            grp_payload = grp_res.json()
            groups = grp_payload if isinstance(grp_payload, list) else grp_payload.get("items", [])
        except Exception:
            continue

        for grp in groups:
            if today_weekday not in (grp.get("days") or []):
                continue

            sched_raw = str(grp.get("scheduledAt") or "")
            if len(sched_raw) < 5:
                continue

            try:
                sched_time = datetime.strptime(sched_raw[:5], "%H:%M").time()
            except ValueError:
                continue

            lesson_start = datetime.combine(now.date(), sched_time, tzinfo=TZ)
            # Dars boshlanishi bilan (masalan 14:00 dan 14:25 gacha oraliqda) darhol xabar beradi
            if not (lesson_start <= now <= lesson_start + timedelta(minutes=25)):
                continue

            group_id = grp.get("id")
            activity_id = grp.get("extraActivityId") or 0
            if not group_id:
                continue

            if NotificationLog.objects.filter(
                filial=filial, group_id=group_id, lesson_date=now.date()
            ).exists():
                continue

            try:
                _, stats, err = fetch_missing_for_group(filial.kelajak_token, group_id, activity_id, now)
            except Exception:
                continue

            if err or not stats:
                continue

            if stats["missing"]:
                text = format_notification_text(filial.name, grp, stats, now)
                kb = build_refresh_keyboard(filial.id, group_id, activity_id)
                messages_to_send.append((filial.telegram_chat_id, text, kb))

            NotificationLog.objects.create(
                filial=filial,
                group_id=group_id,
                lesson_date=now.date(),
            )

    return messages_to_send