# TODO / заметка: таймауты OTLP-экспорта в PostHog

Дата: 2026-12-06  
Статус: **анализ, без реализации** (решение по правкам — позже)  
Связанный код: `analytics.py` (`_init_logs`, `shutdown_analytics`), `tracing.py` (`init_tracing`, `shutdown_tracing`), `metrics.py` (`init_metrics`), `config.py` (`POSTHOG_*`, `TRACES_SAMPLE_RATIO`), `main.py` (порядок init/shutdown), `compose.vps.yml` (`stop_grace_period`)  
Источник: две записи из PostHog Live Logs, `2026-12-06T04:51:10Z` / `04:51:18Z`, `service.name=twitch-telegram-bot`, `service.version=dev`, `opentelemetry 1.45.2`

---

## Главный вывод

Это **не ошибки приложения** — это внутренний лог OTLP-экспортёра: одна пачка логов и одна пачка спанов не уехали в PostHog за 10-секундный дедлайн и были выброшены. Бот при этом работал; телеметрия за окно ~20 с потеряна (до 512 записей логов и до 512 спанов).

Окно было **транзиентным**, а не поломкой конфигурации: обе записи об ошибке всё-таки доехали до PostHog через 12–19 с, то есть эндпоинт восстановился. Причина — 429/5xx от PostHog или кратковременный сбой egress с VPS; точный код ответа без серверных логов не подтверждён.

Логи упали на 8 с раньше спанов только потому, что у логов интервал батча 1 с, у спанов — 5 с. Оба экспортёра ходят в один `POSTHOG_HOST`, поэтому падают синхронно.

---

## Что именно печатает сообщение

`opentelemetry/exporter/otlp/common/http.py:221` (`_OTLPHTTPClient.export`):

| Параметр | Значение в 1.45.2 | Где |
|---|---|---|
| Дедлайн на весь экспорт | **10 с** (`_DEFAULT_TIMEOUT`) | `exporter/otlp/common/http.py:31` |
| Попытки | **6** (`_MAX_RETRIES`) | `exporter/otlp/common/http.py:30` |
| Backoff | `2**retry × jitter(0.8–1.2)` → 1 с, 2 с, 4 с… | `exporter/otlp/common/http.py:139` |
| Повторяемые ответы | **429 / 502 / 503 / 504** + ошибки соединения | `exporter/otlp/common/http.py:36-44` |
| `Retry-After` | берётся из заголовка; если больше остатка дедлайна — падение сразу, без WARNING «Transient error» | `exporter/otlp/common/http.py:196,221` |
| Интервал батча логов | **1 с**, до 512 записей, очередь 2048 | `sdk/_logs/_internal/export/__init__.py:53-56` |
| Интервал батча спанов | **5 с**, до 512 спанов, очередь 2048 | `sdk/trace/export/__init__.py:41-44` |
| Сжатие | по умолчанию `none` (несжатый protobuf) | `exporter/otlp/proto/http/_common/__init__.py:170` |

В 10-секундный дедлайн реально влезает 2–3 попытки. Слово «shutdown» в тексте — это перечисление всех причин одной строкой SDK (`retry + 1 == _MAX_RETRIES or backoff > deadline or shutdown_event.is_set()`), а не признак остановки процесса.

---

## Таймлайн (доказательство транзиентности)

| сигнал | `timestamp` (создана запись) | `observed_timestamp` (принята PostHog) | задержка |
|---|---|---|---|
| `Failed to export logs batch…` | 04:51:10.394Z | 04:51:29.187Z | +18.8 с |
| `Failed to export spans batch…` | 04:51:18.325Z | 04:51:30.632Z | +12.3 с |

Отсюда:

1. Процесс был жив как минимум до 04:51:30 и успешно выгрузил эти записи — значит, это не SIGKILL при деплое и не постоянная недоступность PostHog.
2. Оба сигнала упали в одном окне → общая причина одна: `https://us.i.posthog.com` (rate limit / кратковременный сбой / egress VPS), а не отдельный экспортёр.

---

## Что в репозитории повышает вероятность таких окон

| # | Фактор | Где | Эффект |
|---|---|---|---|
| 1 | `TRACES_SAMPLE_RATIO = 1.0` | `config.py:169` | Спан на каждый `requests`-вызов, каждый вызов Telegram Bot API и каждый job (`tracing.py:166-260`) → большие батчи, дольше аплоад, выше шанс упереться в дедлайн и в лимиты ингеста |
| 2 | Нет сжатия OTLP | `analytics.py:150`, `tracing.py:135`, `metrics.py:59` | Несжатый protobuf на исходящем канале VPS — прямой путь к таймаутам |
| 3 | Петля обратной связи в логах | `analytics.py:160` | `LoggingHandler` на корневом логгере ловит и **сам экспортёр**: его `Transient error … retrying` (WARNING) и `Failed to export …` (ERROR) уходят обратно в тот же OTLP-пайплайн. Оба разбираемых события попали в PostHog именно так (`instrumentation_scope = opentelemetry.exporter.otlp.proto.http._log_exporter@`) — телеграмма о сбое телеграфа едет по сломанному телеграфу |
| 4 | Три экспортёра в один хост | logs/traces/metrics | При проблеме на стороне PostHog упираются в лимиты синхронно, каждая со своей сессией и дедлайном |
| 5 | Shutdown не влезает в grace | `compose.vps.yml:52` (`stop_grace_period: 25s`), `main.py:49-50`, `analytics.py:179-186`, `tracing.py:293-298` | `shutdown_tracing()` → `force_flush()` (до 30 с) → `shutdown_analytics()` → `force_flush()` (до 30 с): в худшем случае 60 с > 25 с → SIGKILL посреди флаша. В деплой даст такие же сообщения, но с настоящей причиной «shutdown» |

---

## Предлагаемые правки (по убыванию эффекта, ещё не сделано)

1. `OTEL_EXPORTER_OTLP_COMPRESSION=gzip` в `.env` — включает gzip для всех трёх экспортёров без правок кода (аргумент `compression=None` → читается из env).
2. `TRACES_SAMPLE_RATIO=0.1–0.2` в `.env` — самый большой рычаг по объёму (сейчас 1.0).
3. Не отправлять в OTLP собственные логи SDK: фильтр на `LoggingHandler`, отбрасывающий записи с `record.name.startswith("opentelemetry.exporter")` (`analytics.py:160`). Убирает петлю и шум, stdout-логи остаются.
4. Уложить shutdown в 25 с: `force_flush(timeout_millis=8000)` для обоих провайдеров и/или флашить их параллельно вместо дефолтных 30 с каждый.
5. Опционально: явный `timeout` экспортёрам (например, 5 с), чтобы при недоступном PostHog пачки отбрасывались быстрее и не задерживали очередь.
6. Диагностика на будущее: при разборе искать рядом по времени WARNING `Transient error … retrying in …` — в нём будет код ответа/ошибка соединения.

---

## Чеклист

- [ ] Решить, нужны ли правки вообще (окно было ~20 с, потеря — 2 пачки)
- [ ] `.env`: `OTEL_EXPORTER_OTLP_COMPRESSION=gzip`
- [ ] `.env`: снизить `TRACES_SAMPLE_RATIO`
- [ ] `analytics.py`: фильтр на `LoggingHandler` для `opentelemetry.exporter.*`
- [ ] `analytics.py` / `tracing.py`: `force_flush` с таймаутом < `stop_grace_period`
- [ ] (опционально) явный `timeout=` у `OTLPLogExporter` / `OTLPSpanExporter` / `OTLPMetricExporter`
- [ ] После правок — перезапуск на VPS и проверка, что сообщения `Failed to export … batch` больше не появляются при недоступном PostHog
