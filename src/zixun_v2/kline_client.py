"""Small, bounded TCP client for the provider's historical K-line protocol.

The provider returns its normal ``{"Ins": ..., "data": [...]}`` payload in
one or more zlib-compressed packets. This module deliberately knows only the
wire protocol; persisting a payload and deciding when it is used for a forecast
belongs to :mod:`zixun_v2.forecast`.
"""
from __future__ import annotations

import json
import socket
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_HEADER_SIZE = 8
_TRAILER_SIZE = 2
_RESPONSE_METADATA_SIZE = 16
_REQUEST_VERSION = 2
_REQUEST_HISTORY_RANGE = 1002
_REQUEST_HISTORY_BY_COUNT = 1003
_PACKET_TERMINATOR = 3


class KlineClientError(RuntimeError):
    """Base class for recoverable provider connection and protocol failures."""


class KlineTransportError(KlineClientError):
    """The provider could not be reached or closed its response early."""


class KlineProtocolError(KlineClientError):
    """A response packet did not satisfy the provider framing contract."""


@dataclass(frozen=True)
class _ResponsePacket:
    request_id: int
    current_sequence: int
    maximum_sequence: int
    compressed_payload: bytes


def _xor_checksum(data: bytes) -> int:
    checksum = 0
    for value in data:
        checksum ^= value
    return checksum


class KlineClient:
    """Query one historical K-line response over a TCP connection.

    A client can be created with an endpoint and used as a context manager, or
    constructed without one and connected later for compatibility with the
    original standalone script.
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        timeout_seconds: float = 20.0,
        max_response_bytes: int = 64 * 1024 * 1024,
        sock: socket.socket | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self.host = host
        self.port = port
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self._socket = sock

    def __enter__(self) -> KlineClient:
        self.connect()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()

    def connect(self, addr: str | None = None, port: int | None = None) -> None:
        """Open the provider connection once; ``addr``/``port`` override defaults."""

        if addr is not None:
            self.host = addr
        if port is not None:
            self.port = port
        if self._socket is not None:
            return
        if not self.host or self.port is None:
            raise KlineTransportError("K-line provider host and port are required")
        try:
            self._socket = socket.create_connection((self.host, self.port), timeout=self.timeout_seconds)
            self._socket.settimeout(self.timeout_seconds)
        except OSError as exc:
            raise KlineTransportError(f"cannot connect to K-line provider {self.host}:{self.port}: {exc}") from exc

    def close(self) -> None:
        sock, self._socket = self._socket, None
        if sock is None:
            return
        try:
            sock.close()
        except OSError:
            pass

    @staticmethod
    def _request_packet(function_id: int, payload: Mapping[str, Any]) -> bytes:
        try:
            content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise KlineProtocolError(f"cannot encode K-line request: {exc}") from exc
        if len(content) > 0xFFFF:
            raise KlineProtocolError("K-line request payload exceeds protocol packet limit")
        return b"".join(
            (
                _REQUEST_VERSION.to_bytes(1, "little"),
                function_id.to_bytes(4, "little"),
                len(content).to_bytes(2, "little"),
                (0).to_bytes(1, "little"),
                content,
                _xor_checksum(content).to_bytes(1, "little"),
                _PACKET_TERMINATOR.to_bytes(1, "little"),
            )
        )

    def _send_request(self, function_id: int, payload: Mapping[str, Any]) -> None:
        self.connect()
        if self._socket is None:  # pragma: no cover - guarded by connect()
            raise KlineTransportError("K-line provider socket is unavailable")
        try:
            self._socket.sendall(self._request_packet(function_id, payload))
        except OSError as exc:
            raise KlineTransportError(f"cannot send K-line request: {exc}") from exc

    def _take_packet(self, buffer: bytearray) -> tuple[_ResponsePacket | None, bytearray]:
        if len(buffer) < _HEADER_SIZE:
            return None, buffer
        body_length = int.from_bytes(buffer[5:7], "little")
        if body_length < _RESPONSE_METADATA_SIZE:
            raise KlineProtocolError("K-line response body is shorter than its metadata")
        packet_length = _HEADER_SIZE + body_length + _TRAILER_SIZE
        if packet_length > self.max_response_bytes:
            raise KlineProtocolError("K-line response packet exceeds configured size limit")
        if len(buffer) < packet_length:
            return None, buffer
        packet = bytes(buffer[:packet_length])
        remainder = buffer[packet_length:]
        if packet[-1] != _PACKET_TERMINATOR:
            raise KlineProtocolError("K-line response has an invalid terminator")
        body = packet[_HEADER_SIZE:-_TRAILER_SIZE]
        if packet[-2] != _xor_checksum(body):
            raise KlineProtocolError("K-line response checksum does not match its payload")
        metadata = body[:_RESPONSE_METADATA_SIZE]
        return (
            _ResponsePacket(
                request_id=int.from_bytes(metadata[12:16], "little"),
                current_sequence=int.from_bytes(metadata[8:10], "little"),
                maximum_sequence=int.from_bytes(metadata[10:12], "little"),
                compressed_payload=body[_RESPONSE_METADATA_SIZE:],
            ),
            remainder,
        )

    @staticmethod
    def _decode_response(payload: bytes) -> bytes:
        try:
            return zlib.decompress(payload)
        except zlib.error as exc:
            # Some deployments disable compression while keeping the same
            # response envelope. Only accept that form when it is visibly
            # JSON; otherwise a corrupt compressed payload must remain an
            # actionable error instead of becoming a mysterious JSON error.
            if payload.lstrip().startswith((b"{", b"[")):
                return payload
            raise KlineProtocolError("K-line response cannot be decompressed") from exc

    def _receive_response(self, request_id: int) -> dict[str, Any]:
        if self._socket is None:  # pragma: no cover - guarded by _send_request()
            raise KlineTransportError("K-line provider socket is unavailable")
        buffer = bytearray()
        fragments: list[bytes] = []
        total_payload_bytes = 0
        expected_sequence: int | None = None
        while True:
            try:
                chunk = self._socket.recv(64 * 1024)
            except OSError as exc:
                raise KlineTransportError(f"cannot read K-line response: {exc}") from exc
            if not chunk:
                raise KlineTransportError("K-line provider closed the response before it completed")
            buffer.extend(chunk)
            if len(buffer) + total_payload_bytes > self.max_response_bytes:
                raise KlineProtocolError("K-line response exceeds configured size limit")
            while True:
                packet, buffer = self._take_packet(buffer)
                if packet is None:
                    break
                if packet.request_id != request_id:
                    raise KlineProtocolError(
                        f"K-line response request id {packet.request_id} does not match {request_id}"
                    )
                if packet.current_sequence > packet.maximum_sequence:
                    raise KlineProtocolError("K-line response sequence range is invalid")
                if expected_sequence is not None and packet.current_sequence != expected_sequence:
                    raise KlineProtocolError("K-line response packets are not contiguous")
                expected_sequence = packet.current_sequence + 1
                total_payload_bytes += len(packet.compressed_payload)
                if total_payload_bytes > self.max_response_bytes:
                    raise KlineProtocolError("K-line response exceeds configured size limit")
                fragments.append(packet.compressed_payload)
                if packet.current_sequence != packet.maximum_sequence:
                    continue
                decoded = self._decode_response(b"".join(fragments))
                try:
                    response = json.loads(decoded.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise KlineProtocolError("K-line response is not valid UTF-8 JSON") from exc
                if not isinstance(response, Mapping):
                    raise KlineProtocolError("K-line response must be a JSON object")
                return dict(response)

    def request_history_by_count(
        self,
        request_id: int,
        instrument_id: str,
        /,
        *,
        cycle_type: int = 3,
        query_count: int = 4000,
        end_date: int = 0,
        end_time: int = 0,
    ) -> dict[str, Any]:
        """Return the latest ``query_count`` bars for one provider contract."""

        instrument = instrument_id.strip()
        if not instrument:
            raise ValueError("instrument_id must not be empty")
        if request_id < 0:
            raise ValueError("request_id must not be negative")
        if cycle_type < 0 or query_count < 1 or end_date < 0 or end_time < 0:
            raise ValueError("K-line query values must be non-negative and query_count must be positive")
        request = {
            "nRequestID": request_id,
            "GlobalID": 0,
            "ExchangeID": "",
            "InstrumentID": instrument,
            "CycleType": cycle_type,
            "QryNum": query_count,
            "EndDate": end_date,
            "EndTime": end_time,
        }
        self._send_request(_REQUEST_HISTORY_BY_COUNT, request)
        return self._receive_response(request_id)

    def request_history_range(
        self,
        request_id: int,
        instrument_id: str,
        /,
        *,
        cycle_type: int = 3,
        start_date: int = 0,
        start_time: int = 0,
        end_date: int = 0,
        end_time: int = 0,
    ) -> dict[str, Any]:
        """Return provider history for an explicit date/time range."""

        instrument = instrument_id.strip()
        if not instrument:
            raise ValueError("instrument_id must not be empty")
        if request_id < 0 or min(cycle_type, start_date, start_time, end_date, end_time) < 0:
            raise ValueError("K-line query values must be non-negative")
        request = {
            "nRequestID": request_id,
            "GlobalID": 0,
            "ExchangeID": "",
            "InstrumentID": instrument,
            "CycleType": cycle_type,
            "StartDate": start_date,
            "StartTime": start_time,
            "EndDate": end_date,
            "EndTime": end_time,
        }
        self._send_request(_REQUEST_HISTORY_RANGE, request)
        return self._receive_response(request_id)

    # The original standalone client exposed these spellings. Keeping them
    # avoids breaking a local script while making the successful response
    # usable by callers instead of printing it to stdout.
    def reqhistorydatabynum(
        self,
        reqid: int,
        instrumentid: str,
        /,
        cycletype: int = 1,
        qrynum: int = 4000,
        enddate: int = 0,
        endtime: int = 0,
    ) -> dict[str, Any]:
        return self.request_history_by_count(
            reqid,
            instrumentid,
            cycle_type=cycletype,
            query_count=qrynum,
            end_date=enddate,
            end_time=endtime,
        )

    def reqhistorydata(
        self,
        reqid: int,
        instrumentid: str,
        /,
        cycletype: int = 1,
        startdate: int = 0,
        starttime: int = 0,
        enddate: int = 0,
        endtime: int = 0,
    ) -> dict[str, Any]:
        return self.request_history_range(
            reqid,
            instrumentid,
            cycle_type=cycletype,
            start_date=startdate,
            start_time=starttime,
            end_date=enddate,
            end_time=endtime,
        )


# Compatibility with the original lowercase class name in this workspace.
class klineclient(KlineClient):
    pass
