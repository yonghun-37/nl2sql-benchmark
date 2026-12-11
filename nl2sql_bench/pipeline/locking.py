import os
from typing import BinaryIO


def acquire_prediction_lock(file: BinaryIO) -> None:
    """Lock the run through its predictions file until the handle closes."""
    acquire_file_lock(file, blocking=False)


def acquire_file_lock(file: BinaryIO, *, blocking: bool = True) -> None:
    """Lock a file until the handle closes."""
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
