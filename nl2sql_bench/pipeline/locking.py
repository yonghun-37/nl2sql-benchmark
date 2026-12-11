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


def repair_jsonl_tail(file: BinaryIO) -> int:
    """Remove an interrupted final line and seek to the append position while locked."""
    end = file.seek(0, os.SEEK_END)
    position = end
    while position:
        start = max(0, position - 4096)
        file.seek(start)
        newline = file.read(position - start).rfind(b"\n")
        if newline >= 0:
            position = start + newline + 1
            break
        position = start
    if position != end:
        file.truncate(position)
    file.seek(position)
    return position
