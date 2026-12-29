# news-digest — дайджест новостей ЕСКС с портала info.gosuslugi.ru

Консольная утилита на Python для регулярной рассылки дайджеста официальных новостей портала [info.gosuslugi.ru/news](https://info.gosuslugi.ru/news/) (ЕСКС — Единая система контекстных справок). Утилита без браузера собирает карточки новостей по четырём разделам — **СМЭВ 3**, **ЕИП НСУД**, **ЕСНСИ** и **СМЭВ 4** — сохраняет новые в хранилище (SQLite или PostgreSQL), поручает LLM (локальной Ollama или OpenAI-совместимому API) кратко изложить суть публикаций и отправляет результат письмом (HTML + обычный текст) по SMTP. Запускается по расписанию средствами ОС (cron, Task Scheduler).

Код — один скрипт `digest_service.py` и пакет `storage/` с реализациями хранилища; веб-интерфейса нет.

- [news-digest — дайджест новостей ЕСКС с портала info.gosuslugi.ru](#news-digest--дайджест-новостей-ескс-с-портала-infogosuslugiru)
  - [Как это работает](#как-это-работает)
    - [Этап `--parse`](#этап---parse)
    - [Этап `--send`](#этап---send)
  - [Возможности](#возможности)
  - [Требования и установка](#требования-и-установка)
    - [Структура проекта](#структура-проекта)
  - [Настройка](#настройка)
    - [1. Секреты — файл `.env`](#1-секреты--файл-env)
    - [2. `config.yaml`](#2-configyaml)
  - [Запуск](#запуск)
    - [Флаги](#флаги)
    - [Типовые команды](#типовые-команды)
    - [Первый запуск](#первый-запуск)
    - [Расписание](#расписание)
  - [Как формируется письмо](#как-формируется-письмо)
    - [Тема](#тема)
    - [Содержимое](#содержимое)
  - [База данных](#база-данных)
    - [`news_items` — реестр новостей](#news_items--реестр-новостей)
    - [`digest_runs` — журнал запусков `--send`](#digest_runs--журнал-запусков---send)
  - [Логи и диагностика](#логи-и-диагностика)
  - [Нюансы и ограничения](#нюансы-и-ограничения)
  - [Лицензия](#лицензия)

## Как это работает

```
info.gosuslugi.ru/news/      ленты из config.yaml (sections[])
        │  HTTP GET → httpx + BeautifulSoup            этап --parse
        ▼
хранилище (SQLite / PostgreSQL)
   news_items                новые карточки, дедупликация по SHA-256
        │  неотправленные (digest_id IS NULL),
        │  фильтр по дате публикации (-F / -T)        этап --send
        ▼
LLM: Ollama или OpenAI-совместимый API
        │  один запрос на раздел, JSON → Markdown
        ▼
письмо SMTP (text/plain + text/html)      digest_runs — журнал запуска
```

Этапы независимы: `--parse` только пополняет базу, `--send` работает лишь с тем, что в ней уже есть. Этапы запускаются **двумя последовательными вызовами** (совместный `-p -s` в текущей версии падает — см. [«Известные проблемы»](#известные-проблемы-текущей-версии)):

```bash
python digest_service.py -p && python digest_service.py -s
```

### Этап `--parse`

1. Обходит каждый URL из `sections` (12 лент: 4 раздела × 3 типа новостей — «Важная информация», «Техработы», «Нормативная информация»).
2. Из блока `div#news-list` выбирает карточки `div.news-item`: заголовок, дату публикации (переводит «25 декабря 2026» → `2026-12-25`) и текст анонса.
3. Хэширует связку «раздел + id карточки + заголовок» (SHA-256) и записывает только те карточки, которых ещё не было. Одна и та же новость, попавшая в несколько лент, не задваивается.

### Этап `--send`

1. Создаёт запись в `digest_runs` со статусом `RUNNING` и привязывает к ней необработанные новости (`digest_id IS NULL`) — отдельно по каждому разделу.
2. Для каждого раздела, где есть новости, отправляет LLM их список в виде JSON и получает Markdown-текст. В письме перед текстом раздела добавляется заголовок-ссылка `## [Название раздела](URL раздела)`.
3. Формирует тему письма, печатает дайджест в консоль и (если это не `--dry-run`) отправляет письмо.
4. Обновляет запись журнала: `SUCCESS` (или `SUCCESS-DEBUG` с флагом `--debug`).
5. Если на любом шаге произошла ошибка — помечает запуск `ERROR`, сохраняет текст ошибки и **возвращает новости в очередь** (`digest_id` снова становится пустым), чтобы они ушли в следующем запуске.

Разделы перебираются в алфавитном порядке: ЕИП НСУД, ЕСНСИ, СМЭВ 3, СМЭВ 4. Разделы без новостей пропускаются; если новых новостей нет вовсе, письмо не формируется, а запуск завершается как `SUCCESS` с нулевым счётчиком.

## Возможности

- **Без браузера и Playwright:** `httpx` + `BeautifulSoup4`, следование редиректам.
- **Выбор хранилища в конфиге:** локальный файл SQLite или PostgreSQL (`storage.backend`); остальной код с СУБД не работает напрямую.
- **Дедупликация и история:** хранилище исключает повторную отправку одних и тех же новостей.
- **Выбор LLM в конфиге:** локальная `Ollama` или любой OpenAI-совместимый API (`llm.provider`), низкая температура по умолчанию (`0.1`).
- **Строгий промпт:** модель обязана использовать только переданные новости, без аналитики и оценок, группируя однотипные публикации.
- **Письмо в двух форматах:** адаптивный HTML с inline-стилями + `text/plain`.
- **Фильтр по дате публикации** (`-F` / `-T`), **отладочная рассылка** разработчику (`--debug`), **режим без отправки** (`--dry-run`).
- **Журнал запусков** в хранилище и ротируемый лог-файл; при сбое новости возвращаются в очередь.

## Требования и установка

| Компонент | Версия / условие | Комментарий |
|---|---|---|
| Python | **3.12+** | В коде f-строки с вложенными кавычками (допустимы с 3.12) и `sqlite3.connect(..., autocommit=True)`; на 3.11 и младше скрипт не запускается (`SyntaxError`) |
| Хранилище | SQLite ≥ 3.35 **или** PostgreSQL | Для SQLite нужна поддержка `RETURNING` (в Linux берётся системная библиотека); PostgreSQL проверен на 16.2 |
| Пакеты Python | `requirements.txt` **плюс** `markdown`, `click` | В `requirements.txt` эти два пакета не указаны, а скрипт их импортирует; `psycopg` нужен только для бэкенда PostgreSQL (ставится из `requirements.txt`) |
| LLM | локальный сервер [Ollama](https://ollama.com) **или** OpenAI-совместимый API (`/chat/completions`) | нужен для этапа `--send` |
| Почта | SMTP-релей с поддержкой STARTTLS (обычно порт 587) | SMTPS (SSL сразу при подключении, порт 465) не поддерживается |

```bash
git clone https://github.com/Basfer/news-digest.git
cd news-digest

python -m venv .venv
source .venv/bin/activate            # Windows PowerShell: .venv\Scripts\Activate.ps1

pip install -r requirements.txt markdown click
```

### Структура проекта

```
news-digest/
├── digest_service.py       # CLI, парсер портала, LLM, письмо, оркестрация
├── storage/                # слой хранилища
│   ├── __init__.py         # create_storage(): выбор бэкенда по config.yaml
│   ├── base.py             # BaseStorage — общий интерфейс
│   ├── sqlite_storage.py   # SQLiteStorage (sqlite3)
│   └── postgres_storage.py # PostgresStorage (psycopg 3)
├── config.yaml             # ленты портала, хранилище, LLM, SMTP, логирование
├── requirements.txt        # зависимости (без markdown и click)
├── sample.env              # шаблон файла .env
├── .env                    # секреты; создаётся из sample.env и не хранится в git
├── LICENSE                 # Apache License 2.0
├── README.md
├── news_digest.db          # база SQLite (бэкенд sqlite), в .gitignore
└── logs/                   # digest_service.log и его ротация, в .gitignore
```

## Настройка

### 1. Секреты — файл `.env`

Скопируйте `sample.env` в `.env` и заполните значения. Файл ищется от каталога скрипта вверх, поэтому скрипт можно запускать из любого рабочего каталога; переменные окружения имеют приоритет над `.env`.

| Переменная | Назначение | Ключ в `config.yaml` |
|---|---|---|
| `POSTGRES_HOST` | Адрес сервера PostgreSQL (для бэкенда `postgres`) | `storage.postgres.host` |
| `POSTGRES_PORT` | Порт PostgreSQL | `storage.postgres.port` |
| `POSTGRES_DB` | Имя базы данных | `storage.postgres.dbname` |
| `POSTGRES_USER` | Пользователь с правом создавать таблицы в базе | `storage.postgres.user` |
| `POSTGRES_PASSWORD` | Пароль | `storage.postgres.password` |
| `LLM_BASE_URL` | Базовый URL OpenAI-совместимого API (без `/chat/completions`) | `llm.cloud.base_url` |
| `LLM_MODEL` | Название модели | `llm.cloud.model` |
| `CLOUD_LLM_API_KEY` | API-ключ | `llm.cloud.api_key` |
| `SMTP_HOST` | Адрес SMTP-сервера | `email.smtp_host` |
| `SMTP_PORT` | Порт SMTP для STARTTLS (обычно 587; значение 465 из `sample.env` — это SMTPS, который код не поддерживает) | `email.smtp_port` |
| `SMTP_USERNAME` | Логин SMTP | `email.username` |
| `SMTP_PASSWORD` | Пароль SMTP | `email.password` |
| `MAIL_SENDER` | Адрес отправителя (заголовок `From`) | `email.sender` |
| `MAIL_RECIPIENTS` | Получатели — строка с адресами через запятую, точку с запятой или пробел | `email.recipients` |
| `MAIL_RECIPIENTS_DEBUG` | Получатели в режиме `--debug` | `email.recipients_debug` |

Какие переменные нужны, зависит от запуска:

- `--parse` и `--send` с бэкендом `postgres` — `POSTGRES_*` (без них скрипт падает на подключении к базе);
- `--send` — LLM-переменные (при `llm.provider: "cloud"`) и, если это не `--dry-run`, SMTP-переменные.

### 2. `config.yaml`

Содержимое файла обрабатывается `os.path.expandvars()` **до** разбора YAML: конструкции `$VAR` и `${VAR}` заменяются значениями переменных окружения (включая загруженный `.env`). Если переменная не задана, в конфиг попадает литерал `$VAR` — ошибка проявится позже, при использовании значения.

```yaml
sections:
  - name: "СМЭВ 3"                          # раздел: заголовок в письме и ключ группировки в БД
    desc: "СМЭВ 3: Важная информация"        # описание — только для логов
    priority: 1                              # влияет лишь на порядок обхода лент
    url: "https://info.gosuslugi.ru/news/section/%D0%A1%D0%9C%D0%AD%D0%92_3/?news_type=583"
  # … остальные 11 лент по той же схеме (см. config.yaml в репозитории):
  #   СМЭВ 3, ЕИП НСУД, ЕСНСИ, СМЭВ 4 × news_type=583 (важное), 582 (техработы), 584 (нормативное)

max_pages_per_section: 1     # страниц на одну ленту; по умолчанию 3 (см. «Нюансы»)
request_timeout_sec: 30       # таймаут HTTP-запросов к порталу; по умолчанию 20

storage:                      # секция обязательна
  backend: "postgres"         # "sqlite" (по умолчанию, если не указано) или "postgres"
  sqlite:
    db_path: "./news_digest.db"   # путь к файлу; относительный путь — от рабочего каталога
  postgres:
    host: "$POSTGRES_HOST"        # по умолчанию 127.0.0.1
    port: $POSTGRES_PORT          # по умолчанию 5432; после подстановки должно получиться число
    dbname: "$POSTGRES_DB"        # по умолчанию smev_digest
    user: "$POSTGRES_USER"        # обязателен, пустым быть не может
    password: "$POSTGRES_PASSWORD"
    sslmode: "prefer"             # по умолчанию prefer

llm:
  provider: "cloud"           # "ollama" или "cloud"
  temperature: 0.1            # по умолчанию 0.1

  ollama:                    # используется при provider: "ollama" (POST {base_url}/api/chat)
    base_url: "http://127.0.0.1:11434"
    model: "qwen2.5:14b"
    timeout_sec: 180          # по умолчанию 180

  cloud:                     # используется при provider: "cloud" (POST {base_url}/chat/completions)
    base_url: "$LLM_BASE_URL"
    model: "$LLM_MODEL"
    api_key: "$CLOUD_LLM_API_KEY"
    timeout_sec: 360         # по умолчанию 60

email:
  enabled: true
  smtp_host: "$SMTP_HOST"
  smtp_port: $SMTP_PORT       # без кавычек: после подстановки должно получиться число
  use_tls: true               # STARTTLS; по умолчанию true
  username: "$SMTP_USERNAME"
  password: "$SMTP_PASSWORD"
  sender: "$MAIL_SENDER"
  recipients: "$MAIL_RECIPIENTS"        # строка (не YAML-список): запятая, точка с запятой или пробел
  recipients_debug: "$MAIL_RECIPIENTS_DEBUG"
  subject_prefix: "Дайджест новостей ЕСКС"   # по умолчанию «[Дайджест новостей]»

logging:
  level: "DEBUG"                        # по умолчанию INFO
  log_file: "./logs/digest_service.log" # по умолчанию ./logs/digest_service.log (от рабочего каталога)
  max_bytes: 1048576                    # 1 МБ — размер до ротации
  backup_count: 5                       # хранить 5 архивных файлов (.1 … .5)
```

Замечания по хранилищу:

- **`config.yaml` в репозитории поставляется с `backend: "postgres"`.** Для работы с SQLite переключите на `"sqlite"` и задайте `sqlite.db_path`. Поддерживается и старый формат — путь в `storage.db_path` без `backend`.
- Оба блока `llm.ollama` и `llm.cloud` могут присутствовать одновременно — используется только блок выбранного провайдера. Всё, что не относится к секретам, можно указывать в YAML напрямую, без переменных окружения.

## Запуск

### Флаги

| Флаг | Действие |
|---|---|
| `-c, --config <путь>` | Путь к конфигу (по умолчанию `config.yaml` в текущем каталоге) |
| `-p, --parse` | Собрать новости с портала и записать новые в базу |
| `-s, --send` | Сформировать дайджест по неотправленным новостям из базы и отправить письмо |
| `-d, --dry-run` | Не отправлять письмо и не сохранять новости: с `-p` только считает найденные карточки, с `-s` выводит дайджест в консоль |
| `-D, --debug` | С `-s`: отправить письмо получателям из `recipients_debug` вместо основного списка |
| `-F, --date-from DD.MM.YYYY` | Брать в дайджест новости с датой публикации не раньше указанной |
| `-T, --date-to DD.MM.YYYY` | …и не позднее указанной |
| `-h, --help` | Справка |

Без `-p` или `-s` скрипт загружает конфиг, подключается к хранилищу (создаёт файл базы или схему PostgreSQL) и завершает работу. При успехе код возврата — 0, при ошибке — 1 (в лог пишется трассировка).

Границы диапазона `-F`/`-T` включаются. Новости вне диапазона остаются в базе неотправленными и попадут в следующий запуск без фильтра.

### Типовые команды

```bash
# Проверка доступа к порталу и парсера: счётчики в логе, база не пополняется
python digest_service.py -p -d

# Штатный запуск: собрать, затем отправить (два вызова)
python digest_service.py -p && python digest_service.py -s

# Посмотреть дайджест в консоли, не отправляя письмо
python digest_service.py -s -d

# Дайджест за период (например, дослать пропущенное)
python digest_service.py -p && python digest_service.py -s -F 01.12.2026 -T 15.12.2026

# Проверить письмо на себе, не тревожа подписчиков
python digest_service.py -p && python digest_service.py -s --debug
```

Важно для PostgreSQL: этап `--send` в текущей версии работает **только с флагом `-F`** — без него запуск падает (см. [«Известные проблемы»](#известные-проблемы-текущей-версии)). Для еженедельной рассылки нижнюю границу удобно вычислять на лету:

```bash
python digest_service.py -s -F $(date -d '7 days ago' +%d.%m.%Y)
```

`--dry-run` на этапе `--send` не отменяет запись в базу: новости будут помечены обработанными и повторно не отправятся (подробнее — в разделе [«Нюансы и ограничения»](#нюансы-и-ограничения)).

### Первый запуск

Ленты портала содержат и старые публикации (в списках встречаются новости многолетней давности), поэтому при первом запуске в дайджест попадёт весь архив. Чтобы этого избежать:

1. Временно поставьте в конфиге `email.enabled: false`.
2. Один раз выполните штатный запуск — база заполнится текущими новостями, они будут помечены как обработанные, письмо не отправится:
   - SQLite: `python digest_service.py -p && python digest_service.py -s`
   - PostgreSQL: `python digest_service.py -p && python digest_service.py -s -F 01.01.2000`
3. Верните `email.enabled: true` и запускайте по расписанию.

### Расписание

Пути в конфиге относительные, поэтому запускать скрипт нужно из каталога проекта.

**Linux, cron** (каждый понедельник в 08:30, `crontab -e`):

```cron
# SQLite
30 8 * * 1 cd /opt/news-digest && (.venv/bin/python digest_service.py -p && .venv/bin/python digest_service.py -s) >> logs/cron.out 2>&1

# PostgreSQL: знак % в crontab экранируется
30 8 * * 1 cd /opt/news-digest && (.venv/bin/python digest_service.py -p && .venv/bin/python digest_service.py -s -F $(date +\%d.\%m.\%Y -d '7 days ago')) >> logs/cron.out 2>&1
```

**Windows, Планировщик заданий** — простая задача с еженедельным триггером. Этапы удобно объединить в командный файл:

```bat
@echo off
cd /d C:\path\to\news-digest
.venv\Scripts\python.exe digest_service.py -p || exit /b 1
.venv\Scripts\python.exe digest_service.py -s
```

- Программа: `C:\path\to\news-digest\run_digest.cmd`
- Рабочая папка: `C:\path\to\news-digest`

## Как формируется письмо

### Тема

`{subject_prefix} за период с ДД.ММ.ГГГГ по ДД.ММ.ГГГГ`

- **Начало периода** — дата из `-F`; иначе дата последнего запуска со статусом `SUCCESS` (запуски `SUCCESS-DEBUG` не учитываются); если успешных запусков ещё не было — самая ранняя дата публикации среди новостей текущего запуска; если и её нет — сегодня.
- **Конец периода** — дата из `-T`, иначе сегодня.

### Содержимое

- Письмо состоит из блоков «раздел → ответ LLM» в алфавитном порядке разделов. Шапка письма содержит тему и число новостей; ссылки в письме ведут на страницы разделов портала.
- В LLM уходит JSON-список новостей раздела с полями `section_name`, `section_url`, `title`, `summary_raw`, `first_seen_at`, `newsdate`. Один запрос — один раздел. С PostgreSQL даты приходят в виде строк с временем и поясом (`2026-12-18 00:00:00+03:00`), с SQLite — как `2026-12-18`.
- Системный промпт требует: использовать только переданные новости, без фактов, аналитики, оценок и общих выводов; однотипные новости группировать в одну запись с сохранением всех деталей; для каждой записи выводить заголовок H3 (по источнику или близко к тексту) и краткое описание на 1–3 предложения, менее формальным языком, с сохранением дат, версий и номеров; ключевую информацию выделять жирным, критичную — красным; отвечать на русском аккуратным Markdown. «Красное» выделение средствами Markdown невозможно, поэтому оно оформляется inline-HTML (`<span style="color:red">…</span>`), который попадает в HTML-часть письма как есть.
- **Форматы:** часть `text/plain` — Markdown-ответ LLM без преобразования; часть `text/html` — результат `markdown.markdown()` (расширения `fenced_code`, `tables`, `nl2br`) внутри шаблона письма с inline-стилями (максимальная ширина 680 px).

## База данных

Схема создаётся автоматически при подключении (`init_schema()`) и одинакова для обоих бэкендов; отличается только физический тип колонок.

### `news_items` — реестр новостей

| Колонка | SQLite | PostgreSQL | Описание |
|---|---|---|---|
| `news_hash` | TEXT PK | TEXT PK | SHA-256 от связки «раздел + id карточки + заголовок» |
| `category` | TEXT | TEXT | Константа `ЕСКС` |
| `section_name`, `section_url` | TEXT | TEXT | Раздел и ссылка на его страницу (без параметров запроса) |
| `title`, `summary_raw` | TEXT | TEXT | Заголовок и текст анонса |
| `url` | TEXT | TEXT | Не заполняется (NULL) |
| `newsdate` | TEXT | TIMESTAMPTZ | Дата публикации (`YYYY-MM-DD` в SQLite) |
| `first_seen_at` | TEXT | TIMESTAMPTZ | Время первого обнаружения |
| `digest_id` | INTEGER | INTEGER | Ссылка на `digest_runs.id` — запуск, в который новость включена. NULL — ожидает отправки |

### `digest_runs` — журнал запусков `--send`

| Колонка | SQLite | PostgreSQL | Описание |
|---|---|---|---|
| `id` | INTEGER PK | BIGSERIAL PK | Номер запуска |
| `started_at`, `finished_at` | TEXT | TIMESTAMPTZ | Время начала / окончания (UTC) |
| `provider`, `model` | TEXT | TEXT | LLM-провайдер и модель |
| `new_items_count` | INTEGER | INTEGER | Сколько новостей включено в дайджест |
| `email_sent` | INTEGER | BOOLEAN | 1 / true — скрипт дошёл до шага отправки (в том числе при `email.enabled: false`); 0 / false — в `--dry-run` или без новостей |
| `status` | TEXT | TEXT | `RUNNING`, `SUCCESS`, `SUCCESS-DEBUG`, `ERROR` |
| `digest_text` | TEXT | TEXT | Текст дайджеста (Markdown), сгруппированный по разделам |
| `error_message` | TEXT | TEXT | Первые 2000 символов текста ошибки |

При статусе `ERROR` в запись попадают также уже накопленные к моменту сбоя `new_items_count` и `digest_text`. Запуски `ERROR` и `RUNNING` не учитываются при подсчёте периода.

Полезные запросы (в `psql` те же запросы с `\x` по вкусу):

```bash
sqlite3 news_digest.db "select id, status, new_items_count, email_sent, finished_at from digest_runs order by id desc limit 5"
sqlite3 news_digest.db "select digest_text from digest_runs where status like 'SUCCESS%' order by id desc limit 1"
sqlite3 news_digest.db "select count(*) from news_items where digest_id is null"   # очередь на отправку

psql -h $POSTGRES_HOST -U $POSTGRES_USER -d $POSTGRES_DB -c "select id, status, new_items_count, email_sent, finished_at from digest_runs order by id desc limit 5"
```

## Логи и диагностика

Лог пишется одновременно в консоль и в файл `logging.log_file` (ротация по размеру). Пример:

```
2026-12-29 16:14:39 [INFO] smev_digest: Старт запуска (dry_run=False, storage=sqlite, config=config.yaml)
2026-12-29 16:14:40 [INFO] smev_digest: Раздел 'ЕИП НСУД: Важная информация': найдено ссылок 10
2026-12-29 16:14:45 [INFO] smev_digest: публикаций по ЕИП НСУД к обработке: 11
2026-12-29 16:14:45 [INFO] smev_digest: Запуск #1 завершен успешно (новых новостей: 82, email_sent=0)
```

| Сообщение | Значение |
|---|---|
| `Старт запуска (dry_run=…, storage=…, config=…)` | Конфиг загружен, выбран бэкенд хранилища |
| `Раздел '…': найдено ссылок N` | Карточек найдено в ленте, включая уже сохранённые |
| `Новых публикаций: N` | Суммарное число найденных карточек, а не число добавленных в базу |
| `публикаций по … к обработке: N` | Новостей раздела взято в дайджест |
| `Письмо отправлено получателям: …` / `Отправка email отключена в конфиге` | Итог шага отправки |
| `Ошибка сбора новостей: …` / `Ошибка выполнения дайджеста: …` | Исходная ошибка с трассировкой; запуск `--send` получает статус `ERROR` |

| Симптом | Причина | Что делать |
|---|---|---|
| `ModuleNotFoundError: No module named 'markdown'` (или `click`) | Не установлены пакеты вне `requirements.txt` | `pip install -r requirements.txt markdown click` |
| `SyntaxError: f-string: unmatched '['` | Python младше 3.12 | Обновить Python |
| `UnboundLocalError: cannot access local variable 'digest_id'` | Совместный `-p -s` либо неверный формат `-F` / `-T`; исходная ошибка — в строке лога `Ошибка выполнения дайджеста` | Запускать этапы по отдельности; использовать `DD.MM.YYYY` |
| `ValueError: Неподдерживаемый storage.backend: …` | Опечатка в `storage.backend` | Использовать `sqlite` или `postgres` |
| `KeyError: 'storage'` | В конфиге нет секции `storage` | Добавить секцию |
| `psycopg.errors.InvalidTextRepresentation: invalid input syntax for type timestamp with time zone: ""` | PostgreSQL, `--send` без `-F` | Всегда указывать `-F` (см. «Известные проблемы») |
| `psycopg.errors.InFailedSqlTransaction: current transaction is aborted…` | Следствие предыдущей ошибки: статус запуска не записался и остался `RUNNING` | Почистить запись вручную, запускать с `-F` |
| `KeyError: 0` в `get_dtfrom` | PostgreSQL, `--send` без `-F` | Всегда указывать `-F` |
| `psycopg.OperationalError` (connection refused, password authentication failed…) | PostgreSQL недоступен или неверны учётные данные | Проверить `POSTGRES_*`, права пользователя на создание таблиц |
| `ValueError: invalid literal for int() with base 10: '$POSTGRES_PORT'` | Не заданы `POSTGRES_*` | Заполнить `.env` |
| `RuntimeError: Не задан пользователь БД` | `POSTGRES_USER` пуста | Задать переменную |
| `time data '…' does not match format '%d.%m.%Y'` | Неверный формат даты в `-F` / `-T` | Использовать `DD.MM.YYYY` |
| `ValueError: invalid literal for int() with base 10: '$SMTP_PORT'` | Переменная окружения не задана | Проверить `.env` |
| `RuntimeError: Не задан API-ключ в переменной окружения CLOUD_LLM_API_KEY` | `CLOUD_LLM_API_KEY` пуста | Задать переменную |
| `RuntimeError: Список получателей email.recipients пуст.` | Пустые `MAIL_RECIPIENTS` / `MAIL_RECIPIENTS_DEBUG` | Задать переменные |
| `ValueError: Неподдерживаемый llm.provider: …` | Опечатка в `llm.provider` | Использовать `ollama` или `cloud` |
| `httpx.ConnectError` / `HTTPStatusError` | Портал или LLM-сервер недоступны | Проверить сеть, `base_url`, таймауты |
| `ConnectionRefusedError` / таймаут при отправке письма | SMTP-релей недоступен или не поддерживает STARTTLS | Проверить `SMTP_HOST`, `SMTP_PORT`, `use_tls` |
| Во всех лентах `найдено ссылок 0` | Сайт недоступен или сменилась разметка | Открыть URL ленты; поправить селекторы в `extract_news_from_html()` |
| `ValueError` в `ru_date_to_iso` | Портал изменил формат даты | Поправить `MONTHS_RU` / формат в `ru_date_to_iso()` |

Запросы к порталу выполняются с `User-Agent: Mozilla/5.0 (compatible; SmevNewsDigestBot/1.0)` (задаётся в `parse_news()`). Ноль ссылок в одной ленте — норма, если в этом типе новостей пусто.

## Нюансы и ограничения

- **Что помечает новости обработанными.** Режим `-s -d` (`--dry-run`), флаг `--debug` и запуск с `email.enabled: false` помечают новости так же, как обычная рассылка — повторно они не отправятся. Это расходится со справкой `--dry-run` («не записывать в БД»): для этапа `--send` в базу пишутся и журнал, и отметки о новостях.
- **Когда фиксируются отметки о новостях.** В SQLite (режим `autocommit`) привязка новостей к запуску записывается сразу, в PostgreSQL — только в конце запуска, вместе с журналом. Поэтому при прерванном процессе SQLite «теряет» новости, не отправив их, а PostgreSQL, наоборот, отправит их повторно, если процесс оборвался уже после отправки письма.
- **Хранилище открывается при любом запуске** — даже без `-p`/`-s` создаётся файл базы или подключение к PostgreSQL.
- **Пагинация не работает.** Скрипт запрашивает `?page=N`, а портал этот параметр игнорирует (кнопка «Показать еще» на сайте использует `PAGEN_1=N`). При `max_pages_per_section > 1` одна и та же страница скачивается повторно, поэтому достаточно значения 1; за один обход берётся только первая страница каждой ленты (около 10 карточек).
- **Один запрос к LLM на раздел.** Все новости раздела уходят одним JSON без разбиения на части — при большом накоплении новостей можно упереться в контекст модели (особенно локальной).
- **Ссылок на отдельные новости нет.** В LLM передаются только тексты анонсов, а ссылки в письме ведут на страницы разделов.
- **HTML не очищается.** HTML-часть письма — прямой вывод `markdown.markdown()` без экранирования HTML из ответа модели (вспомогательная функция `_format_inline_html()` в коде есть, но нигде не вызывается).
- **Относительные пути** (`db_path`, `log_file`, `config.yaml`) считаются от рабочего каталога запуска, а не от каталога скрипта. Файл `.env`, напротив, ищется от каталога скрипта.
- **Неверный формат `-F`/`-T`** (`DD.MM.YYYY` вместо иного) приводит к `UnboundLocalError` вместо исходной `ValueError`; запись в журнал при этом не добавляется.

## Лицензия

Распространяется по лицензии [Apache License 2.0](LICENSE).
