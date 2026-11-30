"""Browser path: InvoiceOps session cookie, context selection and CSRF."""

from __future__ import annotations

import httpx
import pytest
from conftest import GRP_A1, ORG_A, WS_A, WS_B, WS_G, FakeInvoiceOps, bearer

API = "/api/2.0/mlflow"
ORIGIN = "https://mlflow.example.test"


@pytest.fixture
def one_context(invoiceops: FakeInvoiceOps) -> str:
    invoiceops.add_session("mls_session_one_" + "1" * 30, [(ORG_A, None)])
    return "mls_session_one_" + "1" * 30


@pytest.fixture
def many_contexts(invoiceops: FakeInvoiceOps) -> str:
    cookie = "mls_session_many_" + "2" * 30
    invoiceops.add_session(cookie, [(ORG_A, None), (ORG_A, GRP_A1)])
    return cookie


def jar(cookie: str, **extra: str) -> dict[str, str]:
    value = "; ".join([f"__Host-mlflow_session={cookie}", *(f"{k}={v}" for k, v in extra.items())])
    return {"Cookie": value}


def nav(cookie: str) -> dict[str, str]:
    return {**jar(cookie), "Sec-Fetch-Site": "same-origin"}


def test_session_opens_ui_without_second_login(gateway: str, one_context: str) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        page = c.get("/", headers={**jar(one_context), "accept": "text/html"})
        assert page.status_code == 200
        assert "<html" in page.text.lower()
        assert "set-cookie" not in page.headers
        assert c.get("/static-files/index.html", headers=jar(one_context)).status_code in (200, 404)


def test_session_sees_only_its_scope(
    gateway: str, one_context: str, tokens: dict[str, str]
) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        created = c.post(
            f"{API}/experiments/create",
            json={"name": "from-ui"},
            headers={**jar(one_context), "Origin": ORIGIN},
        )
        assert created.status_code == 200, created.text
        # The same experiment is the one the org A token sees; org B does not.
        assert (
            "from-ui"
            in c.post(
                f"{API}/experiments/search",
                json={"max_results": 100},
                headers=bearer(tokens["a_write"]),
            ).text
        )
        assert (
            "from-ui"
            not in c.post(
                f"{API}/experiments/search",
                json={"max_results": 100},
                headers=bearer(tokens["b_write"]),
            ).text
        )
        listing = c.get("/ajax-api/3.0/mlflow/workspaces", headers=jar(one_context)).json()
        assert [w["name"] for w in listing["workspaces"]] == [WS_A]


def test_cookie_writes_require_same_origin(gateway: str, one_context: str) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        body = {"name": "csrf-probe"}
        for headers in (
            jar(one_context),
            {**jar(one_context), "Origin": "https://app.example.test"},
            {**jar(one_context), "Origin": "https://evil.example"},
            {**jar(one_context), "Origin": "null"},
        ):
            assert (
                c.post(f"{API}/experiments/create", json=body, headers=headers).status_code == 403
            )
        assert (
            "csrf-probe"
            not in c.get(
                f"{API}/experiments/search", params={"max_results": 100}, headers=jar(one_context)
            ).text
        )


def test_context_selection_is_validated_against_the_session(
    gateway: str, many_contexts: str
) -> None:
    with httpx.Client(base_url=gateway, follow_redirects=False, timeout=30) as c:
        ambiguous = c.get(
            f"{API}/experiments/search", params={"max_results": 100}, headers=jar(many_contexts)
        )
        assert ambiguous.status_code == 409
        page = c.get("/", headers={**jar(many_contexts), "accept": "text/html"})
        assert page.status_code == 200 and WS_G in page.text and WS_A in page.text
        # ?context= sets a host-only HttpOnly cookie and redirects without the parameter.
        chosen = c.get("/", params={"context": WS_G}, headers=nav(many_contexts))
        assert chosen.status_code == 303 and chosen.headers["location"] == "/"
        cookie = chosen.headers["set-cookie"].lower()
        assert f"mlflow_ctx={WS_G}" in cookie and "httponly" in cookie and "secure" in cookie
        assert "domain=" not in cookie
        ok = c.get(
            f"{API}/experiments/search",
            params={"max_results": 100},
            headers=jar(many_contexts, mlflow_ctx=WS_G),
        )
        assert ok.status_code == 200
        # A context the session does not own is refused, whether requested or forged in the cookie.
        assert c.get("/", params={"context": WS_B}, headers=nav(many_contexts)).status_code == 403
        forged = c.get(
            f"{API}/experiments/search",
            params={"max_results": 100},
            headers=jar(many_contexts, mlflow_ctx=WS_B),
        )
        assert forged.status_code == 409
        # The context parameter is honoured for sessions only, never for tokens.
        token_call = c.get("/", params={"context": WS_G}, headers={"Authorization": "Bearer nope"})
        assert token_call.status_code == 401


def test_contexts_are_isolated_from_each_other(gateway: str, many_contexts: str) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        org = jar(many_contexts, mlflow_ctx=WS_A)
        grp = jar(many_contexts, mlflow_ctx=WS_G)
        h = {"Origin": ORIGIN}
        made = c.post(f"{API}/experiments/create", json={"name": "org-only"}, headers={**org, **h})
        assert made.status_code == 200
        exp_id = made.json()["experiment_id"]
        assert (
            c.get(
                f"{API}/experiments/get", params={"experiment_id": exp_id}, headers=org
            ).status_code
            == 200
        )
        assert (
            c.get(
                f"{API}/experiments/get", params={"experiment_id": exp_id}, headers=grp
            ).status_code
            == 404
        )


def test_bearer_wins_and_cookie_never_reaches_mlflow(
    gateway: str, one_context: str, tokens: dict[str, str]
) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        response = c.get(
            f"{API}/experiments/search",
            params={"max_results": 100},
            headers={**jar(one_context), **bearer(tokens["b_write"])},
        )
        assert response.status_code == 200
        assert "from-ui" not in response.text  # org B's token decided the workspace


def _create(c: httpx.Client, headers: dict[str, str], name: str) -> httpx.Response:
    return c.post(
        f"{API}/experiments/create", json={"name": name}, headers={**headers, "Origin": ORIGIN}
    )


def test_session_write_follows_the_selected_context(
    gateway: str, invoiceops: FakeInvoiceOps
) -> None:
    cookie = "mls_session_scoped_" + "3" * 30
    invoiceops.add_session(cookie, [(ORG_A, None), (ORG_A, GRP_A1)], can_write=[True, False])
    with httpx.Client(base_url=gateway, timeout=30) as c:
        org = jar(cookie, mlflow_ctx=WS_A)
        grp = jar(cookie, mlflow_ctx=WS_G)
        assert _create(c, org, "scoped-org-write").status_code == 200
        denied = _create(c, grp, "scoped-grp-write")
        assert denied.status_code == 403, denied.text
        assert denied.json()["error_code"] == "FORBIDDEN"
        # Reads still work in the read-only context, and nothing was created there.
        search = c.get(f"{API}/experiments/search", params={"max_results": 100}, headers=grp)
        assert search.status_code == 200
        assert "scoped-grp-write" not in search.text


def test_session_without_can_write_fails_closed(gateway: str, invoiceops: FakeInvoiceOps) -> None:
    cookie = "mls_session_legacy_" + "4" * 30
    invoiceops.add_session(cookie, [(ORG_A, None)], can_write=None)
    with httpx.Client(base_url=gateway, timeout=30) as c:
        assert _create(c, jar(cookie), "legacy-write").status_code == 403
        read = c.get(f"{API}/experiments/search", params={"max_results": 100}, headers=jar(cookie))
        assert read.status_code == 200


def test_read_only_session_cannot_write_through_any_write_endpoint(
    gateway: str, invoiceops: FakeInvoiceOps
) -> None:
    cookie = "mls_session_reader_" + "5" * 30
    invoiceops.add_session(cookie, [(ORG_A, None)], can_write=False)
    with httpx.Client(base_url=gateway, timeout=30) as c:
        headers = {**jar(cookie), "Origin": ORIGIN}
        for path, body in (
            ("experiments/create", {"name": "reader-probe"}),
            ("runs/create", {"experiment_id": "0"}),
            ("registered-models/create", {"name": "reader-model"}),
        ):
            response = c.post(f"{API}/{path}", json=body, headers=headers)
            assert response.status_code == 403, (path, response.text)


def test_write_in_an_unselected_multi_context_session_asks_for_a_context(
    gateway: str, invoiceops: FakeInvoiceOps
) -> None:
    cookie = "mls_session_pending_" + "6" * 30
    invoiceops.add_session(cookie, [(ORG_A, None), (ORG_A, GRP_A1)], can_write=[False, False])
    with httpx.Client(base_url=gateway, timeout=30) as c:
        response = _create(c, jar(cookie), "pending-write")
        # The context decides the permission, so it is asked for first (not a premature 403).
        assert response.status_code == 409
