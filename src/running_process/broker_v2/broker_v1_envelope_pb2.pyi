from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class FrameKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    FRAME_KIND_REQUEST: _ClassVar[FrameKind]
    FRAME_KIND_RESPONSE: _ClassVar[FrameKind]
    FRAME_KIND_EVENT: _ClassVar[FrameKind]
    FRAME_KIND_CANCEL: _ClassVar[FrameKind]

class PayloadEncoding(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PAYLOAD_ENCODING_NONE: _ClassVar[PayloadEncoding]
    PAYLOAD_ENCODING_ZSTD: _ClassVar[PayloadEncoding]
    PAYLOAD_ENCODING_SNAPPY: _ClassVar[PayloadEncoding]
    PAYLOAD_ENCODING_LZ4: _ClassVar[PayloadEncoding]

class ErrorCode(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ERROR_CODE_UNSPECIFIED: _ClassVar[ErrorCode]
    ERROR_VERSION_UNSUPPORTED: _ClassVar[ErrorCode]
    ERROR_SERVICE_UNKNOWN: _ClassVar[ErrorCode]
    ERROR_BACKEND_SPAWN_FAILED: _ClassVar[ErrorCode]
    ERROR_RATE_LIMITED: _ClassVar[ErrorCode]
    ERROR_SHUTTING_DOWN: _ClassVar[ErrorCode]
    ERROR_PEER_REJECTED: _ClassVar[ErrorCode]
    ERROR_INTERNAL: _ClassVar[ErrorCode]
    ERROR_VERSION_BLOCKED: _ClassVar[ErrorCode]
    ERROR_FD_PRESSURE: _ClassVar[ErrorCode]
FRAME_KIND_REQUEST: FrameKind
FRAME_KIND_RESPONSE: FrameKind
FRAME_KIND_EVENT: FrameKind
FRAME_KIND_CANCEL: FrameKind
PAYLOAD_ENCODING_NONE: PayloadEncoding
PAYLOAD_ENCODING_ZSTD: PayloadEncoding
PAYLOAD_ENCODING_SNAPPY: PayloadEncoding
PAYLOAD_ENCODING_LZ4: PayloadEncoding
ERROR_CODE_UNSPECIFIED: ErrorCode
ERROR_VERSION_UNSUPPORTED: ErrorCode
ERROR_SERVICE_UNKNOWN: ErrorCode
ERROR_BACKEND_SPAWN_FAILED: ErrorCode
ERROR_RATE_LIMITED: ErrorCode
ERROR_SHUTTING_DOWN: ErrorCode
ERROR_PEER_REJECTED: ErrorCode
ERROR_INTERNAL: ErrorCode
ERROR_VERSION_BLOCKED: ErrorCode
ERROR_FD_PRESSURE: ErrorCode

class Frame(_message.Message):
    __slots__ = ("envelope_version", "kind", "payload_protocol", "payload", "request_id", "payload_encoding", "deadline_unix_ms", "traceparent", "tracestate")
    ENVELOPE_VERSION_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_ENCODING_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    TRACEPARENT_FIELD_NUMBER: _ClassVar[int]
    TRACESTATE_FIELD_NUMBER: _ClassVar[int]
    envelope_version: int
    kind: FrameKind
    payload_protocol: int
    payload: bytes
    request_id: int
    payload_encoding: PayloadEncoding
    deadline_unix_ms: int
    traceparent: str
    tracestate: str
    def __init__(self, envelope_version: _Optional[int] = ..., kind: _Optional[_Union[FrameKind, str]] = ..., payload_protocol: _Optional[int] = ..., payload: _Optional[bytes] = ..., request_id: _Optional[int] = ..., payload_encoding: _Optional[_Union[PayloadEncoding, str]] = ..., deadline_unix_ms: _Optional[int] = ..., traceparent: _Optional[str] = ..., tracestate: _Optional[str] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ("client_min_protocol", "client_max_protocol", "service_name", "wanted_version", "client_version", "client_capabilities", "auth_token", "request_id", "connection_id", "peer_pid", "client_lib_name", "client_lib_version", "peer_attestation_nonce", "capability_token", "client_keepalive_secs")
    CLIENT_MIN_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    CLIENT_MAX_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    SERVICE_NAME_FIELD_NUMBER: _ClassVar[int]
    WANTED_VERSION_FIELD_NUMBER: _ClassVar[int]
    CLIENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    CLIENT_CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    AUTH_TOKEN_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PEER_PID_FIELD_NUMBER: _ClassVar[int]
    CLIENT_LIB_NAME_FIELD_NUMBER: _ClassVar[int]
    CLIENT_LIB_VERSION_FIELD_NUMBER: _ClassVar[int]
    PEER_ATTESTATION_NONCE_FIELD_NUMBER: _ClassVar[int]
    CAPABILITY_TOKEN_FIELD_NUMBER: _ClassVar[int]
    CLIENT_KEEPALIVE_SECS_FIELD_NUMBER: _ClassVar[int]
    client_min_protocol: int
    client_max_protocol: int
    service_name: str
    wanted_version: str
    client_version: str
    client_capabilities: int
    auth_token: bytes
    request_id: str
    connection_id: int
    peer_pid: int
    client_lib_name: str
    client_lib_version: str
    peer_attestation_nonce: bytes
    capability_token: bytes
    client_keepalive_secs: int
    def __init__(self, client_min_protocol: _Optional[int] = ..., client_max_protocol: _Optional[int] = ..., service_name: _Optional[str] = ..., wanted_version: _Optional[str] = ..., client_version: _Optional[str] = ..., client_capabilities: _Optional[int] = ..., auth_token: _Optional[bytes] = ..., request_id: _Optional[str] = ..., connection_id: _Optional[int] = ..., peer_pid: _Optional[int] = ..., client_lib_name: _Optional[str] = ..., client_lib_version: _Optional[str] = ..., peer_attestation_nonce: _Optional[bytes] = ..., capability_token: _Optional[bytes] = ..., client_keepalive_secs: _Optional[int] = ...) -> None: ...

class HelloReply(_message.Message):
    __slots__ = ("negotiated", "refused")
    NEGOTIATED_FIELD_NUMBER: _ClassVar[int]
    REFUSED_FIELD_NUMBER: _ClassVar[int]
    negotiated: Negotiated
    refused: Refused
    def __init__(self, negotiated: _Optional[_Union[Negotiated, _Mapping]] = ..., refused: _Optional[_Union[Refused, _Mapping]] = ...) -> None: ...

class Negotiated(_message.Message):
    __slots__ = ("negotiated_protocol", "daemon_version", "backend_pipe", "warnings", "server_capabilities", "keepalive_interval_secs", "handle_passed_token", "connection_id")
    NEGOTIATED_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    DAEMON_VERSION_FIELD_NUMBER: _ClassVar[int]
    BACKEND_PIPE_FIELD_NUMBER: _ClassVar[int]
    WARNINGS_FIELD_NUMBER: _ClassVar[int]
    SERVER_CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    KEEPALIVE_INTERVAL_SECS_FIELD_NUMBER: _ClassVar[int]
    HANDLE_PASSED_TOKEN_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    negotiated_protocol: int
    daemon_version: str
    backend_pipe: str
    warnings: _containers.RepeatedScalarFieldContainer[str]
    server_capabilities: int
    keepalive_interval_secs: int
    handle_passed_token: bytes
    connection_id: int
    def __init__(self, negotiated_protocol: _Optional[int] = ..., daemon_version: _Optional[str] = ..., backend_pipe: _Optional[str] = ..., warnings: _Optional[_Iterable[str]] = ..., server_capabilities: _Optional[int] = ..., keepalive_interval_secs: _Optional[int] = ..., handle_passed_token: _Optional[bytes] = ..., connection_id: _Optional[int] = ...) -> None: ...

class Refused(_message.Message):
    __slots__ = ("reason", "daemon_min_protocol", "daemon_max_protocol", "code", "details", "retry_after_ms")
    class DetailsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    REASON_FIELD_NUMBER: _ClassVar[int]
    DAEMON_MIN_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    DAEMON_MAX_PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    CODE_FIELD_NUMBER: _ClassVar[int]
    DETAILS_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_MS_FIELD_NUMBER: _ClassVar[int]
    reason: str
    daemon_min_protocol: int
    daemon_max_protocol: int
    code: ErrorCode
    details: _containers.ScalarMap[str, str]
    retry_after_ms: int
    def __init__(self, reason: _Optional[str] = ..., daemon_min_protocol: _Optional[int] = ..., daemon_max_protocol: _Optional[int] = ..., code: _Optional[_Union[ErrorCode, str]] = ..., details: _Optional[_Mapping[str, str]] = ..., retry_after_ms: _Optional[int] = ...) -> None: ...

class HandoffOffer(_message.Message):
    __slots__ = ("handle_value", "token", "service_name", "correlation_id")
    HANDLE_VALUE_FIELD_NUMBER: _ClassVar[int]
    TOKEN_FIELD_NUMBER: _ClassVar[int]
    SERVICE_NAME_FIELD_NUMBER: _ClassVar[int]
    CORRELATION_ID_FIELD_NUMBER: _ClassVar[int]
    handle_value: int
    token: bytes
    service_name: str
    correlation_id: int
    def __init__(self, handle_value: _Optional[int] = ..., token: _Optional[bytes] = ..., service_name: _Optional[str] = ..., correlation_id: _Optional[int] = ...) -> None: ...

class HandoffAck(_message.Message):
    __slots__ = ("token", "accepted", "error_detail", "correlation_id")
    TOKEN_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    ERROR_DETAIL_FIELD_NUMBER: _ClassVar[int]
    CORRELATION_ID_FIELD_NUMBER: _ClassVar[int]
    token: bytes
    accepted: bool
    error_detail: str
    correlation_id: int
    def __init__(self, token: _Optional[bytes] = ..., accepted: _Optional[bool] = ..., error_detail: _Optional[str] = ..., correlation_id: _Optional[int] = ...) -> None: ...
