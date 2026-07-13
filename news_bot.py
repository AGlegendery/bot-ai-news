import os
import sys
import json
import time
import re
import asyncio
from datetime import datetime, timezone
from typing import Dict, Optional

import feedparser
import cloudscraper
from bs4 import BeautifulSoup
from tavily import TavilyClient
from openai import OpenAI
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from telegram.constants import ParseMode

# ============================================
# Configuration
# ============================================
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")

if not all([OPENAI_API_KEY, TELEGRAM_BOT_TOKEN]):
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r") as f:
            cfg = json.load(f)
        OPENAI_API_KEY = cfg.get("openai_api_key", OPENAI_API_KEY)
        OPENAI_BASE_URL = cfg.get("openai_base_url", OPENAI_BASE_URL)
        OPENAI_MODEL = cfg.get("openai_model", OPENAI_MODEL)
        TELEGRAM_BOT_TOKEN = cfg.get("telegram_bot_token", TELEGRAM_BOT_TOKEN)
        TAVILY_API_KEY = cfg.get("tavily_api_key", TAVILY_API_KEY)

if not all([OPENAI_API_KEY, TELEGRAM_BOT_TOKEN]):
    print("ERROR: Missing OPENAI_API_KEY and/or TELEGRAM_BOT_TOKEN in config.json")
    sys.exit(1)

client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)

tavily_client = TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None

# ============================================
# RSS Feeds - Iran & Middle East War News
# ============================================
WAR_FEEDS = [
    "https://feeds.bbci.co.uk/news/world/middle_east/rss.xml",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://www.theguardian.com/world/middleeast/rss",
    "https://apnews.com/rss/world",
    "https://www.iranintl.com/en/rss",
    "https://www.timesofisrael.com/feed/",
    "https://www.haaretz.com/rss",
]

# ============================================
# Cache System (1 hour TTL)
# ============================================
cache: Dict[str, Dict] = {}
CACHE_TTL = 3600

def get_cache(key: str) -> Optional[str]:
    entry = cache.get(key)
    if entry and (time.time() - entry["ts"]) < CACHE_TTL:
        return entry["data"]
    return None

def set_cache(key: str, data: str):
    cache[key] = {"ts": time.time(), "data": data}

# ============================================
# Active Operations (for /stop)
# ============================================
active_operations: Dict[int, bool] = {}

# ============================================
# Helpers
# ============================================

def fetch_rss(feeds: list, max_per: int = 5) -> list:
    items = []
    seen = set()
    for url in feeds:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:max_per]:
                key = entry.title.strip().lower()[:60]
                if key in seen:
                    continue
                seen.add(key)
                summary = ""
                if hasattr(entry, 'summary'):
                    summary = entry.summary[:350]
                elif hasattr(entry, 'description'):
                    summary = entry.description[:350]
                items.append({
                    "title": entry.title.strip(),
                    "summary": summary,
                    "source": feed.feed.get("title", url),
                })
        except Exception as e:
            print(f"  [WARN] RSS fail {url}: {e}")
    return items

def ask_ai(system: str, user: str) -> str:
    try:
        resp = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.3,
        )
        return resp.choices[0].message.content
    except Exception as e:
        return f"⚠️ خطا در ارتباط با هوش مصنوعی: {e}"

def split_long(text: str, limit: int = 4096) -> list:
    chunks = []
    while len(text) > limit:
        cut = text[:limit].rfind('\n\n')
        if cut == -1:
            cut = text.rfind('\n', 0, limit)
        if cut == -1:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks

def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)

def now_hm() -> str:
    return datetime.now().strftime("%H:%M")

def bar(percent: int) -> str:
    filled = percent // 10
    empty = 10 - filled
    p = str(percent).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"{'▓' * filled}{'░' * empty}  {p}٪"

async def reply(update: Update, text: str):
    for chunk in split_long(text):
        try:
            await update.message.reply_text(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except Exception:
            await update.message.reply_text(chunk, disable_web_page_preview=True)

async def progress_msg(context, chat_id, text):
    return await context.bot.send_message(chat_id=chat_id, text=text)

async def update_progress(context, chat_id, msg_id, text):
    try:
        await context.bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id)
    except Exception:
        pass

# ============================================
# Feature: /Warnew
# ============================================

def fetch_war_news() -> str:
    cached = get_cache("warnews")
    if cached:
        return cached
    news = fetch_rss(WAR_FEEDS)
    if not news:
        return "⚠️ در حال حاضر خبر جدیدی یافت نشد."

    items_text = ""
    for i, n in enumerate(news, 1):
        items_text += f"""
--- Item {i} ---
Title: {n['title']}
Source: {n['source']}
Summary: {n['summary']}
"""
    system_prompt = (
        "You are Caren, a news radar for Iran and Middle East. "
        "You speak Persian. You summarize war/conflict news about Iran, Israel, and the US."
    )
    user_prompt = f"""Take these news items and create a Persian digest.

RULES:
1. Pick the TOP 10 most relevant items.
2. Translate to fluent Persian.
3. Do NOT use any HTML tags. Use emoji and line structure for formatting.
4. Each item gets a 1-2 sentence Persian summary.
5. Mention the source in parentheses.
6. Use Persian numerals (۱. ۲. ۳. …).
7. Start with: 🔥 آخرین اخبار جنگ و تنش‌های خاورمیانه
8. End with: 🤖 Caren | رادار خبر

Format each item like:
۱. عنوان خبر
   خلاصه خبر...
   📌 منبع: نام منبع

News:
{items_text}"""
    result = ask_ai(system_prompt, user_prompt)
    result = strip_html(result)
    set_cache("warnews", result)
    return result

# ============================================
# Feature: /Currencystate
# ============================================

def parse_currency_api() -> Optional[dict]:
    """Try JSON APIs for Iranian currency rates (more reliable than HTML scraping)."""
    # Source 1: exchangerate-api free endpoint
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get("https://open.er-api.com/v6/latest/USD", timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            rates = data.get("rates", {})
            if rates and "IRR" in rates:
                irr = rates["IRR"]
                prices = {
                    "USD_IRR": str(int(irr)),
                    "EUR_IRR": str(int(irr / rates.get("EUR", 1))),
                    "GBP_IRR": str(int(irr / rates.get("GBP", 1))),
                    "TRY_IRR": str(int(irr / rates.get("TRY", 1))),
                    "AED_IRR": str(int(irr / rates.get("AED", 1))),
                }
                if prices:
                    return prices
    except Exception as e:
        print(f"  [WARN] er-api failed: {e}")

    # Source 2: Bonbast HTML scrape
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get("https://bonbast.com", timeout=20)
        soup = BeautifulSoup(resp.text, "lxml")
        table = soup.find("table", {"class": "table"})
        if table:
            prices = {}
            for row in table.find_all("tr"):
                cols = row.find_all("td")
                if len(cols) >= 3:
                    name = cols[0].get_text(strip=True).upper()
                    price = cols[1].get_text(strip=True).replace(",", "").replace("\u200c", "")
                    if name and price:
                        prices[name] = price
            if prices:
                return prices
    except Exception as e:
        print(f"  [WARN] bonbast HTML failed: {e}")

    # Source 3: tgju.org HTML scrape
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get("https://www.tgju.org/", timeout=20)
        soup = BeautifulSoup(resp.text, "lxml")
        prices = {}
        currency_rows = soup.select("table.table tbody tr")
        for row in currency_rows:
            cols = row.find_all("td")
            if len(cols) >= 2:
                name = cols[0].get_text(strip=True)
                val = cols[1].get_text(strip=True).replace(",", "")
                if name and val:
                    prices[name] = val
        if prices:
            return prices
    except Exception as e:
        print(f"  [WARN] tgju HTML failed: {e}")

    return None

def parse_bonbast() -> Optional[dict]:
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get("https://bonbast.com", timeout=20)
        soup = BeautifulSoup(resp.text, "lxml")

        table = soup.find("table", {"class": "table"})
        if not table:
            return None

        prices = {}
        for row in table.find_all("tr"):
            cols = row.find_all("td")
            if len(cols) >= 3:
                name = cols[0].get_text(strip=True).upper()
                price = cols[1].get_text(strip=True).replace(",", "").replace("\u200c", "")
                prices[name] = price
        return prices if prices else None
    except Exception as e:
        print(f"  [WARN] bonbast parse failed: {e}")
    return None

def parse_tgju() -> Optional[dict]:
    try:
        scraper = cloudscraper.create_scraper()
        resp = scraper.get("https://www.tgju.org/", timeout=20)
        soup = BeautifulSoup(resp.text, "lxml")

        prices = {}
        currency_rows = soup.select("table.table tbody tr")
        for row in currency_rows:
            cols = row.find_all("td")
            if len(cols) >= 2:
                name = cols[0].get_text(strip=True)
                val = cols[1].get_text(strip=True).replace(",", "")
                prices[name] = val
        return prices if prices else None
    except Exception as e:
        print(f"  [WARN] tgju parse failed: {e}")
    return None

def fetch_currency() -> str:
    cached = get_cache("currencystate")
    if cached:
        return cached

    # Merge data from ALL sources
    all_prices: Dict[str, str] = {}

    # Source 1: JSON API (currency rates)
    api_prices = parse_currency_api()
    if api_prices:
        all_prices.update(api_prices)

    # Source 2 & 3 are already inside parse_currency_api()

    header = "═══════════════════════════\n💰  قیمت‌های امروز بازار ایران\n═══════════════════════════\n"
    footer = f"\n───────────────────────────\n🕐 بروزرسانی: {now_hm()}\n🤖 Caren | رادار خبر"

    # Essential items that MUST always appear
    essential = [
        ("💵", "دلار آمریکا", ["USD", "USD_IRR", "دلار"]),
        ("💶", "یورو", ["EUR", "EUR_IRR", "یورو"]),
        ("💷", "پوند انگلیس", ["GBP", "GBP_IRR", "پوند"]),
        ("🥇", "طلای ۱۸ عیار", ["GOLD", "GOLD_18", "طلای ۱۸", "طلا"]),
        ("🥈", "نقره", ["SILVER", "نقره"]),
        ("🪙", "سکه امامی", ["COIN", "COIN_EMAMI", "سکه"]),
        ("🪙", "لیر ترکیه", ["TRY", "TRY_IRR", "لیر"]),
        ("🇦🇪", "درهم امارات", ["AED", "AED_IRR", "درهم"]),
    ]

    lines = [header]
    used_keys = set()

    for emoji, label, keys in essential:
        found = False
        for search_key in keys:
            for pk, pv in all_prices.items():
                if search_key in pk.upper() and pk not in used_keys:
                    lines.append(f"{emoji}  {label}: {pv} تومان")
                    used_keys.add(pk)
                    found = True
                    break
            if found:
                break
        if not found:
            lines.append(f"{emoji}  {label}: ⚠️ ناموجود")

    # Show any extra prices not matched above
    for pk, pv in all_prices.items():
        if pk not in used_keys:
            lines.append(f"•  {pk}: {pv} تومان")

    lines.append(footer)
    result = "\n".join(lines)

    set_cache("currencystate", result)
    return result

# ============================================
# Feature: /research
# ============================================

def research_topic(topic: str) -> str:
    if not tavily_client:
        return "⚠️ API تحقیقات (Tavily) پیکربندی نشده است."
    try:
        search = tavily_client.search(query=topic, search_depth="advanced", max_results=6)
        results = search.get("results", [])
        if not results:
            return f"⚠️ مطلبی در مورد «{topic}» یافت نشد."

        items_text = ""
        for i, r in enumerate(results, 1):
            items_text += f"""
--- Result {i} ---
Title: {r.get('title','')}
Content: {r.get('content','')[:500]}
URL: {r.get('url','')}
"""
        system_prompt = (
            "You are Caren, a news radar for Iran and Middle East. "
            "You speak Persian and summarize news in Persian."
        )
        user_prompt = f"""Summarize these search results about "{topic}" in Persian.

RULES:
1. Write a comprehensive Persian summary.
2. Do NOT use any HTML tags. Use emoji and line structure for formatting.
3. Include key points (Persian numerals ۱. ۲. ۳. …).
4. List source URLs at the end under "🔗 منابع".
5. Start with: 🔍 نتایج تحقیق: {topic}
6. End with: 🤖 Caren | رادار خبر

Results:
{items_text}"""
        result = ask_ai(system_prompt, user_prompt)
        return strip_html(result)
    except Exception as e:
        return f"⚠️ خطا در تحقیق: {e}"

# ============================================
# Bot Handlers
# ============================================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "<b>سلام! من کارِن هستم 🤖</b>\n\n"
        "رادار خبری خاورمیانه و ایران\n\n"
        "دستورات:\n"
        "• /Warnew - آخرین اخبار جنگ و تنش‌ها\n"
        "• /Currencystate - قیمت‌های روز ارز و طلا\n"
        "• /research - جستجوی موضوع دلخواه\n"
        "• /stop - لغو عملیات جاری\n\n"
        "<i>— Caren | رادار خبر</i>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

async def cmd_warnew(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    active_operations[chat_id] = True
    msg = await progress_msg(context, chat_id,
        f"📡 دریافت اخبار از منابع...\n{bar(10)}\n\n⏳ ممکنه کمی طول بکشه ...")

    result = await asyncio.to_thread(fetch_war_news)

    if not active_operations.get(chat_id, True):
        await update_progress(context, chat_id, msg.message_id, "🛑 عملیات لغو شد.")
        active_operations.pop(chat_id, None)
        return

    await update_progress(context, chat_id, msg.message_id,
        f"📰 پردازش خبرهای دریافتی...\n{bar(40)}\n\n⏳ ممکنه کمی طول بکشه ...")
    await asyncio.sleep(0.3)

    if not active_operations.get(chat_id, True):
        await update_progress(context, chat_id, msg.message_id, "🛑 عملیات لغو شد.")
        active_operations.pop(chat_id, None)
        return

    await update_progress(context, chat_id, msg.message_id,
        f"🤖 تحلیل و خلاصه‌سازی...\n{bar(70)}\n\n⏳ ممکنه کمی طول بکشه ...")
    await asyncio.sleep(0.3)

    await update_progress(context, chat_id, msg.message_id,
        f"✅ خلاصه آماده ارسال است!\n{bar(100)}")
    await asyncio.sleep(0.2)
    active_operations.pop(chat_id, None)
    await reply(update, result)

async def cmd_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    active_operations[chat_id] = True
    msg = await progress_msg(context, chat_id,
        f"📡 دریافت قیمت‌ها از بازار...\n{bar(20)}\n\n⏳ ممکنه کمی طول بکشه ...")

    result = await asyncio.to_thread(fetch_currency)

    if not active_operations.get(chat_id, True):
        await update_progress(context, chat_id, msg.message_id, "🛑 عملیات لغو شد.")
        active_operations.pop(chat_id, None)
        return

    await update_progress(context, chat_id, msg.message_id,
        f"📊 پردازش و دسته‌بندی قیمت‌ها...\n{bar(60)}\n\n⏳ ممکنه کمی طول بکشه ...")
    await asyncio.sleep(0.3)

    await update_progress(context, chat_id, msg.message_id,
        f"✅ قیمت‌ها آماده ارسال است!\n{bar(100)}")
    await asyncio.sleep(0.2)
    active_operations.pop(chat_id, None)
    await reply(update, result)

async def cmd_research(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_research"] = True
    await update.message.reply_text(
        "🔍 لطفاً موضوع مورد نظر خود را ارسال کنید:\n\n"
        "مثال: آخرین تحولات برجام، روابط ایران و عربستان، تحریم‌های جدید آمریکا"
    )

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting_research"):
        return
    context.user_data.pop("awaiting_research", None)
    topic = update.message.text.strip()
    chat_id = update.effective_chat.id
    active_operations[chat_id] = True
    msg = await progress_msg(context, chat_id,
        f"🔍 جستجوی «{topic}»...\n{bar(20)}\n\n⏳ ممکنه کمی طول بکشه ...")

    result = await asyncio.to_thread(research_topic, topic)

    if not active_operations.get(chat_id, True):
        await update_progress(context, chat_id, msg.message_id, "🛑 عملیات لغو شد.")
        active_operations.pop(chat_id, None)
        return

    await update_progress(context, chat_id, msg.message_id,
        f"📚 بررسی منابع یافت شده...\n{bar(50)}\n\n⏳ ممکنه کمی طول بکشه ...")
    await asyncio.sleep(0.3)

    if not active_operations.get(chat_id, True):
        await update_progress(context, chat_id, msg.message_id, "🛑 عملیات لغو شد.")
        active_operations.pop(chat_id, None)
        return

    await update_progress(context, chat_id, msg.message_id,
        f"🤖 تحلیل و خلاصه‌سازی...\n{bar(80)}\n\n⏳ ممکنه کمی طول بکشه ...")
    await asyncio.sleep(0.3)

    await update_progress(context, chat_id, msg.message_id,
        f"✅ نتایج آماده ارسال است!\n{bar(100)}")
    await asyncio.sleep(0.2)
    active_operations.pop(chat_id, None)
    await reply(update, result)

async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id in active_operations:
        active_operations[chat_id] = False
        await update.message.reply_text("🛑 عملیات لغو شد.")
    else:
        await update.message.reply_text("⚠️ عملیات فعالی برای لغو وجود ندارد.")

async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚠️ دستور نامعتبر.\n"
        "از /start برای مشاهده دستورات استفاده کنید."
    )

# ============================================
# Main
# ============================================

def main():
    print("=" * 50)
    print("  Caren News Radar Bot")
    print(f"  Model: {OPENAI_MODEL}")
    print(f"  Base URL: {OPENAI_BASE_URL}")
    print("=" * 50)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("Warnew", cmd_warnew))
    app.add_handler(CommandHandler("Currencystate", cmd_currency))
    app.add_handler(CommandHandler(["research", "Research", "r"], cmd_research))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))

    print("Bot is polling... Press Ctrl+C to stop.")
    app.run_polling()

if __name__ == "__main__":
    main()
