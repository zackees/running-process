"""Wire contract shared with broker/client_v2.rs and running-process-broker-v2."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from socket import socketpair

import pytest

from running_process.broker_v2 import BrokerError, Service

SERVICE = Service("test", "1.0.0")


@pytest.mark.parametrize("client", [SERVICE, Service("other", "1.0.0"), Service("test", "2.0.0")])
def test_negotiate(client: Service) -> None:
    left, right = socketpair()
    left.settimeout(3)
    right.settimeout(3)
    with (
        left,
        right,
        left.makefile("rwb") as server,
        right.makefile("rwb") as stream,
        ThreadPoolExecutor() as pool,
    ):
        future = pool.submit(SERVICE.serve_hello, server, "private-endpoint")
        if client == SERVICE:
            assert client.negotiate(stream) == "private-endpoint"
        else:
            with pytest.raises(BrokerError, match="service"):
                client.negotiate(stream)
        future.result(timeout=3)


def test_frozen_request_frame() -> None:
    # Frame(protocol=1,request_id=1,payload=Hello(1,1,"test","1.0.0")).
    request = bytes.fromhex("01 17000000 0801 2211 0801 1001 1a04 74657374 2205 312e302e30 2801")
    stream = BytesIO(request)
    SERVICE.serve_hello(stream, "abc")
    assert stream.getvalue()[len(request) :] == bytes.fromhex(
        "01 18000000 0801 1001 2210 0a0e 0801 1205 312e302e30 1a03 616263 2801"
    )


@pytest.mark.parametrize(
    "packet", [b"", b"\x02\0\0\0\0", b"\x01\x01\0\x01\0", b"\x01\x01\0\0\0\xff"]
)
def test_invalid_packet(packet: bytes) -> None:
    with pytest.raises(BrokerError):
        SERVICE.serve_hello(BytesIO(packet), "private-endpoint")
