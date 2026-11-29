"""Small filesystem helpers shared by the jobs that publish output files."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, text: str) -> Path:
    """Write ``text`` to ``path`` so a concurrent reader sees the old or the new file, never half.

    The content goes to a temporary file in the same directory (so the final
    rename stays on one filesystem), is flushed to disk, and then replaces
    ``path`` with :func:`os.replace`, which is atomic on POSIX and Windows. This
    matters when a web server is serving the file while a re-run rewrites it, as
    in the Docker Compose stack, where the dashboard reads the pipeline's output
    from a shared volume.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        # mkstemp creates 0600; published files are meant to be read by other
        # processes (e.g. the unprivileged nginx user in the dashboard container).
        tmp.chmod(0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    return path
