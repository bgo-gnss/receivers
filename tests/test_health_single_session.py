"""A health check must use ONE control-port connection, not one per SBF block.

SEYD, FAGD and GRVV (2026-11) ended up refusing 28784 until rebooted, after
~2 years of uptime under a health check that opened ~10 connections (and on
fw 5.7 sent ~10 logins) every 5 minutes. These tests drive the real extractor
against a fake PolaRx5 on a localhost socket.
"""

import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

import pytest

from receivers.health.polarx5_tcp_extractor import PolaRX5TCPExtractor

BLOCK_IDS = {
    "PowerStatus": 4101,
    "ReceiverStatus": 4014,
    "DiskStatus": 4059,
    "PVTGeodetic": 4007,
    "PVTSatCartesian": 4008,
    "ChannelStatus": 4013,
    "NTRIPClientStatus": 4053,
    "NTRIPServerStatus": 4122,
    "ReceiverSetup": 5902,
}

LOG_SESSION_REPLY = (
    "$R: getLogSession\r\n"
    '  LogSession, LOG1, Enabled, DSK1, "15s_24hr", After1Year, High, Continuous\r\n'
)


def sbf_block(block_id: int, payload_len: int = 400) -> bytes:
    length = 8 + payload_len
    return (
        b"$@" + b"\x00\x00" + struct.pack("<HH", block_id, length) + bytes(payload_len)
    )


class FakePolaRx5:
    """Answers ``esoc`` like a real PolaRx5, and ``getLogSession`` with text.

    Reply order measured on SEYD/GRVV (fw 5.5/5.6, 2026-11-30): the SBF block
    comes FIRST, at the next epoch (``block_delay``), then the
    ``$R: esoc, IP10, <name>`` / ``SBFOnce`` text and the prompt, sometimes
    later still (``text_delay``). Blocks in ``missing`` are never emitted.

    ``close_after`` drops a connection after that many commands on it, to
    simulate a cellular link breaking mid-check.
    """

    def __init__(
        self,
        close_after: Optional[int] = None,
        late_prompt: bool = False,
        drop_on: Optional[str] = None,
        block_delay: float = 0.0,
        text_delay: float = 0.0,
        missing: Tuple[str, ...] = (),
        ascii_delay: float = 0.0,
        drops_early_input: bool = False,
    ):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.connections = 0
        self.commands: List[List[str]] = []
        self.close_after = close_after
        self.late_prompt = late_prompt
        self.drop_on = drop_on  # hang up on this command WITHOUT replying (once)
        self.block_delay, self.text_delay, self.missing = (
            block_delay,
            text_delay,
            missing,
        )
        self.ascii_delay = ascii_delay
        # Real receivers DROP a command typed before their prompt is back
        # (live on SEYD 2026-11-30): input received mid-reply is discarded.
        self.drops_early_input = drops_early_input
        self.dropped: List[str] = []
        self._stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        self.srv.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                continue
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        cmds: List[str] = []
        self.commands.append(cmds)
        conn.sendall(b"IP10>")
        buf = b""
        with conn:
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode().strip()
                    cmds.append(cmd)
                    if self.drop_on and cmd.endswith(self.drop_on):
                        self.drop_on = None
                        return
                    if cmd.startswith("esoc"):
                        name = cmd.split(",")[-1].strip()
                        time.sleep(self.block_delay)
                        if name not in self.missing:
                            conn.sendall(sbf_block(BLOCK_IDS.get(name, 1)))
                        time.sleep(self.text_delay)
                        if self.drops_early_input:
                            conn.setblocking(False)
                            try:
                                early = conn.recv(4096)
                            except BlockingIOError:
                                early = b""
                            conn.setblocking(True)
                            if early:
                                self.dropped.append(early.decode().strip())
                        conn.sendall(
                            f"$R: {cmd}\r\n  SBFOnce, IP10, {name}\r\nIP10>".encode()
                        )
                        if self.late_prompt:
                            time.sleep(0.05)
                            conn.sendall(b"IP10>")  # a stray prompt after the block
                    elif cmd == "getLogSession":
                        time.sleep(self.ascii_delay)
                        conn.sendall(LOG_SESSION_REPLY.encode() + b"IP10>")
                    else:
                        conn.sendall(b"$E: Invalid command!\r\nIP10>")
                    if self.close_after and len(cmds) >= self.close_after:
                        return

    def stop(self) -> None:
        self._stop = True
        self.srv.close()


@pytest.fixture
def fake():
    servers: List[FakePolaRx5] = []

    def make(**kw) -> FakePolaRx5:
        s = FakePolaRx5(**kw)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.stop()


def extractor_for(port: int) -> PolaRX5TCPExtractor:
    ex = PolaRX5TCPExtractor("127.0.0.1", "TEST", port=port, timeout=2.0)
    ex.tcp_username = ex.tcp_password = None  # pre-5.7: no login
    ex.firmware_version = "5.5.0"
    return ex


PORTS_DONE = {"control": {"port": 0, "open": True, "status": "ok", "detail": "open"}}


def test_whole_health_check_uses_one_connection(fake) -> None:
    srv = fake()
    ex = extractor_for(srv.port)
    health = ex.extract_health_data(port_status=dict(PORTS_DONE))
    assert srv.connections == 1, srv.commands
    assert health["data_quality"]["control_connections"] == 1
    sent = srv.commands[0]
    # every block was asked for, on that one connection
    for name in ("PowerStatus", "ReceiverStatus", "PVTSatCartesian", "ReceiverSetup"):
        assert any(c.endswith(name) for c in sent), (name, sent)
    assert "getLogSession" in sent
    assert health["metrics"]["logging_sessions"]


def test_given_port_status_is_not_probed_again(fake, monkeypatch) -> None:
    srv = fake()
    ex = extractor_for(srv.port)
    monkeypatch.setattr(
        ex, "_check_port_status", lambda: pytest.fail("ports probed twice")
    )
    health = ex.extract_health_data(port_status=dict(PORTS_DONE))
    assert health["metrics"]["ports"]["control"]["open"] is True


EXPECTED = (
    "PowerStatus",
    "ReceiverStatus",
    "DiskStatus",
    "PVTGeodetic",
    "PVTSatCartesian",
    "NTRIPClientStatus",
    "NTRIPServerStatus",
    "ReceiverSetup",
    "getLogSession",
)


def test_broken_session_reopens_once_and_finishes(fake, monkeypatch) -> None:
    # A prompt slower than the session's prompt wait leaves the reply's trailing
    # text for the NEXT query to meet; switch the wait off to reproduce that.
    monkeypatch.setattr(PolaRX5TCPExtractor, "ESOC_PROMPT_WAIT_S", 0.0)
    srv = fake(close_after=3)  # the link drops after the 3rd command
    ex = extractor_for(srv.port)
    health = ex.extract_health_data(port_status=dict(PORTS_DONE))
    flat = [c for conn in srv.commands for c in conn]
    # No query is lost to the dead socket: every one reached the receiver.
    for name in EXPECTED:
        assert any(c.endswith(name) for c in flat), (name, srv.commands)
    assert health["metrics"]["logging_sessions"]
    # One reconnect per drop, never one per block.
    assert srv.connections <= 1 + len(flat) // 3 + 1
    assert srv.connections < len(flat)


def test_stray_prompt_does_not_end_the_next_ascii_reply(fake) -> None:
    srv = fake(late_prompt=True)
    ex = extractor_for(srv.port)
    health = ex.extract_health_data(port_status=dict(PORTS_DONE))
    assert srv.connections == 1
    sessions = health["metrics"].get("logging_sessions")
    assert sessions, "getLogSession reply was cut short by a stale prompt"


def test_login_is_sent_once_per_check_on_fw57(fake) -> None:
    srv = fake()
    ex = extractor_for(srv.port)
    ex.tcp_username, ex.tcp_password = "u", "p"
    ex.firmware_version = "5.7.0"
    ex.extract_health_data(port_status=dict(PORTS_DONE))
    logins = [c for conn in srv.commands for c in conn if c.startswith("login")]
    assert len(logins) == 1, logins


def test_outside_a_check_each_query_still_owns_its_connection(fake) -> None:
    srv = fake()
    ex = extractor_for(srv.port)
    assert ex._send_ascii_command("getLogSession")
    assert ex._send_ascii_command("getLogSession")
    assert srv.connections == 2


def test_hangup_mid_reply_does_not_wait_out_the_deadline(fake) -> None:
    srv = fake(drop_on="PowerStatus")  # closes with the reply still owed
    ex = extractor_for(srv.port)
    t0 = time.monotonic()
    assert ex._send_ascii_command("getLogSession")  # warm, owned connection
    with ex._single_session():
        # The hang-up is noticed at once (no 2 s spin) and the query is retried
        # on a fresh connection, which answers.
        assert ex._query_power_status() is not None
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"spun {elapsed:.1f}s on a closed socket"
        assert ex._send_ascii_command("getLogSession")  # same retried session
    assert srv.connections == 3  # warm-up, the dropped session, the retry


def test_previous_replys_trailing_text_does_not_end_the_wait(fake, monkeypatch) -> None:
    """The live failure: on a shared session the previous request's trailing
    ``$R: esoc`` text lands in this read, then a pause before the block. The old
    "data received + 0.5 s pause => give up" rule lost ReceiverStatus, DiskStatus
    and three more blocks on SEYD."""
    # A prompt slower than the session's prompt wait leaves the reply's trailing
    # text for the NEXT query to meet; switch the wait off to reproduce that.
    monkeypatch.setattr(PolaRX5TCPExtractor, "ESOC_PROMPT_WAIT_S", 0.0)
    srv = fake(block_delay=0.7, text_delay=0.3)
    ex = extractor_for(srv.port)
    with ex._single_session():
        assert ex._send_sbf_request("PowerStatus", 4101) is not None
        assert ex._send_sbf_request("ReceiverStatus", 4014) is not None
    assert srv.connections == 1


def test_a_block_that_never_comes_ends_at_its_own_reply(fake) -> None:
    srv = fake(missing=("NTRIPClientStatus",))
    ex = extractor_for(srv.port)
    t0 = time.monotonic()
    with ex._single_session():
        assert ex._send_sbf_request("NTRIPClientStatus", 4053) is None
    # Answered at once, so it ends at once: not at the 0.5 s pause, not at 2 s.
    assert time.monotonic() - t0 < 0.3


def test_trailing_esoc_text_does_not_end_an_ascii_reply(fake, monkeypatch) -> None:
    """Live on ELDC/SEYD/HAFC: ReceiverSetup's trailing ``$R: esoc`` text, then
    a pause, ended the getLogSession read with no log sessions in it."""
    # A prompt slower than the session's prompt wait leaves the reply's trailing
    # text for the NEXT query to meet; switch the wait off to reproduce that.
    monkeypatch.setattr(PolaRX5TCPExtractor, "ESOC_PROMPT_WAIT_S", 0.0)
    srv = fake(block_delay=0.2, text_delay=0.3, ascii_delay=1.2)
    ex = extractor_for(srv.port)
    with ex._single_session():
        assert ex._send_sbf_request("ReceiverSetup", 5902) is not None
        reply = ex._send_ascii_command("getLogSession")
    assert reply and "LogSession, LOG1" in reply


def test_next_command_waits_for_the_previous_prompt(fake) -> None:
    """A command sent between an esoc's block and its prompt was dropped by
    the receiver; the session must wait for the prompt before sending on."""
    srv = fake(text_delay=0.3, drops_early_input=True)
    ex = extractor_for(srv.port)
    with ex._single_session():
        assert ex._send_sbf_request("ReceiverSetup", 5902) is not None
        reply = ex._send_ascii_command("getLogSession")
    assert not srv.dropped, srv.dropped
    assert reply and "LogSession, LOG1" in reply
