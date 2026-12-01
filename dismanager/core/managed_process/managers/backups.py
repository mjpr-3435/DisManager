from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ...bootstrap.paths import BACKUPS_DIR
from ...files import (
    copy_tree_with_progress,
    count_files,
    path_size_bytes,
    remove_path,
)

if TYPE_CHECKING:
    from ..process import ManagedProcess

_logger = logging.getLogger(__name__)

BACKUP_LOG_FILENAME = 'backup_log.txt'
_LOG_PREFIX = 'Backup created on: '

# Reserved directory names under `.backups/<process>/temp/`.
_TEMP_DIRNAME = 'temp'
_PACK_DIRNAME = 'pack'
_UNPACK_DIRNAME = 'unpack'
_BACKUP_TO_REMOVE_DIRNAME = 'backup_to_remove'
_PROCESS_TO_REPLACE_DIRNAME = 'process_to_replace'


@dataclass(slots=True, frozen=True)
class BackupEntry:
    """Metadata for a single stored process backup."""

    name: str
    path: Path
    created_at: str
    size_bytes: int


class BackupManager:
    """Manages rotating backups under ``.backups/<process_name>``."""

    def __init__(self, process: ManagedProcess) -> None:
        self._process = process
        self._operation_lock = threading.Lock()
        self.backups_dir.mkdir(parents=True, exist_ok=True)

    @property
    def backups_dir(self) -> Path:
        """Return the resolved ``.backups/<process_name>`` directory."""
        return (BACKUPS_DIR / self._process.name).resolve()

    def is_busy(self) -> bool:
        """Return ``True`` while a backup or restore operation is in progress."""
        return self._operation_lock.locked()

    @contextlib.contextmanager
    def _acquire_operation(self) -> Iterator[None]:
        # Non-blocking atomic acquisition: fail fast if another operation is already running.
        if not self._operation_lock.acquire(blocking=False):
            raise RuntimeError(f"A backup or restore operation is already in progress for '{self._process.name}'.")
        try:
            yield
        finally:
            self._operation_lock.release()

    def list_backups(self) -> list[BackupEntry]:
        """Return existing numbered backups within ``1..max_backups``, ordered 1..N."""
        indexed = _scan_backups(self.backups_dir, self._process.name, self._process.client.config.backups)
        return [
            BackupEntry(
                name=path.name,
                path=path,
                created_at=_read_backup_timestamp(path / BACKUP_LOG_FILENAME),
                size_bytes=path_size_bytes(path),
            )
            for _, path in indexed
        ]

    def make(self, on_progress: Callable[[int, int], None] | None = None) -> Path:
        """Create a rotating backup ``<process_name> 1`` from the process directory."""
        with self._acquire_operation():
            resolved_source = self._process.path.resolve()
            if not resolved_source.is_dir():
                raise FileNotFoundError(f"Process directory '{resolved_source}' does not exist.")

            backups_root = self.backups_dir
            backups_root.mkdir(parents=True, exist_ok=True)

            temp_dir = backups_root / _TEMP_DIRNAME
            pack_dir = temp_dir / _PACK_DIRNAME
            backup_to_remove = temp_dir / _BACKUP_TO_REMOVE_DIRNAME

            # Do not overwrite a pending backup left behind by an interrupted rotation.
            if backup_to_remove.exists():
                raise RuntimeError(
                    f"Previous backup rotation directory still exists at '{backup_to_remove}'. "
                    'Inspect or remove it before creating a new backup.'
                )

            # `temp/pack` can only hold an incomplete staging copy, so it is safe to clear.
            temp_dir.mkdir(parents=True, exist_ok=True)
            remove_path(pack_dir)

            total = count_files(resolved_source) if on_progress is not None else 0
            if on_progress is not None:
                on_progress(0, total)

            # Stage 1: Copy process files and write backup metadata into `temp/pack`.
            _logger.info("[%s] Starting backup: staging files into '%s'.", self._process.name, pack_dir)
            try:
                copy_tree_with_progress(resolved_source, pack_dir, on_progress, total=total)
                _logger.info("[%s] Staged backup files into '%s'.", self._process.name, pack_dir)

                timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                (pack_dir / BACKUP_LOG_FILENAME).write_text(f'{_LOG_PREFIX}{timestamp}\n', encoding='utf-8')
                _logger.info("[%s] Wrote '%s' into staged backup.", self._process.name, BACKUP_LOG_FILENAME)
            except BaseException:
                # If copying or writing metadata fails, discard `temp/pack` and re-raise.
                _logger.error("[%s] Backup staging failed; cleaning up '%s'.", self._process.name, pack_dir)
                remove_path(pack_dir)
                raise

            # Stage 2: Build renames in reverse order (highest index first) so each slot is freed before use.
            max_backups = self._process.client.config.backups
            indexed = _scan_backups(backups_root, self._process.name, max_backups)
            target_dir = backups_root / f'{self._process.name} 1'

            moves: list[tuple[Path, Path]] = []
            for idx, path in reversed(indexed):
                if idx >= max_backups:
                    # Move the oldest retained backup into `temp/backup_to_remove`; delete only after publication.
                    moves.append((path, backup_to_remove))
                else:
                    moves.append((path, backups_root / f'{self._process.name} {idx + 1}'))
            # Publish the newly staged backup into slot 1.
            moves.append((pack_dir, target_dir))

            _logger.info("[%s] Rotating existing backups and publishing '%s'.", self._process.name, target_dir.name)
            _publish_moves(
                self._process.name,
                moves,
                cleanup_path=backup_to_remove,
                staging_artifact=pack_dir,
                temp_dir=temp_dir,
            )
            _logger.info("[%s] Backup created: '%s'.", self._process.name, target_dir.name)
            return target_dir

    def restore(self, backup_dir: Path, on_progress: Callable[[int, int], None] | None = None) -> None:
        """Unpack ``backup_dir`` into staging and swap it with the process directory."""
        with self._acquire_operation():
            resolved_backup = backup_dir.resolve()
            if not resolved_backup.is_dir():
                raise FileNotFoundError(f"Backup directory '{resolved_backup}' does not exist.")

            backups_root = self.backups_dir
            backups_root.mkdir(parents=True, exist_ok=True)
            resolved_target = self._process.path.resolve()
            resolved_target.mkdir(parents=True, exist_ok=True)

            # Staging lives under `.backups/<process>/temp/` on the same filesystem as the process directory.
            temp_dir = backups_root / _TEMP_DIRNAME
            unpack_dir = temp_dir / _UNPACK_DIRNAME
            process_to_replace = temp_dir / _PROCESS_TO_REPLACE_DIRNAME

            # Do not overwrite live process data left behind by an interrupted restore.
            if process_to_replace.exists():
                raise RuntimeError(
                    f"Previous restore recovery directory still exists at '{process_to_replace}'. "
                    'Inspect or remove it before running another restore.'
                )

            # `temp/unpack` can only hold an incomplete staging copy, so it is safe to clear.
            temp_dir.mkdir(parents=True, exist_ok=True)
            remove_path(unpack_dir)

            total = count_files(resolved_backup, exclude_name=BACKUP_LOG_FILENAME) if on_progress is not None else 0
            if on_progress is not None:
                on_progress(0, total)

            # Stage 1: Copy backup contents (excluding `backup_log.txt`) into `temp/unpack`.
            _logger.info(
                "[%s] Starting restore from '%s': unpacking into '%s'.",
                self._process.name,
                resolved_backup.name,
                unpack_dir,
            )
            try:
                copy_tree_with_progress(
                    resolved_backup,
                    unpack_dir,
                    on_progress,
                    total=total,
                    exclude_name=BACKUP_LOG_FILENAME,
                )
                _logger.info("[%s] Unpacked backup files into '%s'.", self._process.name, unpack_dir)
            except BaseException:
                # If unpacking fails, discard `temp/unpack` and re-raise while leaving the process untouched.
                _logger.error("[%s] Restore unpacking failed; cleaning up '%s'.", self._process.name, unpack_dir)
                remove_path(unpack_dir)
                raise

            # Stage 2: Swap the live process directory with `temp/unpack`, rolling back if publication fails.
            _logger.info(
                "[%s] Swapping process directory '%s' via '%s'.",
                self._process.name,
                resolved_target,
                process_to_replace,
            )
            _publish_moves(
                self._process.name,
                [
                    (resolved_target, process_to_replace),
                    (unpack_dir, resolved_target),
                ],
                cleanup_path=process_to_replace,
                staging_artifact=unpack_dir,
                temp_dir=temp_dir,
            )
            _logger.info("[%s] Backup restored from '%s'.", self._process.name, resolved_backup.name)


# =========================================
#            Internal Helpers
# =========================================


def _scan_backups(backups_root: Path, process_name: str, max_backups: int) -> list[tuple[int, Path]]:
    prefix = f'{process_name} '
    indexed: list[tuple[int, Path]] = []
    with contextlib.suppress(OSError):
        for entry in backups_root.iterdir():
            if not entry.is_dir() or not entry.name.startswith(prefix):
                continue
            suffix = entry.name.removeprefix(prefix)
            if not suffix.isdigit():
                continue
            idx = int(suffix)
            if 1 <= idx <= max_backups and (entry / BACKUP_LOG_FILENAME).is_file():
                indexed.append((idx, entry))
    indexed.sort(key=lambda item: item[0])
    return indexed


def _publish_moves(
    process_name: str,
    moves: list[tuple[Path, Path]],
    *,
    cleanup_path: Path,
    staging_artifact: Path,
    temp_dir: Path,
) -> None:
    """Execute directory renames in order, rolling back on failure and cleaning up only on success."""
    completed: list[tuple[Path, Path]] = []
    try:
        for source, target in moves:
            _logger.debug("[%s] Renaming '%s' -> '%s'.", process_name, source, target)
            source.rename(target)
            completed.append((source, target))
    except BaseException as exc:
        _logger.error("[%s] Publication failed during rename; rolling back %d step(s).", process_name, len(completed))
        rollback_failed = False
        for source, target in reversed(completed):
            try:
                target.rename(source)
            except OSError:
                rollback_failed = True
                _logger.exception("[%s] Could not roll back '%s' to '%s'.", process_name, target, source)
        if rollback_failed:
            raise OSError(
                f"Backup publication and rollback failed. Preserve recovery files in '{temp_dir}'."
            ) from exc
        remove_path(staging_artifact)
        raise

    # All renames succeeded; remove the replaced backup or process directory if present.
    if cleanup_path.exists():
        try:
            _logger.info("[%s] Cleaning up '%s'.", process_name, cleanup_path)
            remove_path(cleanup_path)
        except OSError:
            _logger.warning(
                "[%s] Could not remove temporary directory '%s'.",
                process_name,
                cleanup_path,
                exc_info=True,
            )


def _read_backup_timestamp(log_path: Path) -> str:
    text = log_path.read_text(encoding='utf-8').strip()
    return text.removeprefix(_LOG_PREFIX).strip()
