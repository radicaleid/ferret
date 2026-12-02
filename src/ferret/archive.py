"""Safe extraction of archives downloaded from a facility (no absolute paths, no links)."""
from __future__ import annotations

import tarfile
from pathlib import Path


def safe_extract(tgz: str | Path, dest: str | Path) -> None:
    tgz, dest = Path(tgz), Path(dest)
    with tarfile.open(tgz) as tf:
        for m in tf.getmembers():
            target = (dest / m.name).resolve()
            if not str(target).startswith(str(dest.resolve())) or m.issym() or m.islnk():
                raise ValueError(f"unsafe member in {tgz}: {m.name}")
        tf.extractall(dest, filter="data") if hasattr(tarfile, "data_filter") else tf.extractall(dest)
