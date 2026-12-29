from abc import ABC, abstractmethod
from datetime import date, datetime


class BaseStorage(ABC):
    """Единый контракт для работы с хранилищем новостей и истории запусков."""

    @abstractmethod
    def init_schema(self) -> None:
        """Создает необходимые таблицы при их отсутствии."""

    @abstractmethod
    def start_run(self, started_at: str, provider: str, model: str) -> int:
        """Регистрирует старт запуска дайджеста и возвращает его ID."""

    @abstractmethod
    def news_exists(self, news_hash: str) -> bool:
        """Проверяет, встречалась ли новость ранее."""

    @abstractmethod
    def save_news_item(self, item: dict) -> None:
        """Сохраняет новую публикацию в хранилище (с sent_in_digest = 0)."""

    @abstractmethod
    def get_dtfrom(self, digest_id: int, dtfrom: str = '') -> date:
        """Сохраняет новую публикацию в хранилище (с sent_in_digest = 0)."""

    @abstractmethod
    def news_for_digest(self, secname: str, digest_id: int, dtfrom: str = '', dtto: str = '') -> list:
        """Выборка списка свежих новостей для отправки в дайджесте."""

    @abstractmethod
    def finish_run(self, digest_id: int, finished_at: str, model: str, new_items_count: int, email_sent: int,
                   status: str, digest_text: str='', error_message: str='') -> None:
        """Фиксирует успешное завершение запуска."""

    @abstractmethod
    def close(self) -> None:
        """Закрывает соединение с БД."""