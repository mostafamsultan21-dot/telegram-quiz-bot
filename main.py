#!/usr/bin/env python3
"""
Telegram Interactive Quiz Builder Bot — Full Edition v3
────────────────────────────────────────────────────────
New in v3:
  • Africa/Cairo timezone throughout
  • 3-option schedule menu (Now / Relative / Time Picker)
  • Interactive inline time-picker with hour/minute/AM-PM/day/presets
  • Confirmation summary with live countdown
  • Pre-publish edit buttons (schedule & duration) for pending quizzes
"""

import asyncio
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from time import time as now_ts
from zoneinfo import ZoneInfo

from telegram import (
    Update,
    Poll,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    ChatPermissions,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    PollAnswerHandler,
    ContextTypes,
    filters,
)
from telegram.request import HTTPXRequest

logging.basicConfig(
    format="%(asctime)s — %(levelname)s — %(message)s",
    level=logging.WARNING,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
CAIRO_TZ = ZoneInfo("Africa/Cairo")

# ── Conversation states ──────────────────────────────────────────────────────
(
    BUILDING_QUESTION,  # 0
    ADDING_OPTION,  # 1
    TYPING_OPTION,  # 2
    SELECTING_CORRECT,  # 3
    AFTER_QUESTION,  # 4
    SETTINGS,  # 5
    SCHEDULE_MENU,  # 6  — 3-option scheduling menu
    WAITING_RELATIVE,  # 7  — free-text relative delay input
    SCHEDULE_PICKER,  # 8  — inline time-picker UI
    SCHEDULE_CONFIRM,  # 9  — confirm with countdown
    WAITING_DURATION,  # 10
    WAITING_GROUP,  # 11
    PREV_QUIZZES,  # 12
    QUIZ_DETAIL,  # 13
    RESEND_GROUP,  # 14
    RESEND_DURATION,  # 15
    EDIT_QUIZ_DURATION,  # 16
    WAITING_LOCK_OFFSET,  # 17
    WAITING_UNLOCK_OFFSET,  # 18
) = range(19)

PAGE_SIZE = 10

# ── Persistent storage ───────────────────────────────────────────────────────
DATA_DIR = Path(__file__).parent / "data"
STORE_PATH = DATA_DIR / "quizzes.json"


def _load() -> dict:
    if STORE_PATH.exists():
        try:
            return json.loads(STORE_PATH.read_text("utf-8"))
        except Exception:
            return {}
    return {}


def _save(data: dict) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    STORE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def _record_quiz(
    quiz_id: str, title: str, questions: list, settings: dict, user_id: int = 0
) -> None:
    data = _load()
    data[quiz_id] = {
        "id": quiz_id,
        "title": title,
        "questions": questions,
        "settings": settings,
        "created_at": datetime.now(CAIRO_TZ).isoformat(timespec="seconds"),
        "results": None,
        "user_id": user_id,
    }
    _save(data)


def _record_results(quiz_id: str, results: dict) -> None:
    data = _load()
    if quiz_id in data:
        data[quiz_id]["results"] = results
        _save(data)


def _update_quiz_field(quiz_id: str, **kwargs) -> None:
    """Patch individual top-level fields or settings sub-fields in a quiz record."""
    data = _load()
    if quiz_id not in data:
        return
    for k, v in kwargs.items():
        if k.startswith("settings."):
            data[quiz_id]["settings"][k[9:]] = v
        else:
            data[quiz_id][k] = v
    _save(data)


# ── Global session tracking ──────────────────────────────────────────────────
_poll_to_session: dict[str, str] = {}
_poll_correct: dict[str, int] = {}
_sessions: dict[str, dict] = {}

# ── Pending group-selection state (keyed by user_id) ─────────────────────────
# Populated when user enters WAITING_GROUP or RESEND_GROUP.
# Lets the /id command handler know who's waiting and how to notify them.
# Structure: { user_id: {"private_chat_id": int, "mode": "new"|"resend"} }
_user_awaiting_group: dict[int, dict] = {}


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Pure helpers                                                            ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def _blank_q() -> dict:
    return {"text": None, "photo": None, "options": []}


def _init(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = len(_load()) + 1
    title = f"اختبار #{n} — {datetime.now(CAIRO_TZ).strftime('%Y-%m-%d')}"
    ctx.user_data["quiz"] = {
        "quiz_id": str(uuid.uuid4()),
        "title": title,
        "questions": [],
        "current": _blank_q(),
        "settings": {
            "schedule": 0,
            "duration": 3600,
            "group_id": None,
            "lock_offset": 5,
            "unlock_offset": 10,
        },
    }


def _qd(ctx) -> dict:
    return ctx.user_data["quiz"]


def _cur(ctx) -> dict:
    return ctx.user_data["quiz"]["current"]


def _human(secs: int) -> str:
    if secs <= 0:
        return "الآن"
    if secs < 60:
        return f"{secs}ث"
    h, m = divmod(secs // 60, 60)
    if h and m:
        return f"{h}س {m}د"
    return f"{h}س" if h else f"{m}د"


def _fmt_time(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}ث"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}د {sec}ث"
    h, m2 = divmod(m, 60)
    return f"{h}س {m2}د {sec}ث"


def _parse_delay(text: str) -> int:
    """Parse a schedule string into seconds from now (Cairo TZ)."""
    t = text.strip()
    if t in ("الآن", "now", "0"):
        return 0
    # +30m / 30m / +2h / 2h / 45 (plain minutes)
    m = re.fullmatch(r"\+?(\d+)\s*([smhسمد])", t, re.IGNORECASE)
    if m:
        v, u = int(m.group(1)), m.group(2).lower()
        mult = {"s": 1, "m": 60, "د": 60, "م": 60, "h": 3600, "س": 3600}
        return v * mult.get(u, 60)
    if t.isdigit():  # plain number → minutes
        return int(t) * 60
    # HH:MM exact time (24-hour, Cairo TZ)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
    if m:
        now = datetime.now(CAIRO_TZ)
        target = now.replace(
            hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0
        )
        if target <= now:
            target += timedelta(days=1)
        return int((target - now).total_seconds())
    raise ValueError


def _parse_duration(text: str) -> int:
    t = text.strip()
    total = 0
    found = re.findall(r"(\d+)\s*([hHسmMدقم])", t)
    for val, unit in found:
        total += int(val) * (3600 if unit.lower() in ("h", "س") else 60)
    if not found:
        if t.isdigit():
            total = int(t) * 60
        else:
            raise ValueError
    if total < 30:
        raise ValueError
    return total


def _sorted_lb(results: dict, total_q: int) -> list[dict]:
    if not results or "participants" not in results:
        return []
    start = results.get("quiz_start_time", 0)
    rows = []
    for uid, p in results["participants"].items():
        score = p.get("score", 0)
        taken = max(0.0, p.get("last_answer_time", start) - start)
        rows.append(
            {
                "uid": uid,
                "name": p.get("name", "مشارك"),
                "score": score,
                "total": total_q,
                "pct": round(score / total_q * 100) if total_q else 0,
                "taken": taken,
            }
        )
    rows.sort(key=lambda r: (-r["score"], r["taken"]))
    return rows


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Time-picker helpers                                                     ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def _default_tp() -> dict:
    """Default picker state: now + 1 hour, rounded to 5 min."""
    dt = datetime.now(CAIRO_TZ) + timedelta(hours=1)
    mins = (dt.minute // 5) * 5
    h = dt.hour % 12 or 12
    ampm = "م" if dt.hour >= 12 else "ص"
    today = datetime.now(CAIRO_TZ).date()
    day = "today" if dt.date() == today else "tomorrow"
    return {"h": h, "m": mins, "ampm": ampm, "day": day}


def _preset_tp(add_minutes: int) -> dict:
    """Return picker state for (now + add_minutes), rounded to 5 min."""
    dt = datetime.now(CAIRO_TZ) + timedelta(minutes=add_minutes)
    mins = (dt.minute // 5) * 5
    h = dt.hour % 12 or 12
    ampm = "م" if dt.hour >= 12 else "ص"
    today = datetime.now(CAIRO_TZ).date()
    day = "today" if dt.date() == today else "tomorrow"
    return {"h": h, "m": mins, "ampm": ampm, "day": day}


def _tp_to_dt(tp: dict) -> datetime:
    """Convert picker dict to a Cairo-tz datetime."""
    h24 = tp["h"] % 12 + (12 if tp["ampm"] == "م" else 0)
    base = datetime.now(CAIRO_TZ).date()
    if tp["day"] == "tomorrow":
        base += timedelta(days=1)
    return datetime(base.year, base.month, base.day, h24, tp["m"], tzinfo=CAIRO_TZ)


def _tp_to_delay(tp: dict) -> int:
    """Seconds from now until the picker time (min 0)."""
    delta = (_tp_to_dt(tp) - datetime.now(CAIRO_TZ)).total_seconds()
    return max(0, int(delta))


def _countdown_text(delay: int) -> str:
    if delay <= 0:
        return "الآن"
    h, rem = divmod(delay, 3600)
    m = rem // 60
    if h and m:
        return f"{h} ساعة و {m} دقيقة"
    if h:
        return f"{h} ساعة"
    return f"{m} دقيقة"


def _confirm_text(tp: dict) -> str:
    delay = _tp_to_delay(tp)
    day_label = "اليوم" if tp["day"] == "today" else "غداً"
    time_str = f"{tp['h']:02d}:{tp['m']:02d} {tp['ampm']} — {day_label}"
    return (
        "✅ *تأكيد موعد الإرسال*\n\n"
        f"🕒 الوقت المحدد: *{time_str}* (Africa/Cairo)\n"
        f"⏳ المتبقي: *{_countdown_text(delay)}*\n\n"
        "هل تريد تأكيد هذا الموعد؟"
    )


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Keyboard builders                                                       ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def _main_kbd() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ إنشاء اختبار جديد", callback_data="new_quiz"),
                InlineKeyboardButton(
                    "📚 الاختبارات السابقة", callback_data="prev_quizzes"
                ),
            ]
        ]
    )


def _with_main_menu(rows: list) -> list:
    """Append a 'القائمة الرئيسية' back-button row to any keyboard row list."""
    return list(rows) + [
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")]
    ]


def _options_kbd(options: list) -> InlineKeyboardMarkup:
    rows = []
    if len(options) >= 2:
        rows.append(
            [InlineKeyboardButton("💾 حفظ السؤال", callback_data="save_question")]
        )
    rows.append([InlineKeyboardButton("➕ إضافة خيار", callback_data="add_option")])
    return InlineKeyboardMarkup(rows)


def _after_question_kbd() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        _with_main_menu(
            [
                [
                    InlineKeyboardButton(
                        "➕ إضافة سؤال آخر", callback_data="add_question"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "✅ إنهاء الاختبار", callback_data="finish_quiz"
                    )
                ],
            ]
        )
    )


def _settings_kbd(s: dict | None = None) -> InlineKeyboardMarkup:
    s = s or {}
    lock = s.get("lock_offset", 5)
    unlock = s.get("unlock_offset", 10)
    return InlineKeyboardMarkup(
        _with_main_menu(
            [
                [
                    InlineKeyboardButton(
                        "⏰ وقت إرسال الاختبار", callback_data="set_schedule"
                    )
                ],
                [InlineKeyboardButton("⏳ مدة الاختبار", callback_data="set_duration")],
                [
                    InlineKeyboardButton(
                        f"🔒 قفل: -{lock}د", callback_data="set_lock_offset"
                    ),
                    InlineKeyboardButton(
                        f"🔓 فتح: +{unlock}د", callback_data="set_unlock_offset"
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "📢 تحديد الجروب وإرسال", callback_data="set_group"
                    )
                ],
            ]
        )
    )


_NAV_BACK = "⬅️ Back"
_NAV_HOME = "🏠 Main Menu"


def _group_selection_reply_kbd() -> ReplyKeyboardMarkup:
    """Reply keyboard with a native group-picker button (KeyboardButtonRequestChat)."""
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(
                    "📋 اختر جروب من قائمتك",
                    request_chat=KeyboardButtonRequestChat(
                        request_id=42,
                        chat_is_channel=False,  # groups & supergroups only
                    ),
                )
            ],
            [KeyboardButton(_NAV_BACK), KeyboardButton(_NAV_HOME)],
        ],
        one_time_keyboard=True,
        resize_keyboard=True,
        input_field_placeholder="@username  أو  -100xxxxxxxxx  أو اختر من القائمة",
    )


async def _handle_nav_button(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Return True and go to main menu if the user tapped a nav button."""
    text = (update.message.text or "").strip() if update.message else ""
    if text not in (_NAV_BACK, _NAV_HOME):
        return False
    _user_awaiting_group.pop(update.effective_user.id, None)
    context.user_data.clear()
    await update.message.reply_text(
        "🏠 تم العودة إلى القائمة الرئيسية.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text("👇", reply_markup=_main_kbd())
    return True


async def _nav_to_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Fallback handler: nav button pressed from any inline-only state."""
    await _handle_nav_button(update, context)
    return ConversationHandler.END


def get_main_keyboard() -> ReplyKeyboardMarkup:
    """Persistent nav keyboard shown at the bottom during all text-input states."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(_NAV_BACK), KeyboardButton(_NAV_HOME)]],
        resize_keyboard=True,
        input_field_placeholder="اكتب ردك هنا...",
    )


def _schedule_menu_kbd() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⚡ الآن", callback_data="sched_now")],
            [InlineKeyboardButton("⏱️ بعد مدة معينة", callback_data="sched_relative")],
            [InlineKeyboardButton("🕒 في وقت محدد", callback_data="sched_picker")],
        ]
    )


def _tp_kbd(tp: dict) -> InlineKeyboardMarkup:
    h, m, ampm, day = tp["h"], tp["m"], tp["ampm"], tp["day"]
    today_mark = " ✅" if day == "today" else ""
    tomorrow_mark = " ✅" if day == "tomorrow" else ""
    return InlineKeyboardMarkup(
        [
            # Up arrows
            [
                InlineKeyboardButton("🔼", callback_data="tp_hu"),
                InlineKeyboardButton("🔼", callback_data="tp_mu"),
                InlineKeyboardButton("🔼", callback_data="tp_ap"),
            ],
            # Time display
            [
                InlineKeyboardButton(
                    f"  {h:02d}:{m:02d} {ampm}  ", callback_data="tp_noop"
                )
            ],
            # Down arrows
            [
                InlineKeyboardButton("🔽", callback_data="tp_hd"),
                InlineKeyboardButton("🔽", callback_data="tp_md"),
                InlineKeyboardButton("🔽", callback_data="tp_ap"),
            ],
            # Day selector
            [
                InlineKeyboardButton(f"📅 اليوم{today_mark}", callback_data="tp_today"),
                InlineKeyboardButton(
                    f"📅 غداً{tomorrow_mark}", callback_data="tp_tomorrow"
                ),
            ],
            # Quick presets
            [
                InlineKeyboardButton("+15د", callback_data="tp_p15"),
                InlineKeyboardButton("+30د", callback_data="tp_p30"),
                InlineKeyboardButton("+1س", callback_data="tp_p60"),
            ],
            # Actions
            [
                InlineKeyboardButton("✅ تأكيد الوقت", callback_data="tp_confirm"),
                InlineKeyboardButton("❌ إلغاء", callback_data="tp_cancel"),
            ],
        ]
    )


def _confirm_kbd() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("نعم، اعتمد ✅", callback_data="sched_accept"),
                InlineKeyboardButton("✏️ تعديل", callback_data="sched_edit"),
            ],
        ]
    )


def _lb_kbd(
    quiz_id: str, page: int, total: int, is_pending: bool = False
) -> InlineKeyboardMarkup:
    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton("⬅️ السابق", callback_data=f"lb_{quiz_id}_{page - 1}")
        )
    if (page + 1) * PAGE_SIZE < total:
        nav.append(
            InlineKeyboardButton("التالي ➡️", callback_data=f"lb_{quiz_id}_{page + 1}")
        )
    rows = []
    if nav:
        rows.append(nav)
    if is_pending:
        rows.append(
            [
                InlineKeyboardButton(
                    "⏱️ تعديل وقت الإرسال", callback_data=f"edit_sched_{quiz_id}"
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "⏳ تعديل مدة الاختبار", callback_data=f"edit_dur_{quiz_id}"
                )
            ]
        )
    rows += [
        [
            InlineKeyboardButton(
                "🔄 إعادة إرسال الاختبار", callback_data=f"resend_{quiz_id}"
            )
        ],
        [InlineKeyboardButton("🔙 رجوع للقائمة", callback_data="prev_quizzes")],
    ]
    return InlineKeyboardMarkup(rows)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Text builders                                                           ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def _options_list(opts: list) -> str:
    if not opts:
        return "_لا توجد خيارات بعد_"
    return "\n".join(f"  {i + 1}. {o}" for i, o in enumerate(opts))


def _settings_text(qd: dict) -> str:
    s = qd["settings"]
    n = len(qd["questions"])
    sch = _human(s["schedule"]) if s["schedule"] else "الآن"
    dur = _human(s["duration"])
    grp = f"`{s['group_id']}`" if s["group_id"] else "_غير محدد_"
    lock_off = s.get("lock_offset", 5)
    unlock_off = s.get("unlock_offset", 10)
    lock_lbl = f"{lock_off} دقيقة قبل البدء" if lock_off > 0 else "معطّل"
    unlock_lbl = f"{unlock_off} دقيقة بعد الانتهاء" if unlock_off > 0 else "معطّل"
    return (
        f"⚙️ *{qd['title']}*\n\n"
        f"📝 عدد الأسئلة : {n}\n"
        f"⏰ وقت الإرسال : {sch}\n"
        f"⏳ مدة الاختبار : {dur}\n"
        f"🔒 قفل الجروب  : {lock_lbl}\n"
        f"🔓 فتح الجروب  : {unlock_lbl}\n"
        f"📢 الجروب       : {grp}\n\n"
        "اضغط زراً لتعديله أو اضغط *📢 تحديد الجروب وإرسال* للنشر."
    )


def _lb_page_text(quiz: dict, rows: list[dict], page: int) -> str:
    total = len(rows)
    t_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    start = page * PAGE_SIZE
    chunk = rows[start : start + PAGE_SIZE]
    lines = [
        f"📊 *{quiz['title']}*",
        f"📝 {len(quiz.get('questions', []))} أسئلة  |  📅 {quiz.get('created_at', '')[:10]}",
        f"👥 المشاركون: {total}  |  صفحة {page + 1}/{t_pages}\n",
        "  الترتيب | الاسم | النتيجة | % | الوقت",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
    ]
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}
    for i, r in enumerate(chunk, start=start):
        rank = medals.get(i, f"{i + 1}.")
        lines.append(
            f"{rank} *{r['name']}*\n"
            f"    {r['score']}/{r['total']} | {r['pct']}% | {_fmt_time(r['taken'])}"
        )
    if not chunk:
        lines.append("_لا يوجد مشاركون بعد — سيظهر الترتيب بعد انتهاء الاختبار_")
    return "\n".join(lines)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Schedule context helpers                                                ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def _apply_confirmed_schedule(
    delay: int,
    context: ContextTypes.DEFAULT_TYPE,
    update: Update,
) -> int:
    """
    Apply the confirmed delay to the right place based on schedule_ctx,
    then return the next ConversationHandler state.
    """
    ctx_key = context.user_data.get("schedule_ctx", "settings")
    msg = update.callback_query.message if update.callback_query else update.message

    if ctx_key == "settings":
        _qd(context)["settings"]["schedule"] = delay
        label = _human(delay) if delay else "الآن"
        await msg.reply_text(f"✅ وقت الإرسال: *{label}*", parse_mode="Markdown")
        await msg.reply_text(
            _settings_text(_qd(context)),
            parse_mode="Markdown",
            reply_markup=_settings_kbd(_qd(context)["settings"]),
        )
        return SETTINGS

    elif ctx_key == "resend":
        context.user_data["resend"]["schedule"] = delay
        await msg.reply_text(
            "⏳ *مدة الاختبار*\n\n• `30` — 30 دقيقة\n• `1h` — ساعة\n• `1h30m`",
            parse_mode="Markdown",
        )
        return RESEND_DURATION

    elif ctx_key.startswith("edit_"):
        quiz_id = ctx_key[len("edit_") :]
        _update_quiz_field(quiz_id, **{"settings.schedule": delay})
        quiz = _load().get(quiz_id)
        await msg.reply_text(
            f"✅ تم تحديث وقت الإرسال إلى: *{_human(delay) if delay else 'الآن'}*",
            parse_mode="Markdown",
        )
        # Re-show quiz detail
        if quiz:
            total_q = len(quiz.get("questions", []))
            rows = _sorted_lb(quiz.get("results"), total_q)
            is_pend = quiz.get("results") is None
            text = _lb_page_text(quiz, rows, 0)
            kbd = _lb_kbd(quiz_id, 0, len(rows), is_pending=is_pend)
            await msg.reply_text(text, parse_mode="Markdown", reply_markup=kbd)
        return QUIZ_DETAIL

    return ConversationHandler.END


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  /start                                                                  ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    user = update.effective_user
    first_name = user.first_name if user else ""
    greeting = f"أهلاً {first_name}!" if first_name else "أهلاً!"
    text = (
        f"{greeting} في بوت الاختبارات التفاعلي! 📚🎯\n\n"
        "هذا البوت مخصص لإنشاء وتجهيز الاختبارات والأسئلة بأسلوب سلس وتفاعلي.\n\n"
        "مميزات البوت:\n"
        "🖼️ إضافة أسئلة نصية أو صور للمسائل.\n"
        "🔘 إضافة الخيارات والإجابات بسهولة عبر الأزرار.\n"
        "⏰ جدولة موعد إرسال الاختبار وتحديد مدته.\n"
        "📢 نشر الاختبارات مباشرة في الجروب المحدد.\n\n"
        "اضغط على الزر أدناه للبدء في تجهيز اختبارك الجديد! 👇\n\n"
        "✍️ تم التطوير بواسطة: @AL_sultan205\n\n"
        "🕊️ صدقة جارية لي ولوالدي رحمه الله."
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=_main_kbd())
    elif update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(text, reply_markup=_main_kbd())
    return ConversationHandler.END


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  New-quiz entry                                                          ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def new_quiz_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    _init(context)
    await update.callback_query.edit_message_text(
        "📝 *السؤال الأول*\n\nأرسل *نص السؤال*، أو أرسل *صورة مع تعليق* ليكون السؤال.",
        parse_mode="Markdown",
    )
    await update.callback_query.message.reply_text(
        "👇 أو استخدم الأزرار أدناه للتنقل:",
        reply_markup=get_main_keyboard(),
    )
    return BUILDING_QUESTION


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  BUILDING_QUESTION                                                       ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def receive_question_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    q = _cur(context)
    q["text"] = update.message.text.strip()
    q["photo"] = None
    q["options"] = []
    await update.message.reply_text(
        f"✅ *السؤال:*\n{q['text']}\n\n"
        f"*الخيارات:*\n{_options_list(q['options'])}\n\n"
        "أضف خيارات الإجابة — الحد الأدنى خياران:",
        parse_mode="Markdown",
        reply_markup=_options_kbd(q["options"]),
    )
    return ADDING_OPTION


async def receive_question_photo(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    q = _cur(context)
    q["photo"] = update.message.photo[-1].file_id
    q["text"] = (update.message.caption or "📷 السؤال في الصورة أعلاه").strip()
    q["options"] = []
    await update.message.reply_photo(
        photo=q["photo"],
        caption=(
            f"✅ *السؤال:*\n{q['text']}\n\n"
            f"*الخيارات:*\n{_options_list(q['options'])}\n\n"
            "أضف خيارات الإجابة — الحد الأدنى خياران:"
        ),
        parse_mode="Markdown",
        reply_markup=_options_kbd(q["options"]),
    )
    return ADDING_OPTION


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  ADDING_OPTION                                                           ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def add_option_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    await update.callback_query.message.reply_text(
        "✏️ اكتب نص الخيار:",
        reply_markup=get_main_keyboard(),
    )
    return TYPING_OPTION


async def save_question_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    q = _cur(context)
    if len(q["options"]) < 2:
        await query.answer("يجب إضافة خيارين على الأقل!", show_alert=True)
        return ADDING_OPTION
    await query.answer()
    kbd = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"{i + 1}. {opt}", callback_data=f"correct_{i}")]
            for i, opt in enumerate(q["options"])
        ]
    )
    if q["photo"]:
        await query.message.reply_text(
            "🎯 *اختر الإجابة الصحيحة:*",
            parse_mode="Markdown",
            reply_markup=kbd,
        )
    else:
        await query.edit_message_text(
            "🎯 *اختر الإجابة الصحيحة:*",
            parse_mode="Markdown",
            reply_markup=kbd,
        )
    return SELECTING_CORRECT


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  TYPING_OPTION                                                           ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def receive_option(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    q = _cur(context)
    q["options"].append(update.message.text.strip())
    hint = (
        "أضف المزيد أو احفظ السؤال:"
        if len(q["options"]) >= 2
        else "أضف خياراً آخر (الحد الأدنى خياران):"
    )
    await update.message.reply_text(
        f"✅ تمت إضافة الخيار.\n\n"
        f"*الخيارات الحالية:*\n{_options_list(q['options'])}\n\n{hint}",
        parse_mode="Markdown",
        reply_markup=_options_kbd(q["options"]),
    )
    return ADDING_OPTION


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  SELECTING_CORRECT                                                       ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def correct_option_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    idx = int(query.data.split("_")[1])
    q = _cur(context)
    qd = _qd(context)
    qd["questions"].append(
        {
            "text": q["text"],
            "photo": q["photo"],
            "options": list(q["options"]),
            "correct_option_id": idx,
        }
    )
    n = len(qd["questions"])
    await query.edit_message_text(
        f"🎉 *تم حفظ السؤال {n}!*\n\n"
        f"✅ الإجابة الصحيحة: *{q['options'][idx]}*\n\n"
        "ماذا تريد أن تفعل؟",
        parse_mode="Markdown",
        reply_markup=_after_question_kbd(),
    )
    return AFTER_QUESTION


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  AFTER_QUESTION                                                          ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def add_question_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    n = len(_qd(context)["questions"])
    context.user_data["quiz"]["current"] = _blank_q()
    await query.edit_message_text(
        f"📝 *السؤال {n + 1}*\n\n"
        "أرسل *نص السؤال*، أو أرسل *صورة مع تعليق* ليكون السؤال.",
        parse_mode="Markdown",
    )
    return BUILDING_QUESTION


async def finish_quiz_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        _settings_text(_qd(context)),
        parse_mode="Markdown",
        reply_markup=_settings_kbd(_qd(context)["settings"]),
    )
    return SETTINGS


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  SETTINGS                                                                ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def set_schedule_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    context.user_data["schedule_ctx"] = "settings"
    await update.callback_query.message.reply_text(
        "⏰ *وقت إرسال الاختبار*\n\nاختر طريقة الجدولة:",
        parse_mode="Markdown",
        reply_markup=_schedule_menu_kbd(),
    )
    return SCHEDULE_MENU


async def set_duration_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    context.user_data["duration_ctx"] = "settings"
    await update.callback_query.message.reply_text(
        "⏳ *مدة الاختبار*\n\n"
        "• `30` — 30 دقيقة\n"
        "• `1h` — ساعة واحدة\n"
        "• `1h30m` — ساعة ونصف",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )
    return WAITING_DURATION


async def set_lock_offset_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    cur = _qd(context)["settings"].get("lock_offset", 5)
    await update.callback_query.message.reply_text(
        f"🔒 *قفل الجروب قبل الاختبار*\n\n"
        f"الإعداد الحالي: *{cur} دقيقة* قبل بدء الاختبار.\n\n"
        "أرسل عدد الدقائق (مثال: `5`)، أو أرسل `0` لتعطيل القفل.",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )
    return WAITING_LOCK_OFFSET


async def receive_lock_offset(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    try:
        val = int(update.message.text.strip())
        if val < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "❌ أدخل رقماً صحيحاً (0 أو أكثر).",
            reply_markup=get_main_keyboard(),
        )
        return WAITING_LOCK_OFFSET
    _qd(context)["settings"]["lock_offset"] = val
    label = f"{val} دقيقة قبل البدء" if val > 0 else "معطّل"
    await update.message.reply_text(
        f"✅ قفل الجروب: *{label}*",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        _settings_text(_qd(context)),
        parse_mode="Markdown",
        reply_markup=_settings_kbd(_qd(context)["settings"]),
    )
    return SETTINGS


async def set_unlock_offset_cb(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    await update.callback_query.answer()
    cur = _qd(context)["settings"].get("unlock_offset", 10)
    await update.callback_query.message.reply_text(
        f"🔓 *فتح الجروب بعد الاختبار*\n\n"
        f"الإعداد الحالي: *{cur} دقيقة* بعد انتهاء الاختبار.\n\n"
        "أرسل عدد الدقائق (مثال: `10`)، أو أرسل `0` لتعطيل الفتح التلقائي.",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )
    return WAITING_UNLOCK_OFFSET


async def receive_unlock_offset(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    try:
        val = int(update.message.text.strip())
        if val < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "❌ أدخل رقماً صحيحاً (0 أو أكثر).",
            reply_markup=get_main_keyboard(),
        )
        return WAITING_UNLOCK_OFFSET
    _qd(context)["settings"]["unlock_offset"] = val
    label = f"{val} دقيقة بعد الانتهاء" if val > 0 else "معطّل"
    await update.message.reply_text(
        f"✅ فتح الجروب: *{label}*",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        _settings_text(_qd(context)),
        parse_mode="Markdown",
        reply_markup=_settings_kbd(_qd(context)["settings"]),
    )
    return SETTINGS


async def set_group_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    user_id = update.effective_user.id
    _user_awaiting_group[user_id] = {
        "private_chat_id": update.effective_chat.id,
        "mode": "new",
    }
    await update.callback_query.message.reply_text(
        "📢 *تحديد الجروب*\n\n"
        "اختر أيّ طريقة تناسبك:\n\n"
        "1️⃣ اضغط زر *«اختر جروب من قائمتك»* أدناه لاختيار مجموعة مباشرةً من قائمة تيليغرام.\n\n"
        "2️⃣ أرسل المعرّف العام للمجموعة — مثال: `@groupusername`\n\n"
        "3️⃣ اذهب إلى الجروب المستهدف واكتب `/id` أو `/set_group` فيه، وسيُضبط الجروب تلقائياً.\n\n"
        "4️⃣ أعِد توجيه (Forward) أي رسالة من الجروب إلى هنا.\n\n"
        "5️⃣ أرسل رقم معرّف الجروب مباشرةً — مثال: `-1001234567890`",
        parse_mode="Markdown",
        reply_markup=_group_selection_reply_kbd(),
    )
    return WAITING_GROUP


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  SCHEDULE_MENU — three scheduling options                                ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def sched_now_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return await _apply_confirmed_schedule(0, context, update)


async def sched_relative_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    await update.callback_query.message.reply_text(
        "⏱️ *بعد مدة معينة*\n\n"
        "أدخل المدة بأحد هذه الصيغ:\n"
        "• `30m` أو `30` — بعد 30 دقيقة\n"
        "• `2h` — بعد ساعتين\n"
        "• `1h30m` — ساعة ونصف\n"
        "• `14:30` — في الساعة 14:30 بتوقيت القاهرة",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )
    return WAITING_RELATIVE


async def sched_picker_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _default_tp()
    context.user_data["tp"] = tp
    await update.callback_query.message.reply_text(
        "🕒 *اختر وقت الإرسال:*",
        parse_mode="Markdown",
        reply_markup=_tp_kbd(tp),
    )
    return SCHEDULE_PICKER


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  WAITING_RELATIVE                                                        ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def receive_relative(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    try:
        delay = _parse_delay(update.message.text)
    except ValueError:
        await update.message.reply_text(
            "❌ صيغة غير صحيحة.\nجرّب: `30m`, `2h`, `1h30m`, أو `14:30`",
            parse_mode="Markdown",
            reply_markup=get_main_keyboard(),
        )
        return WAITING_RELATIVE
    # Store delay in tp-like dict for the confirm step
    context.user_data["pending_delay"] = delay
    context.user_data["pending_from"] = "relative"
    # Show confirmation
    label = _human(delay) if delay else "الآن"
    if delay > 0:
        remaining = _countdown_text(delay)
        confirm_msg = (
            f"✅ *تأكيد موعد الإرسال*\n\n"
            f"⏱️ الوقت المحدد: *بعد {label}*\n"
            f"⏳ المتبقي: *{remaining}*\n\n"
            "هل تريد تأكيد هذا الموعد؟"
        )
    else:
        confirm_msg = (
            "✅ *تأكيد الإرسال الفوري*\n\n"
            "⚡ الاختبار سيُرسل الآن فور تحديد الجروب.\n\n"
            "هل تريد تأكيد ذلك؟"
        )
    await update.message.reply_text(
        confirm_msg, parse_mode="Markdown", reply_markup=_confirm_kbd()
    )
    return SCHEDULE_CONFIRM


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  SCHEDULE_PICKER — inline time-picker callbacks                          ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def _tp_get(ctx) -> dict:
    return ctx.user_data.setdefault("tp", _default_tp())


async def _tp_update(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tp: dict
) -> None:
    context.user_data["tp"] = tp
    try:
        await update.callback_query.edit_message_reply_markup(reply_markup=_tp_kbd(tp))
    except Exception:
        pass


async def tp_hour_up(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["h"] = tp["h"] % 12 + 1
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_hour_down(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["h"] = (tp["h"] - 2) % 12 + 1
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_min_up(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["m"] = (tp["m"] + 5) % 60
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_min_down(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["m"] = (tp["m"] - 5) % 60
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_ampm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["ampm"] = "ص" if tp["ampm"] == "م" else "م"
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["day"] = "today"
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    tp["day"] = "tomorrow"
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    data = update.callback_query.data
    mins = {"tp_p15": 15, "tp_p30": 30, "tp_p60": 60}.get(data, 15)
    tp = _preset_tp(mins)
    await _tp_update(update, context, tp)
    return SCHEDULE_PICKER


async def tp_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return SCHEDULE_PICKER


async def tp_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    tp = _tp_get(context)
    context.user_data["pending_delay"] = _tp_to_delay(tp)
    context.user_data["pending_from"] = "picker"
    await update.callback_query.message.reply_text(
        _confirm_text(tp), parse_mode="Markdown", reply_markup=_confirm_kbd()
    )
    return SCHEDULE_CONFIRM


async def tp_cancel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    await update.callback_query.message.reply_text(
        "⏰ *وقت إرسال الاختبار*\n\nاختر طريقة الجدولة:",
        parse_mode="Markdown",
        reply_markup=_schedule_menu_kbd(),
    )
    return SCHEDULE_MENU


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  SCHEDULE_CONFIRM — accept or re-edit                                   ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def sched_accept_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    delay = context.user_data.pop("pending_delay", 0)
    context.user_data.pop("pending_from", None)
    return await _apply_confirmed_schedule(delay, context, update)


async def sched_edit_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    # Re-open the time picker if we came from it, else the menu
    origin = context.user_data.pop("pending_from", "menu")
    if origin == "picker":
        tp = _tp_get(context)
        await update.callback_query.message.reply_text(
            "🕒 *اختر وقت الإرسال:*",
            parse_mode="Markdown",
            reply_markup=_tp_kbd(tp),
        )
        return SCHEDULE_PICKER
    else:
        await update.callback_query.message.reply_text(
            "⏰ *وقت إرسال الاختبار*\n\nاختر طريقة الجدولة:",
            parse_mode="Markdown",
            reply_markup=_schedule_menu_kbd(),
        )
        return SCHEDULE_MENU


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  WAITING_DURATION                                                        ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def receive_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    try:
        dur = _parse_duration(update.message.text)
    except ValueError:
        await update.message.reply_text(
            "❌ صيغة غير صحيحة أو المدة قصيرة جداً.\nجرّب: `30`, `1h`, `1h30m`",
            parse_mode="Markdown",
            reply_markup=get_main_keyboard(),
        )
        return WAITING_DURATION

    dur_ctx = context.user_data.pop("duration_ctx", "settings")

    if dur_ctx == "settings":
        _qd(context)["settings"]["duration"] = dur
        await update.message.reply_text(
            f"✅ مدة الاختبار: *{_human(dur)}*",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            _settings_text(_qd(context)),
            parse_mode="Markdown",
            reply_markup=_settings_kbd(_qd(context)["settings"]),
        )
        return SETTINGS

    elif dur_ctx == "resend":
        r = context.user_data["resend"]
        r["duration"] = dur
        new_id = str(uuid.uuid4())
        when = f"بعد {_human(r['schedule'])}" if r["schedule"] else "الآن"
        await update.message.reply_text(
            f"✅ سيُرسل *{r['title']}* {when}\n"
            f"إلى الجروب `{r['group_id']}` لمدة {_human(dur)}.",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove(),
        )
        _record_quiz(
            new_id,
            r["title"],
            r["questions"],
            {"schedule": r["schedule"], "duration": dur, "group_id": r["group_id"]},
            user_id=update.effective_user.id,
        )
        asyncio.create_task(
            _run_quiz_session(
                bot=context.bot,
                chat_id=r["group_id"],
                quiz_id=new_id,
                questions=r["questions"],
                delay=r["schedule"],
                duration=dur,
            )
        )
        asyncio.create_task(
            _schedule_group_lock(
                bot=context.bot,
                chat_id=r["group_id"],
                delay=r["schedule"],
                lock_minutes=r.get("lock_offset", 5),
                duration=dur,
                unlock_minutes=r.get("unlock_offset", 10),
            )
        )
        await update.message.reply_text("🚀 تم الجدولة!", reply_markup=_main_kbd())
        return ConversationHandler.END

    elif dur_ctx.startswith("edit_"):
        quiz_id = dur_ctx[len("edit_") :]
        _update_quiz_field(quiz_id, **{"settings.duration": dur})
        quiz = _load().get(quiz_id)
        await update.message.reply_text(
            f"✅ تم تحديث مدة الاختبار إلى: *{_human(dur)}*",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove(),
        )
        if quiz:
            total_q = len(quiz.get("questions", []))
            rows = _sorted_lb(quiz.get("results"), total_q)
            is_pend = quiz.get("results") is None
            text = _lb_page_text(quiz, rows, 0)
            kbd = _lb_kbd(quiz_id, 0, len(rows), is_pending=is_pend)
            await update.message.reply_text(
                text, parse_mode="Markdown", reply_markup=kbd
            )
        return QUIZ_DETAIL

    return ConversationHandler.END


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Group-ID extraction helper (forward / @username / numeric fallback)     ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def _extract_group_id(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple:
    """
    Extract a group Chat ID from the message.
    Returns (chat_id_str, error_markdown) — exactly one is None.

    Priority:
      0. chat_shared        → from KeyboardButtonRequestChat tap
      1. Forwarded message  → read chat from forward_origin
      2. @username text     → resolve via bot.get_chat()
      3. Numeric string     → silent fallback
    """
    msg = update.message

    # ── 0. Native group-picker (KeyboardButtonRequestChat) ──────────────────
    if msg.chat_shared is not None:
        return str(msg.chat_shared.chat_id), None

    # ── 1. Forwarded message ────────────────────────────────────────────────
    if msg.forward_origin is not None:
        origin = msg.forward_origin
        if hasattr(origin, "chat") and origin.chat is not None:
            return str(origin.chat.id), None
        # Forwarded from a hidden/private user — no group info
        return None, (
            "❌ لم أتمكن من تحديد الجروب من هذه الرسالة المُعادة.\n\n"
            "يرجى إعادة توجيه رسالة *من الجروب المستهدف* مباشرةً،\n"
            "أو أرسل معرّف المجموعة العام مثل: `@groupusername`"
        )

    text = (msg.text or "").strip()

    # ── 2. @username ────────────────────────────────────────────────────────
    if text.startswith("@"):
        try:
            chat = await context.bot.get_chat(text)
            return str(chat.id), None
        except Exception:
            return None, (
                f"❌ لم أتمكن من إيجاد المجموعة `{text}`.\n\n"
                "تأكد أن المعرّف صحيح وأن البوت مضاف للمجموعة."
            )

    # ── 3. Numeric Chat ID (silent fallback) ────────────────────────────────
    if re.match(r"^-?\d+$", text):
        return text, None

    # ── 4. Unrecognised input ────────────────────────────────────────────────
    return None, (
        "❌ صيغة غير مفهومة.\n\n"
        "لتحديد الجروب، إما:\n"
        "• أعِد توجيه (Forward) أي رسالة من الجروب إلى هنا\n"
        "• أو أرسل المعرّف العام للمجموعة مثل: `@groupusername`"
    )


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  WAITING_GROUP — publishes the quiz                                      ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def receive_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    group_id, err = await _extract_group_id(update, context)
    if err:
        await update.message.reply_text(err, parse_mode="Markdown")
        return WAITING_GROUP

    # Clean up awaiting-group state
    _user_awaiting_group.pop(update.effective_user.id, None)

    qd = _qd(context)
    s = qd["settings"]
    s["group_id"] = group_id
    delay = s["schedule"]
    duration = s["duration"]
    n = len(qd["questions"])

    await update.message.reply_text(
        "✅ *تم! الاختبار جاهز للإرسال.*\n\n"
        f"📝 عدد الأسئلة : {n}\n"
        f"⏰ وقت الإرسال : {_human(delay) if delay else 'الآن'}\n"
        f"⏳ مدة الاختبار : {_human(duration)}\n"
        f"📢 الجروب       : `{group_id}`",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    _record_quiz(
        qd["quiz_id"], qd["title"], qd["questions"], s, user_id=update.effective_user.id
    )
    asyncio.create_task(
        _run_quiz_session(
            bot=context.bot,
            chat_id=group_id,
            quiz_id=qd["quiz_id"],
            questions=list(qd["questions"]),
            delay=delay,
            duration=duration,
        )
    )
    asyncio.create_task(
        _schedule_group_lock(
            bot=context.bot,
            chat_id=group_id,
            delay=delay,
            lock_minutes=s.get("lock_offset", 5),
            duration=duration,
            unlock_minutes=s.get("unlock_offset", 10),
        )
    )
    when = f"بعد {_human(delay)}" if delay else "الآن"
    await update.message.reply_text(
        f"🚀 سيُرسل الاختبار {when}.\n\nاستخدم الأزرار أدناه 👇",
        reply_markup=_main_kbd(),
    )
    return ConversationHandler.END


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  PREV_QUIZZES                                                            ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def prev_quizzes_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    current_user_id = update.effective_user.id
    quizzes = list(
        reversed(
            [q for q in _load().values() if q.get("user_id", 0) == current_user_id]
        )
    )
    if not quizzes:
        await query.edit_message_text(
            "📭 *لا توجد اختبارات سابقة.*\n\nأنشئ اختباراً جديداً للبدء!",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "➕ إنشاء اختبار جديد", callback_data="new_quiz"
                        )
                    ]
                ]
            ),
        )
        return PREV_QUIZZES

    rows = []
    for q in quizzes[:20]:
        n_q = len(q.get("questions", []))
        status = "✅" if q.get("results") else "⏳"
        label = f"{status} {q['title']} ({n_q} أسئلة)"
        rows.append([InlineKeyboardButton(label, callback_data=f"quiz_{q['id']}")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="back_start")])

    await query.edit_message_text(
        "📚 *الاختبارات السابقة*\n\n✅ مكتمل  |  ⏳ لم يُرسل أو جارٍ\n\nاختر اختباراً للتفاصيل:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return PREV_QUIZZES


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  QUIZ_DETAIL                                                             ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def quiz_detail_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    quiz_id = query.data[len("quiz_") :]
    quiz = _load().get(quiz_id)
    if not quiz:
        await query.answer("⚠️ الاختبار غير موجود.", show_alert=True)
        return PREV_QUIZZES

    total_q = len(quiz.get("questions", []))
    rows = _sorted_lb(quiz.get("results"), total_q)
    is_pend = quiz.get("results") is None
    text = _lb_page_text(quiz, rows, 0)
    kbd = _lb_kbd(quiz_id, 0, len(rows), is_pending=is_pend)
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kbd)
    return QUIZ_DETAIL


async def paginate_lb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    parts = query.data.split("_")
    page = int(parts[-1])
    quiz_id = "_".join(parts[1:-1])
    quiz = _load().get(quiz_id)
    if not quiz:
        await query.answer("⚠️ الاختبار غير موجود.", show_alert=True)
        return QUIZ_DETAIL

    total_q = len(quiz.get("questions", []))
    rows = _sorted_lb(quiz.get("results"), total_q)
    is_pend = quiz.get("results") is None
    text = _lb_page_text(quiz, rows, page)
    kbd = _lb_kbd(quiz_id, page, len(rows), is_pending=is_pend)
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kbd)
    return QUIZ_DETAIL


async def edit_sched_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Open the schedule menu to edit a pending quiz's send time."""
    query = update.callback_query
    await query.answer()
    quiz_id = query.data[len("edit_sched_") :]
    context.user_data["schedule_ctx"] = f"edit_{quiz_id}"
    await query.message.reply_text(
        "⏱️ *تعديل وقت الإرسال*\n\nاختر طريقة الجدولة الجديدة:",
        parse_mode="Markdown",
        reply_markup=_schedule_menu_kbd(),
    )
    return SCHEDULE_MENU


async def edit_dur_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Open duration input to edit a pending quiz's duration."""
    query = update.callback_query
    await query.answer()
    quiz_id = query.data[len("edit_dur_") :]
    context.user_data["duration_ctx"] = f"edit_{quiz_id}"
    await query.message.reply_text(
        "⏳ *تعديل مدة الاختبار*\n\n"
        "• `30` — 30 دقيقة\n"
        "• `1h` — ساعة\n"
        "• `1h30m` — ساعة ونصف",
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )
    return EDIT_QUIZ_DURATION


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  RESEND flow                                                             ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def resend_prompt_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    quiz_id = query.data[len("resend_") :]
    quiz = _load().get(quiz_id)
    if not quiz:
        await query.answer("⚠️ الاختبار غير موجود.", show_alert=True)
        return QUIZ_DETAIL

    user_id = update.effective_user.id
    _user_awaiting_group[user_id] = {
        "private_chat_id": update.effective_chat.id,
        "mode": "resend",
    }
    context.user_data["resend"] = {
        "quiz_id": quiz_id,
        "questions": quiz["questions"],
        "title": quiz["title"],
        "schedule": 0,
        "duration": 3600,
        "group_id": None,
    }
    await query.message.reply_text(
        f"🔄 *إعادة إرسال: {quiz['title']}*\n\n"
        f"📝 {len(quiz['questions'])} أسئلة\n\n"
        "اختر أيّ طريقة لتحديد الجروب:\n\n"
        "1️⃣ اضغط زر *«اختر جروب من قائمتك»* أدناه.\n"
        "2️⃣ أرسل المعرّف العام — مثال: `@groupusername`\n"
        "3️⃣ اذهب للجروب واكتب `/id` أو `/set_group` فيه.\n"
        "4️⃣ أعِد توجيه (Forward) أي رسالة من الجروب.\n"
        "5️⃣ أرسل رقم معرّف الجروب — مثال: `-1001234567890`",
        parse_mode="Markdown",
        reply_markup=_group_selection_reply_kbd(),
    )
    return RESEND_GROUP


async def resend_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if await _handle_nav_button(update, context):
        return ConversationHandler.END
    user_id = update.effective_user.id

    # If /id command pre-set the group_id, use it directly
    r = context.user_data.get("resend", {})
    if r.get("group_id"):
        group_id = r["group_id"]
        _user_awaiting_group.pop(user_id, None)
        context.user_data["schedule_ctx"] = "resend"
        await update.message.reply_text(
            f"✅ *تم تعيين الجروب:* `{group_id}`\n\n⏰ اختر طريقة الجدولة:",
            parse_mode="Markdown",
            reply_markup=_schedule_menu_kbd(),
        )
        return SCHEDULE_MENU

    group_id, err = await _extract_group_id(update, context)
    if err:
        await update.message.reply_text(err, parse_mode="Markdown")
        return RESEND_GROUP

    _user_awaiting_group.pop(user_id, None)
    context.user_data["resend"]["group_id"] = group_id
    context.user_data["schedule_ctx"] = "resend"
    await update.message.reply_text(
        "⏰ *وقت إرسال الاختبار*\n\nاختر طريقة الجدولة:",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        "اختر طريقة الجدولة:",
        reply_markup=_schedule_menu_kbd(),
    )
    return SCHEDULE_MENU


async def resend_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handles duration input at the end of the resend flow."""
    context.user_data["duration_ctx"] = "resend"
    return await receive_duration(update, context)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  /cancel                                                                 ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _user_awaiting_group.pop(update.effective_user.id, None)
    context.user_data.clear()
    await update.message.reply_text(
        "❌ تم الإلغاء.\n\nاضغط /start للبدء.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text("👇", reply_markup=_main_kbd())
    return ConversationHandler.END


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  /restart                                                                ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def restart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restart the bot process. Only works in private chats (not groups)."""
    if update.effective_chat.type != "private":
        return  # silently ignore in groups

    await update.message.reply_text("🔄 جاري إعادة تشغيل البوت الآن...")
    # Give Telegram time to deliver the reply before replacing the process
    await asyncio.sleep(0.5)
    os.execl(sys.executable, sys.executable, *sys.argv)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Quiz runner                                                             ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def _schedule_group_lock(
    bot,
    chat_id: str,
    delay: int,
    lock_minutes: int,
    duration: int,
    unlock_minutes: int,
) -> None:
    """Lock the group before the quiz starts and unlock it after it ends."""
    try:
        if lock_minutes > 0:
            lock_sleep = max(0, delay - lock_minutes * 60)
            if lock_sleep > 0:
                await asyncio.sleep(lock_sleep)
            try:
                await bot.set_chat_permissions(
                    chat_id=chat_id,
                    permissions=ChatPermissions(can_send_messages=False),
                )
            except TelegramError as e:
                logger.warning("Could not lock group %s: %s", chat_id, e)
            unlock_sleep = (delay - lock_sleep) + duration + unlock_minutes * 60
        else:
            unlock_sleep = delay + duration + unlock_minutes * 60

        if unlock_minutes > 0 or lock_minutes > 0:
            await asyncio.sleep(unlock_sleep)
            try:
                await bot.set_chat_permissions(
                    chat_id=chat_id,
                    permissions=ChatPermissions(can_send_messages=True),
                )
            except TelegramError as e:
                logger.warning("Could not unlock group %s: %s", chat_id, e)

    except Exception:
        logger.exception("Unexpected error in group lock scheduler (chat=%s)", chat_id)


async def send_quiz_questions(
    bot,
    chat_id: str,
    questions_list: list,
    session_id: str,
) -> tuple[list, dict, dict]:
    """Send all quiz questions one by one.

    Returns (msg_ids, poll_to_session_map, poll_correct_map) so the caller
    can update the session and global tracking dicts.
    """
    total_questions = len(questions_list)
    msg_ids: list = []
    poll_to_session_map: dict = {}
    poll_correct_map: dict = {}

    for index, q in enumerate(questions_list, start=1):
        try:
            if q.get("photo"):
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=q["photo"],
                    caption=f"❓ *السؤال {index} من {total_questions}*",
                    parse_mode="Markdown",
                )
                await asyncio.sleep(0.5)

            msg = await bot.send_poll(
                chat_id=chat_id,
                question=f"({index}/{total_questions}) {q['text']}",
                options=q["options"],
                type=Poll.QUIZ,
                correct_option_id=q["correct_option_id"],
                is_anonymous=False,
            )
            msg_ids.append(msg.message_id)
            poll_to_session_map[msg.poll.id] = session_id
            poll_correct_map[msg.poll.id] = q["correct_option_id"]

            if index < total_questions:
                await asyncio.sleep(0.8)

        except Exception as e:
            print(f"Error sending question {index}: {e}")
            await asyncio.sleep(1)

    return msg_ids, poll_to_session_map, poll_correct_map


async def _run_quiz_session(
    bot,
    chat_id: str,
    quiz_id: str,
    questions: list,
    delay: int,
    duration: int,
) -> None:
    try:
        if delay > 0:
            await asyncio.sleep(delay)

        session_id = str(uuid.uuid4())
        start_ts = now_ts()
        session: dict = {
            "chat_id": chat_id,
            "quiz_id": quiz_id,
            "participants": {},
            "msg_ids": [],
            "total": len(questions),
            "start_ts": start_ts,
        }
        _sessions[session_id] = session

        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"🎓 *بدأ الاختبار!*\n"
                f"{len(questions)} أسئلة — لديك {_human(duration)} للإجابة."
            ),
            parse_mode="Markdown",
        )

        msg_ids, poll_map, correct_map = await send_quiz_questions(
            bot, chat_id, questions, session_id
        )
        session["msg_ids"] = msg_ids
        _poll_to_session.update(poll_map)
        _poll_correct.update(correct_map)

        await asyncio.sleep(duration)

        for msg_id in session["msg_ids"]:
            try:
                await bot.stop_poll(chat_id=chat_id, message_id=msg_id)
            except Exception:
                pass

        end_ts = now_ts()
        _record_results(
            quiz_id,
            {
                "chat_id": chat_id,
                "participants": session["participants"],
                "quiz_start_time": start_ts,
                "quiz_end_time": end_ts,
            },
        )

        await bot.send_message(
            chat_id=chat_id,
            text=(
                "⏱ *انتهى وقت الاختبار!*\n\n"
                "سيتم الإعلان عن أفضل 3 مشاركين خلال 5 دقائق. 🏆"
            ),
            parse_mode="Markdown",
        )
        asyncio.create_task(_announce_top3(bot, chat_id, session, delay_secs=300))

    except TelegramError as e:
        logger.error("TelegramError in quiz session (chat=%s): %s", chat_id, e)
        try:
            await bot.send_message(
                chat_id=chat_id, text=f"⚠️ حدث خطأ أثناء الاختبار: {e}"
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Unexpected error in quiz session (chat=%s)", chat_id)


async def _announce_top3(bot, chat_id: str, session: dict, delay_secs: int) -> None:
    try:
        await asyncio.sleep(delay_secs)
        participants = session["participants"]
        total = session["total"]
        start_ts = session["start_ts"]

        if not participants:
            await bot.send_message(chat_id=chat_id, text="⏱ لم يشارك أحد في الاختبار.")
            return

        rows = sorted(
            [
                {
                    "name": p["name"],
                    "score": p.get("score", 0),
                    "pct": round(p.get("score", 0) / total * 100) if total else 0,
                    "taken": max(0.0, p.get("last_answer_time", start_ts) - start_ts),
                }
                for p in participants.values()
            ],
            key=lambda r: (-r["score"], r["taken"]),
        )
        top3 = rows[:3]
        medals = ["🥇", "🥈", "🥉"]
        places = ["المركز الأول", "المركز الثاني", "المركز الثالث"]
        lines = [f"🏆 *نتائج الاختبار — أفضل 3 مشاركين ({total} سؤال):*\n"]
        for i, r in enumerate(top3):
            lines.append(
                f"{medals[i]} *{places[i]}:* {r['name']}\n"
                f"    النتيجة: {r['score']}/{total} | {r['pct']}% | الوقت: {_fmt_time(r['taken'])}"
            )
        await bot.send_message(
            chat_id=chat_id, text="\n".join(lines), parse_mode="Markdown"
        )

    except TelegramError as e:
        logger.error("TelegramError in top-3 (chat=%s): %s", chat_id, e)
    except Exception:
        logger.exception("Unexpected error in top-3 (chat=%s)", chat_id)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Poll-answer tracker                                                     ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def handle_poll_answer(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    answer = update.poll_answer
    session_id = _poll_to_session.get(answer.poll_id)
    if not session_id:
        return
    session = _sessions.get(session_id)
    if not session:
        return

    user = answer.user
    uid = str(user.id)
    ts = now_ts()

    if uid not in session["participants"]:
        session["participants"][uid] = {
            "name": user.full_name,
            "score": 0,
            "last_answer_time": ts,
        }

    p = session["participants"][uid]
    p["name"] = user.full_name
    p["last_answer_time"] = ts

    if answer.option_ids:
        correct = _poll_correct.get(answer.poll_id)
        if correct is not None and answer.option_ids[0] == correct:
            p["score"] = p.get("score", 0) + 1


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Global error handler                                                    ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception:", exc_info=context.error)
    if isinstance(update, Update):
        target = update.effective_message
        if target:
            try:
                await target.reply_text(
                    "⚠️ حدث خطأ غير متوقع. حاول مجدداً أو اكتب /start للبدء من جديد."
                )
            except Exception:
                pass


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  /id  and  /set_group — run inside a target group to bind it             ║
# ╚══════════════════════════════════════════════════════════════════════════╝


async def group_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    When the user types /id or /set_group *inside a group*, the bot:
      • Checks whether that user has an active quiz session awaiting a group.
      • For 'new' mode: immediately launches the quiz and notifies the private chat.
      • For 'resend' mode: pre-sets the group_id in user_data and prompts the
        user to return to the private chat to finish scheduling.
    Works even if the bot has no admin rights in the group (read messages suffice).
    """
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return

    # Only act in groups / supergroups
    if chat.type not in ("group", "supergroup"):
        await update.message.reply_text(
            "هذا الأمر مخصص للاستخدام داخل الجروبات فقط.\n"
            "اذهب إلى الجروب المستهدف واكتبه هناك."
        )
        return

    user_id = user.id
    chat_id = str(chat.id)
    pending = _user_awaiting_group.get(user_id)

    if not pending:
        await update.message.reply_text(
            "❌ لا يوجد اختبار نشط ينتظر تحديد الجروب.\n"
            "ابدأ بإنشاء اختبار في المحادثة الخاصة مع البوت أولاً."
        )
        return

    mode = pending["mode"]
    private_chat_id = pending["private_chat_id"]

    if mode == "new":
        # Access the quiz data from user_data (shared across handlers)
        user_data = context.application.user_data.get(user_id, {})
        qd = user_data.get("quiz")
        if not qd:
            await update.message.reply_text(
                "❌ لم أجد بيانات الاختبار. أعِد المحاولة من البوت."
            )
            return

        s = qd["settings"]
        s["group_id"] = chat_id
        delay = s["schedule"]
        duration = s["duration"]
        n = len(qd["questions"])

        _record_quiz(qd["quiz_id"], qd["title"], qd["questions"], s, user_id=user_id)
        asyncio.create_task(
            _run_quiz_session(
                bot=context.bot,
                chat_id=chat_id,
                quiz_id=qd["quiz_id"],
                questions=list(qd["questions"]),
                delay=delay,
                duration=duration,
            )
        )
        asyncio.create_task(
            _schedule_group_lock(
                bot=context.bot,
                chat_id=chat_id,
                delay=delay,
                lock_minutes=s.get("lock_offset", 5),
                duration=duration,
                unlock_minutes=s.get("unlock_offset", 10),
            )
        )
        when = f"بعد {_human(delay)}" if delay else "الآن"

        await update.message.reply_text(f"✅ تم! سيُرسل الاختبار ({n} أسئلة) {when}.")
        _user_awaiting_group.pop(user_id, None)

        # Notify the user's private chat
        try:
            await context.bot.send_message(
                chat_id=private_chat_id,
                text=(
                    "✅ *تم تعيين الجروب وإطلاق الاختبار!*\n\n"
                    f"📝 عدد الأسئلة : {n}\n"
                    f"⏰ وقت الإرسال : {_human(delay) if delay else 'الآن'}\n"
                    f"⏳ مدة الاختبار : {_human(duration)}\n"
                    f"📢 الجروب       : `{chat_id}`"
                ),
                parse_mode="Markdown",
                reply_markup=ReplyKeyboardRemove(),
            )
            await context.bot.send_message(
                chat_id=private_chat_id,
                text=f"🚀 سيُرسل الاختبار {when}.",
                reply_markup=_main_kbd(),
            )
        except Exception:
            pass

    elif mode == "resend":
        # Pre-set group_id; the resend_group handler will pick it up on next message
        user_data = context.application.user_data.get(user_id, {})
        if "resend" in user_data:
            user_data["resend"]["group_id"] = chat_id

        _user_awaiting_group.pop(user_id, None)
        await update.message.reply_text(
            f"✅ تم تعيين الجروب.\nعد إلى المحادثة الخاصة مع البوت لاختيار وقت الإرسال."
        )
        try:
            await context.bot.send_message(
                chat_id=private_chat_id,
                text=(
                    f"✅ *تم تعيين الجروب:* `{chat_id}`\n\n"
                    "أرسل أي رسالة هنا للمتابعة في اختيار وقت الإرسال."
                ),
                parse_mode="Markdown",
                reply_markup=ReplyKeyboardRemove(),
            )
        except Exception:
            pass


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║  Entry point                                                             ║
# ╚══════════════════════════════════════════════════════════════════════════╝


def main() -> None:
    request = HTTPXRequest(connect_timeout=30, read_timeout=30, write_timeout=30)
    app = Application.builder().token(BOT_TOKEN).request(request).build()

    # ── Shared schedule-picker handlers (used from multiple parent states) ──
    PICKER_HANDLERS = [
        CallbackQueryHandler(tp_hour_up, pattern="^tp_hu$"),
        CallbackQueryHandler(tp_hour_down, pattern="^tp_hd$"),
        CallbackQueryHandler(tp_min_up, pattern="^tp_mu$"),
        CallbackQueryHandler(tp_min_down, pattern="^tp_md$"),
        CallbackQueryHandler(tp_ampm, pattern="^tp_ap$"),
        CallbackQueryHandler(tp_today, pattern="^tp_today$"),
        CallbackQueryHandler(tp_tomorrow, pattern="^tp_tomorrow$"),
        CallbackQueryHandler(tp_preset, pattern=r"^tp_p(15|30|60)$"),
        CallbackQueryHandler(tp_noop, pattern="^tp_noop$"),
        CallbackQueryHandler(tp_confirm_cb, pattern="^tp_confirm$"),
        CallbackQueryHandler(tp_cancel_cb, pattern="^tp_cancel$"),
    ]

    CONFIRM_HANDLERS = [
        CallbackQueryHandler(sched_accept_cb, pattern="^sched_accept$"),
        CallbackQueryHandler(sched_edit_cb, pattern="^sched_edit$"),
    ]

    SCHEDULE_MENU_HANDLERS = [
        CallbackQueryHandler(sched_now_cb, pattern="^sched_now$"),
        CallbackQueryHandler(sched_relative_cb, pattern="^sched_relative$"),
        CallbackQueryHandler(sched_picker_cb, pattern="^sched_picker$"),
    ]

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(new_quiz_cb, pattern="^new_quiz$"),
            CallbackQueryHandler(prev_quizzes_cb, pattern="^prev_quizzes$"),
        ],
        states={
            BUILDING_QUESTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_question_text),
                MessageHandler(filters.PHOTO, receive_question_photo),
            ],
            ADDING_OPTION: [
                CallbackQueryHandler(add_option_cb, pattern="^add_option$"),
                CallbackQueryHandler(save_question_cb, pattern="^save_question$"),
            ],
            TYPING_OPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_option),
            ],
            SELECTING_CORRECT: [
                CallbackQueryHandler(correct_option_cb, pattern=r"^correct_\d+$"),
            ],
            AFTER_QUESTION: [
                CallbackQueryHandler(add_question_cb, pattern="^add_question$"),
                CallbackQueryHandler(finish_quiz_cb, pattern="^finish_quiz$"),
            ],
            SETTINGS: [
                CallbackQueryHandler(set_schedule_cb, pattern="^set_schedule$"),
                CallbackQueryHandler(set_duration_cb, pattern="^set_duration$"),
                CallbackQueryHandler(set_lock_offset_cb, pattern="^set_lock_offset$"),
                CallbackQueryHandler(
                    set_unlock_offset_cb, pattern="^set_unlock_offset$"
                ),
                CallbackQueryHandler(set_group_cb, pattern="^set_group$"),
            ],
            SCHEDULE_MENU: SCHEDULE_MENU_HANDLERS,
            WAITING_RELATIVE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_relative),
            ],
            SCHEDULE_PICKER: PICKER_HANDLERS,
            SCHEDULE_CONFIRM: CONFIRM_HANDLERS,
            WAITING_DURATION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_duration),
            ],
            WAITING_GROUP: [
                MessageHandler(filters.StatusUpdate.CHAT_SHARED, receive_group),
                MessageHandler(filters.FORWARDED, receive_group),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_group),
            ],
            PREV_QUIZZES: [
                CallbackQueryHandler(quiz_detail_cb, pattern=r"^quiz_.+$"),
                CallbackQueryHandler(new_quiz_cb, pattern="^new_quiz$"),
                CallbackQueryHandler(start, pattern="^back_start$"),
            ],
            QUIZ_DETAIL: [
                CallbackQueryHandler(paginate_lb_cb, pattern=r"^lb_.+$"),
                CallbackQueryHandler(resend_prompt_cb, pattern=r"^resend_.+$"),
                CallbackQueryHandler(edit_sched_cb, pattern=r"^edit_sched_.+$"),
                CallbackQueryHandler(edit_dur_cb, pattern=r"^edit_dur_.+$"),
                CallbackQueryHandler(prev_quizzes_cb, pattern="^prev_quizzes$"),
            ],
            RESEND_GROUP: [
                MessageHandler(filters.StatusUpdate.CHAT_SHARED, resend_group),
                MessageHandler(filters.FORWARDED, resend_group),
                MessageHandler(filters.TEXT & ~filters.COMMAND, resend_group),
            ],
            # After resend_group → SCHEDULE_MENU → SCHEDULE_PICKER/CONFIRM → RESEND_DURATION
            RESEND_DURATION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, resend_duration),
            ],
            # Edit pending quiz duration
            EDIT_QUIZ_DURATION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_duration),
            ],
            WAITING_LOCK_OFFSET: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_lock_offset),
            ],
            WAITING_UNLOCK_OFFSET: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_unlock_offset),
            ],
        },
        fallbacks=[
            CommandHandler("start", start),
            CommandHandler("cancel", cancel),
            CallbackQueryHandler(start, pattern="^main_menu$"),
            MessageHandler(filters.Text([_NAV_BACK, _NAV_HOME]), _nav_to_main_menu),
        ],
        per_user=True,
        per_chat=True,
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    # /id and /set_group — handled globally so they work inside groups
    app.add_handler(CommandHandler(["id", "set_group"], group_id_command))
    app.add_handler(CommandHandler("restart", restart_cmd))
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_error_handler(error_handler)

    print("البوت يعمل بنجاح...")
    app.run_polling()


if __name__ == "__main__":
    main()
