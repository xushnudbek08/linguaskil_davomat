from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="❌ O‘tmaganlar"),
                KeyboardButton(text="✅ O‘tganlar"),
            ],
            [
                KeyboardButton(text="⚙️ Guruh va vaqtlar"),
                KeyboardButton(text="🔄 Yangilash"),
            ],
            [
                KeyboardButton(text="🔑 Tokenni ulash"),
            ],
        ],
        resize_keyboard=True,
    )


def groups_manage_inline_kb(schedules: list) -> InlineKeyboardMarkup:
    rows = []
    for g in schedules:
        rows.append([
            InlineKeyboardButton(
                text=f"🗑 {g.group_name} ({g.face_id_start:%H:%M} – {g.face_id_end:%H:%M})",
                callback_data=f"del_grp:{g.id}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="➕ Guruh qo‘shish", callback_data="add_grp_start")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def api_groups_select_inline_kb(api_groups: list) -> InlineKeyboardMarkup:
    rows = []
    for idx, grp in enumerate(api_groups[:25]):
        name = (grp.get("name") or f"Guruh #{idx + 1}").strip()
        start = str(grp.get("scheduledAt") or "")[:5]
        end = str(grp.get("finishesAt") or "")[:5]
        time_part = f" ({start}–{end})" if start and end else (f" ({start})" if start else "")
        rows.append([
            InlineKeyboardButton(text=f"👥 {name}{time_part}"[:60], callback_data=f"pick_grp:{idx}")
        ])
    rows.append([
        InlineKeyboardButton(text="✍️ Guruh nomini qo‘lda yozish", callback_data="pick_grp_manual")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def all_report_inline_kb(active_tab: str, missing_count: int, passed_count: int) -> InlineKeyboardMarkup:
    m_label = f"• ❌ O‘tmaganlar ({missing_count})" if active_tab == "missing" else f"❌ O‘tmaganlar ({missing_count})"
    p_label = f"• ✅ O‘tganlar ({passed_count})" if active_tab == "passed" else f"✅ O‘tganlar ({passed_count})"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=m_label, callback_data="all_view:missing"),
                InlineKeyboardButton(text=p_label, callback_data="all_view:passed"),
            ],
            [
                InlineKeyboardButton(text="🔄 Yangilash", callback_data=f"all_view:{active_tab}"),
            ],
        ]
    )


def group_alert_inline_kb(
    active_tab: str,
    filial_id: int,
    group_id: int,
    activity_id: int,
    missing_count: int,
    passed_count: int,
    sched_id: int = 0,
) -> InlineKeyboardMarkup:
    m_label = f"• ❌ O‘tmagan ({missing_count})" if active_tab == "missing" else f"❌ O‘tmagan ({missing_count})"
    p_label = f"• ✅ O‘tgan ({passed_count})" if active_tab == "passed" else f"✅ O‘tgan ({passed_count})"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=m_label,
                    callback_data=f"grp_view:missing:{filial_id}:{group_id}:{activity_id}:{sched_id}",
                ),
                InlineKeyboardButton(
                    text=p_label,
                    callback_data=f"grp_view:passed:{filial_id}:{group_id}:{activity_id}:{sched_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Yangilash",
                    callback_data=f"grp_view:{active_tab}:{filial_id}:{group_id}:{activity_id}:{sched_id}",
                )
            ],
        ]
    )