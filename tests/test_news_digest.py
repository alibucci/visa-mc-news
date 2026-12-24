"""Тесты дайджеста. Все внешние вызовы (RSS, Gemini, Slack) замоканы."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests

import news_digest as nd

NOW = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc)
WEBHOOK = "https://hooks.slack.test/services/T/B/X"


# ---------------------------------------------------------------- помощники


def rss(entries: list[dict]) -> bytes:
    items = []
    for e in entries:
        date = format_datetime(e.get("date", NOW - timedelta(hours=2)))
        source = f'<source url="https://pub.example">{e["source"]}</source>' if e.get("source") else ""
        items.append(
            f"<item><title>{e['title']}</title><link>{e['link']}</link>"
            f"<description>{e.get('desc', '')}</description><pubDate>{date}</pubDate>{source}</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>t</title>'
        + "".join(items)
        + "</channel></rss>"
    ).encode()


class FakeResponse:
    def __init__(self, status=200, content=b"", payload=None, headers=None, text=None):
        self.status_code = status
        self.content = content
        self._payload = payload
        self.headers = headers or {}
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def gemini_payload(items: list[dict]) -> dict:
    return {"candidates": [{"content": {"parts": [{"text": json.dumps({"items": items}, ensure_ascii=False)}]}}]}


class Net:
    """Подменяет requests.get / requests.post и записывает вызовы."""

    def __init__(self, feeds: dict[str, object], gemini: list | None = None, slack_status=200):
        self.feeds = feeds
        self.gemini = list(gemini or [])
        self.slack_status = slack_status
        self.gemini_calls: list[dict] = []
        self.slack_posts: list[str] = []

    def get(self, url, headers=None, timeout=None):
        value = self.feeds.get(url)
        if value is None or isinstance(value, Exception):
            raise value or requests.ConnectionError("нет такого фида")
        if isinstance(value, int):
            return FakeResponse(status=value)
        return FakeResponse(content=value)

    def post(self, url, headers=None, json=None, timeout=None):
        if "generativelanguage" in url:
            self.gemini_calls.append({"headers": headers, "body": json})
            resp = self.gemini.pop(0)
            if isinstance(resp, Exception):
                raise resp
            return resp
        self.slack_posts.append(json["text"])
        return FakeResponse(status=self.slack_status, text="ok")


@pytest.fixture
def net(monkeypatch):
    holder = {}

    def install(*args, **kwargs):
        fake = Net(*args, **kwargs)
        monkeypatch.setattr(nd.requests, "get", fake.get)
        monkeypatch.setattr(nd.requests, "post", fake.post)
        holder["net"] = fake
        return fake

    monkeypatch.setattr(nd.time, "sleep", lambda s: None)
    return install


OFFICIAL = nd.Source("Visa IR", "https://ir.visa.test/rss", official=True)
MEDIA = nd.Source("Finextra", "https://media.test/rss")
KZ = nd.Source("Kursiv", "https://kursiv.test/rss")
BROKEN = nd.Source("Profit.kz", "https://broken.test/rss")


# ---------------------------------------------------------------- утилиты


def test_normalize_url_strips_tracking():
    a = nd.normalize_url("http://www.Example.com/news/item/?utm_source=x&b=2&a=1&fbclid=zz#top")
    b = nd.normalize_url("https://example.com/news/item?a=1&b=2")
    assert a == b == "https://example.com/news/item?a=1&b=2"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Visa launches tap to pay", True),
        ("Mastercard's new fees", True),
        ("Мастеркард снизит комиссии", True),
        ("Банк выпустил карту Виза", True),
        ("Карты визы и мастеркарда", True),
        ("Новый телевизор и визуальный дизайн", False),
        ("Apple Pay expands", False),
    ],
)
def test_keyword_filter(text, expected):
    assert nd.mentions_brand(text) is expected


# ---------------------------------------------------------------- сбор RSS


def test_collect_filters_media_and_freshness_and_survives_failures(net):
    fake = net(
        {
            OFFICIAL.url: rss(
                [
                    {"title": "Visa reports fiscal results", "link": "https://ir.visa.test/1"},
                    {"title": "Old release", "link": "https://ir.visa.test/old", "date": NOW - timedelta(hours=40)},
                ]
            ),
            MEDIA.url: rss(
                [
                    {"title": "Mastercard cuts interchange", "link": "https://media.test/a?utm_source=rss"},
                    {"title": "Stripe raises money", "link": "https://media.test/b"},
                ]
            ),
            BROKEN.url: 503,
        }
    )
    items, failed = nd.collect([MEDIA, BROKEN, OFFICIAL], NOW)
    assert [it.title for it in items] == ["Visa reports fiscal results", "Mastercard cuts interchange"]
    assert items[0].official and items[0].id == "n1"
    assert items[1].key == "https://media.test/a"
    assert failed == ["Profit.kz"]
    assert fake.gemini_calls == []


def test_google_news_publisher_and_title_suffix(net):
    gsrc = nd.Source("Google News: Kazakhstan", "https://news.google.com/rss/search?q=kz")
    net({gsrc.url: rss([{"title": "Visa opens office in Almaty - Kursiv", "link": "https://g.test/x", "source": "Kursiv"}])})
    items, _ = nd.collect([gsrc], NOW)
    assert items[0].title == "Visa opens office in Almaty"
    assert items[0].source == "Kursiv"


def test_google_news_empty_title_after_suffix_is_skipped(net):
    gsrc = nd.Source("Visa Казахстан (Google News)", "https://news.google.com/rss/search?q=site", official=True)
    net({gsrc.url: rss([{"title": "- visa.com.kz", "link": "https://g.test/empty", "source": "visa.com.kz"}])})
    items, _ = nd.collect([gsrc], NOW)
    assert items == []


def test_collect_drops_duplicates_keeping_official(net):
    net(
        {
            MEDIA.url: rss([{"title": "Visa launches Flex Credential", "link": "https://media.test/flex"}]),
            OFFICIAL.url: rss([{"title": "Visa Launches Flex Credential!", "link": "https://ir.visa.test/flex"}]),
        }
    )
    items, _ = nd.collect([MEDIA, OFFICIAL], NOW)
    assert len(items) == 1 and items[0].official


def test_local_sources_keep_payment_news_without_brand(net):
    local = nd.Source("Kursiv", "https://kursiv.test/local", local=True)
    net(
        {
            local.url: rss(
                [
                    {"title": "Нацбанк ужесточил требования к эквайрингу", "link": "https://kursiv.test/1"},
                    {"title": "Нацбанк сохранил базовую ставку", "link": "https://kursiv.test/2"},
                ]
            ),
            MEDIA.url: rss([{"title": "Нацбанк ужесточил требования к эквайрингу в РК", "link": "https://media.test/1"}]),
        }
    )
    items, _ = nd.collect([local, MEDIA], NOW)
    assert [it.url for it in items] == ["https://kursiv.test/1"]


NBK_XML = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>НБК</title>
<item><link>https://nbk.test/ru/news/1</link><title><b>{fresh}</b></title>
<description>Банкаралық мобильді төлемдер жүйесіндегі лимитті ұлғайту туралы</description></item>
<item><link>https://nbk.test/ru/news/2</link><title><b>{old}</b></title>
<description>Ескі жаңалық</description></item>
</channel></rss>"""


def test_nbk_feed_date_in_title_and_no_keyword_filter(net):
    nbk = nd.Source("Нацбанк РК", "https://nbk.test/rss", local=True, keyword_filter=False)
    xml = NBK_XML.format(
        fresh=format_datetime((NOW - timedelta(hours=5)).astimezone(nd.ASTANA_TZ)),
        old=format_datetime(NOW - timedelta(days=3)),
    )
    net({nbk.url: xml.encode()})
    items, failed = nd.collect([nbk], NOW)
    assert failed == []
    assert len(items) == 1
    it = items[0]
    assert it.title.startswith("Банкаралық мобильді төлемдер")
    assert it.published == NOW - timedelta(hours=5)
    assert it.snippet == ""


def test_date_from_title_ignores_normal_titles():
    assert nd.date_from_title("Visa launches Tap to Phone") is None
    assert nd.date_from_title("Thu, 17 Dec 2026 16:51:00 +0500") == datetime(2026, 12, 17, 11, 51, tzinfo=timezone.utc)


def test_title_ru_replaces_title_in_message():
    item = make_item(1, title="Лимитті ұлғайту туралы")
    results = {
        "n1": {"relevant": True, "tags": ["эмиссия"], "kz": True, "summary": "S", "title_ru": "Об увеличении лимита", "same_as": None}
    }
    entries = nd.select([item], results)
    assert entries[0].item.title == "Об увеличении лимита"
    assert item.title == "Лимитті ұлғайту туралы"  # исходный объект не меняется
    assert "Об увеличении лимита" in nd.build_message(entries, [], NOW)


def test_classify_tags_are_validated(net):
    answer = [
        {"id": "n1", "relevant": True, "tags": ["эквайринг", "кэшбэк", "безопасность", "технологии"]},
        {"id": "n2", "relevant": True, "tags": "эмиссия"},
        {"id": "n3", "relevant": False},
    ]
    net({}, gemini=[FakeResponse(payload=gemini_payload(answer))])
    res = nd.classify([make_item(1), make_item(2), make_item(3)], "k", "m")
    assert res["n1"]["tags"] == ["эквайринг", "безопасность"]
    assert res["n2"]["tags"] == ["эмиссия"]
    assert res["n3"]["tags"] == []


# ---------------------------------------------------------------- Gemini


def make_item(i, official=False, title=None, hours=1):
    return nd.Item(
        id=f"n{i}",
        source="Visa IR" if official else "Finextra",
        feed="x",
        official=official,
        title=title or f"Visa news {i}",
        url=f"https://n.test/{i}",
        key=f"https://n.test/{i}",
        published=NOW - timedelta(hours=hours),
        snippet="",
    )


def test_call_gemini_retries_on_429_and_5xx(net):
    fake = net(
        {},
        gemini=[
            FakeResponse(status=429, payload={"error": "quota"}),
            FakeResponse(status=503, payload={"error": "busy"}),
            FakeResponse(payload=gemini_payload([{"id": "n1", "relevant": True}])),
        ],
    )
    data = nd.call_gemini("p", "key", "gemini-flash-latest")
    assert data["items"][0]["id"] == "n1"
    assert len(fake.gemini_calls) == 3
    call = fake.gemini_calls[0]
    assert call["headers"]["x-goog-api-key"] == "key"
    assert call["body"]["generationConfig"] == {"responseMimeType": "application/json"}
    assert "temperature" not in json.dumps(call["body"])


def test_call_gemini_does_not_retry_on_400(net):
    fake = net({}, gemini=[FakeResponse(status=400, payload={"error": "bad"})])
    with pytest.raises(nd.LLMError):
        nd.call_gemini("p", "key", "m")
    assert len(fake.gemini_calls) == 1


def test_call_gemini_skips_thought_parts_and_fences(net):
    payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "thinking...", "thought": True},
                        {"text": '```json\n{"items": [{"id": "n1"}]}\n```'},
                    ]
                }
            }
        ]
    }
    net({}, gemini=[FakeResponse(payload=payload)])
    assert nd.call_gemini("p", "k", "m") == {"items": [{"id": "n1"}]}


def test_classify_batches_by_40(net, monkeypatch):
    items = [make_item(i) for i in range(1, 46)]
    answers = [
        FakeResponse(payload=gemini_payload([{"id": it.id, "relevant": False} for it in items[:40]])),
        FakeResponse(payload=gemini_payload([{"id": it.id, "relevant": False} for it in items[40:]])),
    ]
    fake = net({}, gemini=answers)
    results = nd.classify(items, "k", "m")
    assert len(fake.gemini_calls) == 2
    assert len(results) == 45


def test_select_merges_duplicates_prefers_official():
    items = [make_item(1), make_item(2, official=True), make_item(3), make_item(4)]
    results = {
        "n1": {"relevant": True, "tags": ["эквайринг"], "kz": True, "summary": "S1", "same_as": "n2"},
        "n2": {"relevant": True, "tags": ["эквайринг"], "kz": False, "summary": "S2", "same_as": None},
        "n3": {"relevant": False, "tags": [], "kz": False, "summary": "", "same_as": None},
        "n4": {"relevant": True, "tags": [], "kz": False, "summary": "S4", "same_as": None},
    }
    entries = nd.select(items, results)
    assert [e.item.id for e in entries] == ["n2", "n4"]
    assert entries[0].kz is True  # kz от дубля переносится на группу
    assert entries[0].summary == "S2"


# ---------------------------------------------------------------- сообщение


def test_build_message_kz_block_first_and_failed_footer():
    entries = [
        nd.Entry(make_item(1, official=True, title="Visa <new> rules & fees"), ["правила и тарифы"], False, "Важно."),
        nd.Entry(make_item(2, title="Mastercard в Казахстане"), ["эмиссия", "технологии"], True, "Для KZ."),
    ]
    text = nd.build_message(entries, ["Profit.kz"], NOW)
    assert text.index("Казахстан и регион") < text.index("*Мир*")
    assert text.index("Mastercard в Казахстане") < text.index("Visa &lt;new&gt; rules &amp; fees")
    assert "✅ <https://n.test/1|" in text
    assert "_Finextra_ · эмиссия, технологии" in text
    assert "_Visa IR_ · правила и тарифы" in text
    assert text.rstrip().endswith("_Не удалось открыть: Profit.kz_")


def test_message_link_has_no_utm():
    item = make_item(1)
    item.url = "https://www.finextra.com/pressarticle/1/x?utm_medium=rss&utm_source=feed&id=5"
    text = nd.build_message([nd.Entry(item, [], False, "")], [], NOW)
    assert "<https://www.finextra.com/pressarticle/1/x?id=5|" in text


def test_build_message_empty():
    assert "Новых новостей по теме за сутки нет" in nd.build_message([], [], NOW)
    assert nd.build_message([], [], NOW, post_empty=False) is None


# ---------------------------------------------------------------- состояние


def test_state_prunes_older_than_30_days(tmp_path):
    path = tmp_path / "sent.json"
    path.write_text(
        json.dumps(
            {
                "urls": {
                    "https://old.test": (NOW - timedelta(days=31)).isoformat(),
                    "https://new.test": (NOW - timedelta(days=2)).isoformat(),
                }
            }
        )
    )
    state = nd.load_state(path, NOW)
    assert list(state["urls"]) == ["https://new.test"]
    assert nd.load_state(tmp_path / "missing.json", NOW)["urls"] == {}


# ---------------------------------------------------------------- run целиком


def feeds_for_run():
    return {
        OFFICIAL.url: rss([{"title": "Visa sets new merchant rules", "link": "https://ir.visa.test/rules"}]),
        MEDIA.url: rss(
            [
                {"title": "Visa new merchant rules explained", "link": "https://media.test/rules?utm_medium=x"},
                {"title": "Mastercard dividend declared", "link": "https://media.test/div"},
            ]
        ),
        KZ.url: rss([{"title": "Visa запускает токенизацию в Казахстане", "link": "https://kursiv.test/kz"}]),
        BROKEN.url: requests.ConnectionError("boom"),
    }


GEMINI_OK = [
    {"id": "n1", "relevant": True, "tags": ["эквайринг"], "kz": True, "summary": "Новые правила.", "same_as": None},
    {"id": "n2", "relevant": True, "tags": ["эквайринг"], "kz": False, "summary": "Пересказ.", "same_as": "n1"},
    {"id": "n3", "relevant": False, "tags": [], "kz": False, "summary": "", "same_as": None},
    {"id": "n4", "relevant": True, "tags": [], "kz": True, "summary": "Токены в KZ.", "same_as": None},
]


def test_run_posts_and_saves_state(net, tmp_path):
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    state = tmp_path / "state" / "sent.json"
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k"}
    code = nd.run(env, NOW, [OFFICIAL, MEDIA, KZ, BROKEN], state)
    assert code == 0
    assert len(fake.slack_posts) == 1
    msg = fake.slack_posts[0]
    assert "✅ <https://ir.visa.test/rules|Visa sets new merchant rules>" in msg
    assert "Visa new merchant rules explained" not in msg  # дубль склеен
    assert "dividend" not in msg
    assert "_Не удалось открыть: Profit.kz_" in msg
    saved = json.loads(state.read_text())
    assert set(saved["urls"]) == {
        "https://ir.visa.test/rules",
        "https://media.test/rules",
        "https://media.test/div",
        "https://kursiv.test/kz",
    }
    assert saved["last_run"].startswith("2026-12-18")

    # второй запуск: всё уже отправлено → «новостей нет», Gemini не вызывается
    code = nd.run(env, NOW + timedelta(hours=1), [OFFICIAL, MEDIA, KZ, BROKEN], state)
    assert code == 0
    assert "Новых новостей по теме за сутки нет" in fake.slack_posts[1]
    assert len(fake.gemini_calls) == 1


def test_run_post_empty_disabled(net, tmp_path):
    fake = net({MEDIA.url: rss([])})
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k", "POST_EMPTY": "0"}
    assert nd.run(env, NOW, [MEDIA], tmp_path / "s.json") == 0
    assert fake.slack_posts == []


def test_run_llm_down_warns_and_keeps_state(net, tmp_path):
    fake = net(feeds_for_run(), gemini=[FakeResponse(status=503, payload={})] * 7)
    state = tmp_path / "sent.json"
    code = nd.run({"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k"}, NOW, [OFFICIAL, MEDIA, KZ], state)
    assert code == 1
    assert len(fake.gemini_calls) == 7
    assert len(fake.slack_posts) == 1 and "Gemini недоступен" in fake.slack_posts[0]
    assert not state.exists()


def test_run_dry_run_prints_and_does_not_post(net, tmp_path, capsys):
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    state = tmp_path / "sent.json"
    code = nd.run({"DRY_RUN": "1", "GEMINI_API_KEY": "k"}, NOW, [OFFICIAL, MEDIA, KZ, BROKEN], state)
    assert code == 0
    assert fake.slack_posts == []
    assert "Visa sets new merchant rules" in capsys.readouterr().out
    assert not state.exists()


def test_ignore_state_only_in_dry_run(net, tmp_path, capsys):
    state = tmp_path / "sent.json"
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k"}
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))] * 2)
    assert nd.run(env, NOW, [OFFICIAL, MEDIA, KZ], state) == 0
    # без DRY_RUN флаг игнорируется: всё уже отправлено, Gemini не зовём
    assert nd.run({**env, "IGNORE_STATE": "1"}, NOW, [OFFICIAL, MEDIA, KZ], state) == 0
    assert len(fake.gemini_calls) == 1
    # с DRY_RUN — проверяем заново и печатаем, состояние не трогаем
    before = state.read_text()
    assert nd.run({**env, "IGNORE_STATE": "1", "DRY_RUN": "1"}, NOW, [OFFICIAL, MEDIA, KZ], state) == 0
    assert len(fake.gemini_calls) == 2
    assert "Visa sets new merchant rules" in capsys.readouterr().out
    assert state.read_text() == before


def test_run_requires_webhook_unless_dry_run(net, tmp_path):
    net({})
    assert nd.run({"GEMINI_API_KEY": "k"}, NOW, [], tmp_path / "s.json") == 2


# ---------------------------------------------------------------- ежедневный режим (DAILY)


def test_daily_waits_until_post_at_and_runs_once_per_day(net, monkeypatch, tmp_path):
    early = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)  # 06:00 по Астане
    clock = {"now": early}
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += timedelta(seconds=seconds)

    monkeypatch.setattr(nd, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(nd.time, "sleep", fake_sleep)
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    state = tmp_path / "sent.json"
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k", "DAILY": "1"}

    assert nd.run(env, early, [OFFICIAL, MEDIA, KZ], state) == 0
    # ждал до 10:05 (сбор), потом до 10:30 (отправка)
    assert sleeps[0] == pytest.approx((4 * 60 + 5) * 60)
    assert clock["now"] == datetime(2026, 12, 21, 5, 30, tzinfo=timezone.utc)
    assert len(fake.slack_posts) == 1
    saved = json.loads(state.read_text())
    assert saved["last_daily"] == "2026-12-21"

    # второй запуск по расписанию в тот же день — ничего не делает
    assert nd.run(env, clock["now"] + timedelta(hours=1), [OFFICIAL, MEDIA, KZ], state) == 0
    assert len(fake.slack_posts) == 1


def test_daily_late_start_posts_immediately(net, monkeypatch, tmp_path):
    late = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)  # 16:00 по Астане
    monkeypatch.setattr(nd, "utcnow", lambda: late)
    sleeps = []
    monkeypatch.setattr(nd.time, "sleep", sleeps.append)
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k", "DAILY": "1"}
    assert nd.run(env, late, [OFFICIAL, MEDIA, KZ], tmp_path / "s.json") == 0
    assert sleeps == [] and len(fake.slack_posts) == 1


def test_daily_ignored_in_dry_run(net, monkeypatch, tmp_path):
    monkeypatch.setattr(nd, "utcnow", lambda: NOW - timedelta(hours=3))
    sleeps = []
    monkeypatch.setattr(nd.time, "sleep", sleeps.append)
    net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    assert nd.run({"DRY_RUN": "1", "DAILY": "1", "GEMINI_API_KEY": "k"}, NOW - timedelta(hours=3), [OFFICIAL], tmp_path / "s.json") == 0
    assert sleeps == []


def test_daily_too_early_exits_without_posting(net, tmp_path):
    fake = net(feeds_for_run())
    early = datetime(2026, 12, 24, 19, 43, tzinfo=timezone.utc)  # 00:43 по Астане, до сбора больше 5 ч
    state = tmp_path / "s.json"
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k", "DAILY": "1"}
    assert nd.run(env, early, [OFFICIAL], state) == 0
    assert fake.slack_posts == [] and not state.exists()


def test_schedule_covers_any_github_delay_up_to_13_hours():
    """При любом опоздании GitHub от 0 до 13 ч хотя бы один cron стартует в окне 05:05–10:05 по Астане."""
    workflow = (nd.STATE_PATH.parent.parent / ".github/workflows/daily.yml").read_text(encoding="utf-8")
    crons = [(int(h), int(m)) for m, h in nd.re.findall(r'cron: "(\d+) (\d+) \* \* \*"', workflow)]
    assert crons
    target = nd.daily_target(datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc), nd.DEFAULT_POST_AT)
    latest = target - timedelta(minutes=nd.PREPARE_MINUTES)
    earliest = latest - timedelta(hours=nd.MAX_WAIT_HOURS)
    starts = [datetime(2026, 12, day, h, m, tzinfo=timezone.utc) for day in (24, 25) for h, m in crons]
    for delay in range(0, 13 * 60 + 1, 5):
        assert any(earliest <= s + timedelta(minutes=delay) <= latest for s in starts), f"опоздание {delay} мин"


# ---------------------------------------------------------------- память об отправленных темах


def test_sent_topics_are_remembered_and_repeats_dropped(net, tmp_path):
    state = tmp_path / "sent.json"
    env = {"SLACK_WEBHOOK_URL": WEBHOOK, "GEMINI_API_KEY": "k"}
    repeat = [
        {"id": "n1", "relevant": True, "tags": [], "kz": True, "summary": "Пересказ.", "repeat_of": "h1"},
        {"id": "n2", "relevant": True, "tags": [], "kz": True, "summary": "Новое.", "repeat_of": "h99"},
    ]
    other = nd.Source("Profit.kz", "https://profit.test/rss")
    feeds = {
        **feeds_for_run(),
        other.url: rss(
            [
                {"title": "Правила Visa для мерчантов: пересказ", "link": "https://profit.test/1"},
                {"title": "Visa назначила дату запуска", "link": "https://profit.test/2"},
            ]
        ),
    }
    fake = net(feeds, gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK)), FakeResponse(payload=gemini_payload(repeat))])
    assert nd.run(env, NOW, [OFFICIAL, MEDIA, KZ], state) == 0
    topics = json.loads(state.read_text())["topics"]
    # запоминаем только отправленное: без дублей и нерелевантных
    assert {t["title"] for t in topics} == {"Visa sets new merchant rules", "Visa запускает токенизацию в Казахстане"}
    assert {t["date"] for t in topics} == {"2026-12-18"}

    assert nd.run(env, NOW, [other], state) == 0
    prompt = fake.gemini_calls[1]["body"]["contents"][0]["parts"][0]["text"]
    assert "Visa sets new merchant rules" in prompt.split("Уже отправлено:")[1].split("Новости:")[0]
    assert "пересказ" not in fake.slack_posts[1]
    assert "Visa назначила дату запуска" in fake.slack_posts[1]  # неизвестный id повтора игнорируем


def test_topics_older_than_14_days_are_forgotten(tmp_path):
    path = tmp_path / "sent.json"
    path.write_text(
        json.dumps(
            {
                "urls": {},
                "topics": [
                    {"date": "2026-12-03", "title": "старая", "text": ""},
                    {"date": "2026-12-04", "title": "ещё помним", "text": ""},
                    {"title": "битая запись"},
                ],
            }
        )
    )
    assert [t["title"] for t in nd.load_state(path, NOW)["topics"]] == ["ещё помним"]


def test_ignore_state_compares_only_with_previous_days(net, tmp_path):
    state = tmp_path / "sent.json"
    topics = [{"date": "2026-12-17", "title": "ВЧЕРА", "text": ""}, {"date": "2026-12-18", "title": "СЕГОДНЯ", "text": ""}]
    state.write_text(json.dumps({"urls": {}, "topics": topics}))
    fake = net(feeds_for_run(), gemini=[FakeResponse(payload=gemini_payload(GEMINI_OK))])
    assert nd.run({"DRY_RUN": "1", "IGNORE_STATE": "1", "GEMINI_API_KEY": "k"}, NOW, [OFFICIAL, MEDIA, KZ], state) == 0
    prompt = fake.gemini_calls[0]["body"]["contents"][0]["parts"][0]["text"]
    assert "ВЧЕРА" in prompt and "СЕГОДНЯ" not in prompt
