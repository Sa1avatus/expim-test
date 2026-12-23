# Задание 1. Архитектура и структура данных

## 1. Архитектурная схема

```mermaid
flowchart LR
    subgraph Sources[Источники]
        OZ[Ozon Seller API]
        WB[Wildberries API]
        MAN[Ручной ввод / 1С / Excel]
    end
    subgraph Ingest[Слой интеграции]
        CONN[Коннекторы: Ozon, WB\nпо одному интерфейсу]
        RAW[(raw_events\nсырые ответы + хэш)]
        NORM[Нормализатор\nмаппинг SKU, валюты, статусов]
    end
    subgraph Core[Ядро: единые данные]
        CAT[(Каталог: products,\nlistings)]
        OPS[(Операции: purchases, sales,\nreturns, expenses)]
        LED[(stock_movements +\nfifo_allocations)]
        FIN[(Финансовые проводки\nledger_entries)]
    end
    subgraph Calc[Расчёты]
        FIFO[FIFO-движок\nпересчёт с даты изменения]
        MART[Витрины / материализованные\nпредставления отчётов]
    end
    subgraph Mods[Модули — читают ядро, не меняют его схему]
        UI[Веб-аналитика]
        AI[ИИ-ассистенты / агенты]
        AUTO[Автоматизация процессов]
        PROC[Закупки]
    end
    OZ --> CONN
    WB --> CONN
    MAN --> NORM
    CONN --> RAW --> NORM --> OPS
    CAT --- OPS
    OPS --> FIFO --> LED --> FIN --> MART
    MART --> UI
    MART --> AI
    OPS --> AUTO
    PROC --> OPS
    OPS -. событие operation.changed .-> FIFO
```

## 2. Сущности и связи

```mermaid
erDiagram
    products ||--o{ product_listings : "разные ID на площадках"
    products ||--o{ purchase_lines : ""
    purchases ||--|{ purchase_lines : ""
    purchase_lines ||--o{ stock_movements : "партия = FIFO-слой"
    products ||--o{ sale_lines : ""
    sales ||--|{ sale_lines : ""
    sale_lines ||--o{ fifo_allocations : "списание"
    purchase_lines ||--o{ fifo_allocations : "из какой партии"
    sales ||--o{ returns : ""
    sales ||--o{ expenses : "прямые расходы"
    channels ||--o{ product_listings : ""
    channels ||--o{ sales : ""
    expenses }o--|| expense_types : ""
    sync_runs ||--o{ raw_events : ""
    raw_events ||--o| sales : "источник"
```

## 3. SQL-структура (целевая, PostgreSQL)

```sql
CREATE TABLE channels (code TEXT PRIMARY KEY, name TEXT NOT NULL);           -- ozon, wb, ...
CREATE TABLE products (id BIGSERIAL PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL);
CREATE TABLE product_listings (                       -- один товар — разные ID на площадках
  product_id BIGINT REFERENCES products, channel TEXT REFERENCES channels,
  external_id TEXT NOT NULL, PRIMARY KEY (channel, external_id));

CREATE TABLE purchases (id BIGSERIAL PRIMARY KEY, doc_date DATE NOT NULL, supplier TEXT, currency CHAR(3) DEFAULT 'RUB');
CREATE TABLE purchase_lines (                         -- партия: цена фиксируется здесь
  id BIGSERIAL PRIMARY KEY, purchase_id BIGINT REFERENCES purchases,
  product_id BIGINT REFERENCES products, qty INT CHECK (qty > 0),
  unit_cost NUMERIC(14,2) NOT NULL);

CREATE TABLE sales (
  id BIGSERIAL PRIMARY KEY, channel TEXT REFERENCES channels, external_id TEXT NOT NULL,
  sold_at TIMESTAMPTZ NOT NULL, source_version INT NOT NULL DEFAULT 1,
  UNIQUE (channel, external_id));                     -- идемпотентность загрузки
CREATE TABLE sale_lines (id BIGSERIAL PRIMARY KEY, sale_id BIGINT REFERENCES sales,
  product_id BIGINT REFERENCES products, qty INT, unit_price NUMERIC(14,2));
CREATE TABLE returns (id BIGSERIAL PRIMARY KEY, sale_line_id BIGINT REFERENCES sale_lines,
  returned_at TIMESTAMPTZ, qty INT, restock BOOLEAN);   -- restock=true возвращает партию на склад

CREATE TABLE expense_types (code TEXT PRIMARY KEY, name TEXT);  -- commission, logistics, ads, ...
CREATE TABLE expenses (id BIGSERIAL PRIMARY KEY, channel TEXT, expense_type TEXT REFERENCES expense_types,
  sale_line_id BIGINT NULL REFERENCES sale_lines,       -- NULL = общий расход, распределяется правилом
  product_id BIGINT NULL, period_date DATE NOT NULL, amount NUMERIC(14,2) NOT NULL,
  external_id TEXT, UNIQUE (channel, expense_type, external_id));

CREATE TABLE stock_movements (id BIGSERIAL PRIMARY KEY, product_id BIGINT, moved_at TIMESTAMPTZ,
  qty INT, kind TEXT CHECK (kind IN ('purchase','sale','return','writeoff')), ref_line_id BIGINT);
CREATE TABLE fifo_allocations (                         -- результат расчёта, пересобирается движком
  sale_line_id BIGINT REFERENCES sale_lines, purchase_line_id BIGINT REFERENCES purchase_lines,
  qty INT, unit_cost NUMERIC(14,2), PRIMARY KEY (sale_line_id, purchase_line_id));

CREATE TABLE sync_runs (id BIGSERIAL PRIMARY KEY, channel TEXT, kind TEXT, period_from DATE, period_to DATE,
  started_at TIMESTAMPTZ, status TEXT, rows_received INT, rows_expected INT);
CREATE TABLE raw_events (id BIGSERIAL PRIMARY KEY, sync_run_id BIGINT REFERENCES sync_runs,
  channel TEXT, external_id TEXT, payload JSONB, payload_hash TEXT, received_at TIMESTAMPTZ);
```

Прототип (`app.py`) использует упрощённый поднабор: `products`, `product_listings`, `purchases` (партия = строка),
`sales`, `sale_expenses`; FIFO-распределение считается на лету.

## 4. Как связаны поступления, товары, продажи и деньги

* **Поступление** создаёт партию (`purchase_line`) с фиксированной ценой — это FIFO-слой.
* **Продажа** (`sale_line`) на площадке идентифицирует товар через `product_listings` (внешний ID → внутренний товар).
* **FIFO-движок** сопоставляет продажи и партии → `fifo_allocations` (сколько штук из какой партии по какой цене). Сумма аллокаций = себестоимость продажи.
* **Возврат** с `restock=true` возвращает штуки в ту же партию (аллокация уменьшается), иначе — списание.
* **Расходы** привязаны к строке продажи или (общие) распределяются правилом пропорционально выручке/штукам.
* **Прибыль** = выручка − Σ аллокаций − Σ расходов. Любой показатель раскрывается до строк-источников (drill-down в UI).

## 5. Интеграция с Ozon и Wildberries

1. **Коннектор на площадку** с единым интерфейсом `fetch(period, cursor) → страницы сырых данных`; различия API скрыты внутри.
2. **Сначала сырьё**: каждая страница ответа сохраняется в `raw_events` с хэшем → можно перепроцессить без повторных запросов, есть аудит.
3. **Нормализация**: маппинг SKU через `product_listings`; неизвестный ID уходит в очередь «не сопоставлено», а не теряется.
4. **Идемпотентность**: уникальный ключ `(channel, external_id)` и `UPSERT`; если хэш изменился — обновляем запись и увеличиваем `source_version`.
5. **Задним числом**: ежедневная синхронизация перечитывает скользящее окно (например, 60 дней); при изменении операции датой D фиксируется событие, FIFO пересчитывается **с даты D** только для затронутых товаров.
6. Расписание, повторы с экспоненциальной паузой, лимиты API (rate limit), `sync_runs` для контроля полноты.

## 6. Расширяемость без переработки ядра

* **Единые справочники и операции** — новые модули (закупки, ИИ-агенты, автоматизация) читают/пишут те же `products`, `purchases`, `sales`, а не заводят свои копии.
* **Новая площадка** = новая строка в `channels` + новый коннектор; схема не меняется.
* **Новый вид расхода** = строка в `expense_types`.
* **События** (`operation.changed`) — модули подписываются, ядро о них не знает (слабая связность).
* **Витрины** отчётов отделены от операционных таблиц: ИИ-ассистент работает по ним (и по API), не по сырым таблицам.
* **Схема меняется миграциями** (только добавление колонок/таблиц, обратная совместимость).

## 7. Обоснование решений

| Решение | Почему |
| --- | --- |
| PostgreSQL | транзакции, оконные функции, JSONB для сырья, партиционирование по дате |
| Деньги — `NUMERIC`/копейки | нет ошибок округления в финансовых отчётах |
| Партии неизменяемы, аллокации — производные | можно безопасно пересчитать FIFO после правки задним числом |
| Сырые данные хранятся отдельно | воспроизводимость и разбор споров с площадками |
| Идемпотентные ключи `(channel, external_id)` | повторная выгрузка не создаёт дублей |
| FIFO на Python/SQL-движке, а не в UI | один источник истины, тестируемая логика |
