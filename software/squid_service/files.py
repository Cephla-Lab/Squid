"""Writing a file the service keeps: the old one stays until the new one is complete."""

import contextlib
import os
import threading
from pathlib import Path


@contextlib.contextmanager
def replacing(path: Path):
    """Open a text file that takes the place of `path` when the block ends without an error.

    What the block writes goes to a file beside `path`. After an error (a full disk, text that cannot be written)
    that file is removed and `path` is as it was: opening `path` itself for writing would have emptied it first.
    """
    beside = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(beside, "w", encoding="utf-8") as f:
            yield f
        os.replace(beside, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(beside)
        raise
