"""Verify SDK HTTPS against disposable loopback listeners with different trust roots."""

import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from factory.isolated_runs.opensandbox import (
    OpenSandboxAccessError,
    OpenSandboxAdapter,
    OpenSandboxUnavailable,
)

_MARKER = "loopback-test-only-api-key"
_LIST = b'{"items":[],"pagination":{"page":1,"pageSize":1,"totalItems":0,"totalPages":0,"hasNextPage":false}}'


@pytest.mark.level("integration")
@unittest.skipUnless(shutil.which("openssl"), "TLS fixture requires the openssl executable")
class TransportTLSTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _listener(self, name: str, *, redirect: str | None = None) -> tuple[str, Path, list[str]]:
        cert, key = (self.directory / f"{name}.{suffix}" for suffix in ("crt", "key"))
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        received: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                received.append(self.headers.get("OPEN-SANDBOX-API-KEY", ""))
                if redirect is not None:
                    self.send_response(302)
                    self.send_header("Location", redirect)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(_LIST)))
                self.end_headers()
                self.wfile.write(_LIST)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.addCleanup(stop)
        return f"https://localhost:{server.server_port}", cert, received

    def _adapter(self, origin: str, ca: Path | None) -> OpenSandboxAdapter:
        return OpenSandboxAdapter(
            endpoint=origin,
            api_key=_MARKER,
            project_id="fixture-project",
            tls=ssl.create_default_context(cafile=ca),
        )

    def test_valid_private_ca_and_key_wrong_ca_and_wrong_hostname(self) -> None:
        origin, cert, received = self._listener("correct")
        _, other_ca, other_received = self._listener("foreign")
        for endpoint, ca in (
            (origin, None),
            (origin, other_ca),
            (origin.replace("localhost", "127.0.0.1"), cert),
        ):
            with self.subTest(endpoint=endpoint, ca=ca), self.assertRaises(OpenSandboxAccessError):
                self._adapter(endpoint, ca).probe()
        self.assertEqual(received, [])
        self._adapter(origin, cert).probe()
        self.assertEqual(received, [_MARKER])
        self.assertEqual(other_received, [])

    def test_redirect_does_not_reach_second_origin(self) -> None:
        foreign, foreign_ca, foreign_received = self._listener("foreign")
        origin, ca, received = self._listener("redirect", redirect=foreign + "/v1/sandboxes")
        tls = ssl.create_default_context(cafile=ca)
        tls.load_verify_locations(cafile=foreign_ca)
        adapter = OpenSandboxAdapter(
            endpoint=origin, api_key=_MARKER, project_id="fixture-project", tls=tls
        )
        with self.assertRaises(OpenSandboxUnavailable):
            adapter.probe()
        self.assertEqual(received, [_MARKER])
        self.assertEqual(foreign_received, [])
