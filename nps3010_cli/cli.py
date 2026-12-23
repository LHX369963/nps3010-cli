"""Command-line upper computer for up to two NPS3010 units."""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import statistics
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .errors import NPS3010Error, ProtocolError, TransportError
from .instrument import NPS3010
from .transport import SerialTransport, discover, select_ports


def emit(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")), flush=True)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="nps3010", description="Control up to two NPS3010 bench power supplies")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("-p", "--port", action="append", help="serial port, repeat for two NPS3010 units")
    ap.add_argument("-d", "--device", choices=("1", "2", "all"), help="required only when multiple units are attached")
    ap.add_argument("--timeout", type=float, default=1.0, help="seconds per command attempt")
    ap.add_argument("--retries", type=int, default=10, help="retries for the slow isolated UART")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list and probe attached CH340 adapters")
    sub.add_parser("state", help="read setpoints, output readback, and output state")
    readback = sub.add_parser("readback", help="sample output readback and return one summary")
    readback.add_argument("--samples", type=int, default=7)
    readback.add_argument("--min-interval", type=int, default=120, metavar="MS")
    readback.add_argument("--max-interval", type=int, default=380, metavar="MS")
    readback.add_argument("--json", action="store_true")
    sub.add_parser("read-adc", help="read raw ADC codes and ADC pin voltages")

    setting = sub.add_parser("set", help="set calibrated voltage/current targets")
    setting.add_argument("-v", "--voltage", type=float, help="target voltage in V (0..30)")
    setting.add_argument("-i", "--current", type=float, help="current limit in A (0..10)")
    setting_out = setting.add_mutually_exclusive_group()
    setting_out.add_argument("--on", action="store_true", help="enable output after setting targets")
    setting_out.add_argument("--off", action="store_true", help="disable output after setting targets")

    output = sub.add_parser("output", help="enable or disable output")
    output.add_argument("state", choices=("on", "off"))

    on_cmd = sub.add_parser("on", help="enable output (optionally set voltage/current first)")
    on_cmd.add_argument("-v", "--voltage", type=float, help="target voltage in V (0..30)")
    on_cmd.add_argument("-i", "--current", type=float, help="current limit in A (0..10)")
    sub.add_parser("off", help="disable output")

    cycle = sub.add_parser("cycle", help="power-cycle output (off, wait, on)")
    cycle.add_argument("--wait", type=float, default=1.0, help="seconds to stay off (default: 1.0)")

    sub.add_parser("zero", help="force output off (setpoints are retained)")

    view = sub.add_parser("view", help="select front-panel display values")
    view.add_argument("mode", choices=("set", "live"))

    monitor = sub.add_parser("monitor", help="record calibrated measurements")
    monitor.add_argument("--interval", type=float, default=0.5)
    monitor.add_argument("--count", type=int, default=0, help="0 means unlimited")
    monitor.add_argument("--duration", type=float, default=0, help="seconds; 0 means unlimited")
    monitor.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    monitor.add_argument("--output", type=Path)

    telemetry = sub.add_parser("telemetry", help="capture automatic 20 Hz binary telemetry")
    telemetry.add_argument("--count", type=int, default=0, help="0 means unlimited")
    telemetry.add_argument("--duration", type=float, default=0, help="seconds; 0 means unlimited")
    telemetry.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    telemetry.add_argument("--output", type=Path)

    raw = sub.add_parser("raw", help="send one firmware command")
    raw.add_argument("line")
    return ap


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def state_record(slot: int, port: str, state, sequence: int | None = None) -> dict:
    record = {"timestamp": timestamp(), "slot": slot, "port": port}
    if sequence is not None:
        record["sequence"] = sequence
    return record | state.to_dict()


def connect_all(args: argparse.Namespace, stack: ExitStack) -> list[tuple[int, str, NPS3010]]:
    explicit = args.port
    if not explicit:
        env_ports = os.environ.get("NPS3010_PORT", "").strip()
        if env_ports:
            explicit = [p.strip() for p in env_ports.split(",") if p.strip()]
    selected = select_ports(explicit, args.device, args.timeout, args.retries)
    result = []
    for slot, port in selected:
        transport = stack.enter_context(SerialTransport(port, args.timeout, args.retries))
        result.append((slot, port, NPS3010(transport)))
    return result


def monitor(args: argparse.Namespace, devices: list[tuple[int, str, NPS3010]]) -> None:
    if args.interval < 0.1 or args.count < 0 or args.duration < 0:
        raise ProtocolError("interval must be >= 0.1; count/duration cannot be negative")
    output = args.output.open("w", newline="", encoding="utf-8") if args.output else sys.stdout
    fields = [
        "timestamp", "slot", "port", "sequence", "output", "set_voltage_v",
        "set_current_a", "voltage_v", "current_a", "power_w", "view", "selected_digit",
        "selected_voltage_digit", "selected_current_digit", "constant_current",
        "settling", "fault",
    ]
    writer = csv.DictWriter(output, fieldnames=fields) if args.format == "csv" else None
    if writer:
        writer.writeheader()
    started = time.monotonic()
    sequence = 0
    try:
        while (not args.count or sequence < args.count) and (
            not args.duration or time.monotonic() - started < args.duration
        ):
            tick = time.monotonic()
            sequence += 1
            for slot, port, supply in devices:
                record = state_record(slot, port, supply.state(), sequence)
                if writer:
                    writer.writerow(record)
                    output.flush()
                else:
                    print(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")), file=output, flush=True)
            delay = args.interval - (time.monotonic() - tick)
            if delay > 0:
                time.sleep(delay)
    except KeyboardInterrupt:
        pass
    finally:
        if args.output:
            output.close()


def capture_telemetry(args: argparse.Namespace, devices: list[tuple[int, str, NPS3010]]) -> None:
    if len(devices) != 1:
        raise ProtocolError("telemetry capture supports one selected NPS3010")
    if args.count < 0 or args.duration < 0 or (not args.count and not args.duration):
        raise ProtocolError("telemetry requires positive --count or --duration")
    slot, port, supply = devices[0]
    output = args.output.open("w", newline="", encoding="utf-8") if args.output else sys.stdout
    fields = ["timestamp", "slot", "port", "version", "sequence", "device_time_ms",
              "voltage_v", "current_a", "power_w", "output", "constant_current",
              "settling", "fault"]
    writer = csv.DictWriter(output, fieldnames=fields) if args.format == "csv" else None
    if writer:
        writer.writeheader()
    try:
        for item in supply.transport.telemetry(args.duration, args.count):
            record = {"timestamp": timestamp(), "slot": slot, "port": port} | item.to_dict()
            if writer:
                writer.writerow(record)
                output.flush()
            else:
                print(json.dumps(record, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")), file=output, flush=True)
    finally:
        if args.output:
            output.close()


def readback(args: argparse.Namespace, devices: list[tuple[int, str, NPS3010]]) -> None:
    if args.samples <= 0:
        raise ProtocolError("samples must be positive")
    if not 0 <= args.min_interval <= args.max_interval <= 10000:
        raise ProtocolError("readback intervals require 0 <= min <= max <= 10000 ms")
    samples: dict[int, list] = {slot: [] for slot, _, _ in devices}
    for index in range(args.samples):
        for slot, _, supply in devices:
            samples[slot].append(supply.state())
        if index + 1 < args.samples:
            time.sleep(random.uniform(args.min_interval, args.max_interval) / 1000)
    for slot, port, _ in devices:
        states = samples[slot]
        voltages = [state.voltage_v for state in states]
        currents = [state.current_a for state in states]
        voltage = statistics.median(voltages)
        current = statistics.median(currents)
        voltage_spread = max(voltages) - min(voltages)
        current_spread = max(currents) - min(currents)
        warnings = []
        if voltage_spread > max(abs(voltage) * 0.02, 0.003):
            warnings.append(f"D{slot}.voltage={min(voltages):.6g}..{max(voltages):.6g}")
        if current_spread > max(abs(current) * 0.02, 0.003):
            warnings.append(f"D{slot}.current={min(currents):.6g}..{max(currents):.6g}")
        faults = {state.fault for state in states if state.fault != "NONE"}
        if faults:
            warnings.append(f"D{slot}.fault={','.join(sorted(faults))}")
        if warnings:
            print("warning: " + " ".join(warnings), file=sys.stderr)
        if args.json:
            emit({
                "slot": slot,
                "port": port,
                "voltage_v": voltage,
                "current_a": current,
                "voltage_spread_v": voltage_spread,
                "current_spread_a": current_spread,
                "samples": len(states),
            })
        else:
            prefix = f"D{slot} " if len(devices) > 1 else ""
            print(
                f"{prefix}{voltage} V {current} A "
                f"vspread={voltage_spread:.8g} aspread={current_spread:.8g}"
            )


def run(args: argparse.Namespace) -> int:
    if args.timeout <= 0 or args.retries < 0:
        raise ProtocolError("timeout must be positive and retries cannot be negative")
    if args.command == "list":
        items = discover(args.timeout, args.retries)
        emit({"count": len(items), "max_devices": 2, "devices": items})
        return 0
    with ExitStack() as stack:
        devices = connect_all(args, stack)
        if args.command == "monitor":
            monitor(args, devices)
            return 0
        if args.command == "readback":
            readback(args, devices)
            return 0
        if args.command == "telemetry":
            capture_telemetry(args, devices)
            return 0
        for slot, port, supply in devices:
            if args.command == "state":
                result = supply.state().to_dict()
            elif args.command == "read-adc":
                result = supply.read_adc().to_dict()
            elif args.command == "set":
                supply.set_targets(args.voltage, args.current)
                if args.on:
                    supply.output(True)
                elif args.off:
                    supply.output(False)
                continue
            elif args.command == "output":
                supply.output(args.state == "on")
                continue
            elif args.command == "on":
                if args.voltage is not None or args.current is not None:
                    supply.set_targets(args.voltage, args.current)
                supply.output(True)
                continue
            elif args.command == "off":
                supply.output(False)
                continue
            elif args.command == "cycle":
                if args.wait < 0:
                    raise ProtocolError("cycle wait cannot be negative")
                supply.output(False)
                if args.wait > 0:
                    time.sleep(args.wait)
                supply.output(True)
                continue
            elif args.command == "zero":
                supply.zero()
                continue
            elif args.command == "view":
                supply.view(args.mode)
                continue
            elif args.command == "raw":
                result = {"response": supply.transport.command(args.line)}
            else:
                raise AssertionError("unreachable")
            emit({"slot": slot, "port": port} | result)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run(args)
    except TransportError as exc:
        print(f"nps3010: {exc}", file=sys.stderr)
        return 4
    except (ProtocolError, NPS3010Error) as exc:
        print(f"nps3010: {exc}", file=sys.stderr)
        return 5
