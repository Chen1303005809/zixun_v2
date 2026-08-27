from __future__ import annotations

import json
import zlib

import pytest

from zixun_v2.kline_client import KlineClient, KlineProtocolError


class _FakeSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.sent: list[bytes] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, _size: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def close(self) -> None:
        self.closed = True


def _response_packet(fragment: bytes, *, request_id: int, sequence: int, maximum_sequence: int) -> bytes:
    metadata = b"".join(
        (
            (0).to_bytes(4, "little"),
            (len(fragment)).to_bytes(4, "little"),
            sequence.to_bytes(2, "little"),
            maximum_sequence.to_bytes(2, "little"),
            request_id.to_bytes(4, "little"),
        )
    )
    body = metadata + fragment
    checksum = 0
    for value in body:
        checksum ^= value
    return b"".join(
        (
            (2).to_bytes(1, "little"),
            (2002).to_bytes(4, "little"),
            len(body).to_bytes(2, "little"),
            (1).to_bytes(1, "little"),
            body,
            checksum.to_bytes(1, "little"),
            (3).to_bytes(1, "little"),
        )
    )


def test_query_by_count_reassembles_fragmented_provider_payload() -> None:
    expected = {"Ins": "rb2701", "data": [{"T": "14:00:00", "C": 3210}]}
    compressed = zlib.compress(json.dumps(expected).encode("utf-8"))
    first = _response_packet(compressed[:8], request_id=17, sequence=0, maximum_sequence=1)
    second = _response_packet(compressed[8:], request_id=17, sequence=1, maximum_sequence=1)
    socket = _FakeSocket([first[:11], first[11:] + second])
    client = KlineClient(sock=socket)  # type: ignore[arg-type]

    response = client.request_history_by_count(17, "rb2701", cycle_type=3, query_count=4000)

    assert response == expected
    request = socket.sent[0]
    assert int.from_bytes(request[1:5], "little") == 1003
    request_payload = json.loads(request[8:-2].decode("utf-8"))
    assert request_payload["InstrumentID"] == "rb2701"
    assert request_payload["QryNum"] == 4000
    assert request_payload["CycleType"] == 3


def test_query_by_count_rejects_an_invalid_response_checksum() -> None:
    response = _response_packet(
        zlib.compress(b'{"Ins":"rb2701","data":[]}'),
        request_id=7,
        sequence=0,
        maximum_sequence=0,
    )
    broken = response[:-2] + bytes([response[-2] ^ 0xFF]) + response[-1:]
    client = KlineClient(sock=_FakeSocket([broken]))  # type: ignore[arg-type]

    with pytest.raises(KlineProtocolError, match="checksum"):
        client.request_history_by_count(7, "rb2701")
