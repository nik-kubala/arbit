"""Terminal veto storage, independent of temporary pause and hold records."""
import logging
import os
import stat


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class StopMarker:
    """Reserve a journal entry before the first grant, under the authority lock.

    An existing .stop is itself evidence, regardless of type or contents. The
    journal is a fallback if the directory cannot accept a new .stop. Neither
    positive record is cleared by this process, even after the other succeeds.
    """

    def __init__(self, state, book):
        self.book = book
        self.path = state / f"{book}.stop"
        self.journal = state / f"{book}.stop.pending"
        self.retry_at = None
        try:
            try:
                info = self.journal.lstat()
            except FileNotFoundError:
                with self.journal.open("xb") as stream:
                    stream.write(b"idle\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(state)
                self.pending = False
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 5:
                    raise ValueError
                self.pending = {b"idle\n": False, b"stop\n": True}[self.journal.read_bytes()]
        except (OSError, ValueError, KeyError):
            self.pending = None
            logging.getLogger(__name__).warning("coop: stop_record_unknown book=%s", book)

    def _present(self):
        try:
            self.path.lstat()
        except FileNotFoundError:
            return False
        return True

    def status(self):
        try:
            if self.pending or self._present():
                return "stop"
        except OSError:
            return "hold"
        return "hold" if self.pending is None else None

    def persist(self, now):
        if self.retry_at is not None and now < self.retry_at:
            return
        try:
            if not self._present():
                self.path.touch(exist_ok=False)
            elif self.retry_at is None:
                return
            _sync_directory(self.path.parent)
            self.retry_at = None
        except OSError:
            if self.retry_at is None:
                logging.getLogger(__name__).warning("coop: stop_write_failed book=%s", self.book)
            self.retry_at = now + .25
            if self.pending is False:
                self._save_pending()

    def _save_pending(self):
        try:
            fd = os.open(self.journal, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or os.read(fd, 6) != b"idle\n":
                    return  # preserve unknown evidence
                # Even a short write must leave an ambiguous record, never idle.
                os.ftruncate(fd, 0)
                os.fsync(fd)
                if os.pwrite(fd, b"stop\n", 0) != 5:
                    return
                os.fsync(fd)
                self.pending = True
            finally:
                os.close(fd)
        except OSError:
            pass  # The in-memory veto still propagates; retry the canonical marker.
