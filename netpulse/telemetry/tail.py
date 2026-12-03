"""Read complete JSONL lines without altering the source log."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any

_CHECKPOINT_BYTES = 128


def _identity(path: Path, stat: os.stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}" if stat.st_ino else f"path:{path.resolve()}"


def get_file_identity(path: Path) -> str:
    return _identity(path, os.stat(path))


def make_event_key(*parts: Any) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _cursor_identity(path: Path, stat: os.stat_result) -> str:
    identity = _identity(path, stat)
    # Keep filesystem paths in the reader, outside the persisted cursor.
    return make_event_key(identity) if identity.startswith("path:") else identity


def read_incremental_jsonl_lines(
    path: Path, cursor_state: dict[str, Any] | None
) -> tuple[list[tuple[int, int, str]], dict[str, Any]]:
    state = dict(cursor_state or {})
    offset = state.get("byte_offset", 0)
    generation = state.get("file_generation", 0)
    path_stat = path.stat()
    file_id = _cursor_identity(path, path_stat)
    if (
        file_id == state.get("file_id")
        and path_stat.st_size == state.get("file_size")
        and path_stat.st_mtime_ns == state.get("mtime_ns")
    ):
        state["was_reset"] = False
        return [], state

    lines = []
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        file_id = _cursor_identity(path, stat)
        old_id = state.get("file_id")
        reset = old_id is not None and (file_id != old_id or stat.st_size < offset)
        if offset and not reset and state.get("checkpoint"):
            stream.seek(max(0, offset - _CHECKPOINT_BYTES))
            preceding = stream.read(min(offset, _CHECKPOINT_BYTES))
            reset = hashlib.sha256(preceding).hexdigest() != state["checkpoint"]
        if reset:
            generation = generation + 1 if file_id == old_id else 0
            offset = 0

        stream.seek(offset)
        # Bound the read to the observed file size so a concurrent append can be read next time.
        bytes_left = max(0, stat.st_size - offset)
        while bytes_left:
            line = stream.readline(bytes_left)
            if not line.endswith(b"\n"):
                break
            end = offset + len(line)
            text = line.rstrip(b"\r\n").decode("utf-8-sig" if offset == 0 else "utf-8", errors="replace")
            lines.append((offset, end, text))
            offset = end
            bytes_left -= len(line)

        stream.seek(max(0, offset - _CHECKPOINT_BYTES))
        checkpoint = hashlib.sha256(stream.read(min(offset, _CHECKPOINT_BYTES))).hexdigest()
    state.update(
        file_id=file_id, file_generation=generation, byte_offset=offset,
        file_size=stat.st_size, mtime_ns=stat.st_mtime_ns, was_reset=reset,
        checkpoint=checkpoint,
    )
    return lines, state


def event_file_id(state: dict[str, Any]) -> str:
    """Distinguish a reused inode after a same-file truncation."""
    generation = state.get("file_generation", 0)
    return f'{state["file_id"]}:{generation}' if generation else state["file_id"]
