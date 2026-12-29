import sqlite3
from pathlib import Path
from datetime import date, datetime

from storage.base import BaseStorage


class SQLiteStorage(BaseStorage):
    """Реализация хранилища на базе локального файла SQLite."""

    def __init__(self, db_path: str) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, autocommit=True)
        self.conn.row_factory = sqlite3.Row

    def init_schema(self) -> None:
        self.conn.execute(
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
                    digest_text TEXT,
                    error_message TEXT
                )
            """
        )
        self.conn.execute(
            """
                CREATE TABLE IF NOT EXISTS news_items (
                    news_hash TEXT NOT NULL,
                    category TEXT NOT NULL,
                    section_name TEXT,
                    section_url TEXT,
                    title TEXT NOT NULL,
                    url TEXT,
                    summary_raw TEXT,
                    newsdate TEXT,
                    first_seen_at TEXT NOT NULL,
                    digest_id INTEGER,
                    CONSTRAINT NEWS_ITEMS_PK PRIMARY KEY (news_hash),
                    CONSTRAINT news_items_digest_runs_FK FOREIGN KEY (digest_id) REFERENCES digest_runs(id) ON DELETE SET NULL ON UPDATE CASCADE
                )
            """
        )
        self.conn.commit()

    def start_run(self, started_at: str, provider: str, model: str) -> int:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO digest_runs (started_at, provider, model, status)
            VALUES (?, ?, ?, 'RUNNING')
            """,
            (started_at, provider, model),
        )
        self.conn.commit()
        if cur.lastrowid is None:
            raise RuntimeError("Не удалось получить ID нового запуска в SQLite")
        return int(cur.lastrowid)

    def news_exists(self, news_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM news_items WHERE news_hash = ?",
            (news_hash,),
        ).fetchone()
        return row is not None

    def save_news_item(self, item: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO news_items
            (news_hash, category, section_name, section_url, title, summary_raw, newsdate, first_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
        cur = self.conn.execute("UPDATE news_items SET digest_id = ? WHERE (digest_id is null or digest_id = '') " +
                    "AND category = 'ЕСКС' AND section_name = ? and newsdate >= ?" +
                    ("and newsdate <= ?" if dtto else "") +
                    "RETURNING section_name,section_url,title,summary_raw,first_seen_at,newsdate",
                    (digest_id, secname, dtfrom) + ((dtto,) if dtto else ()))
        return [dict(row) for row in cur.fetchall()]

    def get_dtfrom(self, digest_id: int, dtfrom: str = '') -> date:
        if dtfrom:
            dtfrom = date.fromisoformat(dtfrom)
        else:
            res = self.conn.execute(
                "SELECT finished_at FROM digest_runs WHERE status = 'SUCCESS' order by finished_at desc LIMIT 1"
            ).fetchone()
            if res:
                dtfrom = datetime.fromisoformat(res[0].strip()).date()
        if not dtfrom:
            res = self.conn.execute(
                "SELECT newsdate FROM news_items WHERE digest_id=? AND category = 'ЕСКС' order by newsdate LIMIT 1",
                    (digest_id,)
            ).fetchone()
            if res:
                dtfrom = datetime.fromisoformat(res[0].strip()).date()
        if not dtfrom:
            dtfrom = date.today()
        dtfrom = dtfrom.strftime("%d.%m.%Y")

        return dtfrom

    def finish_run(self, digest_id: int, finished_at: str, model: str, new_items_count: int, email_sent: int,
                   status: str, digest_text: str='', error_message: str='') -> None:
        self.conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, model = ?, new_items_count = ?, email_sent = ?, status = ?, digest_text = ?, error_message = ?
            WHERE id = ?
            """,
            (finished_at, model, new_items_count, email_sent, status, digest_text, error_message, digest_id),
        )
        if error_message:
            self.conn.execute(
                """
                UPDATE news_items
                SET digest_id = null
                WHERE digest_id = ?
                """,
                (digest_id,),
            )
        self.conn.commit()

    def finish_run_error(
        self,
        run_id: int,
        finished_at: str,
        error_message: str,
    ) -> None:
        self.conn.execute(
            """
            UPDATE digest_runs
            SET finished_at = ?, status = 'ERROR', error_message = ?
            WHERE id = ?
            """,
            (finished_at, error_message[:2000], run_id),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()