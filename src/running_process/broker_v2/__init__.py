"""Embedded single-service broker and client for the running-process v2 handshake.

The Rust client_v2 and broker-v2 reuse the frozen v1 envelope. Callers own
the transport, private endpoint, deadlines and backend lifetime. This module
only handles control traffic, never commands or application data.
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass
from typing import Protocol

from google.protobuf.message import DecodeError

from . import broker_v1_envelope_pb2 as wire

_HEADER = struct.Struct("<BI")
_MAX_HELLO = 64 * 1024


class BrokerStream(Protocol):
    def read(self, size: int, /) -> bytes: ...
    def write(self, data: bytes, /) -> int: ...
    def flush(self) -> None: ...


class BrokerError(RuntimeError):
    """Invalid or refused broker handshake."""


def _read(stream: BrokerStream, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        part = stream.read(length - len(data))
        if not part:
            raise BrokerError("truncated broker frame")
        data.extend(part)
    return bytes(data)


def _receive(stream: BrokerStream, kind: int) -> wire.Frame:
    version, size = _HEADER.unpack(_read(stream, _HEADER.size))
    if version != 1 or size > _MAX_HELLO:
        raise BrokerError("invalid broker frame header")
    frame = wire.Frame.FromString(_read(stream, size))
    if (
        frame.envelope_version != 1
        or frame.kind != kind
        or frame.payload_protocol != 0
        or frame.payload_encoding != wire.PAYLOAD_ENCODING_NONE
    ):
        raise BrokerError("invalid broker control envelope")
    return frame


def _send(stream: BrokerStream, frame: wire.Frame) -> None:
    body = frame.SerializeToString()
    if len(body) > _MAX_HELLO:
        raise BrokerError("oversized broker frame")
    packet = _HEADER.pack(1, len(body)) + body
    if stream.write(packet) != len(packet):
        raise BrokerError("incomplete broker write")
    stream.flush()


@dataclass(frozen=True)
class Service:
    """An application-owned v2 service with one allowed backend version."""

    name: str
    version: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", self.name):
            raise ValueError("invalid broker service name")
        if len(self.version) > 64 or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+(-[a-z0-9.]+)?", self.version
        ):
            raise ValueError("invalid broker service version")

    def negotiate(self, stream: BrokerStream) -> str:
        """Exchange Hello for a backend endpoint on a connected broker stream."""
        hello = wire.Hello(
            client_min_protocol=1,
            client_max_protocol=1,
            service_name=self.name,
            wanted_version=self.version,
            peer_pid=os.getpid(),
            client_lib_name="running_process.broker_v2",
        )
        _send(
            stream,
            wire.Frame(
                envelope_version=1,
                kind=wire.FRAME_KIND_REQUEST,
                request_id=1,
                payload=hello.SerializeToString(),
            ),
        )
        try:
            frame = _receive(stream, wire.FRAME_KIND_RESPONSE)
            reply = wire.HelloReply.FromString(frame.payload)
        except DecodeError as exc:
            raise BrokerError("malformed broker response") from exc
        if frame.request_id != 1:
            raise BrokerError("mismatched broker request ID")
        if reply.HasField("refused"):
            raise BrokerError(reply.refused.reason)
        if reply.negotiated.negotiated_protocol != 1 or not reply.negotiated.backend_pipe:
            raise BrokerError("missing or incompatible backend")
        return reply.negotiated.backend_pipe

    def serve_hello(self, stream: BrokerStream, backend_pipe: str) -> None:
        """Route one Hello to an already started backend, refusing mismatches."""
        if not backend_pipe:
            raise ValueError("missing backend endpoint")
        try:
            frame = _receive(stream, wire.FRAME_KIND_REQUEST)
            hello = wire.Hello.FromString(frame.payload)
        except DecodeError as exc:
            raise BrokerError("malformed broker request") from exc
        reply = wire.HelloReply()
        if not hello.client_min_protocol <= 1 <= hello.client_max_protocol:
            reply.refused.code = wire.ERROR_VERSION_UNSUPPORTED
            reply.refused.reason = "incompatible broker protocol"
        elif hello.service_name != self.name:
            reply.refused.code = wire.ERROR_SERVICE_UNKNOWN
            reply.refused.reason = "unknown broker service"
        elif hello.wanted_version != self.version:
            reply.refused.code = wire.ERROR_VERSION_BLOCKED
            reply.refused.reason = "unsupported service version"
        else:
            reply.negotiated.negotiated_protocol = 1
            reply.negotiated.daemon_version = self.version
            reply.negotiated.backend_pipe = backend_pipe
            reply.negotiated.connection_id = hello.connection_id
        _send(
            stream,
            wire.Frame(
                envelope_version=1,
                kind=wire.FRAME_KIND_RESPONSE,
                request_id=frame.request_id,
                payload=reply.SerializeToString(),
                traceparent=frame.traceparent,
                tracestate=frame.tracestate,
            ),
        )
