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

async def reply(update: Update, text: str):
    for chunk in split_long(text):
        try:
            await update.message.reply_text(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except Exception:
            await update.message.reply_text(chunk, disable_web_page_preview=True)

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
3. Use ONLY these HTML tags: <b>bold</b> for headlines, <i>italic</i> for emphasis.
4. Each item gets a 1-2 sentence Persian summary.
5. Mention the source in parentheses.
6. Use Persian numerals (۱. ۲. ۳. …).
7. Start: <b>🔥 آخرین اخبار جنگ و تنش‌های خاورمیانه</b>
8. End: <i>— Caren | رادار خبر</i>

News:
{items_text}"""
    result = ask_ai(system_prompt, user_prompt)
    set_cache("warnews", result)
    return result

# ============================================
# Feature: /Currencystate
# ============================================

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

    prices = parse_bonbast() or parse_tgju()
    if prices:
        label_map = {
            "USD": "دلار آمریکا",
            "EUR": "یورو",
            "GBP": "پوند انگلیس",
            "TRY": "لیر ترکیه",
            "AED": "درهم امارات",
            "GOLD": "طلای ۱۸ عیار",
            "GOLD_18": "طلای ۱۸ عیار",
            "GOLD_24": "طلای ۲۴ عیار",
            "GOLD24": "طلای ۲۴ عیار",
            "SILVER": "نقره",
            "COIN": "سکه امامی",
            "COIN_EMAMI": "سکه امامی",
        }
        lines = ["<b>💰 قیمت‌های امروز بازار ایران</b>\n"]
        for key, label in label_map.items():
            for pk, pv in prices.items():
                if key in pk.upper():
                    lines.append(f"• {label}: <b>{pv}</b> تومان")
                    break
        if len(lines) == 1:
            for pk, pv in list(prices.items())[:8]:
                lines.append(f"• {pk}: <b>{pv}</b> تومان")
        lines.append("\n<i>— Caren | رادار خبر</i>")
        result = "\n".join(lines)
    else:
        result = (
            "<b>💰 قیمت‌های امروز بازار ایران</b>\n\n"
            "⚠️ امکان دریافت قیمت‌ها موقتاً وجود ندارد.\n"
            "لطفاً بعداً تلاش کنید یا به سایت‌های زیر مراجعه نمایید:\n"
            "• bonbast.com\n• tgju.org\n\n"
            "<i>— Caren | رادار خبر</i>"
        )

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
2. Use ONLY <b>bold</b> and <i>italic</i> HTML tags.
3. Include key points (Persian numerals ۱. ۲. ۳. …).
4. List source URLs at the end under "منابع".
5. Start: <b>🔍 نتایج تحقیق: {topic}</b>
6. End: <i>— Caren | رادار خبر</i>

Results:
{items_text}"""
        return ask_ai(system_prompt, user_prompt)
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
        "• /research - جستجوی موضوع دلخواه\n\n"
        "<i>— Caren | رادار خبر</i>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)

async def cmd_warnew(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔄 در حال دریافت آخرین اخبار جنگ و تنش‌ها...")
    result = await asyncio.to_thread(fetch_war_news)
    await reply(update, result)

async def cmd_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔄 در حال دریافت قیمت‌های روز...")
    result = await asyncio.to_thread(fetch_currency)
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
    await update.message.reply_text(f"🔄 در حال تحقیق درباره «{topic}»...")
    result = await asyncio.to_thread(research_topic, topic)
    await reply(update, result)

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
    app.add_handler(CommandHandler("Warnew", cmd_warnew))
    app.add_handler(CommandHandler("Currencystate", cmd_currency))
    app.add_handler(CommandHandler(["research", "Research", "r"], cmd_research))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))

    print("Bot is polling... Press Ctrl+C to stop.")
    app.run_polling()

if __name__ == "__main__":
    main()
