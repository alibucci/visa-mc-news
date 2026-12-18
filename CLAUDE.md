# CLAUDE.md: контекст проекта

Отвечай по-русски.

## Задача

Ежедневный дайджест новостей Visa и Mastercard про физлиц (держатели карт) и эквайринг (мерчанты)
для команды CNP Processing (Казахстан). Короткий текст со ссылками отправляется в Slack.

## Решения (согласованы)

- **Хостинг:** GitHub Actions, публичный репозиторий https://github.com/alibucci/visa-mc-news.
  Расписание: cron `30 5 * * *` = 10:30 по Астане. Плюс ручной запуск `workflow_dispatch` с галочкой `dry_run`.
- **Slack:** ТОЛЬКО канал #visa-mastercard-news через Incoming Webhook (приложение «Visa-MC News»).
  Секрет `SLACK_WEBHOOK_URL`. Другие каналы не трогать.
- **Охват:** мировые новости и новости, влияющие на Казахстан. В сообщении сначала блок
  «Казахстан и регион», потом «Мир».
- **Источники:** только открытые RSS. Без парсинга сайтов и без обхода блокировок
  (никаких прокси, stealth-браузеров и подмены User-Agent).
  * Visa IR: https://investor.visa.com/rss/PressRelease.aspx?LanguageId=1&CategoryWorkflowId=00000000-0000-0000-0000-000000000000&tags=
  * Mastercard IR: https://investor.mastercard.com/rss/PressRelease.aspx?LanguageId=1&CategoryWorkflowId=00000000-0000-0000-0000-000000000000&tags=
  * Finextra: https://www.finextra.com/rss/headlines.aspx
  * Payments Dive: https://www.paymentsdive.com/feeds/news/
  * Kursiv: https://kz.kursiv.media/feed/
  * Profit.kz: https://profit.kz/rss/
  * Google News RSS: `https://news.google.com/rss/search?q=<запрос>+when:2d&hl=..&gl=..&ceid=..`.
    Запросы: "Visa newsroom announces", "Mastercard announces", "Visa OR Mastercard acquiring merchants",
    "Visa OR Mastercard Kazakhstan", "Visa OR Mastercard Казахстан" (hl=ru, gl=KZ, ceid=KZ:ru),
    "Visa OR Mastercard Central Asia".
  * Для СМИ сначала фильтр по словам visa/mastercard/мастеркард/виза. Официальные ленты идут без фильтра.
  * Окно свежести 36 часов. Если источник упал, остальные всё равно обрабатываются, а внизу сообщения
    пишется «Не удалось открыть: ...».
- **LLM:** Gemini, бесплатный тариф, модель `gemini-flash-latest`, REST `generateContent`,
  `responseMimeType: application/json`. Секрет `GEMINI_API_KEY`. Один запрос на все новости (батчи по 40).
  Параметр `temperature` НЕ передавать: в новых моделях Gemini он устарел.
  Для каждой новости модель возвращает: `relevant` (о Visa/MC И про физлиц или эквайринг; отчётность,
  дивиденды, конференции для инвесторов, спонсорство, назначения, въездные визы = false), `category`
  ("физлица"/"эквайринг"/"физлица и эквайринг"), `kz` (про Казахстан/ЦА/СНГ или глобальное изменение
  правил и тарифов, которое затронет KZ), `summary` (1–2 предложения на русском: что произошло и почему
  это важно эквайеру или эмитенту), `same_as` (id дубля). Из дублей оставлять официальный источник
  и помечать его ✅. При ошибке 429 или 5xx повтор с паузой. Если LLM недоступен, отправить в Slack
  предупреждение и не сохранять состояние.
- **Дедупликация:** `state/sent.json` (нормализованные URL без utm-меток, хранятся 30 дней). Workflow каждый
  день коммитит этот файл (`permissions: contents: write`); поле `last_run` меняется при каждом запуске,
  поэтому коммит есть всегда. Это же не даёт GitHub отключить cron через 60 дней без активности.
- Если новостей нет, писать «Новых новостей по теме за сутки нет» (переменная `POST_EMPTY=0` отключает).
- **Стек:** Python 3.12, feedparser, requests. `DRY_RUN=1` печатает сообщение вместо отправки.
  Тесты pytest с замоканными внешними вызовами. README на русском с инструкцией по настройке.

## Правила работы

- Значения секретов никогда не писать в код, коммиты и чат.
- Перед коммитом прогонять `.venv/bin/pytest -q`.
- Новые источники добавлять только как открытые RSS в `SOURCES` (`news_digest.py`).

## Заметки

- Первый dry-run в GitHub Actions (18.12.2026): Visa IR отвечает 403 и из GitHub, поэтому стабильно
  попадает в «Не удалось открыть». Finextra из GitHub открывается (локально был 403). Обходить блокировку
  нельзя; официальные новости Visa пока приходят через Google News («Visa newsroom announces»).
- Gemini на бесплатном тарифе часто отвечает 503 «high demand», поэтому до 7 попыток с паузами до 120 с.
