from storage.base import BaseStorage
from storage.sqlite_storage import SQLiteStorage


def create_storage(cfg_storage: dict) -> BaseStorage:
    """Создает и инициализирует экземпляр хранилища согласно настройкам конфига."""
    backend = str(cfg_storage.get("backend", "sqlite")).strip().lower()

    if backend == "sqlite":
        sqlite_cfg = cfg_storage.get("sqlite") or {}
        db_path = sqlite_cfg.get("db_path") or cfg_storage.get("db_path", "./news_digest.db")
        storage: BaseStorage = SQLiteStorage(db_path)
    elif backend == "postgres":
        # Ленивый импорт, чтобы psycopg не требовался при работе только со SQLite
        from storage.postgres_storage import PostgresStorage

        pg_cfg = cfg_storage.get("postgres") or {}
        storage = PostgresStorage(pg_cfg)
    else:
        raise ValueError(
            f"Неподдерживаемый storage.backend: '{backend}'. Используйте 'sqlite' или 'postgres'."
        )

    storage.init_schema()
    return storage