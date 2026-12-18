# Дайджест новостей Visa и Mastercard для CNP Processing

Каждый день в 10:30 по Астане GitHub Actions собирает новости Visa и Mastercard из открытых RSS-лент.
Gemini отбирает те, что важны процессинговому центру processing.kz: правила и обязательные требования
платёжных систем, тарифы, безопасность, новые технологии, споры, а также новости Казахстана и региона.
К каждой новости он пишет краткое резюме на русском. Готовое сообщение уходит в Slack, в канал **#visa-mastercard-news**.

Порядок блоков в сообщении: сначала **Казахстан и регион**, потом **Мир**. Новости из официальных лент
Visa и Mastercard помечены ✅. Если какой-то источник не открылся, внизу будет строка «Не удалось открыть: …».

## Как это работает

1. **Сбор.** Скрипт читает RSS: Visa IR, Mastercard IR, Finextra, Payments Dive, Kursiv, Profit.kz и
   несколько поисковых запросов Google News (список в `SOURCES` в `news_digest.py`). Сайты не парсятся,
   блокировки не обходятся. Если источник упал, остальные всё равно обрабатываются.
2. **Фильтр.** Берутся новости не старше 36 часов. Из СМИ остаются только те, где упомянуты
   visa / mastercard / мастеркард / виза. Официальные ленты идут без фильтра. Казахстанские источники
   (Kursiv, Profit.kz, запрос про Нацбанк РК) пропускают и новости о картах и платежах без упоминания
   Visa/Mastercard: эквайринг, платёжные карты, процессинг, токенизация, QR-платежи, платёжные системы.
3. **Дедупликация.** URL нормализуется (без utm-меток и якорей) и сверяется с `state/sent.json`,
   где хранятся уже обработанные ссылки за 30 дней.
4. **Gemini** (`gemini-flash-latest`, бесплатный тариф) одним запросом на пакет из 40 новостей определяет:
   релевантна ли новость, 1–2 пометки (эмиссия / эквайринг / правила и тарифы / безопасность / технологии),
   относится ли она к Казахстану, резюме и дубли. Критерии отбора записаны в `PROMPT` в `news_digest.py`.
5. **Slack.** Сообщение отправляется через Incoming Webhook. Если новостей нет, приходит
   «Новых новостей по теме за сутки нет».
6. **Состояние.** Workflow коммитит обновлённый `state/sent.json`. Ежедневный коммит заодно не даёт
   GitHub отключить расписание после 60 дней без активности в репозитории.

Если Gemini недоступен (после повторов на 429/5xx), в Slack уходит предупреждение. Состояние при этом
не сохраняется, и новости попадут в следующий запуск.

## Настройка

### 1. Вебхук Slack

В приложении Slack **Visa-MC News** (api.slack.com/apps): Incoming Webhooks, вебхук для канала
`#visa-mastercard-news`, скопировать URL вида `https://hooks.slack.com/services/...`.

### 2. Ключ Gemini

Создать ключ на https://aistudio.google.com/apikey.

### 3. Секреты репозитория

GitHub: **Settings → Secrets and variables → Actions → New repository secret**:

| Имя | Значение |
|---|---|
| `SLACK_WEBHOOK_URL` | URL вебхука |
| `GEMINI_API_KEY` | ключ Gemini |

Или из терминала (значение вводится в скрытом приглашении и не попадает в историю):

```bash
gh secret set SLACK_WEBHOOK_URL --repo alibucci/visa-mc-news
gh secret set GEMINI_API_KEY --repo alibucci/visa-mc-news
```

Значения секретов не пишите в код, issues и чаты.

### 4. Права на запись

**Settings → Actions → General → Workflow permissions → Read and write permissions → Save.**
Без этого workflow не сможет закоммитить `state/sent.json`.

### 5. Необязательные переменные

**Settings → Secrets and variables → Actions → Variables**:

- `POST_EMPTY=0`: не писать в Slack, когда новостей нет;
- `GEMINI_MODEL`: другая модель Gemini вместо `gemini-flash-latest`.

## Запуск вручную

**Actions → Daily Visa/MC digest → Run workflow**. Галочка **dry_run** (включена по умолчанию) печатает
сообщение в лог шага «Build and send digest», ничего не отправляет и не сохраняет состояние.
Снимите галочку, чтобы отправить сообщение в Slack по-настоящему.

## Локально

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
DRY_RUN=1 GEMINI_API_KEY=... .venv/bin/python news_digest.py
```

## Файлы

- `news_digest.py`: весь код;
- `tests/`: тесты pytest, внешние вызовы замоканы;
- `state/sent.json`: уже обработанные ссылки (коммитит бот);
- `.github/workflows/daily.yml`: расписание и ручной запуск;
- `.github/workflows/tests.yml`: тесты на каждый push.
