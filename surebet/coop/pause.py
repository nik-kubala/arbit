"""One bounded coop/3 pause per bookmaker and origin, under the peer lock."""
import json
import logging
import os
import stat

from .schema import MAX_PAUSE, number, require


def _present(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    require(stat.S_ISREG(info.st_mode) and info.st_size <= 128)
    return True


def _duration(value):
    require(number(value) and 0 < value <= MAX_PAUSE)
    return value


def _write(path, value):
    with path.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())


def _sync(path, flags):
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Pause:
    """Keep the deadline in memory even if the durable timer cannot be replaced.

    The pre-created journal is [] when idle or [seconds] during a pause. A
    truncated journal cannot parse as a shorter wait. Never infer recovery
    from a regular worker heartbeat or from an older committed timer.
    """

    def __init__(self, state, book, owner, boot):
        self.book = book
        self.path = state / f"{book}.{owner}.pause"
        self.tmp = self.path.with_suffix(".pause.tmp")
        self.journal = self.path.with_suffix(".pending")
        self.until = self.seconds = self._recorded = self._saved = 0.
        self.unknown = False
        self.retry_at = 0.
        try:
            if _present(self.path):
                self._saved = _duration(json.loads(self.path.read_bytes()))
            if _present(self.journal):
                record = json.loads(self.journal.read_bytes())
                require(type(record) is list and len(record) <= 1)
                if record:
                    self._recorded = _duration(record[0])
            else:
                # Reserve the directory entry before allowing work, including
                # on upgrade from a peer with just the numeric .pause file.
                _write(self.journal, [])
                _sync(state, os.O_RDONLY | os.O_DIRECTORY)
            if _present(self.tmp):
                require(self._recorded)  # an interrupted legacy write is ambiguous
            self.seconds = max(self._saved, self._recorded)
            if self.seconds:
                self.until = boot + self.seconds  # elapsed downtime is unknown
        except (OSError, ValueError, RecursionError):
            self.unknown = True
            logging.getLogger(__name__).warning("coop: pause_record_unknown book=%s", book)

    def extend(self, now, seconds):
        self.until = max(self.until, now + seconds)
        if seconds > self.seconds:
            self.seconds = seconds
            self.retry_at = 0.  # a longer wait needs its own durable record immediately
        self.sync(now)

    def _replace(self, path, value):
        _write(self.tmp, value)
        self.tmp.replace(path)
        _sync(path.parent, os.O_RDONLY | os.O_DIRECTORY)

    def sync(self, now):
        """Retry the write or cleanup, never restart the monotonic timer."""
        if self.unknown or not self.seconds or now < self.retry_at:
            return
        try:
            if self._saved < self.seconds:
                if self._recorded < self.seconds:
                    # Invalidate the old record before writing an extension.
                    # Even a failed first write leaves a visible unknown hold.
                    _sync(self.journal, os.O_WRONLY | os.O_TRUNC)
                    _write(self.journal, [self.seconds])
                    self._recorded = self.seconds
                self._replace(self.path, self.seconds)
                self._saved = self.seconds
            if now >= self.until:
                if self._recorded:
                    self._replace(self.journal, [])
                    self._recorded = 0.
                self.path.unlink(missing_ok=True)
                self._saved = 0.
                _sync(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                self.seconds = self.until = 0.
            self.retry_at = 0.
        except OSError:
            if not self.retry_at:
                logging.getLogger(__name__).warning("coop: pause_io_hold book=%s", self.book)
            self.retry_at = now + .25  # at most once per heartbeat
