"""Provides a mechanism for not competing with other processes interacting with an MSAL cache."""
import os
import sys
import errno
import stat
import time

import portalocker  # pylint: disable=import-error


LockError = portalocker.exceptions.LockException


def _regular_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _open_lock(path, create):
    if os.name != 'nt':
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        return os.open(path, flags)

    import _winapi  # pylint: disable=import-outside-toplevel,import-error
    import msvcrt  # pylint: disable=import-outside-toplevel,import-error

    # Open the reparse point itself and deny deletion while the handle is live.
    handle = _winapi.CreateFile(
        os.fsdecode(path), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
        3, 0,  # FILE_SHARE_READ | FILE_SHARE_WRITE
        1 if create else _winapi.OPEN_EXISTING,  # CREATE_NEW
        0x00200000, 0)  # FILE_FLAG_OPEN_REPARSE_POINT
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)  # pylint: disable=no-member
    except OSError:
        _winapi.CloseHandle(handle)
        raise


class CrossPlatLock(object):
    """Offers a mechanism for waiting until another process is finished interacting with a shared
    resource. This is specifically written to interact with a class of the same name in the .NET
    extensions library.

    The lock must be in a trusted directory. Reserve its name for cooperating
    processes; pathname checks cannot prevent concurrent directory changes.
    """
    _creation_timeout = 5
    _lock_timeout = 5

    def __init__(self, lockfile_path):
        self._lockpath = lockfile_path
        self._file = None

    def _try_acquire(self, recover):
        existing = None
        try:
            descriptor = _open_lock(self._lockpath, create=True)
        except FileExistsError:
            existing = os.lstat(self._lockpath)
            if not _regular_file(existing):
                raise LockError("Expected a regular lock file with one link")
            if not recover:
                return None
            descriptor = _open_lock(self._lockpath, create=False)

        # Never let portalocker reopen or truncate the path. Lock this descriptor
        # and recheck its identity before changing any contents.
        handle = os.fdopen(descriptor, 'r+b', buffering=0)
        try:
            info = os.fstat(descriptor)
            if existing and not os.path.samestat(info, existing):
                raise LockError("Lock file changed during recovery")
            try:
                portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
            except LockError:
                return None
            info = os.fstat(descriptor)
            current = os.lstat(self._lockpath)
            if not os.path.samestat(info, current):
                return None
            if not _regular_file(info) or not _regular_file(current):
                raise LockError("Expected a regular lock file with one link")
            handle.truncate(0)
            handle.write('{} {}'.format(os.getpid(), sys.argv[0]).encode('utf-8'))
            self._file = handle
            return handle
        finally:
            if self._file is not handle:
                handle.close()

    def __enter__(self):
        recover_at = time.monotonic() + self._creation_timeout
        deadline = recover_at + self._lock_timeout
        while True:
            try:
                handle = self._try_acquire(time.monotonic() >= recover_at)
                if handle:
                    return handle
            except FileNotFoundError:
                if not os.path.isdir(os.path.dirname(self._lockpath) or '.'):
                    raise
            except PermissionError as ex:
                # A Windows owner using DeleteOnClose can produce ACCESS_DENIED
                # instead of SHARING_VIOLATION. Surface persistent access errors.
                if getattr(ex, 'winerror', None) not in (5, 32) or time.monotonic() >= deadline:
                    raise
            if time.monotonic() >= deadline:
                raise LockError("Timed out acquiring lock")
            time.sleep(0.25)

    def __exit__(self, *args):
        try:
            info = os.fstat(self._file.fileno())
            if os.name == 'nt':
                self._file.close()  # Windows requires closing before unlink.
            current = os.lstat(self._lockpath)
            if _regular_file(current) and os.path.samestat(info, current):
                os.remove(self._lockpath)
        except OSError as ex:  # pylint: disable=invalid-name
            if ex.errno not in (errno.ENOENT, errno.EACCES):
                raise
        finally:
            self._file.close()
            self._file = None
