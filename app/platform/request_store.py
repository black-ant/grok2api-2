"""RequestLogStore — JSONL-backed request/audit log with retention."""

from __future__ import annotations
import asyncio
import os
import shutil
from collections import deque
from datetime import date, timedelta
from pathlib import Path
from typing import Any
import orjson
from app.platform.logging.logger import logger
from app.platform.paths import log_path
from app.platform.usage_audit import audit_matches, summarize_audits

from ._request_payload import _DEFAULT_MAX_ENTRIES, _DEFAULT_RETENTION_DAYS, _LOG_FILE_PREFIX, _LOG_FILE_SUFFIX, _REQUEST_STATUS_CLASSES


class RequestLogStore:
    def __init__(
        self,
        *,
        retention_days: int = _DEFAULT_RETENTION_DAYS,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        directory: Path | None = None,
    ) -> None:
        self.retention_days = max(1, retention_days)
        self.max_entries = max(1, max_entries)
        self._entry_count: int | None = None
        self._directory = directory
        self._lock = asyncio.Lock()

    @property
    def directory(self) -> Path:
        return self._directory or log_path("requests")

    def configure(
        self,
        *,
        retention_days: int = _DEFAULT_RETENTION_DAYS,
        max_entries: int | None = None,
    ) -> None:
        self.retention_days = max(1, retention_days)
        if max_entries is not None:
            self.max_entries = max(1, max_entries)

    def retained_dates(self) -> list[str]:
        today = date.today()
        return [
            (today - timedelta(days=offset)).isoformat()
            for offset in range(self.retention_days)
        ]

    def _path_for_date(self, log_date: str | date) -> Path:
        value = log_date.isoformat() if isinstance(log_date, date) else log_date
        return self.directory / f"{_LOG_FILE_PREFIX}{value}{_LOG_FILE_SUFFIX}"

    def _prune_dates_locked(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        retained = set(self.retained_dates())
        for path in self.directory.glob(f"{_LOG_FILE_PREFIX}*{_LOG_FILE_SUFFIX}"):
            log_date = path.stem.removeprefix(_LOG_FILE_PREFIX)
            if log_date not in retained:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

    def _line_counts_locked(self) -> list[tuple[Path, int]]:
        counts: list[tuple[Path, int]] = []
        for log_date in reversed(self.retained_dates()):
            path = self._path_for_date(log_date)
            if not path.exists():
                continue
            try:
                with path.open("rb") as file:
                    count = sum(1 for line in file if line.strip())
            except FileNotFoundError:
                continue
            if count:
                counts.append((path, count))
        return counts

    def _drop_head_locked(self, path: Path, drop: int) -> None:
        """Drop the oldest `drop` lines without loading the whole file into memory."""
        tmp_path = path.with_name(f"{path.name}.tmp")
        try:
            with path.open("rb") as src, tmp_path.open("wb") as dst:
                dropped = 0
                while dropped < drop:
                    line = src.readline()
                    if not line:
                        break
                    if line.strip():
                        dropped += 1
                shutil.copyfileobj(src, dst, 1024 * 1024)
        except FileNotFoundError:
            tmp_path.unlink(missing_ok=True)
            return
        if tmp_path.stat().st_size == 0:
            tmp_path.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            return
        os.replace(tmp_path, path)

    def _trim_overflow_locked(self) -> None:
        counts = self._line_counts_locked()
        total = sum(count for _, count in counts)
        self._entry_count = total
        if self.max_entries <= 0:
            return
        overflow = total - self.max_entries
        if overflow <= 0:
            return
        for path, count in counts:
            if overflow <= 0:
                break
            try:
                if count <= overflow:
                    path.unlink(missing_ok=True)
                    overflow -= count
                    continue
                self._drop_head_locked(path, overflow)
            except OSError as exc:
                logger.warning("request log trim failed: path={} error={}", path.name, exc)
                continue
            overflow = 0
        if overflow <= 0:
            self._entry_count = self.max_entries

    def _cleanup_locked(self) -> None:
        self._prune_dates_locked()
        # Only rescan when the cached count says the cap is already exceeded.
        if self._entry_count is None or self._entry_count > self.max_entries:
            self._trim_overflow_locked()

    def _write_entry_locked(self, entry: dict[str, Any]) -> None:
        self._prune_dates_locked()
        log_date = str(entry.get("log_date") or date.today().isoformat())
        target = self._path_for_date(log_date)
        payload = orjson.dumps(entry) + b"\n"
        fd = os.open(str(target), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        if self._entry_count is not None:
            self._entry_count += 1
        # Appends are cheap; only rescan once the count drifted past the cap a bit.
        slack = max(8, self.max_entries // 50)
        if self._entry_count is None or self._entry_count > self.max_entries + slack:
            self._trim_overflow_locked()

    def _status_matches(self, item: dict[str, Any], status_class: str | None) -> bool:
        if not status_class or status_class == "all":
            return True
        if status_class not in _REQUEST_STATUS_CLASSES:
            return False
        try:
            status_code = int(item.get("status_code"))
        except (TypeError, ValueError):
            return False
        lower_bound = int(status_class[0]) * 100
        return lower_bound <= status_code < lower_bound + 100

    def _read_items_locked(
        self,
        *,
        limit: int,
        offset: int = 0,
        status_class: str | None = None,
    ) -> list[dict[str, Any]]:
        self._cleanup_locked()
        items: list[dict[str, Any]] = []
        read_limit = None if status_class and status_class != "all" else max(1, limit + max(0, offset))
        for log_date in self.retained_dates():
            path = self._path_for_date(log_date)
            if not path.exists():
                continue
            try:
                with path.open("rb") as file:
                    lines = list(file) if read_limit is None else deque(file, maxlen=read_limit)
            except FileNotFoundError:
                continue
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    item = orjson.loads(line)
                except orjson.JSONDecodeError:
                    continue
                if isinstance(item, dict) and self._status_matches(item, status_class):
                    items.append(item)
        items.sort(key=lambda item: float(item.get("created_ts") or 0), reverse=True)
        start = max(0, offset)
        return items[start:start + limit]

    def _read_all_locked(self) -> list[dict[str, Any]]:
        self._cleanup_locked()
        items: list[dict[str, Any]] = []
        for log_date in self.retained_dates():
            path = self._path_for_date(log_date)
            if not path.exists():
                continue
            try:
                with path.open("rb") as file:
                    lines = list(file)
            except FileNotFoundError:
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    item = orjson.loads(line)
                except orjson.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    items.append(item)
        items.sort(key=lambda item: float(item.get("created_ts") or 0), reverse=True)
        return items

    def _read_audit_records_locked(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for item in self._read_all_locked():
            audit = item.get("audit")
            if isinstance(audit, dict):
                records.append(audit)
        return records

    def _read_audit_page_locked(
        self,
        *,
        limit: int,
        offset: int,
        start_ts: float,
        end_ts: float,
        operation: str | None,
        model: str | None,
        status: int | None,
    ) -> tuple[int, list[dict[str, Any]]]:
        records = [
            record
            for record in self._read_audit_records_locked()
            if audit_matches(
                record,
                start_ts=start_ts,
                end_ts=end_ts,
                operation=operation,
                model=model,
                status=status,
            )
        ]
        return len(records), records[max(0, offset):max(0, offset) + limit]

    def _read_entry_locked(self, entry_id: str) -> dict[str, Any] | None:
        self._cleanup_locked()
        needle = f'"id":"{entry_id}"'.encode()
        for log_date in self.retained_dates():
            path = self._path_for_date(log_date)
            if not path.exists():
                continue
            try:
                with path.open("rb") as file:
                    for line in file:
                        if needle not in line:
                            continue
                        try:
                            item = orjson.loads(line)
                        except orjson.JSONDecodeError:
                            continue
                        if isinstance(item, dict) and item.get("id") == entry_id:
                            return item
            except FileNotFoundError:
                continue
        return None

    def _count_locked(self, *, status_class: str | None = None) -> int:
        self._cleanup_locked()
        count = 0
        for log_date in self.retained_dates():
            path = self._path_for_date(log_date)
            if not path.exists():
                continue
            try:
                with path.open("rb") as file:
                    if not status_class or status_class == "all":
                        count += sum(1 for line in file if line.strip())
                    else:
                        for line in file:
                            if not line.strip():
                                continue
                            try:
                                item = orjson.loads(line)
                            except orjson.JSONDecodeError:
                                continue
                            if isinstance(item, dict) and self._status_matches(item, status_class):
                                count += 1
            except FileNotFoundError:
                continue
        return count

    async def add(self, entry: dict[str, Any]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._write_entry_locked, entry)

    async def list(
        self,
        *,
        limit: int = 200,
        offset: int = 0,
        status_class: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._read_items_locked,
                limit=limit,
                offset=offset,
                status_class=status_class,
            )

    async def audit_page(
        self,
        *,
        limit: int,
        offset: int,
        start_ts: float,
        end_ts: float,
        operation: str | None = None,
        model: str | None = None,
        status: int | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._read_audit_page_locked,
                limit=limit,
                offset=offset,
                start_ts=start_ts,
                end_ts=end_ts,
                operation=operation,
                model=model,
                status=status,
            )

    async def audit_summary(
        self,
        *,
        period: str,
        operation: str | None = None,
        model: str | None = None,
        status: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            records = await asyncio.to_thread(self._read_audit_records_locked)
        return summarize_audits(
            records,
            period=period,
            operation=operation,
            model=model,
            status=status,
        )

    async def get(self, entry_id: str) -> dict[str, Any] | None:
        async with self._lock:
            return await asyncio.to_thread(self._read_entry_locked, entry_id)

    async def count(self, *, status_class: str | None = None) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._count_locked, status_class=status_class)
