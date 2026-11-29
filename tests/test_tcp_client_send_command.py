"""send_command must return the WHOLE reply, and only that reply.

Measured on HRIC/VFLS/FAGC/SLEC (2026-11-29): ``lstInternalFile, Identification``
arrives as two TCP segments (1338 B + 214 B), and a reply on a cellular link can
take longer than the caller's ``wait_time``. The old sleep-then-one-recv returned
the first segment only (or nothing), and the unread rest became the start of the
next command's reply.
"""

import time
from typing import List, Optional, Union

import pytest

from receivers.septentrio import tcp_client as tc
from receivers.septentrio.tcp_client import PolaRX5TCPClient, reply_complete

Gap = float  # a pause (seconds) in the reply stream -> recv() times out


class FakeSock:
    """Socket double: ``pending`` is buffered before send(); ``reply`` after."""

    def __init__(
        self,
        reply: List[Union[bytes, Gap]],
        pending: Optional[List[bytes]] = None,
        close_after: bool = False,
    ) -> None:
        self.reply = list(reply)
        self.pending = list(pending or [])
        self.close_after = close_after
        self.sent: List[bytes] = []
        self.timeout: Optional[float] = 1.0
        self._sent_yet = False
        self._gap_left = 0.0

    def gettimeout(self) -> Optional[float]:
        return self.timeout

    def settimeout(self, value: Optional[float]) -> None:
        self.timeout = value

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)
        self._sent_yet = True

    def recv(self, _n: int) -> bytes:
        if self.timeout == 0.0:  # drain mode: only what is already buffered
            if self.pending:
                return self.pending.pop(0)
            raise BlockingIOError
        if self.pending:  # a real socket hands out buffered bytes first
            return self.pending.pop(0)
        if not self._sent_yet:
            raise AssertionError("blocking recv before the command was sent")
        if self._gap_left <= 0 and self.reply and not isinstance(self.reply[0], bytes):
            self._gap_left = float(self.reply.pop(0))  # type: ignore[arg-type]
        if self._gap_left > 0:
            step = min(self._gap_left, self.timeout or 0.0)
            time.sleep(step)
            self._gap_left -= step
            raise TimeoutError
        if self.reply:
            return self.reply.pop(0)  # type: ignore[return-value]
        if self.close_after:
            return b""
        time.sleep(self.timeout or 0.0)
        raise TimeoutError


def client_with(sock: FakeSock) -> PolaRX5TCPClient:
    c = PolaRX5TCPClient("192.0.2.1", "TEST", 28784)
    c._sock = sock  # type: ignore[assignment]
    return c


@pytest.fixture(autouse=True)
def fast_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tc, "_RECV_SLICE_S", 0.05)


IDENT_1 = b"$R; lstInternalFile, Identification\r\n---->\r\n<hwplatform name="
IDENT_2 = b'"PolaRx5" serialnr="4103756"/>\r\nIP11>'


def test_reply_split_across_segments_is_returned_whole() -> None:
    sock = FakeSock([IDENT_1, IDENT_2])
    out = client_with(sock).send_command("lstInternalFile, Identification", 0.1)
    assert 'serialnr="4103756"' in out
    assert out.endswith("IP11>")


def test_reply_slower_than_wait_time_is_not_lost() -> None:
    sock = FakeSock(
        [0.3, b"$R: getElevationMask\r\n  ElevationMask, Tracking, 0\r\nIP11>"]
    )
    out = client_with(sock).send_command(
        "getElevationMask", wait_time=0.05, timeout=2.0
    )
    assert "ElevationMask, Tracking, 0" in out


def test_stale_tail_of_an_earlier_reply_is_not_returned() -> None:
    sock = FakeSock(
        [b"$R: getElevationMask\r\n  ElevationMask, Tracking, 0\r\nIP11>"],
        pending=[b'serialnr="999"/>\r\nIP11>'],
    )
    out = client_with(sock).send_command("getElevationMask")
    assert "999" not in out
    assert out.startswith("$R: getElevationMask")


def test_incomplete_reply_returns_partial_at_deadline() -> None:
    sock = FakeSock([IDENT_1])  # the second segment never comes
    t0 = time.monotonic()
    out = client_with(sock).send_command("lstInternalFile, Identification", timeout=0.3)
    elapsed = time.monotonic() - t0
    assert out == IDENT_1.decode()
    assert 0.25 <= elapsed < 1.5


def test_peer_close_ends_the_read() -> None:
    sock = FakeSock([IDENT_1], close_after=True)
    t0 = time.monotonic()
    out = client_with(sock).send_command("x", timeout=5.0)
    assert out == IDENT_1.decode()
    assert time.monotonic() - t0 < 1.0


def test_socket_timeout_is_restored() -> None:
    sock = FakeSock([b"ok\r\nIP11>"])
    sock.timeout = 8.0
    client_with(sock).send_command("x")
    assert sock.timeout == 8.0


def test_wait_time_never_shortens_the_deadline() -> None:
    sock = FakeSock([0.3, b"ok\r\nIP11>"])
    out = client_with(sock).send_command("x", wait_time=1.0, timeout=0.1)
    assert out.endswith("IP11>")


@pytest.mark.parametrize(
    "buf,done",
    [
        (b"$R: x\r\nIP10>", True),
        (b"$R: x\r\nIP17> \r\n", True),
        (b"$R; lst\r\n---->", False),
        (IDENT_1, False),
        (b"", False),
    ],
)
def test_reply_complete(buf: bytes, done: bool) -> None:
    assert reply_complete(buf) is done


def test_not_connected_raises() -> None:
    with pytest.raises(ConnectionError):
        PolaRX5TCPClient("192.0.2.1", "TEST").send_command("x")
