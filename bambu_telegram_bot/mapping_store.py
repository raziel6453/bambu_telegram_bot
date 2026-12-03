"""Durable, owner-only JSON files for the bot's private state."""
import json
import os
import tempfile


def write_json_atomic(path, data, **dump_options):
    """Replace path atomically (mode 0600); a crash leaves the old or new file."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, **dump_options)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_mapping(path):
    """Return the slot mapping; raise rather than treat a damaged file as empty."""
    try:
        with open(path, encoding="utf-8") as f:
            mapping = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(mapping, dict):
        raise ValueError("Invalid mapping file")
    return mapping
