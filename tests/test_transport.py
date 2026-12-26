
import pytest

import nps3010_cli.transport as transport
from nps3010_cli.errors import ProtocolError, TransportError
from nps3010_cli.transport import SerialTransport, select_ports


def test_encode():
    assert SerialTransport.encode(" STATE ") == b"STATE\n"
    with pytest.raises(ProtocolError):
        SerialTransport.encode("ON\nOFF")


def test_select_two_explicit_ports():
    assert select_ports(["/dev/a", "/dev/b"], "all") == [
        (1, "/dev/a"),
        (2, "/dev/b"),
    ]
    assert select_ports(["/dev/a", "/dev/b"], "2") == [(2, "/dev/b")]


def test_explicit_ports_do_not_enumerate_serial_devices(monkeypatch):
    monkeypatch.setattr(transport, "serial_ports", lambda: pytest.fail("enumerated ports"))
    assert select_ports(["/dev/a"], "1") == [(1, "/dev/a")]


def test_reject_more_than_two():
    with pytest.raises(TransportError, match="at most two"):
        select_ports(["a", "b", "c"], "all")


def test_missing_slot():
    with pytest.raises(TransportError, match="not connected"):
        select_ports(["a"], "2")


def test_unresponsive_slot_does_not_shift_indices(monkeypatch):
    ports = [
        transport.PortInfo("/dev/a", None, None, None, None),
        transport.PortInfo("/dev/b", None, None, None, None),
    ]
    monkeypatch.setattr(transport, "serial_ports", lambda: ports)

    def fake_probe(port, timeout, retries):
        if port == "/dev/a":
            raise TransportError("timed out waiting for STATE")
        return object()

    monkeypatch.setattr(transport, "probe", fake_probe)

    with pytest.raises(TransportError, match=r"slot 1 \(/dev/a\) is not responding"):
        select_ports(None, "1")
    assert select_ports(None, "2") == [(2, "/dev/b")]
    assert select_ports(None, "all") == [(2, "/dev/b")]
