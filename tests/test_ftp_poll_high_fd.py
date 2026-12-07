"""FTP data sockets numbered >= 1024 must still be readable-checked.

The PolaRX5 download loop used select(), which cannot take a descriptor of
1024 or more. The scheduler holds ~750 descriptors normally and more at the
midnight burst, so ~150 downloads a night failed with "filedescriptor out of
range in select()" (rek-d01, every night since at least 2026-11-25).
"""

import os
import resource
import select
import socket

import pytest

from receivers.septentrio.polarx5 import readable_waiter


@pytest.fixture
def high_fd_pair():
    """A connected socket pair whose reading end sits above FD_SETSIZE."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1600:
        pytest.skip(f"RLIMIT_NOFILE hard limit {hard} < 1600")
    if soft < 1600:
        resource.setrlimit(resource.RLIMIT_NOFILE, (1600, hard))
    a, b = socket.socketpair()
    os.dup2(b.fileno(), 1500)
    high = socket.socket(fileno=1500)
    b.close()
    try:
        yield a, high
    finally:
        a.close()
        high.close()
        if soft < 1600:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_select_really_fails_above_1024(high_fd_pair) -> None:
    """Pins the premise: if this ever passes, the test below proves nothing."""
    _, high = high_fd_pair
    with pytest.raises(ValueError, match="filedescriptor out of range"):
        select.select([high], [], [], 0)


def test_waiter_works_above_1024(high_fd_pair) -> None:
    sender, high = high_fd_pair
    wait = readable_waiter(high)
    assert wait(0.05) is False
    sender.sendall(b"SBF")
    assert wait(1.0) is True
    assert high.recv(8) == b"SBF"


def test_peer_close_reads_as_readable(high_fd_pair) -> None:
    """EOF must wake the loop so recv() returns b"" and the transfer ends."""
    sender, high = high_fd_pair
    wait = readable_waiter(high)
    sender.close()
    assert wait(1.0) is True
    assert high.recv(8) == b""


def test_watchdog_close_does_not_hang(high_fd_pair) -> None:
    """The stall watchdog closes the socket under the loop; the wait must
    return at once (POLLNVAL) instead of sleeping out its timeout forever."""
    _, high = high_fd_pair
    wait = readable_waiter(high)
    high.close()
    assert wait(2.0) is True


def test_download_loop_uses_the_waiter_not_select() -> None:
    """Guards the call site: the helper is no use if the loop stops calling it."""
    import inspect

    from receivers.septentrio import polarx5

    src = inspect.getsource(polarx5)
    assert "select.select(" not in src
    assert "wait_readable = readable_waiter(conn)" in src
    assert "if wait_readable(0.5):" in src
