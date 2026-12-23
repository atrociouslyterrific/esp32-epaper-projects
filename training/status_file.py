"""Safe saving of status.json, which the brain, voice and motion trainers all update at once."""
import fcntl
import functools
import json
import os


def one_at_a_time(path):
    """Decorator: only one trainer at a time may read and rewrite the file, so no progress is lost."""
    def wrap(fn):
        @functools.wraps(fn)
        def locked(*args, **kwargs):
            with open(path + ".lock", "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes, even after a crash
                return fn(*args, **kwargs)
        return locked
    return wrap


def save(path, data):
    """Write a temporary file of our own, then swap it in: readers never see half a file."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def next_version(prev_status, key, current):
    """The next unused version number: one more than the highest so far, here or in the history."""
    try:
        with open(prev_status) as f:
            used = [h.get(key) or 0 for h in json.load(f).get("history", [])]
    except Exception:  # no history yet
        used = []
    return max([current, *used]) + 1
