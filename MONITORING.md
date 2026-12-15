# Мониторинг торгового контура в Пантеоне

Документ описывает, как realTrade подключён к стеку `/srv/pantheon`
(Prometheus + Alertmanager + Grafana), что именно измеряется, когда срабатывают
алерты и как это проверить/починить.

## Схема

```
cron */5  trade_metrics.py ──► /srv/pantheon/metrics/trade.prom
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
| `/srv/pantheon/rules/trading.rules.yml` | 7 алертов торгового контура |
| `/srv/pantheon/grafana/dashboards/trading.json` | дашборд «Торговля — realTrade», uid `trading-overview` |
| `/srv/pantheon/alertmanager.yml` | маршрут `service="trading"` → Telegram, остальное → UI |
| `crontab -l` (kvg) | `*/5 * * * * … trade_metrics.py` |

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

### Задачи и сервисы

| Метрика | Смысл |
|---|---|
| `trade_job_last_success_timestamp_seconds{task}` | mtime результата задачи: `evening_report`, `analysis`, `trade_journal`, `trailing`, `autotrade_decisions` |
| `trade_job_age_seconds{task}` | сколько секунд назад задача обновляла результат |
| `trade_systemd_up{unit}` | `systemctl is-active` для `atr-report`, `universal-bot` |
| `trade_systemd_restarts_total{unit}` | `NRestarts` юнита с загрузки |
| `trade_http_up{target="atr-report"}` | HTTPS `https://127.0.0.1:9443/docs` отвечает |
| `trade_http_latency_seconds{target}` | время ответа ATR-сервиса |
| `trade_exporter_last_run_timestamp_seconds` | когда сам экспортёр последний раз отработал |

### Журнал сделок

| Метрика | Смысл |
|---|---|
| `trade_journal_deals_total` | число FIFO-пар в `trade_journal.csv` |
| `trade_journal_net_total_rub` | накопленный net за всё время, ₽ |
| `trade_journal_commission_total_rub` | накопленная фактическая комиссия, ₽ |
| `trade_journal_last_day_net_rub` | net последнего дня в журнале, ₽ |

Журнал обновляется cron-задачей в 19:05, поэтому «последний день» — это
последняя завершённая сессия, а не текущая.

## Алерты (`rules/trading.rules.yml`)

| Алерт | Условие | Severity | Что значит |
|---|---|---|---|
| `TradeApiDown` | `trade_api_up == 0` 5 мин | critical | Finam недоступен: нет котировок/счёта/заявок |
| `TradeServiceDown` | `trade_systemd_up == 0` 2 мин | critical | упал `atr-report` или `universal-bot` |
| `TradeAtrReportDown` | `trade_http_up{target="atr-report"} == 0` 10 мин | warning | HTTPS-сервис ATR не отвечает |
| `TradeMetricsStale` | `time() - node_textfile_mtime_seconds{file=~".*/trade\\.prom"} > 900` 5 мин | critical | cron экспортёра не выполняется или падает |
| `TradeEveningReportStale` | возраст `evening_report` > 26 ч, 30 мин | warning | пропущены оба запуска 06:50/19:00 |
| `TradeJournalStale` | возраст `trade_journal` > 26 ч, 30 мин | warning | cron 19:05 не отработал |
| `TradeEquityDrawdown7d` | `equity / max_over_time(equity[7d]) < 0.9` 15 мин | warning | просадка портфеля больше 10% за неделю |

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
