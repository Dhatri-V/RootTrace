import os
import socket

import pytest
from common.http_client import UpstreamUnavailable, request_upstream


def test_a_stopped_service_is_named_as_a_refused_connection() -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with pytest.raises(UpstreamUnavailable, match="ConnectionRefusedError"):
        # Windows can take just over two seconds to report a refused loopback connection.
        request_upstream(f"http://127.0.0.1:{port}/orders", timeout=5 if os.name == "nt" else 2)


def test_a_slow_service_is_named_as_a_timeout() -> None:
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        with pytest.raises(UpstreamUnavailable, match="TimeoutError"):
            request_upstream(f"http://127.0.0.1:{silent.getsockname()[1]}/orders", timeout=0.2)
