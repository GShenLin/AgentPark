"""Partial-failure recovery, orphan protection, lock error handling, and post-restore boundary regressions."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import sys
import threading
import time

import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning import archive_lock, impact_store, library
from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.impact_store import (
    append_studies,
    impacts_path_for,
    invalidate_index,
    parse_impact_lines,
)
from src.computer_use.fast_actor.learning.strategy import Strategy
from tests.test_computer_use_impact_persistence import _make_study, _measure_writes


def _seed_learning(root: Path, app: str, count: int) -> Archive:
    arch = Archive(root / 'bindings', app)
    st = Strategy()
    st.number = 2
    arch.save(st)
    if count:
        arch.record_impacts([_make_study(i) for i in range(1, count + 1)])
    return arch


def test_archive_mutation_open_impacts_handle_keeps_record_intact_and_retry_succeeds(tmp_path, monkeypatch):
    root = tmp_path / 'space-win'
    monkeypatch.setattr(library, 'project_root', lambda: root)
    app = '1' * 64
    arch = _seed_learning(root, app, 4)

    row, = library.inventory()['records']
    assert row['impact_count'] == 4
    req = library.Mutation(kind='learning', key=app, space='win', revision=row['revision'], action='archive')

    if sys.platform == 'win32':
        # Real Windows WinError 32 sharing violation while impacts log is held open for reading.
        with arch.impacts_path.open('rb'):
            with pytest.raises(PermissionError):
                library.change(req)
    else:
        real_replace = Path.replace

        def _busy_impacts(self, target):
            if self == arch.impacts_path:
                raise PermissionError(errno.EACCES, 'busy')
            return real_replace(self, target)

        monkeypatch.setattr(Path, 'replace', _busy_impacts)
        with pytest.raises(PermissionError):
            library.change(req)
        monkeypatch.setattr(Path, 'replace', real_replace)

    # Main journal and impacts log must BOTH remain intact in learning/ and visible in inventory().
    assert arch.path.exists() and arch.impacts_path.exists()
    assert not list((root / 'history' / 'learning').glob('*'))
    still, = library.inventory()['records']
    assert still['impact_count'] == 4 and still['revision'] == row['revision']

    # Retrying with the same revision after contention clears succeeds atomically.
    library.change(req)
    assert not arch.path.exists() and not arch.impacts_path.exists()
    assert not library.inventory()['records']
    assert len(list((root / 'history' / 'learning').glob('*.json'))) == 1
    assert len(list((root / 'history' / 'learning').glob('*.impacts.jsonl'))) == 1


def test_archive_mutation_rolls_back_impacts_when_journal_move_fails_and_preserves_double_error(tmp_path, monkeypatch):
    root = tmp_path / 'space-rb'
    monkeypatch.setattr(library, 'project_root', lambda: root)
    app = '2' * 64
    arch = _seed_learning(root, app, 3)

    row, = library.inventory()['records']
    req = library.Mutation(kind='learning', key=app, space='rb', revision=row['revision'], action='archive')
    real_replace = Path.replace

    def _fail_journal_move(self, target):
        if self == arch.path:
            raise PermissionError(errno.EACCES, 'journal locked')
        return real_replace(self, target)

    monkeypatch.setattr(Path, 'replace', _fail_journal_move)
    with pytest.raises(PermissionError, match='journal locked'):
        library.change(req)
    monkeypatch.setattr(Path, 'replace', real_replace)

    # Impacts log must be rolled back from history/learning into learning/.
    assert arch.path.exists() and arch.impacts_path.exists()
    assert not list((root / 'history' / 'learning').glob('*'))
    assert library.inventory()['records'][0]['impact_count'] == 3

    # Retry succeeds once journal lock clears.
    library.change(req)
    assert not arch.path.exists() and not arch.impacts_path.exists()

    # Double failure: journal move fails AND rollback fails -> preserve BOTH errors.
    arch2 = _seed_learning(root, '3' * 64, 2)
    row2, = library.inventory()['records']
    req2 = library.Mutation(kind='learning', key='3' * 64, space='rb', revision=row2['revision'], action='archive')

    def _fail_journal_and_rollback(self, target):
        if self == arch2.path:
            raise OSError('journal replace failed')
        if target == arch2.impacts_path:
            raise OSError('rollback replace failed')
        return real_replace(self, target)

    monkeypatch.setattr(Path, 'replace', _fail_journal_and_rollback)
    with pytest.raises(OSError) as exc_info:
        library.change(req2)
    monkeypatch.setattr(Path, 'replace', real_replace)
    assert 'journal replace failed' in str(exc_info.value)
    assert 'rollback replace failed' in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, OSError)


def test_import_profile_cleans_up_on_write_record_failure_and_allows_clean_retry(tmp_path, monkeypatch):
    src = tmp_path / 'src-space'
    dest = tmp_path / 'dest-space'
    app = '4' * 64
    _seed_learning(src, app, 3)

    real_write = library.write_record

    def _fail_write(path, record):
        raise OSError('simulated journal write error')

    monkeypatch.setattr(library, 'write_record', _fail_write)
    with pytest.raises(OSError, match='simulated journal write error'):
        library.import_profile(src, dest)
    monkeypatch.setattr(library, 'write_record', real_write)

    target = dest / 'learning' / f'{app}.json'
    target_impacts = impacts_path_for(target)
    assert not target.exists() and not target_impacts.exists()

    # Retrying succeeds cleanly with all 3 impacts.
    report = library.import_profile(src, dest)
    assert report[0]['written'] is True and not report[0]['conflicts']
    reloaded = Archive(dest / 'bindings', app)
    reloaded.restore(Strategy())
    assert len(reloaded.impacts) == 3

    # Double failure: write_record fails AND cleanup unlink fails -> preserve BOTH errors.
    dest2 = tmp_path / 'dest-double-fail'
    target2_impacts = impacts_path_for(dest2 / 'learning' / f'{app}.json')
    real_unlink = Path.unlink

    def _fail_unlink(self, *args, **kwargs):
        if self == target2_impacts:
            raise PermissionError('orphan cleanup blocked')
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(library, 'write_record', _fail_write)
    monkeypatch.setattr(Path, 'unlink', _fail_unlink)
    with pytest.raises(OSError) as exc_info:
        library.import_profile(src, dest2)
    monkeypatch.setattr(library, 'write_record', real_write)
    monkeypatch.setattr(Path, 'unlink', real_unlink)
    assert 'simulated journal write error' in str(exc_info.value)
    assert 'orphan cleanup blocked' in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, OSError)


def test_existing_orphan_impacts_never_overwritten_or_spliced_and_corrupt_orphan_fails_loudly(tmp_path):
    app = '5' * 64
    src_with_impacts = tmp_path / 'src-full'
    src_empty_impacts = tmp_path / 'src-empty'
    dest = tmp_path / 'dest'
    _seed_learning(src_with_impacts, app, 2)
    _seed_learning(src_empty_impacts, app, 0)

    # Plant a valid orphan .impacts.jsonl in dest with NO main journal.
    orphan_study = _make_study(99)
    orphan_path = impacts_path_for(dest / 'learning' / f'{app}.json')
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_bytes = (orphan_study.model_dump_json() + '\n').encode('utf-8')
    orphan_path.write_bytes(orphan_bytes)

    # Neither an import with impacts nor an import without impacts may overwrite or splice onto the orphan.
    for source_root in (src_with_impacts, src_empty_impacts):
        report = library.import_profile(source_root, dest)
        assert report[0]['written'] is False
        assert report[0]['conflicts'] == ['orphaned impact log']
        assert not (dest / 'learning' / f'{app}.json').exists()
        assert orphan_path.read_bytes() == orphan_bytes

    # Direct Archive operations must also refuse to adopt or splice an orphan impact log.
    arch = Archive(dest / 'bindings', app)
    with pytest.raises(ComputerUseError, match='Orphaned impact log'):
        arch.restore(Strategy())
    with pytest.raises(ComputerUseError, match='Orphaned impact log'):
        arch.record_impacts([_make_study(100)])
    with pytest.raises(ComputerUseError, match='Orphaned impact log'):
        arch.save(Strategy())
    assert not arch.path.exists() and orphan_path.read_bytes() == orphan_bytes

    # Corrupt orphan must fail loudly rather than being silently treated as a benign conflict.
    orphan_path.write_bytes(b'{"corrupt": true\n')
    with pytest.raises(ValidationError):
        library.import_profile(src_with_impacts, dest)
    orphan_path.write_bytes(b'{"truncated": true')
    with pytest.raises(ValueError, match='Truncated impact record'):
        library.import_profile(src_with_impacts, dest)


def test_append_studies_preserves_both_primary_and_rollback_failures(tmp_path, monkeypatch):
    impacts_path = tmp_path / 'learning' / 'app.impacts.jsonl'
    impacts_path.parent.mkdir(parents=True, exist_ok=True)
    seed_study = _make_study(1)
    impacts_path.write_bytes((seed_study.model_dump_json() + '\n').encode('utf-8'))

    # Case 1: fsync fails AND truncate rollback fails -> neither error is swallowed.
    real_open = Path.open

    class _FailingTruncateHandle:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def seek(self, *args):
            return self._inner.seek(*args)

        def tell(self):
            return self._inner.tell()

        def write(self, data):
            return self._inner.write(data)

        def flush(self):
            return self._inner.flush()

        def fileno(self):
            return self._inner.fileno()

        def truncate(self, *_args):
            raise OSError('rollback truncate failed')

    def _wrapped_open(self, mode='r', *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if self == impacts_path and mode == 'a+b':
            return _FailingTruncateHandle(handle)
        return handle

    monkeypatch.setattr(Path, 'open', _wrapped_open)
    monkeypatch.setattr(impact_store.os, 'fsync', lambda _fd: (_ for _ in ()).throw(OSError('primary fsync failed')))
    with pytest.raises(OSError) as exc_info:
        append_studies(impacts_path, [_make_study(2)])
    assert 'primary fsync failed' in str(exc_info.value)
    assert 'rollback truncate failed' in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, OSError)
    assert 'primary fsync failed' in str(exc_info.value.__cause__)

    # Case 2: new file write fails AND empty-file unlink cleanup fails -> both preserved.
    fresh_path = tmp_path / 'learning' / 'fresh.impacts.jsonl'
    real_unlink = Path.unlink
    monkeypatch.setattr(Path, 'open', real_open)
    monkeypatch.setattr(
        Path,
        'unlink',
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError('unlink blocked')) if self == fresh_path else real_unlink(self, *a, **kw),
    )
    with pytest.raises(OSError) as exc_info2:
        append_studies(fresh_path, [_make_study(3)])
    assert 'primary fsync failed' in str(exc_info2.value)
    assert 'unlink blocked' in str(exc_info2.value)


def test_windows_lock_retries_only_contention_and_fails_fast_on_non_contention(tmp_path, monkeypatch):
    journal_path = tmp_path / 'learning' / 'locktest.json'
    journal_path.parent.mkdir(parents=True, exist_ok=True)

    if os.name == 'nt':
        real_locking = archive_lock.msvcrt.locking
        calls = {'n': 0}

        def _non_contention_lock(_fd, _mode, _nbytes):
            calls['n'] += 1
            raise OSError(errno.EBADF, 'Bad file descriptor')

        monkeypatch.setattr(archive_lock.msvcrt, 'locking', _non_contention_lock)
        started = time.perf_counter()
        with pytest.raises(OSError) as exc_info:
            with archive_lock.archive_file_lock(journal_path, create_parent=True, timeout_sec=5.0):
                pass
        elapsed = time.perf_counter() - started
        assert calls['n'] == 1 and elapsed < 0.5 and exc_info.value.errno == errno.EBADF

        # Real contention (EACCES) retries cleanly and succeeds when released.
        attempts = {'n': 0}

        def _transient_contention(fd, mode, nbytes):
            if mode == archive_lock.msvcrt.LK_NBLCK and attempts['n'] < 2:
                attempts['n'] += 1
                raise PermissionError(errno.EACCES, 'Permission denied')
            return real_locking(fd, mode, nbytes)

        monkeypatch.setattr(archive_lock.msvcrt, 'locking', _transient_contention)
        with archive_lock.archive_file_lock(journal_path, create_parent=True, timeout_sec=2.0):
            pass
        assert attempts['n'] == 2

        # Persistent contention times out with TimeoutError chaining the PermissionError cause.
        monkeypatch.setattr(
            archive_lock.msvcrt,
            'locking',
            lambda _fd, _m, _n: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'still locked')),
        )
        with pytest.raises(TimeoutError) as timeout_info:
            with archive_lock.archive_file_lock(journal_path, create_parent=True, timeout_sec=0.02):
                pass
        assert isinstance(timeout_info.value.__cause__, PermissionError)


def test_post_restore_694_impacts_avoids_reparse_and_concurrent_import_inventory_stays_consistent(tmp_path, monkeypatch):
    root = tmp_path / 'space-694'
    monkeypatch.setattr(library, 'project_root', lambda: root)
    app = '6' * 64
    journal_path = root / 'learning' / f'{app}.json'
    initial = [_make_study(i) for i in range(694)]
    write_record(journal_path, Journal(application=app, latest=160, plan=None, reviews=[], references=[], impacts=initial))
    invalidate_index(journal_path)

    # Restore and migrate all 694 impacts.
    arch = Archive(root / 'bindings', app)
    st = Strategy()
    arch.restore(st)
    assert len(arch.impacts) == 694
    st.number = 161
    arch.save(st)
    assert Journal.model_validate_json(journal_path.read_bytes()).impacts == []
    assert len(parse_impact_lines(arch.impacts_path.read_bytes())) == 694

    # Subsequent restore + per-impact writes must not re-parse the 694 historical lines or trigger gen2 GC.
    parse_calls = {'n': 0}
    real_parse = impact_store.parse_impact_lines

    def _counting_parse(raw):
        parse_calls['n'] += 1
        return real_parse(raw)

    monkeypatch.setattr(impact_store, 'parse_impact_lines', _counting_parse)
    arch2 = Archive(root / 'bindings', app)
    arch2.restore(Strategy())
    assert len(arch2.impacts) == 694 and parse_calls['n'] == 0

    rows = _measure_writes(lambda k: arch2.record_impacts([_make_study(2000 + k)]), 5)
    assert parse_calls['n'] == 0
    assert all(not g2 for _, _, g2 in rows), rows
    assert max(tick for _, tick, _ in rows) < 20.0, rows

    # Concurrent inventory reads while impacts are appended stay consistent without errors.
    errors: list[BaseException] = []

    def _reader():
        try:
            for _ in range(10):
                rec, = library.inventory()['records']
                assert rec['impact_count'] >= 699
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=_reader)
    t.start()
    for k in range(5, 10):
        arch2.record_impacts([_make_study(2000 + k)])
    t.join(timeout=10.0)
    assert not t.is_alive() and not errors
    assert library.inventory()['records'][0]['impact_count'] == 704
