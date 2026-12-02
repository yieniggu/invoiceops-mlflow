"""Browser path: InvoiceOps session cookie, context selection and CSRF."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import (
    GRP_A1,
    ORG_A,
    ORG_B,
    WS_A,
    WS_B,
    WS_G,
    FakeInvoiceOps,
    bearer,
    free_port,
    make_settings,
    provision_workspace,
)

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
        assert "content-security-policy" in page.headers and "Grupo" in page.text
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


def _workspace_names(mlflow_server: str) -> set[str]:
    from conftest import UPSTREAM_PASSWORD  # noqa: PLC0415

    listing = httpx.get(
        f"{mlflow_server}/api/3.0/mlflow/workspaces",
        auth=("gateway-admin", UPSTREAM_PASSWORD),
        timeout=30,
    ).json()
    return {w["name"] for w in listing["workspaces"]}


def test_session_with_write_permission_creates_its_workspace_on_entry(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    group = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    workspace = f"grp-{group}"
    cookie = "mls_session_entry_" + "7" * 30
    invoiceops.add_session(cookie, [(ORG_A, group)], can_write=True)
    assert workspace not in _workspace_names(mlflow_server)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        read = c.get(f"{API}/experiments/search", params={"max_results": 5}, headers=jar(cookie))
        assert read.status_code == 200, read.text
        assert workspace in _workspace_names(mlflow_server)
        again = c.get("/", headers={**jar(cookie), "accept": "text/html"})
        assert again.status_code == 200
    assert workspace in _workspace_names(mlflow_server)


def test_read_only_session_does_not_create_a_missing_workspace(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    group = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    workspace = f"grp-{group}"
    cookie = "mls_session_ro_entry_" + "8" * 30
    invoiceops.add_session(cookie, [(ORG_A, group)], can_write=False)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        read = c.get(f"{API}/experiments/search", params={"max_results": 5}, headers=jar(cookie))
        assert read.status_code == 404
    assert workspace not in _workspace_names(mlflow_server)


def test_bearer_read_creates_a_missing_workspace_only_with_the_write_scope(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    # A new group's first connection check is a read: a write token must not get MLflow's 404.
    ro_group = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    rw_group = "fefefefe-fefe-4efe-8efe-fefefefefefe"
    ro_token = "iop_entry_bearer_ro_" + "b" * 30
    rw_token = "iop_entry_bearer_rw_" + "c" * 30
    invoiceops.add_token(ro_token, ORG_A, ["mlflow:read"], group=ro_group)
    invoiceops.add_token(rw_token, ORG_A, ["mlflow:read", "mlflow:write"], group=rw_group)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        ro = c.post(f"{API}/experiments/search", json={"max_results": 5}, headers=bearer(ro_token))
        assert ro.status_code == 404
        rw = c.post(f"{API}/experiments/search", json={"max_results": 5}, headers=bearer(rw_token))
        assert rw.status_code == 200
    names = _workspace_names(mlflow_server)
    assert f"grp-{ro_group}" not in names
    assert f"grp-{rw_group}" in names


def test_context_page_groups_contexts_by_organization_escaped_and_in_order() -> None:
    from invoiceops_mlflow_gateway.app import UI_CSP, render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    group_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    ws_group_b = f"grp-{group_b}"
    contexts = [
        Context(WS_A, ORG_A, None, "USACH - Diplomado <b>v2</b>", can_write=True),
        Context(WS_G, ORG_A, GRP_A1, "USACH - Diplomado <b>v2</b> / 00_<Testing>"),
        Context(ws_group_b, ORG_B, group_b, 'USACH - Auto "2s" / Grupo 1', can_write=True),
    ]
    page = render_context_page(contexts)
    assert 'lang="es"' in page and 'name="viewport"' in page
    assert "Elija un espacio de trabajo de MLflow" in page
    assert "<script" not in page and "http://" not in page and "https://" not in page
    assert "<b>" not in page and "&lt;b&gt;v2&lt;/b&gt;" in page
    assert "00_&lt;Testing&gt;" in page
    # One section per organization, in the order the app listed the contexts.
    sections = page.split("<section>")[1:]
    assert len(sections) == 2
    first, second = sections
    assert f'href="/?context={WS_A}"' in first and f'href="/?context={WS_G}"' in first
    assert first.index(WS_A) < first.index(WS_G)
    assert "Espacio de la organización" in first and "Lectura y escritura" in first
    assert "Solo lectura" in first
    # Reached only through a group: heading from the group label, no organization card.
    assert "<h2>USACH - Auto &quot;2s&quot;</h2>" in second
    assert "Espacio de la organización" not in second and "<h3>Grupos</h3>" in second
    assert f'href="/?context={ws_group_b}"' in second and "Lectura y escritura" in second
    assert "style-src 'self' 'unsafe-inline'" in UI_CSP  # inline <style> is allowed by the CSP


def test_context_page_card_names_include_the_organization() -> None:
    from invoiceops_mlflow_gateway.app import render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    group = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    page = render_context_page(
        [
            Context(WS_A, ORG_A, None, "Colegio <Norte>"),
            Context(f"grp-{group}", ORG_A, group, "Colegio <Norte> / 1A"),
        ]
    )
    assert ".sr-only{" in page
    assert page.count('<span class="sr-only">Colegio &lt;Norte&gt;: </span>') == 2
    for link in page.split("<a ")[1:]:
        assert link.split("</a>")[0].count('class="sr-only"') == 1


def test_context_page_strips_exactly_the_organization_prefix_from_group_labels() -> None:
    from invoiceops_mlflow_gateway.app import render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    group = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    page = render_context_page(
        [
            Context(WS_A, ORG_A, None, "A / B"),
            Context(f"grp-{group}", ORG_A, group, "A / B / G"),
        ]
    )
    assert '<span class="name">G</span>' in page
    assert "<h2>A / B</h2>" in page


def test_context_page_names_an_organization_containing_the_separator_from_several_groups() -> None:
    from invoiceops_mlflow_gateway.app import render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    first, second = (
        "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    )
    page = render_context_page(
        [
            Context(f"grp-{first}", ORG_A, first, "A / B / G1"),
            Context(f"grp-{second}", ORG_A, second, "A / B / G2"),
        ]
    )
    assert "<h2>A / B</h2>" in page
    assert '<span class="name">G1</span>' in page and '<span class="name">G2</span>' in page


def test_context_page_with_a_single_group_names_the_organization_before_the_first_separator() -> (
    None
):
    from invoiceops_mlflow_gateway.app import render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    group = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    page = render_context_page([Context(f"grp-{group}", ORG_A, group, "A / B / G1")])
    assert "<h2>A</h2>" in page and '<span class="name">B / G1</span>' in page


def test_context_pages_are_served_with_nosniff(gateway: str, many_contexts: str) -> None:
    with httpx.Client(base_url=gateway, timeout=30) as c:
        page = c.get("/_gateway/contexts", headers=jar(many_contexts))
    assert page.status_code == 200
    assert page.headers["x-content-type-options"] == "nosniff"


def test_context_page_always_has_an_h2_before_the_group_headings() -> None:
    from invoiceops_mlflow_gateway.app import render_context_page
    from invoiceops_mlflow_gateway.identity import Context

    group = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    page = render_context_page([Context(f"grp-{group}", ORG_A, group, "Solo grupo")])
    assert "<h2>Organización</h2>" in page
    assert page.index("<h2>") < page.index("<h3>")
    assert '<span class="name">Solo grupo</span>' in page


def test_context_page_without_contexts_says_so() -> None:
    from invoiceops_mlflow_gateway.app import render_context_page

    page = render_context_page([])
    assert "No tiene espacios de trabajo disponibles." in page
    assert "<section>" not in page


def test_empty_workspace_page_offers_other_contexts_only_when_there_are_some() -> None:
    from invoiceops_mlflow_gateway.app import render_empty_workspace_page

    assert 'href="/_gateway/contexts"' in render_empty_workspace_page(True)
    assert "/_gateway/contexts" not in render_empty_workspace_page(False)
    assert "aún no tiene contenido" in render_empty_workspace_page(False)


def test_provisioning_failure_on_session_entry_is_generic_and_not_cached(
    invoiceops: FakeInvoiceOps,
) -> None:
    from test_abuse import running

    cookie = "mls_session_provfail_" + "9" * 30
    invoiceops.add_session(cookie, [(ORG_A, None)], can_write=True)
    dead_port = free_port()
    settings = make_settings(f"http://127.0.0.1:{dead_port}", invoiceops.url)  # type: ignore[attr-defined]
    with running(settings) as (base, gateway), httpx.Client(base_url=base, timeout=30) as c:
        response = c.get(
            f"{API}/experiments/search", params={"max_results": 5}, headers=jar(cookie)
        )
        assert response.status_code in (502, 504)
        body = response.json()
        assert body["message"] in ("MLflow is unavailable", "MLflow timed out")
        assert str(dead_port) not in response.text + str(dict(response.headers))
        assert "provisioning" not in response.text and "127.0.0.1" not in response.text
        assert gateway.provisioner._known == set()  # noqa: SLF001


def test_unselected_multi_context_session_creates_no_workspace(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    org, group = "12121212-1212-4212-8212-121212121212", "34343434-3434-4434-8434-343434343434"
    cookie = "mls_session_unselected_" + "a" * 30
    invoiceops.add_session(cookie, [(org, None), (org, group)], can_write=True)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        page = c.get("/", headers={**jar(cookie), "accept": "text/html"})
        assert page.status_code == 200 and f"org-{org}" in page.text
        read = c.get(f"{API}/experiments/search", params={"max_results": 5}, headers=jar(cookie))
        assert read.status_code == 409
    assert {f"org-{org}", f"grp-{group}"}.isdisjoint(_workspace_names(mlflow_server))


def test_context_redirect_creates_nothing_and_the_next_request_does(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    org, group = "56565656-5656-4656-8656-565656565656", "78787878-7878-4878-8878-787878787878"
    workspace = f"grp-{group}"
    cookie = "mls_session_redirect_" + "b" * 30
    invoiceops.add_session(cookie, [(org, None), (org, group)], can_write=True)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        chosen = c.get("/", params={"context": workspace}, headers=nav(cookie))
        assert chosen.status_code == 303
        assert workspace not in _workspace_names(mlflow_server)
        follow = c.get(
            f"{API}/experiments/search",
            params={"max_results": 5},
            headers=jar(cookie, mlflow_ctx=workspace),
        )
        assert follow.status_code == 200, follow.text
    assert workspace in _workspace_names(mlflow_server)


def test_invalid_body_from_a_writer_creates_no_workspace(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    group = "90909090-9090-4090-8090-909090909090"
    cookie = "mls_session_badbody_" + "c" * 30
    invoiceops.add_session(cookie, [(ORG_A, group)], can_write=True)
    with make_gateway(GATEWAY_MAX_BODY_BYTES="1024") as base, httpx.Client(base_url=base) as c:
        too_big = c.post(
            f"{API}/experiments/create",
            content=b"x" * 4096,
            headers={**jar(cookie), "Origin": ORIGIN, "content-type": "application/json"},
        )
        assert too_big.status_code == 413
    assert f"grp-{group}" not in _workspace_names(mlflow_server)


def test_read_only_browser_navigation_to_a_never_written_workspace_gets_a_friendly_404(
    make_gateway: Any, invoiceops: FakeInvoiceOps, mlflow_server: str
) -> None:
    group = "abababab-abab-4bab-8bab-abababababab"
    workspace = f"grp-{group}"
    cookie = "mls_session_friendly_" + "d" * 30
    invoiceops.add_session(cookie, [(ORG_A, group)], can_write=False)
    html_headers = {**jar(cookie), "accept": "text/html"}
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        page = c.get("/", headers=html_headers)
        assert page.status_code == 404
        assert page.headers["content-type"].startswith("text/html")
        assert "aún no tiene contenido" in page.text and "escritura" in page.text
        assert "/_gateway/contexts" not in page.text  # a single context: nothing else to choose
        assert "content-security-policy" in page.headers
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["cache-control"] == "no-store" and page.headers["x-request-id"]
        assert "{" not in page.text.split("</style>")[1]
        assert workspace not in _workspace_names(mlflow_server)
        # API reads keep MLflow's own answer.
        api = c.get(f"{API}/experiments/search", params={"max_results": 5}, headers=jar(cookie))
        assert api.status_code == 404
        assert api.headers["content-type"].startswith("application/json")
        assert "aún no tiene contenido" not in api.text
        # Once somebody writes, the same navigation is proxied to MLflow.
        provision_workspace(mlflow_server, workspace)
        assert c.get("/", headers=html_headers).status_code == 200


def test_friendly_404_links_to_other_contexts_when_the_session_has_several(
    make_gateway: Any, invoiceops: FakeInvoiceOps
) -> None:
    org, group = "cdcdcdcd-cdcd-4dcd-8dcd-cdcdcdcdcdcd", "efefefef-efef-4fef-8fef-efefefefefef"
    cookie = "mls_session_friendly_many_" + "e" * 30
    invoiceops.add_session(cookie, [(org, None), (org, group)], can_write=False)
    with make_gateway() as base, httpx.Client(base_url=base, timeout=30) as c:
        page = c.get("/", headers={**jar(cookie, mlflow_ctx=f"grp-{group}"), "accept": "text/html"})
        assert page.status_code == 404
        assert 'href="/_gateway/contexts"' in page.text


def test_failed_workspace_lookup_for_a_read_only_page_is_generic_and_not_cached(
    invoiceops: FakeInvoiceOps,
) -> None:
    from test_abuse import running

    cookie = "mls_session_lookupfail_" + "f" * 30
    invoiceops.add_session(cookie, [(ORG_A, None)], can_write=False)
    dead_port = free_port()
    settings = make_settings(f"http://127.0.0.1:{dead_port}", invoiceops.url)  # type: ignore[attr-defined]
    with running(settings) as (base, gateway), httpx.Client(base_url=base, timeout=30) as c:
        page = c.get("/", headers={**jar(cookie), "accept": "text/html"})
        assert page.status_code in (502, 504)
        assert page.json()["message"] in ("MLflow is unavailable", "MLflow timed out")
        assert "aún no tiene contenido" not in page.text
        assert str(dead_port) not in page.text + str(dict(page.headers))
        assert "127.0.0.1" not in page.text and "lookup" not in page.text
        assert gateway.provisioner._known == set()  # noqa: SLF001
