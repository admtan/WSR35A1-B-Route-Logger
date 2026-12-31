#!/usr/bin/env python3
"""Provide Wi-SUN B Route and ECHONET Lite support for the BP35A1."""

from __future__ import annotations

import configparser
import io
import ipaddress
import os
import re
import secrets
import stat
import struct
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

ECHONET_PORT = 0x0E1A
EOJ_CONTROLLER = bytes.fromhex("05FF01")
EOJ_LOW_VOLTAGE_SMART_METER = bytes.fromhex("028801")
ESV_GET = 0x62
ESV_GET_SNA = 0x52
ESV_GET_RES = 0x72
EPC_INSTANTANEOUS_POWER = 0xE7
EPC_INSTANTANEOUS_CURRENT = 0xE8

POLL_INTERVAL_SECONDS = 10.0
RESPONSE_TIMEOUT_SECONDS = 60.0
JOIN_TIMEOUT_SECONDS = 90.0
SERIAL_COMMAND_TIMEOUT_SECONDS = 5.0
SERIAL_READ_CHUNK_BYTES = 256
MAX_SERIAL_LINE_BYTES = 4096
PANA_SESSION_LOST_EVENT_CODES = frozenset((0x24, 0x26, 0x27, 0x28, 0x29))

_HEX_2 = re.compile(r"[0-9A-Fa-f]{2}\Z")
_HEX_4 = re.compile(r"[0-9A-Fa-f]{4}\Z")
_HEX_16 = re.compile(r"[0-9A-Fa-f]{16}\Z")
_HEX_32 = re.compile(r"[0-9A-Fa-f]{32}\Z")
_COMMAND_FAILURE = re.compile(
    r"FAIL(?: ER[0-9A-Fa-f]{2}(?=\s|$))?|ER[0-9A-Fa-f]{2}\Z"
)
_SERIAL_LINE_END = re.compile(rb"[\r\n]")


class BRouteError(Exception):
    """Base class for expected B Route failures."""


class ConfigurationError(BRouteError):
    """Report missing or invalid B Route configuration."""


class CommandError(BRouteError):
    """Report a command rejected by the BP35A1."""


class CommandTimeout(BRouteError):
    """Report a BP35A1 command that exceeded its deadline."""


class ProtocolError(BRouteError):
    """Report a malformed BP35A1 or ECHONET Lite message."""


class ResponseTimeout(BRouteError):
    """Report a missing response after the request deadline."""


class SessionLost(BRouteError):
    """Report a PANA session that could not be established or kept."""


class TransmissionRestricted(BRouteError):
    """Report that the BP35A1 reached its radio airtime limit."""


class TransmissionFailed(BRouteError):
    """Report that the BP35A1 could not send a UDP datagram."""


class MeasurementUnavailable(BRouteError):
    """Report a missing or out-of-range meter reading."""


@dataclass(frozen=True)
class MeterConfig:
    """Store validated settings for meter discovery or polling."""

    serial_port: str
    broute_password: str
    broute_id: str
    logfile: Path
    now_power: Path
    now_current: Path
    channel: str
    pan_id: str
    address: str


@dataclass(frozen=True)
class EchonetProperty:
    """Store an ECHONET Lite property code and its data."""

    epc: int
    edt: bytes


@dataclass(frozen=True)
class EchonetFrame:
    """Store an ECHONET Lite message decoded from a datagram."""

    tid: int
    seoj: bytes
    deoj: bytes
    esv: int
    properties: tuple[EchonetProperty, ...]


@dataclass(frozen=True)
class Measurement:
    """Store received power in watts and currents in tenths of amperes."""

    received_at: datetime
    power_w: int
    current_r_tenths_a: int
    current_t_tenths_a: int | None

    @property
    def current_r_text(self) -> str:
        """Return the R phase current in amperes with one decimal place."""
        return format_tenths(self.current_r_tenths_a)

    @property
    def current_t_text(self) -> str:
        """Return the T phase current in amperes, or empty text if absent."""
        if self.current_t_tenths_a is None:
            return ""
        return format_tenths(self.current_t_tenths_a)


@dataclass(frozen=True)
class UdpDatagram:
    """Store an incoming datagram and its BP35A1 receive metadata."""

    sender: str
    destination: str
    remote_port: int
    local_port: int
    secured: bool
    payload: bytes


@dataclass(frozen=True)
class PanDescriptor:
    """Store network details from a BP35A1 active scan."""

    channel: str
    pan_id: str
    address64: str
    lqi: int
    pair_id: str


@dataclass(frozen=True)
class CommandResult:
    """Store response lines and the terminal status of a command."""

    lines: tuple[str, ...]
    terminal: str


@dataclass(frozen=True)
class AdapterInfo:
    """Store the BP35A1 address and current network settings."""

    ipv6_address: str
    channel: str
    pan_id: str


@dataclass(frozen=True)
class AdapterEvent:
    """Store a BP35A1 event code and any sender or parameter."""

    code: int
    sender: str | None
    parameter: str | None


def _require_section(parser: configparser.ConfigParser, name: str) -> None:
    if not parser.has_section(name):
        raise ConfigurationError(f"INI file is missing the [{name}] section")


def _require_value(
    parser: configparser.ConfigParser, section: str, option: str
) -> str:
    value = parser.get(section, option, fallback="").strip()
    if not value:
        raise ConfigurationError(f"[{section}] {option} must not be empty")
    return value


def _validate_credentials(password: str, route_id: str) -> tuple[str, str]:
    try:
        encoded_password = password.encode("ascii")
    except UnicodeEncodeError:
        # UnicodeEncodeError keeps the original password in its arguments.
        raise ConfigurationError(
            "B Route password must contain only ASCII characters"
        ) from None
    if len(encoded_password) != 12 or any(
        byte < 0x21 or byte > 0x7E for byte in encoded_password
    ):
        raise ConfigurationError(
            "B Route password must be 12 printable ASCII characters "
            "with no spaces"
        )
    if not _HEX_32.fullmatch(route_id):
        raise ConfigurationError("B Route ID must be 32 hexadecimal digits")
    return password, route_id.upper()


def _validate_network(
    channel: str, pan_id: str, address: str
) -> tuple[str, str, str]:
    if not _HEX_2.fullmatch(channel) or not 0x21 <= int(channel, 16) <= 0x3C:
        raise ConfigurationError(
            "channel must be two hexadecimal digits from 21 to 3C"
        )
    if not _HEX_4.fullmatch(pan_id) or int(pan_id, 16) == 0xFFFF:
        raise ConfigurationError(
            "panid must be four hexadecimal digits and must not be FFFF"
        )
    try:
        parsed_address = ipaddress.IPv6Address(address)
    except ipaddress.AddressValueError as exc:
        raise ConfigurationError("address must be an IPv6 address") from exc
    if not parsed_address.is_link_local:
        raise ConfigurationError(
            "address must be the link-local IPv6 address returned by SKLL64"
        )
    return channel.upper(), pan_id.upper(), address.upper()


def _read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as stream:
            parser.read_file(stream)
    except FileNotFoundError:
        raise ConfigurationError(f"INI file not found: {path}") from None
    except OSError as exc:
        raise ConfigurationError(f"Could not read INI file: {exc}") from exc
    except UnicodeDecodeError:
        raise ConfigurationError(f"INI file must use UTF-8: {path}") from None
    except configparser.Error as exc:
        # Parser errors can include raw configuration lines with credentials.
        line_number = getattr(exc, "lineno", None)
        if line_number is None and isinstance(exc, configparser.ParsingError):
            line_number = exc.errors[0][0] if exc.errors else None
        location = f"{path}:{line_number}" if line_number is not None else path
        raise ConfigurationError(f"Invalid INI syntax: {location}") from None
    return parser


def _validate_output_paths(
    config_path: Path, outputs: dict[str, Path]
) -> None:
    resolved_paths: dict[Path, str] = {}
    file_ids: dict[tuple[int, int], str] = {}
    for label, path in (("INI file", config_path), *outputs.items()):
        try:
            resolved = path.resolve()
            try:
                metadata = resolved.stat()
            except FileNotFoundError:
                metadata = None
        except (OSError, RuntimeError) as exc:
            raise ConfigurationError(
                f"Could not inspect {label}: {path}: {exc}"
            ) from exc

        previous = resolved_paths.get(resolved)
        if previous is not None:
            raise ConfigurationError(
                f"{label} and {previous} refer to the same file"
            )
        resolved_paths[resolved] = label

        # Resolved paths also need an identity check for existing hard links.
        if metadata is not None and metadata.st_ino:
            identity = (metadata.st_dev, metadata.st_ino)
            previous = file_ids.get(identity)
            if previous is not None:
                raise ConfigurationError(
                    f"{label} and {previous} refer to the same file"
                )
            file_ids[identity] = label


def load_config(path: Path, *, require_network: bool = True) -> MeterConfig:
    """Read settings, allowing an undiscovered network when requested."""
    parser = _read_ini(path)

    for section in ("credential", "path", "settings"):
        _require_section(parser, section)

    password, route_id = _validate_credentials(
        _require_value(parser, "credential", "broute_pw"),
        _require_value(parser, "credential", "broute_id"),
    )
    serial_port = _require_value(parser, "settings", "serialport")

    logfile = Path(_require_value(parser, "path", "logfile"))
    now_power = Path(_require_value(parser, "path", "nowvalue_power"))
    now_current = Path(_require_value(parser, "path", "nowvalue_current"))
    _validate_output_paths(
        path,
        {
            "logfile": logfile,
            "nowvalue_power": now_power,
            "nowvalue_current": now_current,
        },
    )

    channel = parser.get("settings", "channel", fallback="").strip()
    pan_id = parser.get("settings", "panid", fallback="").strip()
    address = parser.get("settings", "address", fallback="").strip()
    if require_network:
        channel, pan_id, address = _validate_network(channel, pan_id, address)

    return MeterConfig(
        serial_port=serial_port,
        broute_password=password,
        broute_id=route_id,
        logfile=logfile,
        now_power=now_power,
        now_current=now_current,
        channel=channel.upper(),
        pan_id=pan_id.upper(),
        address=address.upper(),
    )


def update_network_config(
    path: Path, *, channel: str, pan_id: str, address: str
) -> None:
    """Save the discovered network settings to the existing INI file."""
    channel, pan_id, address = _validate_network(channel, pan_id, address)
    parser = _read_ini(path)
    _require_section(parser, "settings")
    parser.set("settings", "channel", channel)
    parser.set("settings", "panid", pan_id)
    parser.set("settings", "address", address)
    buffer = io.StringIO()
    parser.write(buffer)
    atomic_write_text(
        path,
        buffer.getvalue(),
        default_mode=0o600,
        preserve_existing_mode=False,
    )


def build_get_request(tid: int, epcs: Sequence[int]) -> bytes:
    """Encode a Get request to the low-voltage smart meter."""
    if not 0 <= tid <= 0xFFFF:
        raise ValueError("TID must be a 16-bit unsigned integer")
    if not 1 <= len(epcs) <= 0xFF:
        raise ValueError("ECHONET Lite Get requires 1 to 255 properties")
    body = bytearray()
    body.extend(EOJ_CONTROLLER)
    body.extend(EOJ_LOW_VOLTAGE_SMART_METER)
    body.extend((ESV_GET, len(epcs)))
    for epc in epcs:
        if not 0 <= epc <= 0xFF:
            raise ValueError("EPC must be an 8-bit unsigned integer")
        body.extend((epc, 0x00))
    return b"\x10\x81" + struct.pack(">H", tid) + bytes(body)


def build_measurement_request(tid: int) -> bytes:
    """Encode a Get request for instantaneous power and current."""
    return build_get_request(
        tid, (EPC_INSTANTANEOUS_POWER, EPC_INSTANTANEOUS_CURRENT)
    )


def parse_echonet_frame(payload: bytes) -> EchonetFrame:
    """Decode an ECHONET Lite frame with EHD 0x1081."""
    if len(payload) < 12:
        raise ProtocolError("ECHONET Lite frame is shorter than 12 bytes")
    if payload[:2] != b"\x10\x81":
        raise ProtocolError("ECHONET Lite EHD must be 0x1081")
    tid = struct.unpack(">H", payload[2:4])[0]
    seoj = payload[4:7]
    deoj = payload[7:10]
    esv = payload[10]
    opc = payload[11]
    offset = 12
    properties: list[EchonetProperty] = []
    for _ in range(opc):
        if offset + 2 > len(payload):
            raise ProtocolError("Truncated ECHONET Lite EPC or PDC")
        epc = payload[offset]
        pdc = payload[offset + 1]
        offset += 2
        end = offset + pdc
        if end > len(payload):
            raise ProtocolError("ECHONET Lite EDT is shorter than its PDC")
        properties.append(EchonetProperty(epc=epc, edt=payload[offset:end]))
        offset = end
    if offset != len(payload):
        raise ProtocolError("Unexpected data after the ECHONET Lite frame")
    return EchonetFrame(
        tid=tid,
        seoj=seoj,
        deoj=deoj,
        esv=esv,
        properties=tuple(properties),
    )


def _decode_power(edt: bytes) -> int:
    if len(edt) != 4:
        raise ProtocolError("E7 EDT must be four bytes")
    raw = int.from_bytes(edt, "big", signed=False)
    special = {
        0x80000000: "underflow",
        0x7FFFFFFF: "overflow",
        0x7FFFFFFE: "no measurement data",
    }
    if raw in special:
        raise MeasurementUnavailable(f"Instantaneous power E7: {special[raw]}")
    return int.from_bytes(edt, "big", signed=True)


def _decode_current_phase(
    edt: bytes, phase: str, *, no_data_is_none: bool
) -> int | None:
    if len(edt) != 2:
        raise ProtocolError(f"E8 {phase} phase EDT must be two bytes")
    raw = int.from_bytes(edt, "big", signed=False)
    if raw == 0x7FFE and no_data_is_none:
        return None
    special = {
        0x8000: "underflow",
        0x7FFF: "overflow",
        0x7FFE: "no measurement data",
    }
    if raw in special:
        raise MeasurementUnavailable(
            f"Instantaneous current (E8, {phase} phase): {special[raw]}"
        )
    return int.from_bytes(edt, "big", signed=True)


def decode_measurement_response(
    frame: EchonetFrame,
    expected_tid: int,
    *,
    received_at: datetime | None = None,
) -> Measurement:
    """Validate the meter response and decode power and phase currents."""
    if frame.tid != expected_tid:
        raise ProtocolError("ECHONET Lite response has a mismatched TID")
    if frame.seoj != EOJ_LOW_VOLTAGE_SMART_METER:
        raise ProtocolError(
            "ECHONET Lite response SEOJ is not the low-voltage smart meter"
        )
    if frame.deoj != EOJ_CONTROLLER:
        raise ProtocolError("ECHONET Lite response DEOJ is not the controller")
    if frame.esv == ESV_GET_SNA:
        raise ProtocolError("Smart meter returned Get_SNA")
    if frame.esv != ESV_GET_RES:
        raise ProtocolError(f"Unexpected response ESV: 0x{frame.esv:02X}")
    expected_epcs = (EPC_INSTANTANEOUS_POWER, EPC_INSTANTANEOUS_CURRENT)
    actual_epcs = tuple(prop.epc for prop in frame.properties)
    if actual_epcs != expected_epcs:
        raise ProtocolError("Expected properties E7 and E8 in that order")

    power = _decode_power(frame.properties[0].edt)
    current_edt = frame.properties[1].edt
    if len(current_edt) != 4:
        raise ProtocolError("E8 EDT must be four bytes")
    current_r = _decode_current_phase(
        current_edt[:2], "R", no_data_is_none=False
    )
    current_t = _decode_current_phase(
        current_edt[2:], "T", no_data_is_none=True
    )
    if current_r is None:
        raise ProtocolError("Could not decode the E8 R phase current")
    return Measurement(
        received_at=received_at or datetime.now().astimezone(),
        power_w=power,
        current_r_tenths_a=current_r,
        current_t_tenths_a=current_t,
    )


def parse_erxudp(line: str) -> UdpDatagram:
    """Decode and validate an ERXUDP line in hexadecimal ASCII mode."""
    columns = line.strip().split(maxsplit=8)
    if len(columns) != 9 or columns[0] != "ERXUDP":
        raise ProtocolError("Expected ERXUDP followed by eight fields")
    sender, destination = columns[1], columns[2]
    try:
        ipaddress.IPv6Address(sender)
        ipaddress.IPv6Address(destination)
        remote_port = int(columns[3], 16)
        local_port = int(columns[4], 16)
        secured_value = int(columns[6], 16)
        data_length = int(columns[7], 16)
        payload = bytes.fromhex(columns[8])
    except (ValueError, ipaddress.AddressValueError) as exc:
        raise ProtocolError("Invalid ERXUDP header or payload") from exc
    if secured_value not in (0, 1):
        raise ProtocolError("ERXUDP SECURED must be 0 or 1")
    if len(payload) != data_length:
        raise ProtocolError("ERXUDP DATALEN does not match the payload length")
    return UdpDatagram(
        sender=sender,
        destination=destination,
        remote_port=remote_port,
        local_port=local_port,
        secured=bool(secured_value),
        payload=payload,
    )


def parse_event(line: str) -> AdapterEvent | None:
    """Decode an EVENT line, or return None for other lines."""
    columns = line.strip().split()
    if len(columns) < 2 or columns[0] != "EVENT":
        return None
    try:
        code = int(columns[1], 16)
    except ValueError as exc:
        raise ProtocolError("EVENT code must be hexadecimal") from exc
    sender: str | None = None
    parameter: str | None = None
    if len(columns) >= 3:
        try:
            ipaddress.IPv6Address(columns[2])
        except ipaddress.AddressValueError:
            parameter = columns[2]
        else:
            sender = columns[2]
            if len(columns) >= 4:
                parameter = columns[3]
    return AdapterEvent(code=code, sender=sender, parameter=parameter)


def _same_ipv6(left: str, right: str) -> bool:
    try:
        return ipaddress.IPv6Address(left) == ipaddress.IPv6Address(right)
    except ipaddress.AddressValueError:
        return False


class BP35A1:
    """Exchange BP35A1 commands and line-oriented responses with deadlines."""

    def __init__(self, serial_port: Any) -> None:
        """Use the provided open serial port for adapter communication."""
        self.serial = serial_port
        self._received = bytearray()
        self._pending_lines: deque[str] = deque()

    def clear_input(self) -> None:
        """Discard unread adapter output before starting a new session."""
        self._received.clear()
        self._pending_lines.clear()
        reset_input_buffer = getattr(self.serial, "reset_input_buffer", None)
        if callable(reset_input_buffer):
            reset_input_buffer()

    def _write(self, data: bytes) -> None:
        written = self.serial.write(data)
        if written is not None and written != len(data):
            raise CommandError("Incomplete write to the serial port")

    def _readline_until(self, deadline: float) -> str:
        original_timeout = self.serial.timeout
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                # ROPT and WOPT use CR alone; other replies normally use CRLF.
                ending = _SERIAL_LINE_END.search(self._received)
                if ending is not None:
                    end = ending.start()
                    raw = self._received[:end]
                    del self._received[:end + 1]
                    if end > MAX_SERIAL_LINE_BYTES:
                        raise ProtocolError("BP35A1 response line is too long")
                    if raw:
                        return raw.decode("ascii", errors="replace")
                    continue
                if len(self._received) > MAX_SERIAL_LINE_BYTES:
                    self._received.clear()
                    raise ProtocolError("BP35A1 response line is too long")
                if original_timeout is None or remaining < original_timeout:
                    self.serial.timeout = remaining
                size = min(
                    self.serial.in_waiting or 1, SERIAL_READ_CHUNK_BYTES
                )
                self._received.extend(self.serial.read(size))
        finally:
            if self.serial.timeout != original_timeout:
                self.serial.timeout = original_timeout
        raise CommandTimeout("Timed out waiting for a BP35A1 response line")

    def _read_pending_line_until(self, deadline: float) -> str:
        if self._pending_lines:
            return self._pending_lines.popleft()
        return self._readline_until(deadline)

    def _run_command(
        self,
        command: str,
        *,
        timeout: float = SERIAL_COMMAND_TIMEOUT_SECONDS,
        terminator: bytes = b"\r\n",
        payload: bytes | None = None,
        label: str = "BP35A1 command",
    ) -> CommandResult:
        wire = command.encode("ascii")
        wire += terminator if payload is None else payload
        self._write(wire)
        deadline = time.monotonic() + timeout
        lines: list[str] = []
        while True:
            try:
                line = self._readline_until(deadline)
            except CommandTimeout as exc:
                self._pending_lines.extend(lines)
                raise CommandTimeout(f"{label} timed out") from exc
            except ProtocolError:
                self._pending_lines.extend(lines)
                raise
            if line == "OK" or line.startswith("OK "):
                return CommandResult(lines=tuple(lines), terminal=line)
            failure = _COMMAND_FAILURE.match(line)
            if failure:
                self._pending_lines.extend(lines)
                # Use only the status token, never free-form adapter output.
                raise CommandError(f"{label} failed: {failure.group()}")
            lines.append(line)

    def reset(self) -> None:
        """Reset the BP35A1 and disable command echo."""
        self._run_command("SKRESET", label="SKRESET")
        self._run_command("SKSREG SFE 0", label="Disable command echo")

    def firmware_versions(self) -> tuple[str, str]:
        """Return the stack and application firmware versions."""
        stack_result = self._run_command("SKVER", label="SKVER")
        app_result = self._run_command("SKAPPVER", label="SKAPPVER")
        stack = next(
            (
                line.split(maxsplit=1)[1]
                for line in stack_result.lines
                if line.startswith("EVER ")
            ),
            "unknown",
        )
        app = next(
            (
                line.split(maxsplit=1)[1]
                for line in app_result.lines
                if line.startswith("EAPPVER ")
            ),
            "unknown",
        )
        return stack, app

    def ensure_hex_udp_output(self) -> bool:
        """Enable hexadecimal ERXUDP output and report any flash write."""
        result = self._run_command("ROPT", terminator=b"\r", label="ROPT")
        mode = result.terminal.split(maxsplit=1)
        if len(mode) != 2 or not _HEX_2.fullmatch(mode[1]):
            raise ProtocolError("ROPT did not return a valid output mode")
        if int(mode[1], 16) & 0x01:
            return False
        self._run_command("WOPT 01", terminator=b"\r", label="WOPT")
        verify = self._run_command(
            "ROPT", terminator=b"\r", label="Verify ERXUDP output mode"
        )
        if verify.terminal.upper() != "OK 01":
            raise ProtocolError("ROPT did not confirm the WOPT 01 setting")
        return True

    def set_credentials(self, password: str, route_id: str) -> None:
        """Configure the B Route password and ID for the PANA session."""
        password, route_id = _validate_credentials(password, route_id)
        self._run_command(
            f"SKSETPWD C {password}", label="Set B Route password"
        )
        self._run_command(f"SKSETRBID {route_id}", label="Set B Route ID")

    def set_network(self, channel: str, pan_id: str) -> None:
        """Set the radio channel and PAN ID before joining."""
        channel, pan_id, _ = _validate_network(
            channel, pan_id, "FE80:0000:0000:0000:0000:0000:0000:0001"
        )
        self._run_command(f"SKSREG S2 {channel}", label="Set radio channel")
        self._run_command(f"SKSREG S3 {pan_id}", label="Set PAN ID")

    def info(self) -> AdapterInfo:
        """Read the adapter address and network settings with SKINFO."""
        result = self._run_command("SKINFO", label="SKINFO")
        for line in result.lines:
            columns = line.split()
            if len(columns) >= 6 and columns[0] == "EINFO":
                try:
                    ipaddress.IPv6Address(columns[1])
                except ipaddress.AddressValueError as exc:
                    raise ProtocolError("Invalid EINFO IPv6 address") from exc
                return AdapterInfo(
                    ipv6_address=columns[1],
                    channel=columns[3].upper(),
                    pan_id=columns[4].upper(),
                )
        raise ProtocolError("SKINFO response is missing EINFO")

    def join(
        self, peer_address: str, *, timeout: float = JOIN_TIMEOUT_SECONDS
    ) -> None:
        """Start PANA authentication and wait for the result."""
        try:
            ipaddress.IPv6Address(peer_address)
        except ipaddress.AddressValueError as exc:
            raise ConfigurationError("Invalid peer IPv6 address") from exc
        result = self._run_command(f"SKJOIN {peer_address}", label="SKJOIN")
        self._pending_lines.extend(result.lines)
        deadline = time.monotonic() + timeout
        while True:
            line = self._read_pending_line_until(deadline)
            event = parse_event(line)
            if event is None:
                continue
            if event.sender and not _same_ipv6(event.sender, peer_address):
                continue
            if event.code == 0x25:
                return
            if event.code in PANA_SESSION_LOST_EVENT_CODES:
                raise SessionLost(
                    f"PANA join failed (EVENT {event.code:02X})"
                )

    def convert_address(self, address64: str) -> str:
        """Convert an IEEE address to IPv6 with SKLL64."""
        if not _HEX_16.fullmatch(address64):
            raise ProtocolError("PAN Addr must be 16 hexadecimal digits")
        self._write(f"SKLL64 {address64}\r\n".encode("ascii"))
        deadline = time.monotonic() + SERIAL_COMMAND_TIMEOUT_SECONDS
        while True:
            line = self._readline_until(deadline)
            failure = _COMMAND_FAILURE.match(line)
            if failure and line.startswith("FAIL"):
                raise CommandError(f"SKLL64 failed: {failure.group()}")
            try:
                ipaddress.IPv6Address(line)
            except ipaddress.AddressValueError:
                continue
            return line.upper()

    @staticmethod
    def _descriptor_from_fields(
        fields: dict[str, str]
    ) -> PanDescriptor | None:
        required = ("channel", "pan id", "addr", "lqi")
        if not all(fields.get(name) for name in required):
            return None
        channel = fields["channel"].upper()
        pan_id = fields["pan id"].upper()
        address64 = fields["addr"].upper()
        lqi_text = fields["lqi"]
        if not _HEX_2.fullmatch(channel) or not _HEX_4.fullmatch(pan_id):
            raise ProtocolError("Invalid EPANDESC Channel or Pan ID")
        if not _HEX_16.fullmatch(address64) or not _HEX_2.fullmatch(lqi_text):
            raise ProtocolError("Invalid EPANDESC Addr or LQI")
        return PanDescriptor(
            channel=channel,
            pan_id=pan_id,
            address64=address64,
            lqi=int(lqi_text, 16),
            pair_id=fields.get("pairid", "").upper(),
        )

    def _active_scan_once(self, duration: int) -> list[PanDescriptor]:
        result = self._run_command(
            f"SKSCAN 2 FFFFFFFF {duration:X}", label="Start active scan"
        )
        scan_seconds = 0.01 * (2**duration + 1) * 32
        deadline = time.monotonic() + scan_seconds + 15.0
        self._pending_lines.extend(result.lines)
        descriptors: list[PanDescriptor] = []
        fields: dict[str, str] | None = None

        def finish_descriptor() -> None:
            nonlocal fields
            if fields is None:
                return
            descriptor = self._descriptor_from_fields(fields)
            if descriptor is not None:
                descriptors.append(descriptor)
            fields = None

        while True:
            line = self._read_pending_line_until(deadline)
            stripped = line.strip()
            if stripped == "EPANDESC":
                finish_descriptor()
                fields = {}
                continue
            event = parse_event(stripped)
            if event is not None and event.code == 0x22:
                finish_descriptor()
                return descriptors
            if fields is None:
                continue
            key, separator, value = stripped.partition(":")
            normalized_key = key.strip().lower()
            if separator:
                fields[normalized_key] = value.strip()
            elif normalized_key == "pairid":
                fields[normalized_key] = ""

    def scan(
        self, route_id: str, durations: Iterable[int] = (6, 7)
    ) -> PanDescriptor:
        """Return the strongest matching PAN from the first usable scan."""
        if not _HEX_32.fullmatch(route_id):
            raise ConfigurationError("B Route ID must have 32 hex digits")
        expected_pair_id = route_id[-8:].upper()
        for duration in durations:
            if not 0 <= duration <= 14:
                raise ValueError("Scan duration setting must be from 0 to 14")
            descriptors = self._active_scan_once(duration)
            matching = [
                item
                for item in descriptors
                if not item.pair_id or item.pair_id == expected_pair_id
            ]
            if matching:
                return max(matching, key=lambda item: item.lqi)
        raise ResponseTimeout(
            "Active scan did not find a matching smart meter"
        )

    def request_measurement(
        self,
        *,
        peer_address: str,
        local_address: str,
        tid: int,
        timeout: float = RESPONSE_TIMEOUT_SECONDS,
    ) -> Measurement:
        """Send one encrypted Get request and wait for a matching response."""
        request = build_measurement_request(tid)
        prefix = (
            f"SKSENDTO 1 {peer_address} "
            f"{ECHONET_PORT:04X} 1 {len(request):04X} "
        )
        started = time.monotonic()
        result = self._run_command(
            prefix,
            payload=request,
            label="Send ECHONET Lite request over UDP",
        )
        # Events can arrive before OK and still matter after this request ends.
        self._pending_lines.extend(result.lines)
        deadline = started + timeout
        while True:
            try:
                line = self._read_pending_line_until(deadline)
            except CommandTimeout as exc:
                raise ResponseTimeout(
                    f"No ECHONET Lite response within {timeout:.0f} s"
                ) from exc

            event = parse_event(line)
            if event is not None:
                if event.code == 0x21 and event.parameter:
                    if event.sender and not _same_ipv6(
                        event.sender, peer_address
                    ):
                        continue
                    try:
                        send_status = int(event.parameter, 16)
                    except ValueError as exc:
                        raise ProtocolError(
                            "EVENT 21 status must be hexadecimal"
                        ) from exc
                    if send_status not in (0, 1, 2):
                        raise ProtocolError(
                            f"Unexpected EVENT 21 status: 0x{send_status:02X}"
                        )
                    if send_status == 1:
                        raise TransmissionFailed(
                            "UDP transmission failed (EVENT 21, status 1)"
                        )
                if event.code in PANA_SESSION_LOST_EVENT_CODES:
                    raise SessionLost(
                        f"PANA session lost (EVENT {event.code:02X})"
                    )
                if event.code == 0x32:
                    raise TransmissionRestricted(
                        "Radio airtime limit reached (EVENT 32)"
                    )
                continue

            if not line.startswith("ERXUDP"):
                continue
            datagram = parse_erxudp(line)
            if not _same_ipv6(datagram.sender, peer_address):
                continue
            if not _same_ipv6(datagram.destination, local_address):
                continue
            if (
                datagram.remote_port != ECHONET_PORT
                or datagram.local_port != ECHONET_PORT
            ):
                continue
            if not datagram.secured:
                raise ProtocolError(
                    "Smart meter UDP response is not secured"
                )
            frame = parse_echonet_frame(datagram.payload)
            if frame.tid != tid:
                continue
            return decode_measurement_response(frame, tid)

    def wait_while_idle(self, delay: float) -> None:
        """Handle session and airtime events while waiting to transmit."""
        if delay < 0:
            raise ValueError("Wait duration must be nonnegative")
        deadline = time.monotonic() + delay
        while True:
            try:
                line = self._read_pending_line_until(deadline)
            except CommandTimeout:
                return
            event = parse_event(line)
            if event is None:
                continue
            if event.code == 0x32:
                self.wait_for_transmission_release()
                if time.monotonic() >= deadline:
                    return
                continue
            if event.code in PANA_SESSION_LOST_EVENT_CODES:
                raise SessionLost(
                    f"PANA session lost while idle (EVENT {event.code:02X})"
                )

    def wait_for_transmission_release(self) -> None:
        """Wait for EVENT 33 before transmitting again."""
        while True:
            try:
                line = self._read_pending_line_until(time.monotonic() + 60.0)
            except CommandTimeout:
                continue
            event = parse_event(line)
            if event is None:
                continue
            if event.code == 0x33:
                return
            if event.code in PANA_SESSION_LOST_EVENT_CODES:
                raise SessionLost(
                    "PANA session lost while waiting for airtime to reset "
                    f"(EVENT {event.code:02X})"
                )


class TidGenerator:
    """Allocate sequential 16-bit transaction IDs with wraparound."""

    def __init__(self, initial: int | None = None) -> None:
        """Start from a supplied TID or a random 16-bit value."""
        self._next = secrets.randbelow(0x10000) if initial is None else initial
        if not 0 <= self._next <= 0xFFFF:
            raise ValueError("Initial TID must be a 16-bit unsigned integer")

    def next(self) -> int:
        """Return the next available transaction ID."""
        tid = self._next
        self._next = (self._next + 1) & 0xFFFF
        return tid


def format_tenths(value: int) -> str:
    """Format an integer in tenths as a value with one decimal place."""
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    whole, fraction = divmod(magnitude, 10)
    return f"{sign}{whole}.{fraction}"


def atomic_write_text(
    path: Path,
    text: str,
    *,
    default_mode: int = 0o644,
    preserve_existing_mode: bool = True,
) -> None:
    """Replace a text file atomically, preserving its mode when requested."""
    parent = path.parent
    if not parent.is_dir():
        raise OSError(f"Output directory does not exist: {parent}")
    existing_mode: int | None = None
    if preserve_existing_mode:
        try:
            existing_mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(
            descriptor, "w", encoding="utf-8", newline="\n"
        ) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        target_mode = (
            existing_mode if existing_mode is not None else default_mode
        )
        os.chmod(temporary_path, target_mode)
        os.replace(temporary_path, path)
    except BaseException:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        raise


def write_measurement(config: MeterConfig, measurement: Measurement) -> None:
    """Update the current readings and append the sample to the CSV log."""
    atomic_write_text(config.now_power, f"{measurement.power_w}\n")
    # Existing readers expect only the R phase in the current-value file.
    atomic_write_text(config.now_current, f"{measurement.current_r_text}\n")
    timestamp = measurement.received_at.isoformat(timespec="seconds")
    log_line = (
        f"{timestamp},{measurement.power_w},{measurement.current_r_text},"
        f"{measurement.current_t_text}\n"
    )
    if not config.logfile.parent.is_dir():
        raise OSError(
            f"Log directory does not exist: {config.logfile.parent}"
        )
    with config.logfile.open("a", encoding="utf-8", newline="") as stream:
        stream.write(log_line)
        stream.flush()


def open_serial(port: str) -> Any:
    """Open a serial port with the BP35A1 UART defaults."""
    try:
        import serial
    except ImportError as exc:
        raise ConfigurationError(
            "pyserial is required. Install requirements.txt in the Python "
            "environment running this program"
        ) from exc
    return serial.Serial(
        port=port,
        baudrate=115200,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=1.0,
        write_timeout=5.0,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )
