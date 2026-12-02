# Сервис еженедельного дайджеста новостей ЕСКС (\`info.gosuslugi.ru\`)

Локальный сервис на Python для автоматического мониторинга новостей на портале \[info.gosuslugi.ru/news/\](https\://info.gosuslugi.ru/news/) по четырем разделам:  
- **СМЭВ 3**  
- **ЕИП НСУД**  
- **ЕСНСИ**  
- **СМЭВ 4**

Раз в неделю скрипт собирает новые публикации без использования браузера (\`httpx\` \+ \`BeautifulSoup4\`), отсеивает уже обработанные записи через \`SQLite\`, формирует краткую структурированную сводку через выбранную LLM (\`Ollama\` локально или облачный OpenAI-совместимый API) \*\*без аналитики и домыслов\*\*, после чего рассылает HTML/plain-text письмо списку получателей по SMTP.

---

## Возможности

- **Работа без браузера и Playwright:** разбор HTML-страниц разделов через `httpx` и `BeautifulSoup4`.  
- **Дедупликация и история запусков:** локальная база `SQLite` (`news\_items` и `digest\_runs`) исключает повторную отправку одних и тех же новостей.  
- **Гибкий выбор LLM в конфиге:** переключение между локальной `Ollama` и внешним OpenAI-совместимым API через параметр `llm.provider` в `config.yaml`.  
- **Краткий формат без отсебятины:** строгий системный промпт с низкой температурой (`0.1`) — только заголовки, суть публикации (1–3 предложения) и прямые ссылки на первоисточник.  
- **Письма в двух форматах:** отправка `multipart/alternative` (адаптивный HTML с inline-стилями \+ `text/plain`).  
- **Ротация логов:** запись логов выполнения в файл с автоматической ротацией по размеру (`RotatingFileHandler`).

---

## Структура проекта

```text  
smev-digest/  
├── .env                  \# Секреты (SMTP-логин/пароль, API-ключ облачного LLM)  
├── config.yaml           \# Настройки разделов, LLM, SMTP, БД и логирования  
├── digest\_service.py     \# Основной исполняемый скрипт сервиса  
├── README.md             \# Документация проекта  
├── logs/  
│   └── digest\_service.log \# Ротируемый лог запусков (создается автоматически)  
└── news\_digest.db        \# База данных SQLite (создается автоматически)
```

## **Требования**

> * **Python:** 3.10 или выше  
> * **Зависимости Python:**  
  * httpx  
  * beautifulsoup4  
  * pyyaml  
  * python-dotenv  
> * **LLM-бэкенд (один из вариантов):**  
  * Локально развернутый сервер **Ollama** (например, с моделью qwen2.5:14b)  
  * Доступ к любому **OpenAI-совместимому API** (/v1/chat/completions)  
> * **Почтовый сервер:** доступный корпоративный или внешний SMTP-релей для отправки писем.

## **Установка и настройка**

### **1\. Создание виртуального окружения и установка пакетов**

Bash  
python \-m venv .venv

\# Linux / macOS:  
source .venv/bin/activate

\# Windows (PowerShell):  
.venv\\Scripts\\Activate.ps1

pip install httpx beautifulsoup4 pyyaml python-dotenv

### **2\. Настройка секретов (.env)**

Создайте файл .env в корне проекта (не добавляйте его в Git):

Фрагмент кода  
CLOUD\_LLM\_API\_KEY=ваш\_ключ\_для\_облачного\_api\_если\_используется  
SMTP\_USERNAME=пользователь\_smtp  
SMTP\_PASSWORD=пароль\_smtp

### **3\. Настройка конфигурации (config.yaml)**

Отредактируйте config.yaml под вашу инфраструктуру:

YAML  
sections:  
  \- name: "СМЭВ 3"  
    url: "\[https\://info.gosuslugi.ru/news/section/%D0%A1%D0%9C%D0%AD%D0%92\_3/\](https\://info.gosuslugi.ru/news/section/%D0%A1%D0%9C%D0%AD%D0%92\_3/)"  
  \- name: "ЕИП НСУД"  
    url: "\[https\://info.gosuslugi.ru/news/section/%D0%95%D0%98%D0%9F\_%D0%9D%D0%A1%D0%A3%D0%94/\](https\://info.gosuslugi.ru/news/section/%D0%95%D0%98%D0%9F\_%D0%9D%D0%A1%D0%A3%D0%94/)"  
  \- name: "ЕСНСИ"  
    url: "\[https\://info.gosuslugi.ru/news/section/%D0%95%D0%A1%D0%9D%D0%A1%D0%98/\](https\://info.gosuslugi.ru/news/section/%D0%95%D0%A1%D0%9D%D0%A1%D0%98/)"  
  \- name: "СМЭВ 4"  
    url: "\[https\://info.gosuslugi.ru/news/section/%D0%A1%D0%9C%D0%AD%D0%92\_4/\](https\://info.gosuslugi.ru/news/section/%D0%A1%D0%9C%D0%AD%D0%92\_4/)"

max\_pages\_per\_section: 3  
request\_timeout\_sec: 20

storage:  
  db\_path: "./news\_digest.db"

logging:  
  level: "INFO"  
  log\_file: "./logs/digest\_service.log"  
  max\_bytes: 1048576   \# 1 МБ  
  backup\_count: 5

llm:  
  \# Варианты: "ollama" или "cloud"  
  provider: "ollama"  
  temperature: 0.1

  ollama:  
    base\_url: "\[http\://127.0.0.1:11434\](http\://127.0.0.1:11434)"  
    model: "qwen2.5:14b"  
    timeout\_sec: 180

  cloud:  
    base\_url: "\[https\://api.openai.com/v1\](https\://api.openai.com/v1)"  
    model: "gpt-4o-mini"  
    api\_key\_env: "CLOUD\_LLM\_API\_KEY"  
    timeout\_sec: 60

email:  
  enabled: true  
  smtp\_host: "smtp.example.local"  
  smtp\_port: 587  
  use\_tls: true  
  username\_env: "SMTP\_USERNAME"  
  password\_env: "SMTP\_PASSWORD"  
  sender: "smev-digest@example.local"  
  recipients:  
    \- "user1@example.local"  
    \- "user2@example.local"  
  subject\_prefix: "\[Дайджест ЕСКС: СМЭВ / НСУД / ЕСНСИ\]"

## **Запуск**

### **Тестовый прогон (--dry-run)**

Проверяет доступность сайта, парсинг разделов и генерацию текста через LLM без записи новостей в SQLite и без отправки email:

Bash  
python digest\_service.py \--dry-run

### **Штатный запуск**

Сохраняет найденные новости в базу, генерирует дайджест и отправляет письмо по списку email.recipients:

Bash  
python digest\_service.py \--config config.yaml

**Рекомендация перед первым боевым запуском:** при самом первом запуске сервис увидит все актуальные новости на первых max\_pages\_per\_section страницах разделов как «новые». Чтобы не отправлять коллегам старый архив, перед первым письмом можно временно поставить email.enabled: false, выполнить один прогон для заполнения news\_digest.db, а затем вернуть email.enabled: true.

## **Настройка расписания (раз в неделю)**

### **Linux (cron)**

Откройте планировщик (crontab \-e) и добавьте запуск, например, каждый понедельник в 08:30:

Фрагмент кода  
30 8 \* \* 1 cd /opt/smev-digest && /opt/smev-digest/.venv/bin/python digest\_service.py

### **Windows (Планировщик заданий / Task Scheduler)**

> 1. Создайте простую задачу с триггером **Еженедельно** (например, Понедельник, 08:30).  
> 2. В качестве действия укажите запуск программы:  
   * **Программа или сценарий:** C:\\path\\to\\smev-digest\\.venv\\Scripts\\python.exe  
   * **Аргументы:** digest\_service.py \--config config.yaml  
   * **Рабочая папка:** C:\\path\\to\\smev-digest

## **База данных SQLite**

При первом запуске создаются две таблицы:

> 1. **news\_items** — реестр обнаруженных публикаций:  
   * news\_hash (PK) — SHA-256 от связки раздел \+ URL \+ заголовок  
   * section\_name — название раздела  
   * title, url, summary\_raw — данные карточки новости  
   * first\_seen\_at — время первого обнаружения (UTC)  
   * sent\_in\_digest — флаг отправки в рассылке (0 или 1\)  
> 2. **digest\_runs** — журнал запусков сервиса:  
   * started\_at, finished\_at — время начала и окончания  
   * provider, model — использованные LLM-провайдер и модель  
   * new\_items\_count — количество новых публикаций за запуск  
   * email\_sent — статус отправки письма (0 или 1\)  
   * status, error\_message — итоговый статус (RUNNING, SUCCESS, ERROR) и текст ошибки при сбое.

## **Сопровождение и диагностика**

> * **Логи:** проверяйте ./logs/digest\_service.log — в него записываются этапы сбора по каждому разделу, число новых новостей, статус отправки SMTP и трассировки ошибок.  
> * **Изменение верстки портала:** если структура HTML на info.gosuslugi.ru изменится и число найденных ссылок по разделам станет нулевым, скорректируйте правила отбора ссылок и сниппетов в функции extract\_news\_from\_html() файла digest\_service.py.