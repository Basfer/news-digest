import argparse
import hashlib
import html
import markdown
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import smtplib
from datetime import datetime, timezone, date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import httpx
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from operator import itemgetter

from storage import create_storage


MONTHS_RU = {
    "января": 1, "январь": 1,
    "февраля": 2, "февраль": 2,
    "марта": 3, "март": 3,
    "апреля": 4, "апрель": 4,
    "мая": 5, "май": 5,
    "июня": 6, "июнь": 6,
    "июля": 7, "июль": 7,
    "августа": 8, "август": 8,
    "сентября": 9, "сентябрь": 9,
    "октября": 10, "октябрь": 10,
    "ноября": 11, "ноябрь": 11,
    "декабря": 12, "декабрь": 12,
}


def ru_date_to_iso(text: str) -> str:
    day_str, month_str, year_str = text.strip().lower().split()
    month = MONTHS_RU[month_str]
    dt = date(int(year_str), month, int(day_str))
    return dt.isoformat()  # 'YYYY-MM-DD'


logger = logging.getLogger("smev_digest")

SYSTEM_PROMPT = """Ты формируешь информационный дайджест по официальным новостям портала info.gosuslugi.ru. Правила:
1. Используй ТОЛЬКО переданные во входных данных новости. Не выдумывай факты и не добавляй аналитику, оценки влияния или рекомендации. Не добавляй никаких заголовков, выводов, итогов и тому подобное.
2. Однотипные новости группируй вместе в одну запись, с обязательным сохранением и перечислением всех деталей.
   Для каждой записи выведи:
   - Заголовок H3 (точно по источнику или максимально близко, если он соответствует тексту и не является общей фразой; иначе - сформулируй заголовок по тексту новости)
   - Краткое описание (1–3 предложения по сути новости, менее формальным языком, с сохранением дат, версий и номеров, если они есть в тексте; ключевую информацию выделяй жирным шрифтом, критичную -красным цветом).
         
3. Отвечай на русском языке в аккуратном Markdown."""


def setup_logging(cfg_logging: dict | None) -> None:
    cfg = cfg_logging or {}
    level_name = str(cfg.get("level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)

    log_file = str(cfg.get("log_file", "./logs/digest_service.log"))
    max_bytes = int(cfg.get("max_bytes", 1_048_576))
    backup_count = int(cfg.get("backup_count", 5))

    Path(log_file).parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)


def make_news_hash(section_name: str, id: str, title: str) -> str:
    raw = f"{section_name.strip()}|{id.strip()}|{title.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def extract_news_from_html(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    news_list = soup.find("div", id="news-list", class_="news-list")
    if not news_list:
        return []

    items = []
    for block in news_list.find_all("div", class_="news-item", recursive=False):
        item_id = block.get("id", "")
        title_el = block.find("div", class_="news-item-title")
        date_el = block.find("div", class_="news-item-date")
        txt_el = block.find("div", class_="news-item-txt")
        pinned_el = block.find("img", class_="pinned")

        links = txt_el.find_all("a", href=True) if txt_el else []
        attachments = [
            {
                "text": a.get_text(strip=True),
                "title": a.get("title", "").strip(),
                "href": a["href"].strip(),
            }
            for a in links
        ]

        items.append(
            {
                "id": item_id,
                "title": title_el.get_text(strip=True) if title_el else "",
                "date": ru_date_to_iso(date_el.get_text(strip=True)) if date_el else "",
                "url": links[0]["href"].strip() if links else "",
                "snippet": txt_el.get_text(" ", strip=True) if txt_el else "",
                "attachments": attachments,
                "is_pinned": pinned_el is not None,
            }
        )

    return items


def fetch_section_news(client: httpx.Client, section_name: str, section_url: str, max_pages: int) -> list[dict]:
    collected: list[dict] = []
    seen_in_run: set[str] = set()

    for page in range(1, max_pages + 1):
        sep = "&" if "?" in section_url else "?"
        url = section_url if page == 1 else f"{section_url}{sep}page={page}"
        resp = client.get(url)
        resp.raise_for_status()

        items = extract_news_from_html(resp.text)
        added_on_page = 0
        for item in items:
            # if item["url"] in seen_in_run:
            #     continue
            # seen_in_run.add(item["url"])
            collected.append(
                {
                    "section": section_name,
                    "section_url": url.split('?', 1)[0],
                    "title": item["title"],
                    "id": item["id"],
                    "date": item["date"],
                    "snippet": item["snippet"],
                }
            )
            added_on_page += 1

        if page > 1 and added_on_page == 0:
            break

    return collected


def call_ollama(cfg_ollama: dict, temperature: float, prompt: str) -> str:
    url = f"{cfg_ollama['base_url'].rstrip('/')}/api/chat"
    payload = {
        "model": cfg_ollama["model"],
        "stream": False,
        "options": {"temperature": temperature},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    timeout = float(cfg_ollama.get("timeout_sec", 180))
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["message"]["content"].strip()


def call_cloud_llm(cfg_cloud: dict, temperature: float, prompt: str) -> str:
    api_key = cfg_cloud.get("api_key")
    if not api_key:
        raise RuntimeError(f"Не задан API-ключ в переменной окружения CLOUD_LLM_API_KEY")

    url = f"{cfg_cloud['base_url'].rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": cfg_cloud["model"],
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    timeout = float(cfg_cloud.get("timeout_sec", 60))
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()


def generate_digest(cfg_llm: dict, new_items: list[dict]) -> tuple[str, str]:
    provider = cfg_llm["provider"].strip().lower()
    temperature = float(cfg_llm.get("temperature", 0.1))
    user_payload = json.dumps(new_items, ensure_ascii=False, indent=2, default=str)
    prompt = ("Сформируй краткий дайджест по новым публикациям (JSON):\n" + user_payload)

    if provider == "ollama":
        model_name = cfg_llm["ollama"]["model"]
        text = call_ollama(cfg_llm["ollama"], temperature, prompt)
        return text, model_name
    if provider == "cloud":
        model_name = cfg_llm["cloud"]["model"]
        text = call_cloud_llm(cfg_llm["cloud"], temperature, prompt)
        return text, model_name

    raise ValueError(f"Неподдерживаемый llm.provider: {provider}. Используйте 'ollama' или 'cloud'.")


def _format_inline_html(text: str) -> str:
    """Экранирует текст и безопасно превращает [текст](url), **жирный** и голые ссылки в HTML."""
    placeholders: list[str] = []

    def _stash_link(match: re.Match) -> str:
        label = html.escape(match.group(1).strip())
        href = match.group(2).strip()
        if not re.match(r"^https?://", href, flags=re.IGNORECASE):
            return html.escape(match.group(0))
        safe_href = html.escape(href, quote=True)
        tag = (
            f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer" '
            f'style="color:#0b57d0;text-decoration:none;word-break:break-word;">{label}</a>'
        )
        placeholders.append(tag)
        return f"@@LINK{len(placeholders) - 1}@@"

    working = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", _stash_link, text)

    parts = re.split(r"(\*\*[^*]+\*\*)", working)
    rendered_parts: list[str] = []
    for part in parts:
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            rendered_parts.append(f"<strong>{html.escape(part[2:-2])}</strong>")
        else:
            escaped = html.escape(part)
            escaped = re.sub(
                r"(https?://[^\s<]+)",
                lambda m: (
                    f'<a href="{html.escape(m.group(1), quote=True)}" target="_blank" '
                    f'rel="noopener noreferrer" style="color:#0b57d0;text-decoration:none;'
                    f'word-break:break-word;">{html.escape(m.group(1))}</a>'
                ),
                escaped,
            )
            rendered_parts.append(escaped)

    result = "".join(rendered_parts)
    for idx, tag in enumerate(placeholders):
        result = result.replace(f"@@LINK{idx}@@", tag)
    return result


def build_digest_html(subject: str, digest_markdown: str, new_items_count: int) -> str:
    """Собирает HTML-версию письма с inline-стилями для почтовых клиентов."""
    body_content = markdown.markdown(
        digest_markdown,
        extensions=["fenced_code", "tables", "nl2br"],
    )
    safe_subject = html.escape(subject)
    return f"""<!DOCTYPE html>
    <html lang="ru">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>{safe_subject}</title>
    </head>
    <body style="margin:0;padding:0;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#f4f6f9;padding:24px 12px;">
        <tr>
          <td align="center">
            <table role="presentation" width="680" cellspacing="0" cellpadding="0" style="max-width:680px;width:100%;background-color:#ffffff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">
              <tr>
                <td style="background-color:#1e3a8a;padding:18px 24px;color:#ffffff;">
                  <div style="font-size:17px;font-weight:700;line-height:1.35;">{safe_subject}</div>
                  <div style="font-size:12px;color:#dbeafe;margin-top:4px;">
                    Новых публикаций за период: {new_items_count} · Источник: info.gosuslugi.ru/news/
                  </div>
                </td>
              </tr>
              <tr>
                <td style="padding:20px 24px;">
                  {body_content}
                </td>
              </tr>
              <tr>
                <td style="background-color:#f9fafb;padding:12px 24px;border-top:1px solid #e5e7eb;font-size:12px;color:#6b7280;">
                  Автоматическая рассылка дайджеста новостей ЕСКС (СМЭВ 3, ЕИП НСУД, ЕСНСИ, СМЭВ 4)
                </td>
              </tr>
            </table>
          </td>
        </tr>
      </table>
    </body>
    </html>"""


def send_email(cfg_email: dict, subject: str, body_text: str, body_html: str) -> None:
    if not cfg_email.get("enabled", False):
        logger.info("Отправка email отключена в конфиге (email.enabled: false).")
        return

    recipients = re.findall(r'[^,;\s]+', cfg_email.get("recipients" + ('_debug' if args.debug else '')))
    if not recipients:
        raise RuntimeError("Список получателей email.recipients пуст.")

    smtp_host = cfg_email["smtp_host"]
    smtp_port = int(cfg_email.get("smtp_port", 587))
    use_tls = bool(cfg_email.get("use_tls", True))
    sender = cfg_email["sender"]

    username = cfg_email["username"]
    password = cfg_email["password"]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(body_text, "plain", "utf-8"))
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        if use_tls:
            server.starttls()
        if username and password:
            server.login(username, password)
        server.sendmail(sender, recipients, msg.as_string())

    if cfg_email.get("enabled", False):
        logger.info("Письмо отправлено получателям: %s", recipients)


def load_config(config_path: str) -> list:
    load_dotenv()
    cfg = yaml.safe_load(os.path.expandvars(Path(config_path).read_text(encoding="utf-8")))
    setup_logging(cfg.get("logging"))
    return cfg


def send_digest(storage, cfg: list, dry_run: bool = False, dtfrom: str = '', dtto: str = '', debug: bool = False) -> None:
    dtfrom = '' if dtfrom is None else dtfrom.strip()
    dtto = '' if dtto is None else dtto.strip()
    email_sent = 0
    news_count = 0
    model_used = ''
    digest_id: int | None = None
    digest_text = ''
    try:
        if dtfrom:
            dtfrom = datetime.strptime(dtfrom, "%d.%m.%Y").date().isoformat()
        if dtto:
            dtto = datetime.strptime(dtto, "%d.%m.%Y").date().isoformat()
        started_at = datetime.now(timezone.utc).isoformat()
        provider = cfg["llm"]["provider"].strip().lower()
        model_used = (
            cfg["llm"]["ollama"]["model"]
            if provider == "ollama"
            else cfg["llm"]["cloud"]["model"]
        )
        digest_id = storage.start_run(started_at, provider, model_used)

        sections_order = set([s["name"] for s in cfg['sections']])
        for secname in sorted(sections_order):
            new_items = storage.news_for_digest(secname, digest_id, dtfrom, dtto)
            if not new_items: continue

            news_count += len(new_items)
            logger.info("публикаций по %s к обработке: %d", secname, len(new_items))

            digest_sec_text, model_used = generate_digest(cfg["llm"], new_items)
            digest_text += f'## [{secname}]({new_items[0]['section_url']}) \n{digest_sec_text}\n'

        if news_count:
            dtfrom = storage.get_dtfrom(digest_id=digest_id, dtfrom=dtfrom)
            dtto = (date.fromisoformat(dtto) if dtto else date.today()).strftime("%d.%m.%Y")

            prefix = cfg.get("email", {}).get("subject_prefix", "[Дайджест новостей]")
            subject = f"{prefix} за период с {dtfrom} по {dtto}"

            print("\n" + "=" * 60)
            print(subject)
            print("=" * 60 + "\n")
            print(digest_text)
            print("=" * 60 + "\n")
            digest_html = build_digest_html(subject, digest_text, news_count)

            if not dry_run:
                send_email(cfg["email"], subject, digest_text, digest_html)
                email_sent = 1

        finished_at = datetime.now(timezone.utc).isoformat()

        storage.finish_run(
            digest_id=digest_id,
            finished_at=finished_at,
            model=model_used,
            new_items_count=news_count,
            email_sent=email_sent,
            status='SUCCESS-DEBUG' if debug else 'SUCCESS',
            digest_text=digest_text,
        )
        logger.info("Запуск #%s завершен успешно (новых новостей: %d, email_sent=%d)", digest_id, news_count, email_sent)

    except Exception as exc:
        logger.exception("Ошибка выполнения дайджеста: %s", exc)
        if digest_id is not None:
            # ошибка могла случиться до создания записи о запуске (например, неверный формат дат)
            finished_at = datetime.now(timezone.utc).isoformat()
            try:
                storage.finish_run(
                    digest_id=digest_id,
                    finished_at=finished_at,
                    model=model_used,
                    new_items_count=news_count,
                    email_sent=email_sent,
                    status='ERROR',
                    digest_text=digest_text,
                    error_message=str(exc)[:2000]
                )
            except Exception:
                logger.exception("Не удалось записать статус ERROR для запуска #%s", digest_id)
        raise


def parse_news(storage, cfg: list, dry_run: bool) -> None:
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; SmevNewsDigestBot/1.0)"
        }
        timeout = float(cfg.get("request_timeout_sec", 20))
        max_pages = int(cfg.get("max_pages_per_section", 3))
        sections = sorted(cfg["sections"], key=itemgetter('name', 'priority'))

        grp = ''
        cnt = 0
        with httpx.Client(headers=headers, timeout=timeout, follow_redirects=True) as client:
            for sec in sections:
                if grp != sec["name"]:
                    grp = sec["name"]
                items = fetch_section_news(client, sec["name"], sec["url"], max_pages)
                cnt += len(items)
                logger.info("Раздел '%s': найдено ссылок %d", sec["desc"], len(items))
                if items and not dry_run:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    for item in items:
                        h = make_news_hash(item["section"], item["id"], item["title"])
                        if not storage.news_exists(h):
                            item["hash"] = h
                            item["category"] = 'ЕСКС'
                            item["first_seen_at"] = now_iso
                            storage.save_news_item(item)

        logger.info("Новых публикаций: %d", cnt)

    except Exception as exc:
        logger.exception("Ошибка сбора новостей: %s", exc)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Еженедельный дайджест новостей info.gosuslugi.ru")
    parser.add_argument("-c","--config", default="config.yaml", help="Путь к файлу конфигурации")
    parser.add_argument(
        "-d","--dry-run",
        action="store_true",
        help="Не записывать в БД и не отправлять письма (вывести дайджест в консоль)",
    )
    parser.add_argument(
        "-p","--parse",
        action="store_true",
        help="Выполнить сбор свежих новостей и записать в БД",
    )
    parser.add_argument(
        "-s","--send",
        action="store_true",
        help="Отправить рассылку свежих новостей (из БД)",
    )
    parser.add_argument(
        "-D","--debug",
        action="store_true",
        help="Режим отладки: отправлять рассылку только разработчику, а не реальным подписчикам",
    )
    parser.add_argument(
        "-F", "--date-from",
        help="Отправлять новости начиная с указанной даты (в формате 25.10.2026)",
    )
    parser.add_argument(
        "-T", "--date-to",
        help="Отправлять новости не позднее указанной даты (в формате 31.10.2026)",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    storage_backend = cfg.get("storage", {}).get("backend", "sqlite")
    logger.info("Старт запуска (dry_run=%s, storage=%s, config=%s)", args.dry_run, storage_backend, args.config)

    storage = create_storage(cfg["storage"])

    # соединение с хранилищем закрывается один раз — после всех этапов,
    # чтобы этапы --parse и --send могли выполняться в одном запуске
    try:
        if args.parse:
            parse_news(storage, cfg, dry_run=args.dry_run)
        if args.send:
            send_digest(storage, cfg, dry_run=args.dry_run, dtfrom=args.date_from, dtto=args.date_to, debug=args.debug)
    finally:
        storage.close()
