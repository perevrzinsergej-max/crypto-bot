#!/usr/bin/env python3
"""
Крипто-новостной бот для Telegram-канала.

Режимы:
  python bot.py news     — собрать свежие новости и опубликовать пост (раз в 30 минут)
  python bot.py digest   — опубликовать итоги дня (в 21:00)
  python bot.py run      — работать постоянно: новости каждые 30 мин + итоги в 21:00
  python bot.py preview  — собрать новости и напечатать пост в консоль, ничего не отправляя
"""
from __future__ import annotations

import calendar
import difflib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

# ───────────────────────────── Настройки ─────────────────────────────

def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


BASE_DIR = Path(__file__).resolve().parent
_load_dotenv(BASE_DIR / ".env")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHANNEL_ID = os.environ.get("TELEGRAM_CHANNEL_ID", "")  # @mychannel или -100...
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Moscow"))
DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "21"))
NEWS_INTERVAL_MIN = int(os.environ.get("NEWS_INTERVAL_MIN", "30"))
MAX_NEWS_PER_POST = int(os.environ.get("MAX_NEWS_PER_POST", "6"))
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "3"))
STATE_FILE = Path(os.environ.get("STATE_FILE", BASE_DIR / "data" / "state.json"))

FEEDS: dict[str, str] = {
    # англоязычные
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "The Block": "https://www.theblock.co/rss.xml",
    "Bitcoin Magazine": "https://bitcoinmagazine.com/.rss/full/",
    "CryptoSlate": "https://cryptoslate.com/feed/",
    "NewsBTC": "https://www.newsbtc.com/feed/",
    "CryptoPotato": "https://cryptopotato.com/feed/",
    # русскоязычные
    "ForkLog": "https://forklog.com/feed",
    "Bits.media": "https://bits.media/rss2/",
    "РБК Крипто": "https://www.rbc.ru/crypto/rss/latest",
    "Cointelegraph RU": "https://ru.cointelegraph.com/rss",
    "Incrypted": "https://incrypted.com/feed/",
}

PRICE_COINS = {"bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "ripple": "XRP", "binancecoin": "BNB"}

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; CryptoNewsBot/1.0)"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cryptobot")

# ───────────────────────────── Состояние ─────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state.json повреждён, начинаю с чистого")
    return {"posted": {}, "day_items": [], "day": "", "last_digest": "", "posted_titles": []}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def prune_state(state: dict) -> None:
    cutoff = time.time() - 4 * 86400
    state["posted"] = {k: v for k, v in state["posted"].items() if v > cutoff}
    state["posted_titles"] = state.get("posted_titles", [])[-400:]
    today = datetime.now(TZ).date().isoformat()
    if state.get("day") != today:
        # новый день — копилку для итогов начинаем заново
        state["day"] = today
        state["day_items"] = []

# ───────────────────────────── Сбор новостей ─────────────────────────────

def _clean(text: str, limit: int = 400) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _norm_title(t: str) -> str:
    return re.sub(r"[^\w ]+", "", t.lower()).strip()


def _entry_time(e) -> float | None:
    for key in ("published_parsed", "updated_parsed"):
        st = e.get(key)
        if st:
            return calendar.timegm(st)  # feedparser отдаёт время в UTC
    return None


def fetch_feed(name: str, url: str) -> list[dict]:
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        parsed = feedparser.parse(r.content)
    except Exception as ex:  # одна лента не должна ронять весь сбор
        log.warning("Лента %s недоступна: %s", name, ex)
        return []
    items = []
    for e in parsed.entries[:40]:
        link = e.get("link", "").split("?utm")[0]
        title = _clean(e.get("title", ""), 300)
        if not link or not title:
            continue
        items.append({
            "id": link,
            "source": name,
            "title": title,
            "summary": _clean(e.get("summary", "") or e.get("description", "")),
            "link": link,
            "ts": _entry_time(e) or time.time(),
        })
    return items


def is_duplicate(title: str, known: list[str]) -> bool:
    nt = _norm_title(title)
    return any(difflib.SequenceMatcher(None, nt, k).ratio() > 0.82 for k in known)


def collect_fresh(state: dict) -> list[dict]:
    cutoff = time.time() - LOOKBACK_HOURS * 3600
    all_items: list[dict] = []
    for name, url in FEEDS.items():
        all_items.extend(fetch_feed(name, url))
    log.info("Получено %d записей из %d лент", len(all_items), len(FEEDS))

    fresh, seen_titles = [], list(state.get("posted_titles", []))
    for it in sorted(all_items, key=lambda x: x["ts"], reverse=True):
        if it["ts"] < cutoff or it["id"] in state["posted"]:
            continue
        if is_duplicate(it["title"], seen_titles):
            continue
        seen_titles.append(_norm_title(it["title"]))
        fresh.append(it)
    log.info("Новых уникальных новостей: %d", len(fresh))
    return fresh


def fetch_prices() -> dict:
    try:
        r = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": ",".join(PRICE_COINS), "vs_currencies": "usd", "include_24hr_change": "true"},
            headers=HTTP_HEADERS, timeout=15,
        )
        r.raise_for_status()
        return r.json()
    except Exception as ex:
        log.warning("Цены недоступны: %s", ex)
        return {}


def format_prices(prices: dict) -> str:
    parts = []
    for cid, sym in PRICE_COINS.items():
        p = prices.get(cid)
        if not p:
            continue
        ch = p.get("usd_24h_change") or 0
        arrow = "🟢" if ch >= 0 else "🔴"
        usd = p["usd"]
        price = f"${usd:,.0f}" if usd >= 100 else f"${usd:,.2f}"
        parts.append(f"{arrow} <b>{sym}</b> {price} ({ch:+.1f}%)")
    return "\n".join(parts)

# ───────────────────────────── Claude ─────────────────────────────

NEWS_PROMPT = """Ты — редактор русскоязычного Telegram-канала о криптовалютах.
Ниже свежие новости из разных источников (JSON). Задача:
1. Выбери до {n} самых важных и интересных для криптоинвестора новостей. Объедини новости об одном и том же событии в одну.
   Отбрасывай рекламу, прогнозы-кликбейт, мелкие пресс-релизы.
2. Для каждой напиши: эмодзи по теме, жирный заголовок на русском, 1–2 предложения сути простым языком
   (только факты из источника, ничего не выдумывай), и ссылку на источник.
3. Формат — Telegram HTML: только теги <b>, <i>, <a href="...">. Никакого Markdown.
   Шаблон одной новости:
   🔹 <b>Заголовок</b>
   Суть в 1–2 предложениях. <a href="URL">Источник</a>
4. Новости разделяй пустой строкой. Не пиши вступлений и заключений — только список новостей.
Если ни одна новость не стоит публикации, ответь ровно словом SKIP.

Новости:
{items}"""

DIGEST_PROMPT = """Ты — редактор русскоязычного Telegram-канала о криптовалютах. Сегодня {date}.
Составь вечерний пост «Итоги дня» по всем новостям, собранным за сегодня (JSON ниже), и данным о ценах.

Структура (Telegram HTML: только <b>, <i>, <a href="...">, без Markdown):
📊 <b>Итоги дня — {date}</b>

<b>Рынок</b> — 2–3 предложения о динамике цен (данные ниже) и общем настроении.

<b>Главное за день</b> — 4–7 ключевых событий, каждое: эмодзи, <b>суть</b>, 1–2 предложения, ссылка <a href="URL">подробнее</a>.

Затем короткие тематические блоки, только если по ним есть новости: <b>Регулирование</b>, <b>Бизнес и институционалы</b>,
<b>Технологии и проекты</b>, <b>Взломы и безопасность</b> — по 1–3 пункта одной строкой.

<b>Что это значит</b> — 2–3 предложения вывода, без инвестиционных советов.

Пиши только на основе приведённых фактов, ничего не выдумывай. Объём — до 3000 символов.

Цены (USD, изменение за 24ч):
{prices}

Новости за день:
{items}"""


def ask_claude(prompt: str, effort: str, max_tokens: int = 16000) -> str | None:
    if not ANTHROPIC_API_KEY:
        return None
    import anthropic

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    try:
        resp = client.beta.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=max_tokens,
            output_config={"effort": effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # если модель откажет — запрос уйдёт на запасную модель
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.RateLimitError as ex:
        log.warning("Claude: превышен лимит запросов: %s", ex)
        return None
    except anthropic.APIStatusError as ex:
        log.warning("Claude: ошибка API %s: %s", ex.status_code, ex.message)
        return None
    except anthropic.APIConnectionError as ex:
        log.warning("Claude: нет соединения: %s", ex)
        return None
    if resp.stop_reason == "refusal":
        log.warning("Claude отказался обрабатывать запрос")
        return None
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    return text or None


def _items_json(items: list[dict], with_summary: bool = True) -> str:
    return json.dumps(
        [{"source": i["source"], "title": i["title"], "link": i["link"],
          **({"summary": i["summary"]} if with_summary else {})} for i in items],
        ensure_ascii=False,
    )

# ───────────────────────────── Оформление без ИИ ─────────────────────────────

_CYR = re.compile(r"[а-яё]", re.I)


def translate_ru(text: str) -> str:
    """Бесплатный перевод на русский через Google Translate (без ключа). При ошибке — оригинал."""
    if _CYR.search(text) or os.environ.get("TRANSLATE", "1") == "0":
        return text
    try:
        r = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "ru", "dt": "t", "q": text},
            headers=HTTP_HEADERS, timeout=10,
        )
        r.raise_for_status()
        out = "".join(part[0] for part in r.json()[0] if part and part[0]).strip()
        return out or text
    except Exception as ex:
        log.warning("Перевод не удался: %s", ex)
        return text


def plain_news_post(items: list[dict]) -> str:
    # русскоязычные новости — вперёд, их не нужно переводить
    items = sorted(items, key=lambda i: not _CYR.search(i["title"]))[:MAX_NEWS_PER_POST]
    lines = []
    for it in items:
        title = translate_ru(it["title"])
        lines.append(
            f"🔹 <b>{html.escape(title)}</b>\n"
            f"<i>{html.escape(it['source'])}</i> · <a href=\"{html.escape(it['link'], quote=True)}\">читать</a>"
        )
    return "\n\n".join(lines)


def plain_digest(items: list[dict], prices_txt: str, date: str) -> str:
    # равномерно берём до 15 новостей со всего дня, а не только утренние
    n = 15
    picked = items if len(items) <= n else [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]
    blocks = [f"📊 <b>Итоги дня — {date}</b>"]
    if prices_txt:
        blocks.append(f"<b>Рынок за сутки</b>\n{prices_txt}")
    lines = [f"<b>Главное за день</b> · всего новостей: {len(items)}"]
    for it in picked:
        lines.append(f"▫️ <a href=\"{html.escape(it['link'], quote=True)}\">{html.escape(translate_ru(it['title']))}</a>"
                     f" <i>({html.escape(it['source'])})</i>")
    blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ───────────────────────────── Telegram ─────────────────────────────

def _split(text: str, limit: int = 4000) -> list[str]:
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(cur) + len(block) + 2 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHANNEL_ID:
        log.error("Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHANNEL_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    ok = True
    for chunk in _split(text):
        payload = {"chat_id": TELEGRAM_CHANNEL_ID, "text": chunk, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        r = requests.post(url, json=payload, timeout=30)
        if r.status_code != 200:
            # если ИИ сгенерировал битый HTML — отправим как обычный текст
            log.warning("Telegram HTML не принят (%s), отправляю без разметки", r.text[:200])
            payload.pop("parse_mode")
            payload["text"] = re.sub(r"<[^>]+>", "", chunk)
            r = requests.post(url, json=payload, timeout=30)
        if r.status_code != 200:
            log.error("Ошибка Telegram: %s", r.text[:300])
            ok = False
        time.sleep(1)
    return ok

# ───────────────────────────── Задачи ─────────────────────────────

def build_news_post(fresh: list[dict]) -> str | None:
    candidates = fresh[:40]
    body = ask_claude(NEWS_PROMPT.format(n=MAX_NEWS_PER_POST, items=_items_json(candidates)), effort="low")
    if body and body.strip().upper() == "SKIP":
        return None
    if not body:
        body = plain_news_post(candidates)
    now = datetime.now(TZ).strftime("%H:%M")
    return f"📰 <b>Крипто-новости · {now}</b>\n\n{body}\n\n#новости"


def job_news(dry_run: bool = False) -> None:
    state = load_state()
    prune_state(state)
    fresh = collect_fresh(state)
    if not fresh:
        log.info("Новых новостей нет — пост пропущен")
        save_state(state)
        return
    post = build_news_post(fresh)
    if dry_run:
        print(post or "(ИИ решил, что публиковать нечего)")
        return
    if post and not send_telegram(post):
        return  # не помечаем как опубликованное — попробуем в следующий раз
    for it in fresh:
        state["posted"][it["id"]] = time.time()
        state["posted_titles"].append(_norm_title(it["title"]))
    state["day_items"].extend(
        {k: it[k] for k in ("source", "title", "summary", "link")} for it in fresh
    )
    save_state(state)
    log.info("Опубликовано, в копилке дня %d новостей", len(state["day_items"]))


def job_digest(dry_run: bool = False) -> None:
    state = load_state()
    prune_state(state)
    today = datetime.now(TZ).strftime("%d.%m.%Y")
    items = state["day_items"]
    prices = fetch_prices()
    prices_txt = format_prices(prices)
    if not items:
        log.info("За день нет новостей — итоги не публикуются")
        return
    # ограничиваем объём входа: заголовки + краткие описания последних 150 новостей
    body = ask_claude(
        DIGEST_PROMPT.format(date=today, prices=re.sub(r"<[^>]+>", "", prices_txt) or "нет данных",
                             items=_items_json(items[-150:])),
        effort="medium",
    )
    post = body or plain_digest(items, prices_txt, today)
    if body and prices_txt:
        post += f"\n\n💰 <b>Курсы на {datetime.now(TZ).strftime('%H:%M')}</b>\n{prices_txt}"
    post += "\n\n#итоги_дня"
    if dry_run:
        print(post)
        return
    if send_telegram(post):
        state["last_digest"] = state["day"]
        save_state(state)


def run_forever() -> None:
    log.info("Бот запущен: новости каждые %d мин, итоги в %02d:00 (%s)", NEWS_INTERVAL_MIN, DIGEST_HOUR, TZ)
    next_news = time.time()
    while True:
        now = datetime.now(TZ)
        state = load_state()
        if now.hour == DIGEST_HOUR and state.get("last_digest") != now.date().isoformat():
            try:
                job_digest()
            except Exception:
                log.exception("Ошибка при публикации итогов")
            state = load_state()
            if state.get("last_digest") != now.date().isoformat():
                # чтобы не долбить при ошибке — повтор не раньше чем через 10 минут
                time.sleep(600)
                continue
        if time.time() >= next_news:
            try:
                job_news()
            except Exception:
                log.exception("Ошибка при публикации новостей")
            next_news = time.time() + NEWS_INTERVAL_MIN * 60
        time.sleep(30)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "news":
        job_news()
    elif mode == "digest":
        job_digest()
    elif mode == "preview":
        job_news(dry_run=True)
    elif mode == "preview-digest":
        job_digest(dry_run=True)
    elif mode == "run":
        run_forever()
    else:
        print(__doc__)
        sys.exit(1)
