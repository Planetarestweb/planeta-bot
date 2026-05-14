"""
Planeta Kassa Telegram Bot — версия БЕЗ Anthropic API
Парсит сообщения админа через регулярные выражения.
"""

import os
import re
import json
import logging
from datetime import date

import requests
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    filters, ContextTypes
)

# ─── Config from env ───
BOT_TOKEN     = os.environ["BOT_TOKEN"]
SUPABASE_URL  = os.environ["SUPABASE_URL"]
SUPABASE_KEY  = os.environ["SUPABASE_KEY"]
ALLOWED_USERS = [int(x.strip()) for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("planeta-bot")

# ─── Supabase helpers ───
def supa_get(path: str):
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/{path}",
        headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()

def supa_upsert_shift(shift_date: str, data: dict):
    """Сохраняет смену в Supabase. Мёрджит с существующими данными."""
    existing = supa_get(f"shifts?shift_date=eq.{shift_date}&select=data")
    merged = data
    if existing:
        old_data = existing[0].get("data") or {}
        merged = {**old_data, **data}

    payload = {"shift_date": shift_date, "data": merged}
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/shifts",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
        json=payload,
        timeout=10,
    )
    r.raise_for_status()
    return merged

# ─── Регулярный парсер ───
# Ключевые слова → поля в Supabase
KEYWORD_MAP = {
    # Расходы наличкой по отделам
    r"\b(кухн[яеи])\b":            "expK",
    r"\b(бар|бару)\b":             "expB",
    r"\b(зал|залу)\b":             "expH",
    r"\b(тар[аыеу]|упаковк)":      "expT",

    # Прочее
    r"\b(зарплат|зп|з/п)":         "salary",
    r"\b(инкасс|руслан)":          "inkass",
    r"\b(расч[её]тн|р[\s/.]?с|безнал|счет)": "bankExp",

    # Выручка
    r"ресторан[\s_]*(нал|нальн)":  "restCash",
    r"ресторан[\s_]*(карт|безнал)": "restCard",
    r"клуб[\s_]*(нал|нальн)":      "clubCash",
    r"клуб[\s_]*(карт|безнал)":    "clubCard",
    r"\b(яндекс|yandex)":          "yandex",
}

# Регексп для числа (поддерживает пробелы и точки между цифрами)
NUM_RE = r"(\d[\d\s.,]*)"

def parse_number(s: str) -> int:
    """Извлечь целое число из строки '12 500' или '12.500,00'."""
    cleaned = re.sub(r"[^\d]", "", s.split(",")[0])
    return int(cleaned) if cleaned else 0

def parse_message(text: str) -> dict:
    """
    Разбирает текст построчно. Каждая строка проверяется на ключевое слово + число.
    Если в строке есть граммы — считается списанием.
    """
    result = {}
    writeoff_lines = []
    notes_lines = []

    for line in text.split("\n"):
        line_clean = line.strip()
        if not line_clean:
            continue

        lower = line_clean.lower()

        # Списания (продукты в граммах)
        if re.search(r"\d+\s*(грамм|г\.|\bг\b|кг)", lower):
            writeoff_lines.append(line_clean)
            continue

        # Ищем ключевое слово + число
        matched = False
        for pattern, field in KEYWORD_MAP.items():
            if re.search(pattern, lower):
                num_match = re.search(NUM_RE, line_clean)
                if num_match:
                    val = parse_number(num_match.group(1))
                    if val > 0:
                        result[field] = val
                        matched = True
                        break

        # Если не распознали но есть смысл — в заметки
        if not matched and len(line_clean) > 3 and not line_clean.endswith(":"):
            # игнорируем строки-заголовки типа "Расходы:" "Выручка:"
            if not re.match(r"^[а-яa-z\s]+:\s*$", lower):
                notes_lines.append(line_clean)

    if writeoff_lines:
        result["writeoffText"] = "\n".join(writeoff_lines)
    if notes_lines and not result:
        # Если вообще ничего не распознано — может это полностью заметка
        result["notes"] = "\n".join(notes_lines)

    return result

# ─── Date detection ───
DATE_PATTERNS = [
    (r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b", "DMY"),
    (r"\b(\d{4})-(\d{2})-(\d{2})\b", "YMD"),
]

def detect_date(text: str) -> str:
    for pattern, fmt in DATE_PATTERNS:
        m = re.search(pattern, text)
        if m:
            if fmt == "DMY":
                d, mn, y = m.groups()
                y = ("20" + y) if len(y) == 2 else y
                return f"{int(y):04d}-{int(mn):02d}-{int(d):02d}"
            elif fmt == "YMD":
                y, mn, d = m.groups()
                return f"{y}-{mn}-{d}"
    return date.today().isoformat()

# ─── Formatting ───
def fmt(n) -> str:
    try:
        return f"{int(round(float(n))):,}".replace(",", " ") + " ₽"
    except (TypeError, ValueError):
        return str(n)

FIELD_NAMES = {
    "expK": "🍳 Кухня",
    "expB": "🍹 Бар",
    "expH": "🪑 Зал",
    "expT": "📦 Тара",
    "salary": "👥 Зарплата",
    "inkass": "💼 Инкассация",
    "bankExp": "🏦 Расч. счёт",
    "restCash": "🍽️ Ресторан наличка",
    "restCard": "🍽️ Ресторан карта",
    "clubCash": "🎠 Клуб наличка",
    "clubCard": "🎠 Клуб карта",
    "yandex": "🟡 Яндекс Еда",
}

def summary_text(data: dict, shift_date: str) -> str:
    lines = [f"📋 *Смена за {shift_date}*\n"]
    for k, label in FIELD_NAMES.items():
        if k in data and data[k]:
            lines.append(f"{label}: *{fmt(data[k])}*")
    if data.get("writeoffText"):
        lines.append(f"\n🗑️ *Списания:*\n{data['writeoffText'][:300]}")
    if data.get("notes"):
        lines.append(f"\n📝 _{data['notes'][:200]}_")
    return "\n".join(lines)

# ─── Bot handlers ───
def check_access(user_id: int) -> bool:
    if not ALLOWED_USERS:
        return True
    return user_id in ALLOWED_USERS

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not check_access(user.id):
        await update.message.reply_text(
            f"⛔ Доступ закрыт.\nТвой ID: `{user.id}`\nОтправь его владельцу.",
            parse_mode="Markdown",
        )
        return
    await update.message.reply_text(
        f"👋 Привет, {user.first_name}!\n\n"
        "Я бот *Планета Касса*.\n"
        "Пиши мне что было за смену — я запишу.\n\n"
        "*Пример:*\n"
        "```\n"
        "Кухня 3500\n"
        "Бар 1200\n"
        "Зал 800\n"
        "Зарплата 8000\n"
        "Инкассация 50000\n"
        "```\n\n"
        "*Команды:*\n"
        "/смена — показать текущую смену\n"
        "/итог — баланс налички\n"
        "/help — справка",
        parse_mode="Markdown",
    )

async def cmd_smena(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not check_access(update.effective_user.id): return
    today = date.today().isoformat()
    rows = supa_get(f"shifts?shift_date=eq.{today}&select=*")
    if not rows:
        await update.message.reply_text(f"📋 Смена за {today} пустая.")
        return
    await update.message.reply_text(summary_text(rows[0]["data"], today), parse_mode="Markdown")

async def cmd_itog(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not check_access(update.effective_user.id): return
    today = date.today().isoformat()
    rows = supa_get(f"shifts?shift_date=eq.{today}&select=data")
    if not rows:
        await update.message.reply_text("Нет данных за сегодня.")
        return
    d = rows[0]["data"]
    cash_in = float(d.get("restCash", 0)) + float(d.get("clubCash", 0))
    cash_out = sum(float(d.get(k, 0)) for k in ["expK", "expB", "expH", "expT", "salary", "inkass"])
    balance = cash_in - cash_out
    await update.message.reply_text(
        f"💵 *Наличка за {today}*\n\n"
        f"Пришло: *{fmt(cash_in)}*\n"
        f"Расходы: −{fmt(cash_out)}\n"
        f"────────\n"
        f"*В кассе: {fmt(balance)}*",
        parse_mode="Markdown",
    )

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 *Как пользоваться*\n\n"
        "Пиши построчно: *ключевое слово + сумма*\n\n"
        "Я понимаю:\n"
        "• `Кухня`, `Бар`, `Зал`, `Тара` — расходы\n"
        "• `Зарплата`, `Инкассация`\n"
        "• `Расчётный счёт`, `Безнал`\n"
        "• `Ресторан наличка`, `Ресторан карта`\n"
        "• `Клуб наличка`, `Клуб карта`\n"
        "• `Яндекс Еда`\n\n"
        "Если упоминаешь *граммы* — это списания.\n\n"
        "Дата по умолчанию — сегодня. Можно указать в тексте: `за 13.05.2026`\n\n"
        "*Команды:*\n"
        "/смена — текущая смена\n"
        "/итог — баланс налички\n"
        "/myid — узнать свой ID",
        parse_mode="Markdown",
    )

async def cmd_myid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Твой Telegram ID: `{update.effective_user.id}`",
        parse_mode="Markdown",
    )

async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not check_access(user.id):
        await update.message.reply_text(f"⛔ Доступ закрыт. Твой ID: `{user.id}`", parse_mode="Markdown")
        return

    text = update.message.text.strip()
    if not text:
        return

    parsed = parse_message(text)

    if not parsed:
        await update.message.reply_text(
            "🤔 Не понял что записать.\n\n"
            "Пиши в формате: `Кухня 3500`\n"
            "Подсказка: /help",
            parse_mode="Markdown",
        )
        return

    shift_date = detect_date(text)

    try:
        supa_upsert_shift(shift_date, parsed)
    except Exception as e:
        log.exception("Supabase error")
        await update.message.reply_text(f"❌ Ошибка БД: {e}")
        return

    # Reply with confirmation
    parsed_lines = []
    for k, v in parsed.items():
        if k in FIELD_NAMES:
            parsed_lines.append(f"✅ {FIELD_NAMES[k]}: *{fmt(v)}*")
        elif k == "writeoffText":
            parsed_lines.append(f"✅ Списания записаны")
        elif k == "notes":
            parsed_lines.append(f"📝 Комментарий записан")

    reply = (
        f"📅 *{shift_date}*\n\n"
        + "\n".join(parsed_lines)
        + f"\n\n_Откроется в кассе автоматически._"
    )
    await update.message.reply_text(reply, parse_mode="Markdown")


def main():
    log.info("Starting Planeta Kassa bot...")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("смена", cmd_smena))
    app.add_handler(CommandHandler("smena", cmd_smena))
    app.add_handler(CommandHandler("итог", cmd_itog))
    app.add_handler(CommandHandler("itog", cmd_itog))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Bot is polling…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
