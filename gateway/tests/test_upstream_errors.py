"""Failures of MLflow itself surface as 502 BAD_GATEWAY, never a leaked upstream reply.

Also: upstream replies the gateway must rewrite before they reach the client.
"""

from __future__ import annotations

import http.server
import json
import threading

import httpx
from conftest import (
    ORG_A,
    FakeInvoiceOps,
    bearer,
    free_port,
    make_settings,
)
from test_abuse import API, SERVER_INFO, new_token, running


def test_an_upstream_that_is_down_is_502_bad_gateway(invoiceops: FakeInvoiceOps) -> None:
    token = new_token(invoiceops, "down", ORG_A)
    dead_port = free_port()
    dead = f"http://127.0.0.1:{dead_port}"  # nothing listens there
    settings = make_settings(dead, invoiceops.url)  # type: ignore[attr-defined]
    with running(settings) as (base, gateway), httpx.Client(base_url=base, timeout=30) as c:
        read = c.get(f"{API}/experiments/search", headers=bearer(token))
        write = c.post(f"{API}/experiments/create", json={"name": "x"}, headers=bearer(token))
        for response in (read, write):
            assert response.status_code == 502
            body = response.json()
            assert body["error_code"] == "BAD_GATEWAY"
            assert body["message"] == "MLflow is unavailable"
            assert response.headers["x-request-id"] == body["request_id"]
            # no upstream address in the answer or its headers: the port is the one actually dead
            assert str(dead_port) not in response.text + str(dict(response.headers))
            assert "127.0.0.1" not in response.text
        assert gateway.metrics_snapshot()["by_outcome"]["upstream_error:ConnectError"] >= 2
        # The gateway itself stays healthy and keeps answering locally.
        assert c.get("/_gateway/healthz").status_code == 200


def test_the_leak_assertion_would_catch_the_dead_port(invoiceops: FakeInvoiceOps) -> None:
    """Guard: the asserted port is the one the gateway really dials."""
    dead_port = free_port()
    settings = make_settings(f"http://127.0.0.1:{dead_port}", invoiceops.url)  # type: ignore[attr-defined]
    assert settings.upstream_url.endswith(f":{dead_port}")


def test_mlflow_rejecting_the_gateway_identity_is_502_not_a_401(
    mlflow_server: str, invoiceops: FakeInvoiceOps, provisioned_workspaces: tuple[str, ...]
) -> None:
    token = new_token(invoiceops, "badid", ORG_A)
    settings = make_settings(
        mlflow_server,
        invoiceops.url,  # type: ignore[attr-defined]
        GATEWAY_UPSTREAM_PASSWORD="a-password-mlflow-does-not-know-" + "p" * 10,
    )
    with running(settings) as (base, _), httpx.Client(base_url=base, timeout=30) as c:
        response = c.get(f"{API}/experiments/search", headers=bearer(token))
    assert response.status_code == 502
    body = response.json()
    assert body["error_code"] == "BAD_GATEWAY"
    assert body["message"] == "MLflow rejected the gateway identity"
    # The caller's own credential was fine: no WWW-Authenticate challenge may suggest otherwise.
    assert "www-authenticate" not in response.headers


def test_server_info_from_an_s3_backed_mlflow_reaches_clients_without_direct_transfers(
    invoiceops: FakeInvoiceOps,
) -> None:
    """An S3/MinIO-backed MLflow advertises presigned transfers; the gateway hides them.

    The MLflow of the other tests stores artifacts locally and already answers false, so this
    upstream answers true to prove the gateway itself rewrites the reply.
    """

    class S3BackedMlflow(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(
                {
                    "store_type": "SqlStore",
                    "multipart_uploads_enabled": True,
                    "multipart_downloads_enabled": True,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    upstream = http.server.HTTPServer(("127.0.0.1", 0), S3BackedMlflow)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        token = new_token(invoiceops, "s3info", ORG_A, ["mlflow:read"])
        settings = make_settings(
            f"http://127.0.0.1:{upstream.server_port}",
            invoiceops.url,  # type: ignore[attr-defined]
        )
        with running(settings) as (base, _), httpx.Client(base_url=base, timeout=30) as c:
            response = c.get(SERVER_INFO, headers=bearer(token))
    finally:
        upstream.shutdown()
    assert response.status_code == 200
    info = response.json()
    assert info["multipart_downloads_enabled"] is False
    assert info["multipart_uploads_enabled"] is False
    assert info["store_type"] == "SqlStore"
    assert response.headers["cache-control"] == "no-store"
