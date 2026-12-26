"""CH340 discovery and resilient transport for the isolated UART."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass

import serial
from serial.tools import list_ports

try:
    import termios

    _OPEN_ERRORS: tuple[type[BaseException], ...] = (
        OSError,
        serial.SerialException,
        termios.error,
    )
except ImportError:
    _OPEN_ERRORS = (OSError, serial.SerialException)

from .errors import ProtocolError, TransportError
from .protocol import (
    TELEMETRY_FRAME_SIZE,
    TELEMETRY_SOF,
    State,
    Telemetry,
    parse_state,
    parse_telemetry,
)

VID = 0x1A86
PID = 0x7523
MAX_DEVICES = 2
PROBE_TIMEOUT = 0.45
PROBE_RETRIES = 2


@dataclass(frozen=True)
class PortInfo:
    port: str
    location: str | None
    usb_serial: str | None
    manufacturer: str | None
    product: str | None

    def to_dict(self) -> dict:
        return asdict(self)


def serial_ports() -> list[PortInfo]:
    ports = [
        PortInfo(
            port=item.device,
            location=item.location,
            usb_serial=item.serial_number,
            manufacturer=item.manufacturer,
            product=item.product,
        )
        for item in list_ports.comports()
        if item.vid == VID and item.pid == PID
    ]
    return sorted(ports, key=lambda item: (item.location or "", item.port))


class SerialTransport:
    def __init__(
        self,
        port: str,
        timeout: float = 1.0,
        retries: int = 10,
        quiet: float = 0.12,
    ) -> None:
        if timeout <= 0 or quiet < 0 or retries < 0:
            raise TransportError("timeout must be positive; quiet/retries cannot be negative")
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self.quiet = quiet
        self._serial: serial.Serial | None = None

    def open(self) -> SerialTransport:
        try:
            self._serial = serial.Serial(
                self.port,
                baudrate=9600,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=min(0.1, self.timeout),
                write_timeout=self.timeout,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
                exclusive=True,
            )
            self._serial.reset_input_buffer()
        except _OPEN_ERRORS as exc:
            self.close()
            raise TransportError(f"cannot open {self.port}: {exc}") from exc
        return self

    @property
    def serial(self) -> serial.Serial:
        if self._serial is None:
            raise TransportError("serial session is not open")
        return self._serial

    def close(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            finally:
                self._serial = None

    @staticmethod
    def encode(command: str) -> bytes:
        command = command.strip()
        if not command or "\r" in command or "\n" in command:
            raise ProtocolError("command must be one non-empty ASCII line")
        try:
            return (command + "\n").encode("ascii")
        except UnicodeEncodeError as exc:
            raise ProtocolError("commands must be ASCII") from exc

    def command(self, command: str) -> list[str]:
        try:
            self.serial.reset_input_buffer()
            self.serial.write(self.encode(command))
            self.serial.flush()
            lines: list[str] = []
            deadline = time.monotonic() + self.timeout
            last_data = time.monotonic()
            ascii_line = bytearray()
            while time.monotonic() < deadline:
                raw = self.serial.read(1)
                if raw:
                    last_data = time.monotonic()
                    if raw == TELEMETRY_SOF[:1]:
                        second = self.serial.read(1)
                        if second == TELEMETRY_SOF[1:]:
                            rest = self.serial.read(TELEMETRY_FRAME_SIZE - 2)
                            if len(rest) == TELEMETRY_FRAME_SIZE - 2:
                                try:
                                    parse_telemetry(raw + second + rest)
                                    continue
                                except ProtocolError:
                                    ascii_line.extend(raw + second + rest)
                            else:
                                ascii_line.extend(raw + second + rest)
                        else:
                            ascii_line.extend(raw + second)
                    elif raw in (b"\r", b"\n"):
                        text = ascii_line.decode("ascii", "replace").strip()
                        ascii_line.clear()
                        if text:
                            lines.append(text)
                            # All routine CLI responses have a known first line;
                            # avoid the legacy 120 ms quiet wait where possible.
                            if command == "STATE" and text.startswith("STATE "):
                                break
                    else:
                        ascii_line.extend(raw)
                elif lines and time.monotonic() - last_data >= self.quiet:
                    break
            return lines
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as exc:
            raise TransportError(f"serial I/O failed on {self.port}: {exc}") from exc

    def command_until(self, command: str, prefix: str) -> list[str]:
        last: list[str] = []
        for attempt in range(self.retries + 1):
            last = self.command(command)
            if any(line.startswith(prefix) for line in last):
                return last
            if attempt < self.retries:
                time.sleep(0.1)
        raise TransportError(
            f"{self.port} did not acknowledge {command!r} after "
            f"{self.retries + 1} attempts (last response: {last!r})"
        )

    def state(self) -> State:
        lines = self.command_until("STATE", "STATE ")
        line = next(line for line in lines if line.startswith("STATE "))
        return parse_state(line)

    def telemetry(self, duration: float = 0, count: int = 0):
        started = time.monotonic()
        matched = 0
        previous_sequence: int | None = None
        elapsed_steps = 0
        while (not duration or time.monotonic() - started < duration) and (
            not count or matched < count
        ):
            byte = self.serial.read(1)
            if byte != TELEMETRY_SOF[:1]:
                continue
            if self.serial.read(1) != TELEMETRY_SOF[1:]:
                continue
            rest = self.serial.read(TELEMETRY_FRAME_SIZE - 2)
            if len(rest) != TELEMETRY_FRAME_SIZE - 2:
                continue
            try:
                record = parse_telemetry(TELEMETRY_SOF + rest)
            except ProtocolError:
                continue
            if previous_sequence is not None:
                elapsed_steps += (record.sequence - previous_sequence) & 0xFFFF
            previous_sequence = record.sequence
            # The compact wire frame omits a timestamp. Expose an unwrapped,
            # capture-relative device time while retaining raw sequence.
            record = Telemetry(
                **(record.to_dict() | {"device_time_ms": elapsed_steps * 50})
            )
            matched += 1
            yield record

    def __enter__(self) -> "SerialTransport":  # noqa: UP037
        return self.open()

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


TransportFactory = Callable[[str, float, int], SerialTransport]


def probe(port: str, timeout: float, retries: int) -> State:
    with SerialTransport(port, timeout, retries) as transport:
        return transport.state()


def discover(timeout: float, retries: int) -> list[dict]:
    probe_timeout = min(timeout, PROBE_TIMEOUT)
    probe_retries = min(retries, PROBE_RETRIES)
    found = []
    for slot, metadata in enumerate(serial_ports(), 1):
        item = {"slot": slot, **metadata.to_dict()}
        try:
            item["state"] = probe(metadata.port, probe_timeout, probe_retries).to_dict()
            item["compatible"] = True
        except (TransportError, ProtocolError) as exc:
            item["compatible"] = False
            item["error"] = str(exc)
        found.append(item)
    return found


def compatible_ports(timeout: float = PROBE_TIMEOUT, retries: int = PROBE_RETRIES) -> list[str]:
    found: list[str] = []
    for metadata in serial_ports():
        try:
            probe(metadata.port, timeout, retries)
        except (TransportError, ProtocolError):
            continue
        found.append(metadata.port)
    return found


def select_ports(
    explicit: list[str] | None,
    device: str | None,
    timeout: float = PROBE_TIMEOUT,
    retries: int = PROBE_RETRIES,
) -> list[tuple[int, str]]:
    unavailable: dict[int, tuple[str, str]] = {}
    if explicit:
        paths = list(dict.fromkeys(explicit))
        indexed = list(enumerate(paths, 1))
    else:
        probe_timeout = min(timeout, PROBE_TIMEOUT)
        probe_retries = min(retries, PROBE_RETRIES)
        indexed = []
        for slot, metadata in enumerate(serial_ports(), 1):
            try:
                probe(metadata.port, probe_timeout, probe_retries)
            except (TransportError, ProtocolError) as exc:
                unavailable[slot] = (metadata.port, str(exc))
                continue
            indexed.append((slot, metadata.port))
    if len(indexed) > MAX_DEVICES:
        raise TransportError(
            f"{len(indexed)} NPS3010/explicit ports found; this controller supports at most two"
        )
    if not indexed:
        raise TransportError("no NPS3010 serial port found; connect an NPS3010 or use --port")
    if device is None:
        if len(indexed) == 1:
            return indexed
        raise TransportError(
            "multiple NPS3010 units found; specify --device 1, --device 2, or --device all"
        )
    if device == "all":
        return indexed
    slot = int(device)
    by_slot = dict(indexed)
    if slot not in by_slot:
        if slot in unavailable:
            port, reason = unavailable[slot]
            raise TransportError(f"NPS3010 slot {slot} ({port}) is not responding: {reason}")
        raise TransportError(f"NPS3010 slot {slot} is not connected")
    return [(slot, by_slot[slot])]
