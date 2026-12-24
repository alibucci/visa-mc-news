#!/usr/bin/env python3
"""Ежедневный дайджест новостей Visa и Mastercard для команды CNP Processing.

Собирает открытые RSS-ленты, оставляет свежие (36 ч) и ещё не отправленные новости,
просит Gemini отобрать важные для процессингового центра (правила, тарифы,
безопасность, технологии, Казахстан), склеить дубли и написать
краткое резюме на русском, затем отправляет одно сообщение в Slack через Incoming Webhook.

Переменные окружения:
  SLACK_WEBHOOK_URL  вебхук канала #visa-mastercard-news (не нужен при DRY_RUN=1)
  GEMINI_API_KEY     ключ Gemini API
  GEMINI_MODEL       модель, по умолчанию gemini-flash-latest
  DRY_RUN=1          напечатать сообщение вместо отправки и не сохранять состояние
  POST_EMPTY=0       не писать в Slack, если новостей нет
  IGNORE_STATE=1     только вместе с DRY_RUN=1: проверить и уже отправленные новости (для настройки фильтра)
  DAILY=1            ежедневный выпуск: дождаться POST_AT (по умолчанию 10:30 по Астане), собрать новости
                     за 25 минут до него и не отправлять второй выпуск за тот же день
  POST_AT=10:30      время ежедневного выпуска по Астане
"""

from __future__ import annotations

import calendar
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import feedparser
import requests

log = logging.getLogger("digest")

ASTANA_TZ = timezone(timedelta(hours=5))
FRESH_HOURS = 36
KEEP_DAYS = 30
TOPIC_DAYS = 14  # сколько дней помнить отправленные новости, чтобы не повторять ту же тему из другого издания
BATCH_SIZE = 40
HTTP_TIMEOUT = 30
GEMINI_TIMEOUT = 180
USER_AGENT = "Mozilla/5.0 (compatible; visa-mc-digest/1.0)"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-flash-latest"
TAGS = ("эмиссия", "эквайринг", "правила и тарифы", "безопасность", "технологии")
STATE_PATH = Path(__file__).resolve().parent / "state" / "sent.json"
SLACK_MAX_CHARS = 39000
DEFAULT_POST_AT = "10:30"
PREPARE_MINUTES = 25  # за сколько минут до POST_AT начинать: 7 попыток Gemini занимают до ~25 минут
MAX_WAIT_HOURS = 5  # GitHub обрывает задачу через 6 ч; дальше ждать нельзя

# Для СМИ: новость берём, только если в заголовке или анонсе есть одно из этих слов.
KEYWORDS_RE = re.compile(
    r"\b(visa|mastercard|master\s?card|мастер\s?кард\w*|виза|визы|визе|визу|визой)\b",
    re.IGNORECASE,
)

# Для казахстанских СМИ и запроса про регулятора: новости о картах и платежах берём и без упоминания
# Visa/Mastercard (решения Нацбанка РК о картах, требования к эквайрингу и т.п.). Слово «Нацбанк» само по себе
# не годится: пропустит ставку и курс. Лишнее отсеивает потом Gemini.
LOCAL_KEYWORDS_RE = re.compile(
    r"эквайринг\w*|платёжн\w* карт\w*|платежн\w* карт\w*|карточн\w*|процессинг\w*|токенизац\w*"
    r"|\bqr-плат\w*|платёжн\w* систем\w*|платежн\w* систем\w*",
    re.IGNORECASE,
)

TRACKING_PARAMS = {"fbclid", "gclid", "yclid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "ocid", "cmpid"}


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    official: bool = False
    local: bool = False  # казахстанский источник: пропускать новости о картах и платежах и без Visa/MC
    keyword_filter: bool = True  # False: не фильтровать по словам, всё решает Gemini (лента Нацбанка на казахском)


@dataclass
class Item:
    id: str
    source: str  # кто опубликовал (для Google News — издание)
    feed: str  # из какой ленты пришло
    official: bool
    title: str
    url: str
    key: str  # нормализованный URL для дедупликации
    published: datetime | None
    snippet: str


@dataclass
class Entry:
    item: Item
    tags: list[str]
    kz: bool
    summary: str


class LLMError(Exception):
    pass


class SlackError(Exception):
    pass


def gnews(query: str, hl: str = "en-US", gl: str = "US", ceid: str = "US:en") -> str:
    q = quote_plus(f"{query} when:2d")
    return f"https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"


_IR_TAIL = (
    "rss/PressRelease.aspx?LanguageId=1"
    "&CategoryWorkflowId=00000000-0000-0000-0000-000000000000&tags="
)

SOURCES: list[Source] = [
    # Лента Visa IR (investor.visa.com/rss) убрана 18.12.2026: из GitHub Actions всегда 403. Вместо неё
    # официальные страницы Visa берём из индекса Google News по site: (сайт Visa сами не запрашиваем).
    Source("Visa IR (Google News)", gnews("site:investor.visa.com"), official=True),
    Source("Visa newsroom (Google News)", gnews("site:corporate.visa.com"), official=True),
    Source("Visa Казахстан (Google News)", gnews("site:visa.com.kz", "ru", "KZ", "KZ:ru"), official=True, local=True),
    Source("Mastercard IR", "https://investor.mastercard.com/" + _IR_TAIL, official=True),
    Source("Finextra", "https://www.finextra.com/rss/headlines.aspx"),
    Source("Payments Dive", "https://www.paymentsdive.com/feeds/news/"),
    Source("Kursiv", "https://kz.kursiv.media/feed/", local=True),
    Source("Profit.kz", "https://profit.kz/rss/", local=True),
    # Лента новостей Нацбанка РК (список лент: nationalbank.kz/ru/page/RSS). Тексты в ней на казахском
    # во всех языковых версиях, ссылки ведут на русские страницы. 1–2 новости в день, поэтому без фильтра по словам.
    Source("Нацбанк РК", "https://nationalbank.kz/rss_news_russian.xml", local=True, keyword_filter=False),
    Source("Google News: Visa newsroom", gnews("Visa newsroom announces")),
    Source("Google News: Mastercard announces", gnews("Mastercard announces")),
    Source("Google News: acquiring merchants", gnews("Visa OR Mastercard acquiring merchants")),
    Source("Google News: Kazakhstan", gnews("Visa OR Mastercard Kazakhstan")),
    Source("Google News: Казахстан", gnews("Visa OR Mastercard Казахстан", "ru", "KZ", "KZ:ru")),
    Source("Google News: Central Asia", gnews("Visa OR Mastercard Central Asia")),
    Source("Google News: rules and fees", gnews("(Visa OR Mastercard) (interchange OR mandate OR \"scheme fees\")")),
    Source(
        "Google News: security",
        gnews("(Visa OR Mastercard) (tokenization OR \"3-D Secure\" OR chargeback OR \"Click to Pay\")"),
    ),
    Source(
        "Google News: Нацбанк РК",
        gnews("Национальный банк Казахстана платежные карты OR эквайринг", "ru", "KZ", "KZ:ru"),
        local=True,
    ),
]


# ---------------------------------------------------------------- утилиты


def strip_tracking(url: str) -> str:
    """Тот же URL, но без utm-меток и трекинговых параметров — для ссылки в сообщении."""
    parts = urlsplit((url or "").strip())
    if not parts.query:
        return urlunsplit(parts)
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def normalize_url(url: str) -> str:
    """URL без utm-меток, трекинга, якоря и завершающего слэша — ключ для дедупликации."""
    url = (url or "").strip()
    parts = urlsplit(url)
    scheme = "https" if parts.scheme in ("http", "https", "") else parts.scheme.lower()
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    query.sort()
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def clean_text(value: str, limit: int | None = None) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def mentions_brand(text: str) -> bool:
    return bool(KEYWORDS_RE.search(text or ""))


def mentions_local_payments(text: str) -> bool:
    return bool(LOCAL_KEYWORDS_RE.search(text or ""))


def entry_datetime(entry) -> datetime | None:
    for field in ("published_parsed", "updated_parsed"):
        value = entry.get(field)
        if value:
            return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
    return None


def date_from_title(title: str) -> datetime | None:
    """Некоторые ленты (Нацбанк РК) кладут в title дату, а сам заголовок — в description."""
    if not re.match(r"^[A-Z][a-z]{2}, \d{1,2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}", title):
        return None
    try:
        value = parsedate_to_datetime(title)
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def title_key(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.lower())


# ---------------------------------------------------------------- RSS


def fetch_feed(src: Source, attempts: int = 2) -> list:
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(
                src.url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
                },
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            if parsed.bozo and not parsed.entries:
                raise ValueError(f"не похоже на RSS: {parsed.get('bozo_exception')}")
            return list(parsed.entries)
        except Exception as exc:  # noqa: BLE001 — любая ошибка источника не должна ронять остальные
            last = exc
            if attempt < attempts:
                time.sleep(3)
    raise last  # type: ignore[misc]


def items_from_entries(src: Source, entries: list, now: datetime) -> list[Item]:
    out: list[Item] = []
    cutoff = now - timedelta(hours=FRESH_HOURS)
    for entry in entries:
        url = entry.get("link") or ""
        title = clean_text(entry.get("title", ""))
        snippet = clean_text(entry.get("summary", ""), limit=400)
        published = entry_datetime(entry)
        if published is None and (title_date := date_from_title(title)) and snippet:
            published, title, snippet = title_date, snippet, ""
        if not url or not title:
            continue
        if published and published < cutoff:
            continue
        publisher = src.name
        src_meta = entry.get("source")
        if "news.google.com" in src.url:
            publisher = (src_meta or {}).get("title") or "Google News"
            title = re.sub(rf"(^|\s)-\s*{re.escape(publisher)}$", "", title).strip()
            if not title:  # страница без заголовка, например «- visa.com.kz»
                continue
        text = f"{title} {snippet}"
        needs_filter = src.keyword_filter and not src.official
        if needs_filter and not mentions_brand(text) and not (src.local and mentions_local_payments(text)):
            continue
        out.append(
            Item(
                id="",
                source=publisher,
                feed=src.name,
                official=src.official,
                title=title,
                url=url,
                key=normalize_url(url),
                published=published,
                snippet=snippet,
            )
        )
    return out


def collect(sources: list[Source], now: datetime) -> tuple[list[Item], list[str]]:
    """Возвращает свежие новости без повторов внутри запуска и список упавших источников."""
    items: list[Item] = []
    failed: list[str] = []
    seen_keys: set[str] = set()
    seen_titles: set[str] = set()
    # официальные ленты первыми, чтобы при совпадении URL/заголовка остался официальный источник
    for src in sorted(sources, key=lambda s: not s.official):
        try:
            entries = fetch_feed(src)
        except Exception as exc:  # noqa: BLE001
            log.warning("Источник %s недоступен: %s", src.name, str(exc)[:200])
            failed.append(src.name)
            continue
        fresh = items_from_entries(src, entries, now)
        added = 0
        for it in fresh:
            tkey = title_key(it.title)
            if it.key in seen_keys or tkey in seen_titles:
                continue
            seen_keys.add(it.key)
            seen_titles.add(tkey)
            items.append(it)
            added += 1
        log.info("%-36s записей %3d, после фильтров %3d, добавлено %3d", src.name, len(entries), len(fresh), added)
    for i, it in enumerate(items, 1):
        it.id = f"n{i}"
    return items, failed


# ---------------------------------------------------------------- Gemini

PROMPT = """Ты аналитик казахстанского процессингового центра processing.kz (CNP Processing). Компания обслуживает банки-эмитенты, эквайеров и мерчантов: процессинг карт Visa и Mastercard, эквайринг, токенизация, 3-D Secure, антифрод, споры.
Главный вопрос к каждой новости: придётся ли процессору что-то менять в системах, тарифах или договорах, или это открывает новую услугу для клиентов-банков?

Ниже список новостей в JSON. Для КАЖДОЙ новости верни оценку.

relevant = true, если новость относится к одной из тем:
1. Правила и обязательные требования Visa/Mastercard: обновления правил, сроки внедрения (mandates), новые форматы сообщений, штрафы.
2. Тарифы и комиссии: interchange, scheme fees, комиссии за трансграничные операции.
3. Безопасность и стандарты: 3-D Secure, токенизация (VTS, MDES), Click to Pay, PCI DSS, EMV, борьба с мошенничеством.
4. Новые технологии в процессинге: платежи через ИИ-агентов, мгновенные переводы (Visa Direct, Mastercard Move), A2A-платежи, SoftPOS и Tap to Phone, новые API и сервисы для банков и эквайеров.
5. Чарджбэки и споры: изменения процедур, сроков, кодов причин.
6. Казахстан, Центральная Азия, СНГ: запуски Visa/Mastercard с местными банками, решения Национального банка РК и АРРФР о платёжных картах, эквайринге, платёжных системах, переводах и мгновенных платежах (лимиты, правила, тарифы, QR), локальные партнёрства.
Темы 1–5 — только если речь о Visa или Mastercard (их сети, правилах, сервисах), а не мимоходом.
Visa или Mastercard не обязаны быть главными героями: запуск партнёра на их сервисе (например, подключение к Visa Agentic Ready или Mastercard Agent Pay) тоже подходит.
Новость о запуске, расширении, пилоте или рубеже продукта/сервиса Visa или Mastercard из тем 3–5 бери, даже если она вышла на биржевом или инвестиционном сайте (Yahoo Finance, Simply Wall St, Motley Fool и т.п.): оценивай суть, а не площадку.

relevant = false для:
- новостей для потребителей и маркетинга: кэшбэк, программы лояльности, кобрендовые и новые карты банков в других странах, акции, путешествия;
- финансовой отчётности, прогнозов, акций, дивидендов, buyback, конференций и звонков для инвесторов — то есть новостей, которые целиком про акции, оценку компании или финансовые результаты (сравнения «какую акцию купить», реакция инвесторов без новых фактов о продукте);
- спонсорства, рекламы, мероприятий, кадровых назначений, наград;
- въездных виз и визового режима;
- общих новостей Нацбанка (ставка, инфляция, курс, валютный контроль, рынок капитала, семинары), если они не про карты, эквайринг, платёжные системы или переводы.

Поля ответа:
- tags: 1–2 пометки из списка: "эмиссия", "эквайринг", "правила и тарифы", "безопасность", "технологии". Для нерелевантных — пустой список.
- kz = true, если новость про Казахстан, Центральную Азию или СНГ, либо это глобальное изменение правил, тарифов, требований безопасности или стандартов Visa/Mastercard, которое затронет банки и мерчантов в Казахстане. Иначе false.
- summary: 1–2 предложения на русском: что произошло и что это значит для процессора и его клиентов (эмитентов, эквайеров, мерчантов). Если есть срок внедрения — укажи его. Для нерелевантных — пустая строка.
- title_ru: если заголовок не на русском и не на английском (например, на казахском) — перевод заголовка на русский; иначе пустая строка.
- same_as: если новость описывает то же событие, что и другая новость из этого списка, укажи id той новости; иначе null. Событие то же, даже если издания подают его с разных сторон (одно пишет про весь регион, другое про одну из стран-участниц). Если среди дублей есть official=true, указывай на неё.
- repeat_of: если новость описывает событие, о котором команда уже читала (список «Уже отправлено» ниже), и не добавляет важных новых фактов, укажи id оттуда (например, "h3"); иначе null.
  Важные новые факты: событие перешло на новый этап (подписано, запущено, отменено), впервые названы дата, тариф, требование или технический стандарт, присоединился новый крупный участник. Другое издание, другая формулировка, мнение или пересказ — не новые факты.
  Общая тема — ещё не повтор: запуск Click to Pay другим банком или платежи через ИИ-агентов у другой компании — это отдельные события, для них null.

Верни только JSON вида:
{"items": [{"id": "n1", "relevant": true, "tags": ["правила и тарифы"], "kz": false, "summary": "...", "title_ru": "", "same_as": null, "repeat_of": null}]}
Ровно один объект на каждый id из списка «Новости».
"""


def build_prompt(news: list[dict], history: list[dict]) -> str:
    sent = [{"id": f"h{n}", "date": t["date"], "title": t["title"], "text": t["text"]} for n, t in enumerate(history, 1)]
    return (
        PROMPT
        + "\nУже отправлено:\n"
        + json.dumps(sent, ensure_ascii=False, indent=1)
        + "\n\nНовости:\n"
        + json.dumps(news, ensure_ascii=False, indent=1)
    )


def _parse_gemini(payload: dict) -> dict:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise LLMError(f"пустой ответ Gemini: {str(payload.get('promptFeedback'))[:200]}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Gemini вернул не JSON: {exc}") from exc
    if isinstance(data, list):
        data = {"items": data}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise LLMError("в ответе Gemini нет списка items")
    return data


def _retry_delay(resp: requests.Response | None, attempt: int) -> float:
    if resp is not None:
        header = resp.headers.get("Retry-After")
        if header and header.isdigit():
            return min(float(header), 120.0)
    return min(10.0 * 2 ** (attempt - 1), 120.0)


def call_gemini(prompt: str, api_key: str, model: str, attempts: int = 7) -> dict:
    # бесплатный тариф часто отвечает 503 «high demand»: до 7 попыток, паузы 10, 20, 40, 80, 120, 120 с
    url = GEMINI_URL.format(model=model)
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        # temperature не передаём: в новых моделях Gemini он устарел
        "generationConfig": {"responseMimeType": "application/json"},
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    last = "неизвестная ошибка"
    for attempt in range(1, attempts + 1):
        resp = None
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=GEMINI_TIMEOUT)
        except requests.RequestException as exc:
            last = f"сетевая ошибка: {type(exc).__name__}"
        else:
            if resp.status_code == 200:
                try:
                    return _parse_gemini(resp.json())
                except (LLMError, ValueError) as exc:
                    last = str(exc)
            else:
                last = f"HTTP {resp.status_code}: {clean_text(resp.text, 200)}"
                if resp.status_code != 429 and resp.status_code < 500:
                    raise LLMError(last)
        if attempt < attempts:
            delay = _retry_delay(resp, attempt)
            log.warning("Gemini: %s — повтор через %.0f с (%d/%d)", last, delay, attempt, attempts)
            time.sleep(delay)
    raise LLMError(last)


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "да")
    return bool(value)


def classify(items: list[Item], api_key: str, model: str, history: list[dict] | None = None) -> dict[str, dict]:
    history = history or []
    sent_ids = {f"h{n}": topic for n, topic in enumerate(history, 1)}
    results: dict[str, dict] = {}
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start : start + BATCH_SIZE]
        payload = [
            {
                "id": it.id,
                "source": it.source,
                "official": it.official,
                "title": it.title,
                "text": it.snippet,
                "date": it.published.date().isoformat() if it.published else None,
            }
            for it in batch
        ]
        data = call_gemini(build_prompt(payload, history), api_key, model)
        ids = {it.id for it in batch}
        for row in data["items"]:
            if not isinstance(row, dict) or row.get("id") not in ids:
                continue
            raw_tags = row.get("tags") or []
            if isinstance(raw_tags, str):
                raw_tags = [raw_tags]
            tags = [tag for tag in TAGS if tag in raw_tags][:2] if isinstance(raw_tags, list) else []
            same_as = row.get("same_as")
            repeat_of = row.get("repeat_of")
            results[row["id"]] = {
                "relevant": _as_bool(row.get("relevant")),
                "tags": tags,
                "kz": _as_bool(row.get("kz")),
                "summary": clean_text(str(row.get("summary") or "")),
                "title_ru": clean_text(str(row.get("title_ru") or "")),
                "same_as": same_as if same_as in ids and same_as != row["id"] else None,
                "repeat_of": sent_ids[repeat_of]["title"] if repeat_of in sent_ids else None,
            }
        log.info("Gemini: пакет %d–%d, оценено %d", start + 1, start + len(batch), sum(1 for i in ids if i in results))
    return results


def select(items: list[Item], results: dict[str, dict]) -> list[Entry]:
    """Оставляет релевантные новости, склеивает дубли, из дубля берёт официальный источник."""
    order = {it.id: n for n, it in enumerate(items)}
    relevant = []
    for it in items:
        res = results.get(it.id, {})
        if not res.get("relevant"):
            continue
        if res.get("repeat_of"):
            log.info("Повтор: «%s» — уже отправляли «%s»", it.title, res["repeat_of"])
            continue
        relevant.append(it)
    rel_ids = {it.id for it in relevant}
    parent = {i: i for i in rel_ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for it in relevant:
        other = results[it.id].get("same_as")
        if other in rel_ids:
            parent[find(it.id)] = find(other)

    groups: dict[str, list[Item]] = {}
    for it in relevant:
        groups.setdefault(find(it.id), []).append(it)

    entries: list[Entry] = []
    for group in groups.values():
        rep = min(group, key=lambda it: (not it.official, order[it.id]))
        res = results[rep.id]
        if res.get("title_ru"):
            rep = replace(rep, title=res["title_ru"])
        summary = res["summary"] or next((results[g.id]["summary"] for g in group if results[g.id]["summary"]), "")
        entries.append(
            Entry(
                item=rep,
                tags=res["tags"],
                kz=any(results[g.id]["kz"] for g in group),
                summary=summary,
            )
        )
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    entries.sort(key=lambda e: (not e.item.official, -(e.item.published or epoch).timestamp()))
    return entries


# ---------------------------------------------------------------- Slack


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_entry(e: Entry) -> str:
    mark = "✅ " if e.item.official else ""
    url = strip_tracking(e.item.url).replace("|", "%7C").replace(">", "%3E")
    line = f"• {mark}<{url}|{slack_escape(e.item.title)}> — _{slack_escape(e.item.source)}_"
    if e.tags:
        line += " · " + ", ".join(e.tags)
    if e.summary:
        line += f"\n      {slack_escape(e.summary)}"
    return line


def build_message(entries: list[Entry], failed: list[str], day: datetime, post_empty: bool = True) -> str | None:
    header = f"*Visa и Mastercard: новости за {day:%d.%m.%Y}*"
    footer = f"\n\n_Не удалось открыть: {', '.join(failed)}_" if failed else ""
    if not entries:
        if not post_empty:
            return None
        return f"{header}\nНовых новостей по теме за сутки нет{footer}"

    blocks = [header]
    for title, chunk in (
        (":flag-kz: *Казахстан и регион*", [e for e in entries if e.kz]),
        (":earth_africa: *Мир*", [e for e in entries if not e.kz]),
    ):
        body = "\n".join(format_entry(e) for e in chunk) if chunk else "_нет новостей_"
        blocks.append(f"{title}\n{body}")
    text = "\n\n".join(blocks) + footer
    if len(text) > SLACK_MAX_CHARS:
        text = text[: SLACK_MAX_CHARS - 40].rsplit("\n•", 1)[0] + "\n…(сообщение обрезано)" + footer
    return text


def post_slack(text: str, webhook: str, attempts: int = 3) -> None:
    body = {"text": text, "unfurl_links": False, "unfurl_media": False}
    last = ""
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.post(webhook, json=body, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            last = f"сетевая ошибка: {type(exc).__name__}"
        else:
            if resp.status_code == 200:
                return
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code != 429 and resp.status_code < 500:
                break
        if attempt < attempts:
            time.sleep(5 * attempt)
    raise SlackError(last)


def deliver(text: str, dry_run: bool, webhook: str) -> None:
    if dry_run:
        print("\n" + "=" * 20 + " СООБЩЕНИЕ ДЛЯ SLACK (DRY_RUN) " + "=" * 20)
        print(text)
        print("=" * 71 + "\n")
        return
    post_slack(text, webhook)
    log.info("Сообщение отправлено в Slack (%d символов)", len(text))


# ---------------------------------------------------------------- состояние


def load_state(path: Path, now: datetime) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    urls = data.get("urls") if isinstance(data, dict) else None
    urls = urls if isinstance(urls, dict) else {}
    cutoff = now - timedelta(days=KEEP_DAYS)
    kept = {}
    for key, seen in urls.items():
        try:
            when = datetime.fromisoformat(seen)
        except (TypeError, ValueError):
            continue
        if when >= cutoff:
            kept[key] = seen
    data = data if isinstance(data, dict) else {}
    oldest = (now - timedelta(days=TOPIC_DAYS)).astimezone(ASTANA_TZ).date().isoformat()
    raw_topics = data.get("topics")
    topics = [
        {"date": t["date"], "title": t["title"], "text": str(t.get("text") or "")}
        for t in (raw_topics if isinstance(raw_topics, list) else [])
        if isinstance(t, dict) and isinstance(t.get("date"), str) and isinstance(t.get("title"), str) and t["date"] >= oldest
    ]
    return {"last_run": data.get("last_run"), "last_daily": data.get("last_daily"), "topics": topics, "urls": kept}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "last_run": state.get("last_run"),
        "last_daily": state.get("last_daily"),
        "topics": state.get("topics") or [],
        "urls": dict(sorted(state["urls"].items())),
    }
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- запуск


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def daily_target(now: datetime, post_at: str) -> datetime:
    """Время ежедневного выпуска сегодня (по Астане) в UTC."""
    hour, minute = (int(x) for x in post_at.split(":"))
    local = now.astimezone(ASTANA_TZ).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return local.astimezone(timezone.utc)


def wait_until(moment: datetime, what: str) -> None:
    """GitHub запускает задачи по расписанию с опозданием, поэтому стартуем заранее и ждём нужного времени."""
    delay = (moment - utcnow()).total_seconds()
    if delay <= 0:
        return
    delay = min(delay, MAX_WAIT_HOURS * 3600)
    log.info("Жду %s до %s по Астане (%.0f мин)", what, moment.astimezone(ASTANA_TZ).strftime("%H:%M"), delay / 60)
    time.sleep(delay)


def run(
    env: dict | None = None,
    now: datetime | None = None,
    sources: list[Source] | None = None,
    state_path: Path = STATE_PATH,
) -> int:
    env = dict(os.environ if env is None else env)
    now = now or datetime.now(timezone.utc)
    sources = SOURCES if sources is None else sources
    dry_run = env.get("DRY_RUN", "0").strip() == "1"
    post_empty = env.get("POST_EMPTY", "1").strip() != "0"
    ignore_state = dry_run and env.get("IGNORE_STATE", "0").strip() == "1"
    webhook = env.get("SLACK_WEBHOOK_URL", "").strip()
    api_key = env.get("GEMINI_API_KEY", "").strip()
    model = env.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    daily = env.get("DAILY", "0").strip() == "1" and not dry_run
    post_at = env.get("POST_AT", "").strip() or DEFAULT_POST_AT

    if not dry_run and not webhook:
        log.error("SLACK_WEBHOOK_URL не задан")
        return 2

    state = load_state(state_path, now)
    target = None
    if daily:
        today = now.astimezone(ASTANA_TZ).date().isoformat()
        if state.get("last_daily") == today:
            log.info("Ежедневный выпуск за %s уже отправлен, выхожу", today)
            return 0
        target = daily_target(now, post_at)
        start = target - timedelta(minutes=PREPARE_MINUTES)
        if start - now > timedelta(hours=MAX_WAIT_HOURS):
            log.info("До выпуска больше %d ч, выхожу: его сделает один из следующих запусков", MAX_WAIT_HOURS)
            return 0
        wait_until(start, "начала сбора")
        now = max(now, utcnow())
    items, failed = collect(sources, now)
    if ignore_state:
        log.info("IGNORE_STATE: проверяю и уже отправленные новости")
    new = [it for it in items if ignore_state or it.key not in state["urls"]]
    log.info("Свежих новостей: %d, из них новых (не отправлялись): %d", len(items), len(new))

    day = now.astimezone(ASTANA_TZ).date().isoformat()
    history = state["topics"]
    if ignore_state:  # сегодняшний выпуск проверяем заново, поэтому сравниваем только с прошлыми днями
        history = [t for t in history if t["date"] < day]

    results: dict[str, dict] = {}
    if new:
        try:
            if not api_key:
                raise LLMError("GEMINI_API_KEY не задан")
            results = classify(new, api_key, model, history)
        except LLMError as exc:
            log.error("LLM недоступен: %s", exc)
            warning = (
                f":warning: Дайджест Visa/Mastercard за {now.astimezone(ASTANA_TZ):%d.%m.%Y} не собран: "
                f"Gemini недоступен ({slack_escape(str(exc)[:200])}). "
                f"Новостей в очереди: {len(new)}, они попадут в следующий запуск."
            )
            try:
                deliver(warning, dry_run, webhook)
            except SlackError as slack_exc:
                log.error("Не удалось отправить предупреждение в Slack: %s", slack_exc)
            return 1

    entries = select(new, results)
    log.info("Релевантных после склейки дублей: %d (KZ/регион: %d)", len(entries), sum(e.kz for e in entries))
    text = build_message(entries, failed, now.astimezone(ASTANA_TZ), post_empty)
    if text:
        if target is not None:
            wait_until(target, "отправки")
        try:
            deliver(text, dry_run, webhook)
        except SlackError as exc:
            log.error("Slack не принял сообщение: %s", exc)
            return 1
    else:
        log.info("Новостей нет, POST_EMPTY=0 — в Slack не пишу")

    if dry_run:
        log.info("DRY_RUN: состояние не сохраняю")
        return 0
    stamp = now.isoformat(timespec="seconds")
    for it in new:
        if it.id in results:  # неоценённые моделью новости попробуем в следующий раз
            state["urls"][it.key] = stamp
    state["topics"] += [{"date": day, "title": e.item.title, "text": e.summary} for e in entries]
    state["last_run"] = stamp
    if daily:
        state["last_daily"] = day
    save_state(state_path, state)
    log.info("Состояние сохранено: %d URL", len(state["urls"]))
    return 0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    sys.exit(run())


if __name__ == "__main__":
    main()
