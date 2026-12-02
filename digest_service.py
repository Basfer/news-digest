import argparse
import hashlib
import json
import logging
import os
import smtplib
import sqlite3
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import httpx
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("smev_digest")

SYSTEM_PROMPT = """Ты формируешь еженедельный информационный дайджест по новостям портала info.gosuslugi.ru.
Правила:
1. Используй ТОЛЬКО переданные в входных данных новости. Не выдумывай факты и не добавляй аналитику, оценки влияния или рекомендации.
2. Сгруппируй новости строго по указанным разделам. Если по разделу нет новых новостей — напиши: "Новых публикаций нет."
3. Для каждой новой новости выведи:
   - Заголовок (точно по источнику или максимально близко)
   - Краткое описание (1–3 предложения по сути новости, с сохранением дат, версий и номеров, если они есть в тексте)
   - Ссылку на источник
4. Отвечай на русском языке в аккуратном Markdown."""


def init_db(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS news_items (
            news_hash TEXT PRIMARY KEY,
            section_name TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            summary_raw TEXT,
            first_seen_at TEXT NOT NULL,
            sent_in_digest INTEGER NOT NULL DEFAULT 0
        )
        """
    )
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
    conn.commit()
    return conn


def make_news_hash(section_name: str, url: str, title: str) -> str:
    raw = f"{section_name.strip()}|{url.strip()}|{title.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def extract_news_from_html(html: str, base_url: str) -> list[dict]:
    """
    Извлекает ссылки на новости и краткий текст из HTML страницы раздела.
    При изменении верстки info.gosuslugi.ru скорректируйте селекторы в этой функции.
    """
    soup = BeautifulSoup(html, "html.parser")
    results: list[dict] = []
    seen_urls: set[str] = set()

    # Ищем ссылки на конкретные новости/материалы внутри раздела новостей
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)

        if "info.gosuslugi.ru" not in parsed.netloc:
            continue
        # Отсекаем служебные ссылки, пагинацию и корни разделов
        if "/news/section/" in parsed.path or parsed.path.rstrip("/") == "/news":
            continue
        if "/news/" not in parsed.path and "/articles/" not in parsed.path:
            continue

        title = " ".join(anchor.get_text(" ", strip=True).split())
        if len(title) < 8:
            continue

        # Пытаемся взять краткий текст из родительского блока карточки
        card = anchor.find_parent(["article", "li", "div"])
        snippet = ""
        if card:
            card_text = " ".join(card.get_text(" ", strip=True).split())
            if card_text and card_text != title:
                snippet = card_text[:600]

        clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.query:
            qs = parse_qs(parsed.query)
            if "page" in qs and len(qs) == 1:
                continue
            clean_url = f"{clean_url}?{parsed.query}"

        if clean_url in seen_urls:
            continue
        seen_urls.add(clean_url)

        results.append(
            {
                "title": title,
                "url": clean_url,
                "snippet": snippet,
            }
        )

    return results


def fetch_section_news(
    client: httpx.Client,
    section_name: str,
    section_url: str,
    max_pages: int,
) -> list[dict]:
    collected: list[dict] = []
    seen_in_run: set[str] = set()

    for page in range(1, max_pages + 1):
        sep = "&" if "?" in section_url else "?"
        url = section_url if page == 1 else f"{section_url}{sep}page={page}"
        resp = client.get(url)
        resp.raise_for_status()

        items = extract_news_from_html(resp.text, str(resp.url))
        added_on_page = 0
        for item in items:
            if item["url"] in seen_in_run:
                continue
            seen_in_run.add(item["url"])
            collected.append(
                {
                    "section": section_name,
                    "title": item["title"],
                    "url": item["url"],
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
    api_key_env = cfg_cloud.get("api_key_env", "CLOUD_LLM_API_KEY")
    api_key = os.getenv(api_key_env, "").strip()
    if not api_key:
        raise RuntimeError(f"Не задан API-ключ в переменной окружения {api_key_env}")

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


def generate_digest(cfg_llm: dict, sections_order: list[str], new_items: list[dict]) -> tuple[str, str]:
    provider = cfg_llm["provider"].strip().lower()
    temperature = float(cfg_llm.get("temperature", 0.1))

    grouped: dict[str, list[dict]] = {sec: [] for sec in sections_order}
    for item in new_items:
        grouped.setdefault(item["section"], []).append(item)

    user_payload = json.dumps(grouped, ensure_ascii=False, indent=2)
    prompt = (
        "Сформируй краткий дайджест по новым публикациям за период.\n"
        "Разделы для вывода в том же порядке:\n"
        + "\n".join(f"- {s}" for s in sections_order)
        + "\n\nДанные по новым публикациям (JSON):\n"
        + user_payload
    )

    if provider == "ollama":
        model_name = cfg_llm["ollama"]["model"]
        text = call_ollama(cfg_llm["ollama"], temperature, prompt)
        return text, model_name
    if provider == "cloud":
        model_name = cfg_llm["cloud"]["model"]
        text = call_cloud_llm(cfg_llm["cloud"], temperature, prompt)
        return text, model_name

    raise ValueError(f"Неподдерживаемый llm.provider: {provider}. Используйте 'ollama' или 'cloud'.")


def send_email(cfg_email: dict, subject: str, body_text: str) -> None:
    if not cfg_email.get("enabled", False):
        logger.info("Отправка email отключена в конфиге (email.enabled: false).")
        return

    recipients = cfg_email.get("recipients") or []
    if not recipients:
        raise RuntimeError("Список получателей email.recipients пуст.")

    smtp_host = cfg_email["smtp_host"]
    smtp_port = int(cfg_email.get("smtp_port", 587))
    use_tls = bool(cfg_email.get("use_tls", True))
    sender = cfg_email["sender"]

    username = os.getenv(cfg_email.get("username_env", "SMTP_USERNAME"), "").strip()
    password = os.getenv(cfg_email.get("password_env", "SMTP_PASSWORD"), "").strip()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(body_text, "plain", "utf-8"))

    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        if use_tls:
            server.starttls()
        if username and password:
            server.login(username, password)
        server.sendmail(sender, recipients, msg.as_string())


def run(config_path: str, dry_run: bool = False) -> None:
    load_dotenv()
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    conn = init_db(cfg["storage"]["db_path"])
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
        """,
        (started_at, provider, model_used),
    )
    run_id = cur.lastrowid
    conn.commit()

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; SmevNewsDigestBot/1.0)"
        }
        timeout = float(cfg.get("request_timeout_sec", 20))
        max_pages = int(cfg.get("max_pages_per_section", 3))
        sections = cfg["sections"]
        sections_order = [s["name"] for s in sections]

        fetched_all: list[dict] = []
        with httpx.Client(headers=headers, timeout=timeout, follow_redirects=True) as client:
            for sec in sections:
                items = fetch_section_news(client, sec["name"], sec["url"], max_pages)
                logger.info("Раздел '%s': найдено ссылок %d", sec["name"], len(items))
                fetched_all.extend(items)

        new_items: list[dict] = []
        now_iso = datetime.now(timezone.utc).isoformat()
        for item in fetched_all:
            h = make_news_hash(item["section"], item["url"], item["title"])
            exists = conn.execute(
                "SELECT 1 FROM news_items WHERE news_hash = ?", (h,)
            ).fetchone()
            if not exists:
                item["hash"] = h
                new_items.append(item)
                if not dry_run:
                    conn.execute(
                        """
                        INSERT INTO news_items
                            (news_hash, section_name, title, url, summary_raw, first_seen_at, sent_in_digest)
                        VALUES (?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            h,
                            item["section"],
                            item["title"],
                            item["url"],
                            item["snippet"],
                            now_iso,
                        ),
                    )
        if not dry_run:
            conn.commit()

        logger.info("Новых публикаций к обработке: %d", len(new_items))

        digest_text, model_used = generate_digest(cfg["llm"], sections_order, new_items)
        date_str = datetime.now().strftime("%Y-%m-%d")
        prefix = cfg.get("email", {}).get("subject_prefix", "[Дайджест новостей]")
        subject = f"{prefix} {date_str}"

        print("\n" + "=" * 60)
        print(subject)
        print("=" * 60)
        print(digest_text)
        print("=" * 60 + "\n")

        email_sent = 0
        if not dry_run:
            send_email(cfg["email"], subject, digest_text)
            if cfg.get("email", {}).get("enabled", False):
                email_sent = 1
                for item in new_items:
                    conn.execute(
                        "UPDATE news_items SET sent_in_digest = 1 WHERE news_hash = ?",
                        (item["hash"],),
                    )
                conn.commit()

        finished_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, model = ?, new_items_count = ?, email_sent = ?, status = 'SUCCESS'
            WHERE id = ?
            """,
            (finished_at, model_used, len(new_items), email_sent, run_id),
        )
        conn.commit()

    except Exception as exc:
        logger.exception("Ошибка выполнения дайджеста: %s", exc)
        finished_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, status = 'ERROR', error_message = ?
            WHERE id = ?
            """,
            (finished_at, str(exc)[:2000], run_id),
        )
        conn.commit()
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
    run(args.config, dry_run=args.dry_run)