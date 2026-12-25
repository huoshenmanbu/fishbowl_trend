"""Publish complete JSON documents to readers of a shared path."""
from contextlib import contextmanager
import errno
import json
import os
import time
from pathlib import Path
from uuid import uuid4
from datetime import date
from math import isfinite


def deviation_snapshot(report):
    rows = []
    for row in report.get('results', []):
        value = row.get('deviation_rate')
        if row.get('index_code') and isinstance(value, (float, int)) and isfinite(value):
            rows.append(dict(group=row.get('group') or 'market', index_code=row['index_code'],
                             deviation_rate=value))
            if row.get('status') in ('YES', 'NO'):
                rows[-1]['status'] = row['status']
    return dict(report_date=report.get('report_date'), results=rows)


def previous_deviations(directory, current):
    return next(deviation_history(directory, current), None)


def deviation_history(directory, current):
    """Yield one valid snapshot per earlier date, newest first."""
    candidates = []
    for prefix in ('deviations_', 'trend_result_'):
        for path in directory.glob(prefix + '????-??-??.json'):
            stamp = path.stem[len(prefix):]
            try:
                if date.fromisoformat(stamp).isoformat() == stamp and stamp < current:
                    candidates.append((stamp, prefix == 'deviations_', path))
            except ValueError:
                continue
    last = None
    for stamp, _, path in sorted(candidates, reverse=True):
        if stamp == last:
            continue
        try:
            snapshot = deviation_snapshot(json.loads(path.read_text(encoding='utf-8')))
            if snapshot['report_date'] == stamp and snapshot['results']:
                last = stamp
                yield snapshot
        except (OSError, ValueError, AttributeError, TypeError, OverflowError):
            continue


def write_latest_report(path, report):
    """Archive the last intraday values when the dashboard rolls to a new date."""
    path = Path(path)
    stamp = date.fromisoformat(report['report_date']).isoformat()
    try:
        old = json.loads(path.read_text(encoding='utf-8'))
        prior = date.fromisoformat(old.get('report_date')).isoformat()
        snapshot = deviation_snapshot(old) if prior < stamp else None
    except (OSError, ValueError, AttributeError, TypeError, OverflowError):
        snapshot = None
    if snapshot and snapshot['results']:
        write_json(path.with_name(f'deviations_{prior}.json'), snapshot)
    write_json(path, report)


def write_json(path, payload):
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    handle = temporary.open('x', encoding='utf-8')
    try:
        with handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                break
            except PermissionError as exc:
                # Concurrent readers or writers can briefly hold the Windows destination.
                if getattr(exc, 'winerror', None) not in (5, 32) or attempt == 5:
                    raise
                time.sleep(0.01 * 2 ** attempt)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


@contextmanager
def collection_lock(directory, timeout=0, name='collection.lock'):
    """Serialize collection and publication across processes and release on exit."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / name).open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(handle, fcntl.LOCK_UN)

        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.25)
        try:
            yield True
        finally:
            release()
