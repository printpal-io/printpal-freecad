"""Cross-process file lock (the CAD apps share one data folder)."""
import os
import time

from . import paths


class FileLock:
    def __init__(self, path, timeout=None):
        self.path = path
        self.timeout = timeout
        self.fh = None

    def __enter__(self):
        paths.ensure_dir(os.path.dirname(self.path))
        self.fh = open(self.path, 'a+')
        deadline = None if self.timeout is None else time.time() + self.timeout
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if deadline is not None and time.time() > deadline:
                    self.fh.close()
                    raise TimeoutError(self.path) from None
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            if os.name == 'nt':
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()
