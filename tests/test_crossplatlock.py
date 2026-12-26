import os
import stat
import tempfile
from unittest.mock import patch

import pytest
from msal_extensions import CrossPlatLock, FilePersistence


def test_ensure_file_deleted():
    lockfile = './test_lock_1.txt'

    try:
        FileNotFoundError
    except NameError:
        FileNotFoundError = IOError

    print("Testing with {}".format(CrossPlatLock))
    with CrossPlatLock(lockfile):
        pass

    with pytest.raises(FileNotFoundError):
        with open(lockfile):
            pass


@pytest.fixture
def lock(tmp_path):
    pytest.importorskip("portalocker")
    from msal_extensions.cache_lock import CrossPlatLock as PortalockerLock
    instance = PortalockerLock(tmp_path / "cache.lock")
    instance._creation_timeout = instance._lock_timeout = 0
    return instance


@pytest.mark.parametrize("kind", ["symlink", "dangling", "hardlink"])
def test_reject_lock_links(tmp_path, lock, kind):
    from msal_extensions.cache_lock import LockError
    target = tmp_path / "other"
    if kind != "dangling":
        target.write_bytes(b"unchanged")
    if kind == "hardlink":
        os.link(target, lock._lockpath)
    else:
        lock._lockpath.symlink_to(target)
    with pytest.raises(LockError):
        with lock:
            pytest.fail("Acquired a linked file")
    assert os.path.lexists(lock._lockpath)
    if kind == "dangling":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"unchanged"


def test_recovery_open_does_not_follow_link(tmp_path, lock, monkeypatch):
    from msal_extensions import cache_lock
    path = lock._lockpath
    path.touch()
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    original = cache_lock._open_lock

    def replace_before_open(filename, create):
        if not create:
            path.unlink()
            path.symlink_to(target)
        return original(filename, create)

    monkeypatch.setattr(cache_lock, "_open_lock", replace_before_open)
    with pytest.raises((cache_lock.LockError, OSError)):
        with lock:
            pytest.fail("Acquired a replacement")
    assert path.is_symlink()
    assert target.read_bytes() == b"unchanged"


def test_retry_rejects_link(tmp_path, lock):
    from msal_extensions.cache_lock import LockError
    path = lock._lockpath
    path.touch()
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    lock._creation_timeout = 5

    def replace_on_retry(_):
        path.unlink()
        path.symlink_to(target)

    with patch("msal_extensions.cache_lock.time.sleep", side_effect=replace_on_retry) as wait:
        with pytest.raises(LockError):
            with lock:
                pytest.fail("Acquired a linked file on retry")
    wait.assert_called_once()
    assert target.read_bytes() == b"unchanged"


def test_wait_for_delete_on_close(tmp_path):
    pytest.importorskip("portalocker")
    with tempfile.NamedTemporaryFile(dir=tmp_path) as owner:
        with patch("msal_extensions.cache_lock.time.sleep", side_effect=lambda _: owner.close()):
            with CrossPlatLock(owner.name):
                assert owner.closed
        assert not os.path.exists(owner.name)


def test_contention_timeout_and_stale_recovery(lock):
    import portalocker
    path = lock._lockpath
    with path.open("w+b", buffering=0) as owner:
        owner.write(b"existing owner data longer than a PID")
        owner.seek(0)
        portalocker.lock(owner, portalocker.LOCK_EX | portalocker.LOCK_NB)
        with pytest.raises(portalocker.exceptions.LockException):
            with lock:
                pytest.fail("Acquired a held lock")
        assert owner.read() == b"existing owner data longer than a PID"
    with lock as acquired:
        acquired.seek(0)
        assert acquired.read().startswith(str(os.getpid()).encode() + b" ")
    assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows denies replacement of an open lock")
@pytest.mark.parametrize("link", [True, False])
def test_cleanup_keeps_replacement(tmp_path, lock, link):
    path = lock._lockpath
    with lock:
        path.unlink()
        if link:
            path.symlink_to(tmp_path / "other")
        else:
            path.write_bytes(b"replacement")
    assert os.path.lexists(path)
    assert path.is_symlink() if link else path.read_bytes() == b"replacement"


@pytest.mark.skipif(os.name == "nt", reason="Unix directory modes")
def test_private_cache_directories_preserve_shared_parent(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o770)
    previous = os.umask(0)
    try:
        FilePersistence(str(shared / "new" / "nested" / "cache"))
    finally:
        os.umask(previous)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o770
    for directory in (shared / "new", shared / "new" / "nested"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
