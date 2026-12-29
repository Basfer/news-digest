import os
import psycopg
from psycopg.rows import dict_row
from datetime import date, timezone

from storage.base import BaseStorage


class PostgresStorage(BaseStorage):
    """Реализация хранилища на базе PostgreSQL (драйвер psycopg v3)."""

    def __init__(self, cfg_pg: dict) -> None:
        user = cfg_pg.get("user").strip()
        password = cfg_pg.get("password").strip()

        if not user:
            raise RuntimeError(f"Не задан пользователь БД ")

        self.conn = psycopg.connect(
            host=cfg_pg.get("host", "127.0.0.1"),
            port=int(cfg_pg.get("port", 5432)),
            dbname=cfg_pg.get("dbname", "smev_digest"),
            user=user,
            password=password,
            sslmode=cfg_pg.get("sslmode", "prefer"),
            row_factory=dict_row,
        )

    def init_schema(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS digest_runs (
                    id BIGSERIAL PRIMARY KEY,
                    started_at TIMESTAMPTZ NOT NULL,
                    finished_at TIMESTAMPTZ,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    new_items_count INTEGER NOT NULL DEFAULT 0,
                    email_sent BOOLEAN NOT NULL DEFAULT FALSE,
                    digest_text TEXT,
                    status TEXT NOT NULL,
                    error_message TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS news_items (
                    news_hash TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    section_name TEXT NOT NULL,
                    section_url TEXT,
                    title TEXT NOT NULL,
                    url TEXT,
                    summary_raw TEXT,
                    newsdate TIMESTAMPTZ,
                    first_seen_at TIMESTAMPTZ NOT NULL,
                    digest_id INTEGER,
                    CONSTRAINT news_items_digest_runs_FK FOREIGN KEY (digest_id) REFERENCES digest_runs(id) ON DELETE SET NULL ON UPDATE CASCADE
                )
                """
            )
        self.conn.commit()

    def start_run(self, started_at: str, provider: str, model: str) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO digest_runs (started_at, provider, model, status)
                VALUES (%s, %s, %s, 'RUNNING')
                RETURNING id
                """,
                (started_at, provider, model),
            )
            row = cur.fetchone()
        self.conn.commit()
        if row is None:
            raise RuntimeError("Не удалось получить ID нового запуска в PostgreSQL")
        return int(row['id'])

    def news_exists(self, news_hash: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM news_items WHERE news_hash = %s",
                (news_hash,),
            )
            return cur.fetchone() is not None

    def save_news_item(self, item: dict) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO news_items
                (news_hash, category, section_name, section_url, title, summary_raw, newsdate, first_seen_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (news_hash) DO NOTHING
                """,
                (
                    item['hash'],
                    item['category'],
                    item["section"],
                    item["section_url"],
                    item["title"],
                    item["snippet"],
                    item["date"],
                    item["first_seen_at"]
                ),
            )
        self.conn.commit()

    def news_for_digest(self, secname: str, digest_id: int, dtfrom: str = '', dtto: str = '') -> list:
        # условия по датам добавляются только при непустых границах:
        # PostgreSQL не может сравнить TIMESTAMPTZ с пустой строкой
        where = "(digest_id is null) AND category = 'ЕСКС' AND section_name = %s"
        params: list = [digest_id, secname]
        if dtfrom:
            where += " and newsdate >= %s"
            params.append(dtfrom)
        if dtto:
            where += " and newsdate <= %s"
            params.append(dtto)
        cur = self.conn.execute(
            "UPDATE news_items SET digest_id = %s WHERE " + where +
            " RETURNING section_name,section_url,title,summary_raw,first_seen_at,newsdate",
            params,
        )
        return [dict(row) for row in cur.fetchall()]

    def get_dtfrom(self, digest_id: int, dtfrom: str = '') -> date:
        if dtfrom:
            dtfrom = date.fromisoformat(dtfrom)
        else:
            res = self.conn.execute(
                "SELECT finished_at FROM digest_runs WHERE status = 'SUCCESS' order by finished_at desc LIMIT 1"
            ).fetchone()
            if res:
                # psycopg возвращает словари (dict_row) с объектами datetime; дата берётся в UTC, как в SQLite
                dtfrom = res['finished_at'].astimezone(timezone.utc).date()
        if not dtfrom:
            res = self.conn.execute(
                "SELECT newsdate FROM news_items WHERE digest_id=%s AND category = 'ЕСКС' order by newsdate LIMIT 1",
                    (digest_id,)
            ).fetchone()
            if res:
                dtfrom = res['newsdate'].date()
        if not dtfrom:
            dtfrom = date.today()
        dtfrom = dtfrom.strftime("%d.%m.%Y")

        return dtfrom

    def finish_run(self, digest_id: int, finished_at: str, model: str, new_items_count: int, email_sent: int,
                   status: str, digest_text: str='', error_message: str='') -> None:
        if error_message:
            # ошибочный SQL-запрос мог оставить транзакцию в состоянии aborted:
            # без rollback статус запуска записать не удастся
            self.conn.rollback()
        self.conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = %s, model = %s, new_items_count = %s, email_sent = %s, status = %s, digest_text = %s, error_message = %s
            WHERE id = %s
            """,
            (finished_at, model, new_items_count, bool(email_sent), status, digest_text, error_message, digest_id),
        )
        if error_message:
            self.conn.execute(
                """
                UPDATE news_items
                SET digest_id = null
                WHERE digest_id = %s
                """,
                (digest_id,),
            )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()