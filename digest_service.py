import argparse
import hashlib
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import smtplib
import sqlite3
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import yaml
from bs4 import BeautifulSoup
from click import group
from dotenv import load_dotenv

from operator import itemgetter

from yaml import full_load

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


def init_db(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS digest_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            new_items_count INTEGER NOT NULL DEFAULT 0,
            email_sent INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            error_message TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS news_items (
            news_hash TEXT NOT NULL,
            category TEXT NOT NULL,
            section_name TEXT,
            section_url TEXT,
            title TEXT NOT NULL,
            summary_raw TEXT,
            url TEXT,
            first_seen_at TEXT NOT NULL,
            digest_id INTEGER,
            CONSTRAINT NEWS_ITEMS_PK PRIMARY KEY (news_hash),
            CONSTRAINT news_items_digest_runs_FK FOREIGN KEY (digest_id) REFERENCES digest_runs(id) ON DELETE SET NULL ON UPDATE CASCADE
        )
        """
    )
    conn.commit()
    return conn


def make_news_hash(section_name: str, url: str, title: str) -> str:
    raw = f"{section_name.strip()}|{url.strip()}|{title.strip()}".encode("utf-8")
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
                "date": date_el.get_text(strip=True) if date_el else "",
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
    user_payload = json.dumps(new_items, ensure_ascii=False, indent=2)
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
    blocks_html: list[str] = []
    list_items: list[str] = []

    def _flush_list() -> None:
        nonlocal list_items
        if list_items:
            items_joined = "".join(
                f'<li style="margin:0 0 6px 0;line-height:1.5;">{item}</li>'
                for item in list_items
            )
            blocks_html.append(
                f'<ul style="margin:8px 0 14px 0;padding-left:20px;color:#1f2937;">{items_joined}</ul>'
            )
            list_items = []

    for raw_line in digest_markdown.splitlines():
        line = raw_line.strip()
        if not line:
            _flush_list()
            continue

        if line in {"---", "***", "___"}:
            _flush_list()
            blocks_html.append(
                '<hr style="border:none;border-top:1px solid #e5e7eb;margin:18px 0;">'
            )
            continue

        heading_match = re.match(r"^(#{1,4})\s+(.+)$", line)
        if heading_match:
            _flush_list()
            level = len(heading_match.group(1))
            heading_text = _format_inline_html(heading_match.group(2))
            if level <= 2:
                blocks_html.append(
                    f'<h2 style="margin:20px 0 10px 0;padding:8px 12px;background:#f3f6fb;'
                    f'border-left:4px solid #0b57d0;color:#111827;font-size:16px;'
                    f'line-height:1.35;border-radius:0 4px 4px 0;">{heading_text}</h2>'
                )
            else:
                blocks_html.append(
                    f'<h3 style="margin:14px 0 6px 0;color:#111827;font-size:14px;'
                    f'line-height:1.4;">{heading_text}</h3>'
                )
            continue

        bullet_match = re.match(r"^[-*+]\s+(.+)$", line)
        if bullet_match:
            list_items.append(_format_inline_html(bullet_match.group(1)))
            continue

        _flush_list()
        is_empty_notice = "новых публикаций нет" in line.lower()
        p_style = (
            "margin:6px 0 14px 0;color:#6b7280;font-style:italic;font-size:14px;line-height:1.5;"
            if is_empty_notice
            else "margin:6px 0 12px 0;color:#1f2937;font-size:14px;line-height:1.55;"
        )
        blocks_html.append(f'<p style="{p_style}">{_format_inline_html(line)}</p>')

    _flush_list()
    body_content = "\n".join(blocks_html) if blocks_html else (
        '<p style="margin:0;color:#6b7280;font-size:14px;">Нет данных для отображения.</p>'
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

    recipients = re.findall(r'[^,;\s]+', cfg_email.get("recipients"))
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


def save_news(conn, items):
    now_iso = datetime.now(timezone.utc).isoformat()
    for item in items:
        h = make_news_hash(item["section"], item["id"], item["title"])
        res = conn.execute(
            "SELECT 1 FROM news_items WHERE news_hash = ?", (h,)
        ).fetchone()
        if res is None:
            item["hash"] = h
            conn.execute(
                """
                INSERT INTO news_items
                (news_hash, category, section_name, section_url, title, summary_raw, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    h,
                    'ЕСКС',
                    item["section"],
                    item["section_url"],
                    item["title"],
                    item["snippet"],
                    now_iso,
                ),
            )
    conn.commit()


def load_config(config_path: str) -> list:
    load_dotenv()
    cfg = yaml.safe_load(os.path.expandvars(Path(config_path).read_text(encoding="utf-8")))
    setup_logging(cfg.get("logging"))
    return cfg


def news_for_digest(conn, secname, digest_id):
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("UPDATE news_items SET digest_id = ? WHERE digest_id is null AND category = 'ЕСКС' AND section_name = ?"
                "RETURNING section_name,section_url,title,summary_raw,first_seen_at",
                (digest_id,secname))
    return [dict(row) for row in cur.fetchall()]


def send_digest(cfg: list, dry_run: bool = False) -> None:
    try:
        conn: sqlite3.Connection = init_db(cfg["storage"]["db_path"])
        conn.row_factory = sqlite3.Row
        started_at = datetime.now(timezone.utc).isoformat()
        provider = cfg["llm"]["provider"].strip().lower()
        model_used = (
            cfg["llm"]["ollama"]["model"]
            if provider == "ollama"
            else cfg["llm"]["cloud"]["model"]
        )
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO digest_runs (started_at, provider, model, status)
            VALUES (?, ?, ?, 'RUNNING')
            RETURNING id
            """,
            (started_at, provider, model_used),
        )
        res = cur.fetchone()
        digest_id = res['id']

        now_iso = datetime.now(timezone.utc).isoformat()
        sections_order = set([s["name"] for s in cfg['sections']])
        digest_text = ''
        news_count = 0
        for secname in sections_order:
            new_items = news_for_digest(conn, secname, digest_id)
            if not new_items: continue

            news_count += len(new_items)
            logger.info("Новых публикаций по %s к обработке: %d", secname, len(new_items))

            digest_sec_text, model_used = generate_digest(cfg["llm"], new_items)
            digest_text += f'## [{secname}]({new_items[0]['section_url']}) \n{digest_sec_text}\n'

        print("\n" + "=" * 60)
        print(digest_text)
        print("=" * 60 + "\n")

        date_str = datetime.now().strftime("%d.%m.%Y")
        prefix = cfg.get("email", {}).get("subject_prefix", "[Дайджест новостей]")
        subject = f"{prefix} {date_str}"
        digest_html = build_digest_html(subject, digest_text, news_count)

        email_sent = 0
        if news_count and not dry_run:
            send_email(cfg["email"], subject, digest_text, digest_html)
            if cfg.get("email", {}).get("enabled", False):
                email_sent = 1
                recipients = re.findall(r'[^,;\s]+', cfg["email"].get("recipients"))
                logger.info("Письмо отправлено получателям: %s", recipients)

        finished_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, model = ?, new_items_count = ?, email_sent = ?, status = 'SUCCESS'
            WHERE id = ?
            """,
            (finished_at, model_used, news_count, email_sent, digest_id),
        )
        conn.commit()
        logger.info("Запуск #%s завершен успешно (новых новостей: %d, email_sent=%d)", digest_id, news_count, email_sent)

    except Exception as exc:
        logger.exception("Ошибка выполнения дайджеста: %s", exc)
        finished_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, status = 'ERROR', error_message = ?
            WHERE id = ?
            """,
            (finished_at, str(exc)[:2000], digest_id),
        )
        conn.commit()
        conn.execute(
            """
            UPDATE news_items
            SET digest_id = null
            WHERE digest_id = ?
            """,
            (digest_id,),
        )
        conn.commit()
        raise
    finally:
        conn.close()


def parse_news(cfg: list, dry_run: bool) -> None:
    try:
        conn: sqlite3.Connection = init_db(cfg["storage"]["db_path"])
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
                    save_news(conn, items)

        logger.info("Новых публикаций: %d", cnt)

    except Exception as exc:
        logger.exception("Ошибка сбора новостей: %s", exc)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Еженедельный дайджест новостей info.gosuslugi.ru")
    parser.add_argument("--config", default="config.yaml", help="Путь к файлу конфигурации")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Не записывать в БД и не отправлять письма (вывести дайджест в консоль)",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    logger.info("Старт запуска (dry_run=%s, config=%s)", args.dry_run, args.config)

    parse_news(cfg, dry_run=args.dry_run)

    send_digest(cfg, dry_run=args.dry_run)
