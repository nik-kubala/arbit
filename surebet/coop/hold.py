"""Reversible veto for one bookmaker and reporting node, under the authority lock."""
import logging
import os
import stat

from .stop import _sync_directory


class HoldMarker:
    def __init__(self, state, book, node):
        self.book = book
        self.path = state / f"{book}.{node}.hold"
        self.journal = self.path.with_suffix(".hold.pending")
        self.failed = False
        try:
            try:
                self.journal.lstat()
            except FileNotFoundError:
                # Reserve before admission. Truncation needs no new directory entry.
                with self.journal.open("xb") as stream:
                    stream.write(b"1")
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(state)
                self.pending = False
            else:
                self.pending = self._journal()
        except (OSError, ValueError):
            self.pending = None
            logging.getLogger(__name__).warning("coop: hold_record_unknown book=%s", book)
        self.latched = self.pending is not False

    def _journal(self, *, hold=None):
        flags = os.O_RDONLY if hold is None else os.O_RDWR
        fd = os.open(self.journal, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            data = os.read(fd, 2)
            if data not in (b"", b"1") or len(data) != info.st_size:
                raise ValueError
            if hold is None:
                return not data
            if hold:
                os.ftruncate(fd, 0)
            elif os.pwrite(fd, b"1", 0) != 1:
                raise OSError
            os.fsync(fd)
            return hold
        finally:
            os.close(fd)

    def _present(self):
        try:
            self.path.lstat()
        except FileNotFoundError:
            return False
        return True

    def held(self):
        if not self.latched:
            try:
                self.latched = self._present()
            except OSError:
                self.latched = True
        return self.latched

    def persist(self):
        self.latched = True
        try:
            if not self._present():
                self.path.touch(exist_ok=False)
            elif not self.failed:
                return
            _sync_directory(self.path.parent)
            self.failed = False
        except OSError:
            if not self.failed:
                logging.getLogger(__name__).warning("coop: hold_write_failed book=%s", self.book)
            self.failed = True
            if self.pending is False:
                try:
                    self.pending = self._journal(hold=True)
                except (OSError, ValueError):
                    self.pending = None  # never clear an uncertain record on ready

    def clear(self):
        if not self.latched or self.pending is None:
            return False
        try:
            if self._present():
                self.path.unlink()
            _sync_directory(self.path.parent)
            if self.pending:
                self.pending = self._journal(hold=False)
        except (OSError, ValueError):
            return False
        self.latched = self.failed = False
        return True
