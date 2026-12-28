from __future__ import annotations

import argparse
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from _common import (
    MAX_DURATION_SECONDS,
    SERVICE_PORTS,
    parse_duration,
    parse_port,
    service_healthcheck,
)

MAX_DELAY_MS = 5000
MAX_REQUEST_BYTES = 1024 * 1024
HOP_BY_HOP_HEADERS = {
    "connection",
    "content-length",
    "expect",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def _parse_delay(value: str) -> int:
    try:
        milliseconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("delay must be an integer number of milliseconds") from error
    if not 1 <= milliseconds <= MAX_DELAY_MS:
        raise argparse.ArgumentTypeError(f"delay must be between 1 and {MAX_DELAY_MS} ms")
    return milliseconds


def _make_handler(target_port: int, delay_ms: int) -> type[BaseHTTPRequestHandler]:
    class LatencyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _forward(self) -> None:
            if not self.path.startswith("/") or self.path.startswith("//"):
                self.send_error(400, "Only origin-form request paths are accepted")
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400, "Invalid Content-Length")
                return
            if content_length < 0 or content_length > MAX_REQUEST_BYTES:
                self.send_error(413, "Request body exceeds the 1 MiB proxy limit")
                return
            if self.headers.get("Transfer-Encoding") is not None:
                self.send_error(501, "Chunked request bodies are not supported")
                return

            body = self.rfile.read(content_length) if content_length else None
            time.sleep(delay_ms / 1000)
            headers = {
                name: value
                for name, value in self.headers.items()
                if name.lower() not in HOP_BY_HOP_HEADERS
            }
            request = Request(
                f"http://127.0.0.1:{target_port}{self.path}",
                data=body,
                headers=headers,
                method=self.command,
            )

            try:
                with urlopen(request, timeout=30) as response:
                    status = response.status
                    response_body = response.read()
                    response_headers = response.headers
            except HTTPError as error:
                status = error.code
                response_body = error.read()
                response_headers = error.headers
            except (URLError, TimeoutError, OSError) as error:
                response_body = f"upstream request failed: {error}".encode("utf-8")
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(response_body)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(response_body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                return

            try:
                self.send_response(status)
                for name, value in response_headers.items():
                    if name.lower() not in HOP_BY_HOP_HEADERS:
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response_body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def do_GET(self) -> None:
            self._forward()

        def do_HEAD(self) -> None:
            self._forward()

        def do_POST(self) -> None:
            self._forward()

        def do_PUT(self) -> None:
            self._forward()

        def do_PATCH(self) -> None:
            self._forward()

        def do_DELETE(self) -> None:
            self._forward()

        def do_OPTIONS(self) -> None:
            self._forward()

    return LatencyHandler


def _make_server(
    listen_port: int,
    target_port: int,
    delay_ms: int,
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(
        ("127.0.0.1", listen_port),
        _make_handler(target_port, delay_ms),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a localhost reverse proxy that adds a bounded delay per request."
    )
    parser.add_argument("--service", choices=SERVICE_PORTS, required=True)
    parser.add_argument(
        "--target-port",
        type=parse_port,
        required=True,
        help="localhost port of the running service",
    )
    parser.add_argument(
        "--listen-port",
        type=parse_port,
        default=18080,
        help="localhost proxy port clients must use (default: 18080)",
    )
    parser.add_argument(
        "--delay-ms",
        type=_parse_delay,
        default=500,
        help=f"added delay per request in milliseconds (1-{MAX_DELAY_MS}, default: 500)",
    )
    parser.add_argument(
        "--duration",
        type=parse_duration,
        default=15,
        help=f"proxy lifetime in seconds (1-{MAX_DURATION_SECONDS}, default: 15)",
    )
    parser.add_argument("--apply", action="store_true", help="perform the fault; otherwise dry-run")
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    expected_port = SERVICE_PORTS[args.service]
    if args.target_port != expected_port:
        parser.error(
            f"--target-port {args.target_port} does not match the {args.service} "
            f"service port {expected_port}"
        )
    if args.target_port == args.listen_port:
        parser.error("--target-port and --listen-port must be different")
    if not args.apply:
        print(
            f"Dry run: would add {args.delay_ms}ms to requests routed through "
            f"127.0.0.1:{args.listen_port}, forwarding to {args.service} "
            f"at 127.0.0.1:{args.target_port} for {args.duration}s."
        )
        print("No proxy was started. Add --apply to perform this fault.")
        return 0
    if not service_healthcheck(args.service, args.target_port):
        print(
            f"No healthy {args.service} service found on localhost:{args.target_port}.",
            file=sys.stderr,
        )
        return 1

    try:
        server = _make_server(args.listen_port, args.target_port, args.delay_ms)
    except OSError as error:
        print(
            f"Could not bind latency proxy to 127.0.0.1:{args.listen_port}: {error}",
            file=sys.stderr,
        )
        return 1
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    print(
        f"Latency fault active: requests sent to 127.0.0.1:{args.listen_port} "
        f"wait {args.delay_ms}ms, then forward to {args.service} "
        f"at 127.0.0.1:{args.target_port}. Proxy expires in {args.duration}s."
    )
    print(
        "Cleanup: the localhost proxy will be closed automatically; clients must use "
        "the proxy port for this fault to be observable."
    )
    interrupted = False
    thread_started = False
    try:
        server_thread.start()
        thread_started = True
        deadline = time.monotonic() + args.duration
        while time.monotonic() < deadline:
            if not server_thread.is_alive():
                raise RuntimeError("latency proxy stopped unexpectedly")
            time.sleep(min(0.25, deadline - time.monotonic()))
    except KeyboardInterrupt:
        interrupted = True
        print("Interrupted; closing the latency proxy.")
    finally:
        try:
            if thread_started and server_thread.is_alive():
                server.shutdown()
        finally:
            try:
                server.server_close()
            finally:
                if thread_started:
                    server_thread.join(timeout=5)
                    if server_thread.is_alive():
                        raise RuntimeError("latency proxy server thread did not stop")
        print("Latency proxy closed; requests to the original service are unaffected.")

    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
