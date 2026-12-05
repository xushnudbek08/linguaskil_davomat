import asyncio
import os
import re
import secrets
from datetime import datetime
from asgiref.sync import sync_to_async
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage


import html
from zoneinfo import ZoneInfo
from bot.schedule_data import STATIC_TEACHERS_SCHEDULE




import bot.config as cfg
from main.models import Filial, GroupSchedule
from bot.buttons import (
    main_menu_kb,
    groups_manage_inline_kb,
    api_groups_select_inline_kb,
)
from bot.notifier import (
    extract_jwt_token,
    verify_and_fetch_groups,
    get_groups_from_api,
    get_active_filial_for_chat,
    build_all_report_sync,
    refresh_single_group_sync,
    check_due_lessons_sync,
)

BOT_TOKEN = (
    getattr(cfg, "BOT_TOKEN", None)
    or getattr(cfg, "TOKEN", None)
    or getattr(cfg, "API_TOKEN", None)
    or os.getenv("BOT_TOKEN")
)

dp = Dispatcher(storage=MemoryStorage())


class ConnectState(StatesGroup):
    waiting_for_code_or_token = State()


class GroupSetupState(StatesGroup):
    waiting_group_choice = State()
    waiting_group_name = State()
    waiting_start_time = State()
    waiting_end_time = State()


def format_pair_code(raw: str) -> str:
    clean = "".join(ch for ch in (raw or "").upper() if ch.isalnum())
    if len(clean) == 8:
        return f"{clean[:4]}-{clean[4:]}"
    return (raw or "").strip().upper()


def is_jwt_like(raw: str) -> bool:
    txt = (raw or "").strip()
    return bool(re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", txt)) or len(txt) > 40


def parse_hhmm(raw: str):
    cleaned = (raw or "").strip().replace(".", ":").replace("-", ":")
    return datetime.strptime(cleaned, "%H:%M").time()


@sync_to_async
def bind_filial_chat(code: str, chat_id: int):
    filial = Filial.objects.filter(pair_code=code).first()
    if not filial:
        return None
    filial.telegram_chat_id = chat_id
    filial.is_active = True
    filial.save(update_fields=["telegram_chat_id", "is_active"])
    return filial


@sync_to_async
def get_or_create_filial_for_chat(chat_id: int, title: str):
    filial = get_active_filial_for_chat(chat_id)
    if filial:
        if not filial.is_active:
            filial.is_active = True
            filial.save(update_fields=["is_active"])
        return filial
    raw = secrets.token_hex(4).upper()
    return Filial.objects.create(
        name=(title or "O‘quv markazi")[:120],
        telegram_chat_id=chat_id,
        pair_code=f"{raw[:4]}-{raw[4:]}",
        is_active=True,
    )


@sync_to_async
def save_filial_token(chat_id: int, title: str, token: str):
    qs = Filial.objects.filter(telegram_chat_id=chat_id)
    if qs.exists():
        qs.update(kelajak_token=token, is_active=True)
        return qs.first()
    raw = secrets.token_hex(4).upper()
    return Filial.objects.create(
        name=(title or "O‘quv markazi")[:120],
        telegram_chat_id=chat_id,
        pair_code=f"{raw[:4]}-{raw[4:]}",
        kelajak_token=token,
        is_active=True,
    )


@sync_to_async
def get_filial_and_schedules(chat_id: int):
    filial = get_active_filial_for_chat(chat_id)
    if not filial:
        return None, []
    items = list(GroupSchedule.objects.filter(filial=filial, is_active=True).order_by("face_id_start"))
    return filial, items


@sync_to_async
def save_group_schedule(chat_id: int, group_id, group_name: str, start_t, end_t):
    filial = get_active_filial_for_chat(chat_id)
    if not filial:
        return None
    obj, _ = GroupSchedule.objects.update_or_create(
        filial=filial,
        group_name=group_name,
        defaults={
            "group_id": group_id,
            "face_id_start": start_t,
            "face_id_end": end_t,
            "is_active": True,
        },
    )
    return obj


@sync_to_async
def delete_group_schedule(chat_id: int, schedule_id: int):
    filial = get_active_filial_for_chat(chat_id)
    if not filial:
        return False
    deleted, _ = GroupSchedule.objects.filter(filial=filial, id=schedule_id).delete()
    return deleted > 0


async def handle_token_submission(message: Message, state: FSMContext, raw_text: str):
    token = extract_jwt_token(raw_text)
    wait_msg = await message.answer("⏳ Token tekshirilmoqda...")
    try:
        groups = await sync_to_async(verify_and_fetch_groups)(token)
    except Exception as e:
        await wait_msg.edit_text(f"❌ Token ishlamadi: {e}\n\nQaytadan to‘g‘ri token yuboring yoki /cancel bosing:")
        return

    title = message.chat.title or (message.from_user.full_name if message.from_user else "O‘quv markazi")
    await save_filial_token(message.chat.id, title, token)
    await state.clear()
    await wait_msg.edit_text(
        f"✅ <b>Token muvaffaqiyatli ulandi!</b>\n"
        f"📚 Kelajak tizimidan <b>{len(groups)} ta</b> guruh topildi.\n\n"
        "Endi <b>⚙️ Guruh va vaqtlar</b> tugmasi orqali Face-ID vaqtini belgilashingiz yoki "
        "<b>❌ O‘tmaganlar / ✅ O‘tganlar</b> tugmasini bosishingiz mumkin."
    )


# 1. /start — ham 8 xonali kod, ham to'g'ridan-to'g'ri token bilan ulanish
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)

    if len(parts) == 2 and parts[1].strip():
        code = format_pair_code(parts[1])
        filial = await bind_filial_chat(code, message.chat.id)
        if filial:
            await message.answer(
                f"✅ <b>{filial.name}</b> muvaffaqiyatli ulandi!",
                reply_markup=main_menu_kb(),
            )
            return

    filial = await sync_to_async(get_active_filial_for_chat)(message.chat.id)
    if filial and filial.kelajak_token:
        await message.answer(
            f"Assalomu alaykum! 👋\n\n"
            f"✅ <b>{filial.name}</b> ulangan.\n"
            "Pastdagi tugmalardan foydalaning:",
            reply_markup=main_menu_kb(),
        )
        return

    await state.set_state(ConnectState.waiting_for_code_or_token)
    await message.answer(
        "Assalomu alaykum! 👋\n\n"
        "Ulanish uchun quyidagilardan <b>birini</b> yuboring:\n"
        "1️⃣ Saytdagi <b>8 xonali ulash kodini</b> (masalan: <code>4M34-M5YC</code>)\n"
        "2️⃣ Yoki to‘g‘ridan-to‘g‘ri <b>Kelajak tokenini</b> (<code>eyJ...</code>)\n\n"
        "<i>Bekor qilish: /cancel</i>",
        reply_markup=main_menu_kb(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    if await state.get_state() is None:
        await message.answer("Faol jarayon yo‘q.", reply_markup=main_menu_kb())
        return
    await state.clear()
    await message.answer("❌ Bekor qilindi.", reply_markup=main_menu_kb())


# 2. Tokenni ulash tugmasi
@dp.message(F.text.in_({"🔑 Tokenni ulash", "/token"}))
async def btn_connect_token(message: Message, state: FSMContext):
    await state.set_state(ConnectState.waiting_for_code_or_token)
    await message.answer(
        "🔑 <b>Kelajak tizimi tokenini</b> (yoki 8 xonali kodni) yuboring:\n"
        "<i>(Bekor qilish: /cancel)</i>"
    )


# 3. Kod yoki Token qabul qilish
@dp.message(ConnectState.waiting_for_code_or_token, F.text)
async def process_code_or_token(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw.startswith("/"):
        await message.answer("Avval 8 xonali kodni yoki tokenni yuboring (/cancel).")
        return

    if is_jwt_like(raw):
        await handle_token_submission(message, state, raw)
        return

    code = format_pair_code(raw)
    filial = await bind_filial_chat(code, message.chat.id)
    if not filial:
        await message.answer(
            "❌ <b>Ulash kodi bu bazada topilmadi!</b>\n\n"
            "• Agar sayt boshqa serverda ochilgan bo‘lsa, shu botga to‘g‘ridan-to‘g‘ri <b>Kelajak tokenini</b> (<code>eyJ...</code>) yuboring — sayt kodisiz ham ulanadi."
        )
        return

    await state.clear()
    await message.answer(
        f"✅ <b>Muvaffaqiyatli ulandi!</b>\n\n"
        f"🏢 <b>Markaz:</b> {filial.name}",
        reply_markup=main_menu_kb(),
    )


@dp.message(F.text.regexp(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"))
async def fallback_jwt_token(message: Message, state: FSMContext):
    await handle_token_submission(message, state, message.text)


# 4. Kanalga ulash: /connect XXXX-XXXX
@dp.message(Command("connect"))
@dp.channel_post(Command("connect"))
async def cmd_connect_channel(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Kanalga ulash uchun yozing: <code>/connect XXXX-XXXX</code>")
        return
    code = format_pair_code(parts[1])
    filial = await bind_filial_chat(code, message.chat.id)
    if not filial:
        await message.answer("❌ Ulash kodi noto‘g‘ri.")
        return
    await message.answer(f"✅ Ushbu kanal/guruh <b>{filial.name}</b> markaziga ulandi!")


# 5. Guruh va Face-ID boshlanish/tugash vaqtlarini sozlash
DAY_NAMES = {
    1: "Du",
    2: "Se",
    3: "Chor",
    4: "Pay",
    5: "Jum",
    6: "Shan",
    7: "Yak",
}


def format_days_label(days: list[int]) -> str:
    ordered = sorted(set(int(d) for d in (days or [])))
    if ordered == [1, 3, 5]:
        return "Toq (Du, Chor, Jum)"
    if ordered == [2, 4, 6]:
        return "Juft (Se, Pay, Shan)"
    return ", ".join(DAY_NAMES.get(d, str(d)) for d in ordered) or "Belgilanmagan"


def build_static_schedule_chunks() -> list[str]:
    today_weekday = datetime.now(ZoneInfo("Asia/Tashkent")).isoweekday()
    blocks = ["⚙️ <b>Dars jadvali (Guruhlar va vaqtlar)</b>\n<i>🟢 — bugun darsi bor guruhlar</i>"]

    for t_idx, teacher in enumerate(STATIC_TEACHERS_SCHEDULE, 1):
        t_name = html.escape(" ".join(str(teacher.get("name") or "").split()))
        lessons = teacher.get("lessons") or []
        if not lessons:
            continue

        lines = [f"👨‍🏫 <b>{t_idx}. {t_name}</b>"]
        for l_idx, lesson in enumerate(lessons, 1):
            act = " ".join(str(lesson.get("extraActivityName") or "").split())
            grp = " ".join(str(lesson.get("studentGroupName") or "").split())
            title = f"{act} — {grp}" if (act and grp and act.lower() != grp.lower()) else (act or grp)

            s_time = str(lesson.get("startTime") or "").strip()[:5]
            e_time = str(lesson.get("endTime") or "").strip()[:5]
            days = lesson.get("day") or []
            days_txt = format_days_label(days)
            mark = "🟢" if today_weekday in days else "▫️"

            lines.append(
                f"  {mark} {l_idx}) <b>{html.escape(title)}</b>\n"
                f"      📅 {html.escape(days_txt)} | 🕒 <code>{s_time} – {e_time}</code>"
            )
        blocks.append("\n".join(lines))

    chunks = []
    current = ""
    sep = "\n\n━━━━━━━━━━━━━━\n\n"
    for blk in blocks:
        if not current:
            current = blk
        elif len(current) + len(sep) + len(blk) <= 3850:
            current += sep + blk
        else:
            chunks.append(current)
            current = blk
    if current:
        chunks.append(current)
    return chunks


@dp.message(F.text.in_({"⚙️ Guruh va vaqtlar", "/groups"}))
async def show_groups_menu(message: Message, state: FSMContext):
    await state.clear()
    chunks = build_static_schedule_chunks()
    for part in chunks:
        await message.answer(part, reply_markup=main_menu_kb())


@dp.callback_query(F.data == "add_grp_start")
async def cb_add_group_start(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    filial, _ = await get_filial_and_schedules(callback.message.chat.id)
    api_groups = []
    if filial and filial.kelajak_token:
        try:
            api_groups = await sync_to_async(get_groups_from_api)(filial.kelajak_token)
        except Exception:
            api_groups = []

    if api_groups:
        await state.set_state(GroupSetupState.waiting_group_choice)
        await state.update_data(api_groups=api_groups)
        await callback.message.answer(
            "👥 <b>Qaysi guruh uchun Face-ID vaqtini belgilaymiz?</b>\n"
            "Ro‘yxatdan guruhni tanlang:",
            reply_markup=api_groups_select_inline_kb(api_groups),
        )
    else:
        await state.set_state(GroupSetupState.waiting_group_name)
        await state.update_data(picked_group_id=None)
        await callback.message.answer(
            "👥 <b>Guruh nomini kiriting</b> (masalan: <code>Python-1</code>):\n"
            "<i>Bekor qilish: /cancel</i>"
        )


@dp.callback_query(GroupSetupState.waiting_group_choice, F.data.startswith("pick_grp:"))
async def cb_pick_api_group(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    idx = int(callback.data.split(":")[1])
    data = await state.get_data()
    api_groups = data.get("api_groups") or []
    if idx < 0 or idx >= len(api_groups):
        await callback.message.answer("❌ Guruh topilmadi, qaytadan urinib ko‘ring.")
        return

    grp = api_groups[idx]
    g_id = grp.get("id")
    g_name = (grp.get("name") or f"Guruh #{idx + 1}").strip()
    sched_hint = str(grp.get("scheduledAt") or "")[:5]
    finish_hint = str(grp.get("finishesAt") or "")[:5]

    await state.update_data(picked_group_id=g_id, group_name=g_name)
    await state.set_state(GroupSetupState.waiting_start_time)

    hint_txt = f"\n<i>(Kelajakdagi dars vaqti: {sched_hint}–{finish_hint})</i>" if sched_hint else ""
    await callback.message.answer(
        f"👥 Guruh: <b>{g_name}</b>{hint_txt}\n\n"
        "🟢 <b>Face-ID boshlanish vaqtini kiriting</b> (masalan: <code>14:00</code>):"
    )


@dp.callback_query(GroupSetupState.waiting_group_choice, F.data == "pick_grp_manual")
async def cb_pick_group_manual(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.set_state(GroupSetupState.waiting_group_name)
    await state.update_data(picked_group_id=None)
    await callback.message.answer(
        "✍️ <b>Guruh nomini kiriting</b> (masalan: <code>Frontend-2</code>):"
    )


@dp.message(GroupSetupState.waiting_group_name, F.text)
async def ask_start_time_manual(message: Message, state: FSMContext):
    if message.text.startswith("/"):
        await message.answer("Guruh nomini kiriting yoki /cancel bosing.")
        return
    await state.update_data(group_name=message.text.strip())
    await state.set_state(GroupSetupState.waiting_start_time)
    await message.answer("🟢 <b>Face-ID boshlanish vaqtini kiriting</b> (masalan: <code>14:00</code>):")


@dp.message(GroupSetupState.waiting_start_time, F.text)
async def ask_end_time(message: Message, state: FSMContext):
    try:
        start_t = parse_hhmm(message.text)
    except ValueError:
        await message.answer("❌ Vaqt formati noto‘g‘ri. <code>14:00</code> ko‘rinishida yuboring:")
        return
    await state.update_data(start_time=start_t.strftime("%H:%M"))
    await state.set_state(GroupSetupState.waiting_end_time)
    await message.answer("🔴 <b>Face-ID tugash vaqtini kiriting</b> (masalan: <code>14:30</code>):")


@dp.message(GroupSetupState.waiting_end_time, F.text)
async def finish_group_setup(message: Message, state: FSMContext):
    try:
        end_t = parse_hhmm(message.text)
    except ValueError:
        await message.answer("❌ Vaqt formati noto‘g‘ri. <code>14:30</code> ko‘rinishida yuboring:")
        return

    data = await state.get_data()
    start_t = parse_hhmm(data["start_time"])
    group_name = data["group_name"]
    group_id = data.get("picked_group_id")

    await save_group_schedule(message.chat.id, group_id, group_name, start_t, end_t)
    await state.clear()
    await message.answer(
        f"✅ <b>Guruh Face-ID jadvali saqlandi!</b>\n\n"
        f"👥 <b>Guruh:</b> {group_name}\n"
        f"🟢 <b>Boshlanish vaqti:</b> <code>{start_t:%H:%M}</code>\n"
        f"🔴 <b>Tugash vaqti:</b> <code>{end_t:%H:%M}</code>",
        reply_markup=main_menu_kb(),
    )


@dp.callback_query(F.data.startswith("del_grp:"))
async def cb_delete_group(callback: CallbackQuery):
    sched_id = int(callback.data.split(":")[1])
    ok = await delete_group_schedule(callback.message.chat.id, sched_id)
    if ok:
        await callback.answer("Guruh jadvali o‘chirildi 🗑")
        _, items = await get_filial_and_schedules(callback.message.chat.id)
        await callback.message.edit_reply_markup(reply_markup=groups_manage_inline_kb(items))
    else:
        await callback.answer("Topilmadi", show_alert=True)


# 6. Jonli hisobot tugmalari
async def send_report_mode(message: Message, mode: str):
    wait_msg = await message.answer("⏳ Guruhlar bo‘yicha tekshirilmoqda...")
    try:
        chunks, kb, err = await sync_to_async(build_all_report_sync)(message.chat.id, mode)
        await wait_msg.delete()
        if err:
            await message.answer(err, reply_markup=main_menu_kb())
            return
        if isinstance(chunks, str):
            chunks = [chunks]
        for idx, part in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            await message.answer(part, reply_markup=kb if is_last else None)
    except Exception as e:
        await wait_msg.edit_text(f"❌ Xatolik: {e}")



@dp.message(F.text == "❌ O‘tmaganlar")
async def btn_missing(message: Message):
    await send_report_mode(message, "missing")


@dp.message(F.text == "✅ O‘tganlar")
async def btn_passed(message: Message):
    await send_report_mode(message, "passed")


@dp.message(F.text.in_({"🔄 Yangilash", "/check"}))
async def btn_refresh(message: Message):
    await send_report_mode(message, "missing")


# 7. Inline tugmalar
@dp.callback_query(F.data.startswith("all_view:"))
async def cb_all_view(callback: CallbackQuery):
    mode = callback.data.split(":")[1]
    await callback.answer("Yangilanmoqda...")
    try:
        chunks, kb, err = await sync_to_async(build_all_report_sync)(callback.message.chat.id, mode)
        if err:
            await callback.answer(err, show_alert=True)
            return
        if isinstance(chunks, str):
            chunks = [chunks]
        if len(chunks) == 1:
            await callback.message.edit_text(chunks[0], reply_markup=kb)
        else:
            for idx, part in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                await callback.message.answer(part, reply_markup=kb if is_last else None)
    except TelegramBadRequest:
        await callback.answer("Ma’lumotlar yangi — o‘zgarish yo‘q ✅")
    except Exception as e:
        await callback.answer(f"Xatolik: {e}", show_alert=True)



@dp.callback_query(F.data.startswith("grp_view:"))
async def cb_group_view(callback: CallbackQuery):
    parts = callback.data.split(":")
    mode = parts[1]
    filial_id = int(parts[2])
    teacher_id = int(parts[3])
    lesson_idx = int(parts[4])

    await callback.answer("Tekshirilmoqda...")
    try:
        text, kb, err = await sync_to_async(refresh_single_group_sync)(
            filial_id, teacher_id, lesson_idx, mode
        )
        if err:
            await callback.answer(err, show_alert=True)
            return
        await callback.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await callback.answer("Ma’lumotlar yangi — o‘zgarish yo‘q ✅")
    except Exception as e:
        await callback.answer(f"Xatolik: {e}", show_alert=True)


# 8. Har 60 soniyada Face-ID vaqtlarini tekshiruvchi taymer
async def scheduler_loop(bot: Bot):
    while True:
        try:
            messages = await sync_to_async(check_due_lessons_sync)()
            for chat_id, text, kb in messages:
                try:
                    await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
                except Exception as send_err:
                    print(f"Telegram yuborish xatosi ({chat_id}): {send_err}")
        except Exception as loop_err:
            print(f"Scheduler xatosi: {loop_err}")
        await asyncio.sleep(60)


async def main():
    if not BOT_TOKEN:
        raise ValueError("bot/config.py faylida BOT_TOKEN yoki TOKEN topilmadi!")
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.delete_webhook(drop_pending_updates=True)
    asyncio.create_task(scheduler_loop(bot))
    await dp.start_polling(bot)