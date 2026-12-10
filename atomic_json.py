"""Publish complete JSON documents to readers of a shared path."""
import json
import os
import time
from pathlib import Path
from uuid import uuid4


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
