import os
from typing import BinaryIO


def acquire_prediction_lock(file: BinaryIO) -> None:
    """Lock the run through its predictions file until the handle closes."""
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
