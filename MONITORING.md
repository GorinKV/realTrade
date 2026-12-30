# Мониторинг торгового контура в Пантеоне

Документ описывает, как realTrade подключён к стеку `/srv/pantheon`
(Prometheus + Alertmanager + Grafana), что именно измеряется, когда срабатывают
алерты и как это проверить/починить.

## Схема

```
cron *    trade_metrics.py ──► /srv/pantheon/metrics/trade.prom
                                        │
                          node_exporter (veles-host, textfile)
                                        │  :9101/metrics
                                  Prometheus (Симаргл)
                                   │            │
                          rules/trading.rules.yml
                                   │            │
                            Grafana        Alertmanager
                        «Торговля»      service="trading" → Telegram
```

Ключевое: экспортёр не поднимает свой HTTP-порт. Он пишет текстовый файл в
формате Prometheus, а штатный `node_exporter` на хосте читает его
textfile-коллектором. Это дешевле и надёжнее отдельного сервиса.

## Компоненты

| Файл / объект | Что делает |
|---|---|
| `/home/kvg/realTrade/trade_metrics.py` | собирает метрики (Finam REST, systemd, mtime файлов, журнал) и атомарно пишет `trade.prom` |
| `/srv/pantheon/metrics/trade.prom` | файл метрик (каталог 755, файл 644 — его читает `nobody` из контейнера) |
| `docker-compose.override.yml` → `veles-host` | флаг `--collector.textfile.directory=/host/srv/pantheon/metrics` |
| `/srv/pantheon/rules/trading.rules.yml` | 12 алертов торгового контура |
| `/srv/pantheon/grafana/dashboards/trading.json` | дашборд «Торговля — realTrade», uid `trading-overview` |
| `/srv/pantheon/alertmanager.yml` | маршрут `service="trading"` → Telegram, остальное → UI |
| `control_positions_futures.heartbeat`, `control_positions_stocks.heartbeat` | раздельные отметки успешного прогона `control_positions.py`: минутный `--futures-only` и 30-минутный `--stocks-only` (JSON: время, режим `futures`/`stocks`/`all`, счёт, позиции, заявки); ручной запуск без флагов обновляет оба |
| `crontab -l` (kvg) | `* * * * * … flock -n … trade_metrics.py` (раз в минуту для свежего PnL); `* * * * * … control_positions.py --futures-only` и `*/30 … --stocks-only` (общий flock); `20 * * * * … generate_analysis_report.py` |

## Метрики

Все метрики имеют префикс `trade_`. Константные лейблы экспортёра:
`mythos="veles"`, `service="trading"`. При скрейпе через `veles-host` лейбл
`mythos` конфликтует с лейблом таргета (`svarog`) и Prometheus переименовывает
его в `exported_mythos`; алерты при этом получают `mythos="veles"` из правил.

### Счёт и позиции

| Метрика | Смысл |
|---|---|
| `trade_api_up` | Finam REST ответил (1) или нет (0) |
| `trade_api_latency_seconds` | время ответа `/accounts/{id}` |
| `trade_equity_rub` | стоимость портфеля, ₽ |
| `trade_cash_rub` | свободные рубли |
| `trade_unrealized_pnl_rub` | нереализованный PnL открытых позиций, ₽ |
| `trade_position_notional_rub` | суммарный номинал позиций по текущим ценам, ₽ |
| `trade_positions_open` | число ненулевых позиций |
| `trade_orders_active` | число активных заявок |
| `trade_position_value_rub{symbol}` | стоимость позиции, ₽ |
| `trade_position_pnl_rub{symbol}` | PnL позиции, ₽ |
| `trade_positions_protected` | позиции, полностью покрытые стоп-лоссом (`quantity_sl` ≥ размера позиции) |
| `trade_positions_unprotected` | позиции без стопа **или** с частичным покрытием |
| `trade_positions_partial` | позиции, где стоп закрывает только часть объёма |

Защита считается по активным SLTP-заявкам: суммируется `quantity_sl` по бумаге
(суффикс площадки отбрасывается, `SBER` = `SBER@MISX`), тейк-профит защитой не
считается. Позиция с частичным покрытием попадает и в `partial`, и в
`unprotected`: остаток без стопа — риск, а не защита.

### Задачи и сервисы

| Метрика | Смысл |
|---|---|
| `trade_job_last_success_timestamp_seconds{task}` | mtime результата задачи: `evening_report` (последний любой), `evening_morning`, `evening_interim`, `evening_full`, `analysis`, `trade_journal`, `trailing`, `autotrade_decisions` |
| `trade_job_age_seconds{task}` | сколько секунд назад задача обновляла результат |
| `trade_systemd_up{unit}` | `systemctl is-active` для `atr-report`, `universal-bot` |
| `trade_systemd_restarts_total{unit}` | `NRestarts` юнита с загрузки |
| `trade_http_up{target="atr-report"}` | HTTPS `https://127.0.0.1:9443/docs` отвечает |
| `trade_http_latency_seconds{target}` | время ответа ATR-сервиса |
| `trade_exporter_last_run_timestamp_seconds` | когда сам экспортёр последний раз отработал |

### Живость торговых сервисов и MCP

| Метрика | Смысл |
|---|---|
| `trade_service_up{component="stops_futures"}` | 1, если `control_positions_futures.heartbeat` моложе 5 минут |
| `trade_service_up{component="stops_stocks"}` | 1, если `control_positions_stocks.heartbeat` моложе 45 минут |
| `trade_service_up{component="analysis"}` | 1, если `analysis_latest.md` моложе 2 часов |
| `trade_service_up{component="density_autotrade"}` | 1, если `density_state.json` (минутный цикл `density_autotrade.py`) моложе 5 минут |
| `trade_service_age_seconds{component}` | возраст доказательства жизни, сек |
| `trade_mcp_up{target="finam"}` | HTTPS-шлюз `https://ai.finam.ru/mcp` отвечает |
| `trade_mcp_up{target="tbank"}` | локальный `tinvest-mcp` стартует и отвечает на `initialize` |
| `trade_mcp_latency_seconds{target}` | длительность пробы MCP, сек |

Как устроены пробы:

- **Стопы.** `control_positions.py` работает в двух cron-режимах и пишет
  **раздельные** heartbeat-файлы, чтобы режимы не маскировали падение друг
  друга:
  - `--futures-only` каждую минуту (фьючерсы, шаги трейлинга Si 100 пп /
    BR 10 пп) → `control_positions_futures.heartbeat`, порог **5 минут**
    (5 пропущенных минутных прогонов). На дашборд выведены **только акции**;
    падение фьючерсного режима поднимает critical-алерт
    `TradeFuturesStopsStale`, который уходит в Telegram (`service="trading"`);
  - `--stocks-only` каждые 30 минут (акции: стопы, TP 2.5 ATR, трейлинг) →
    `control_positions_stocks.heartbeat`, порог **45 минут** (один пропуск
    30-минутного cron + запас 15 минут) — это плитка «Стопы и трейлинг
    (акции)» на дашборде;
  - ручной запуск без флагов (`all`) обновляет оба файла, чтобы ручной прогон
    не выглядел как «cron молчит».
  Падение посередине прогона оставляет старый файл — метрика гаснет.
- **Анализ и сделки.** `generate_analysis_report.py` (cron в :20 каждый час)
  перезаписывает `analysis_latest.md`; порог 2 часа = один пропуск прощаем,
  два подряд — нет.
- **MCP Финама.** `GET https://ai.finam.ru/mcp`; ответ 401/403 — нормальный
  признак жизни (шлюз требует OAuth-токен), «нет» ставится только при сетевой
  ошибке или 5xx.
- **MCP Т-Банка.** Экспортёр запускает `/home/kvg/tinvest-mcp/.venv/bin/tinvest-mcp`
  дочерним процессом с теми же `TINVEST_MCP_CONFIG` / `.env` / state-dir, что и
  OpenCode, отправляет JSON-RPC `initialize` и ждёт ответ до 12 с. После ответа
  процесс гасится. Проба занимает ~3–8 с, поэтому весь экспортёр идёт ~10 с.

Метрики с лейблом `component` (а не `service`) намеренно: `service="trading"` —
константный лейбл всех торговых метрик, второй лейбл `service` сделал бы
экспозицию невалидной (дубль имени лейбла).

### Журнал сделок

| Метрика | Смысл |
|---|---|
| `trade_journal_deals_total` | число FIFO-пар в `trade_journal.csv` |
| `trade_journal_net_total_rub` | накопленный net за всё время, ₽ |
| `trade_journal_commission_total_rub` | накопленная фактическая комиссия, ₽ |
| `trade_journal_last_day_net_rub` | net последнего дня в журнале, ₽ |

Журнал обновляется cron-задачей в 00:05 (МСК, после полного отчёта за день), поэтому «последний день» — это
последняя завершённая сессия, а не текущая. Отчёты идут в 06:50, 18:55 и 23:55
МСК; при сбое Finam API отчёт и журнал повторяются до 3 раз с паузой 60 с
(`--attempts 3 --retry-delay 60`), а вывод cron пишется в
`evening_report.cron.log` / `trade_journal.cron.log` в `/home/kvg/realTrade`.

## Дашборд «Обзор Пантеона»

`grafana/dashboards/pantheon-overview.json`, uid `pantheon-overview`.
Раскладка сверху вниз:

| Ряд | Панели |
|---|---|
| 1 | «Дыхание Пантеона» (все цели `up`) и запросы к шлюзу Перуна |
| 2 | счёт: equity, свободный кэш, текущая прибыль, сделки защищены/без стопа |
| 3 | живость: MCP Finam, MCP T-Bank, стопы и трейлинг, анализ и сделки |
| 4 | занятая память сервера и живость каналов Стрибога |
| 5 | загрузка CPU и свободное место на корне |

Плитки живости окрашивают фон: зелёный `ЖИВ`, красный `НЕТ`.

## Алерты (`rules/trading.rules.yml`)

| Алерт | Условие | Severity | Что значит |
|---|---|---|---|
| `TradeApiDown` | `trade_api_up == 0` 5 мин | critical | Finam недоступен: нет котировок/счёта/заявок |
| `TradeServiceDown` | `trade_systemd_up == 0` 2 мин | critical | упал `atr-report` или `universal-bot` |
| `TradeAtrReportDown` | `trade_http_up{target="atr-report"} == 0` 10 мин | warning | HTTPS-сервис ATR не отвечает |
| `TradeMetricsStale` | `time() - node_textfile_mtime_seconds{file=~".*/trade\\.prom"} > 900` 5 мин | critical | cron экспортёра не выполняется или падает |
| `TradeMorningReportStale` | возраст `evening_morning` > 26 ч, 30 мин | warning | не отработал cron 06:50 (утренний отчёт); ошибки — в `evening_report.cron.log` |
| `TradeInterimReportStale` | возраст `evening_interim` > 26 ч, 30 мин | warning | не отработал cron 18:55 (промежуточный, до вечерней сессии) |
| `TradeFullReportStale` | возраст `evening_full` > 26 ч, 30 мин | warning | не отработал cron 23:55 (полный за день, после вечерней сессии) |
| `TradeJournalStale` | возраст `trade_journal` > 26 ч, 30 мин | warning | cron 00:05 не отработал; ошибки — в `trade_journal.cron.log` |
| `TradeEquityDrawdown7d` | `equity / max_over_time(equity[7d]) < 0.9` 15 мин | warning | просадка портфеля больше 10% за неделю |
| `TradeMcpFinamDown` | `trade_mcp_up{target="finam"} == 0` 15 мин | warning | шлюз `ai.finam.ru/mcp` не отвечает: нет данных Финама |
| `TradeMcpTBankDown` | `trade_mcp_up{target="tbank"} == 0` 15 мин | warning | `tinvest-mcp` не стартует или не отвечает на `initialize` |
| `TradeFuturesStopsStale` | `trade_service_up{component="stops_futures"} == 0` 5 мин | critical | минутный cron фьючерсов не ходит: стопы/трейлинг фьючерсов не переставляются; уходит в Telegram (на дашборде плитки нет намеренно) |
| `TradeStocksStopsStale` | `trade_service_up{component="stops_stocks"} == 0` 15 мин | critical | 30-минутный cron акций не ходит (heartbeat старше 45 мин): стопы/трейлинг акций не переставляются |
| `TradeAnalysisServiceStale` | `trade_service_up{component="analysis"} == 0` 30 мин | warning | анализ и автоторговля стоят: новые сделки не открываются |

Порог 26 часов выбран намеренно: отчёт строится дважды в сутки, поэтому
одиночный сбой не должен поднимать тревогу, а два подряд — должны.

## Доставка

- `route` с `service="trading"` → receiver `telegram-trading`;
- Telegram-бот и чат берутся из `/opt/app/telegram.local.json` и вписаны в
  `alertmanager.yml`; файл имеет режим `640 kvg:nogroup`, потому что контейнер
  работает под `nobody`;
- `send_resolved: true` — при восстановлении придёт ✅;
- остальные тревоги Пантеона в Telegram не уходят, только в UI `:9093`.

## Проверка

```bash
# экспортёр и файл
/opt/app/venv/bin/python3 /home/kvg/realTrade/trade_metrics.py
curl -s http://127.0.0.1:9101/metrics | grep '^trade_' | head

# плитки счёта и живости
grep -E '^trade_(mcp|service|positions_protected|positions_unprotected)' \
  /srv/pantheon/metrics/trade.prom
cat /home/kvg/realTrade/control_positions_futures.heartbeat
cat /home/kvg/realTrade/control_positions_stocks.heartbeat

# Prometheus видит метрики и правила
curl -s --get --data-urlencode 'query=trade_equity_rub' http://localhost:9090/api/v1/query
docker exec simargl-collector promtool check rules /etc/prometheus/rules/trading.rules.yml

# Alertmanager: конфиг и доставка
docker exec simargl-alert amtool check-config /etc/alertmanager/alertmanager.yml
curl -s http://localhost:9093/metrics | grep 'notifications_total{integration="telegram"}'

# ручной тест тревоги
curl -X POST http://localhost:9093/api/v2/alerts -H 'Content-Type: application/json' -d \
  '[{"labels":{"alertname":"Test","service":"trading","severity":"warning"},"annotations":{"summary":"тест"}}]'
```

## Известный фон

В Пантеоне есть старые недоступные цели, не связанные с торговлей:
`perun-host:9101` и `stribog-link:9100` (DNS не резолвится), `perun-auth:9100`
(authelia отдаёт 404 на `/metrics`). Они шумят только в UI и не влияют на
торговые алерты.
