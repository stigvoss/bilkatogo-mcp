import logging

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

pytestmark = pytest.mark.anyio


@pytest.fixture
def server(load_server, monkeypatch):
    server = load_server(BILKATOGO_LOGIN_TOKEN="t")

    async def fake_jwt(force=False):
        return "jwt", "test"

    monkeypatch.setattr(server, "_get_jwt", fake_jwt)
    return server


def _answers(server, *answers):
    """Serve the given answers in turn (the last one repeats). An answer is a Response or an exception."""
    server.requests = []
    queue = list(answers)

    def handler(request):
        server.requests.append(request)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    server._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _html(status=503, body="<html><body>Service temporarily unavailable</body></html>"):
    return httpx.Response(status, text=body, headers={"content-type": "text/html"})


CART = {"stat": {}, "lines": []}


# ---- the shop: what the logs showed (get_cart, get_delivery_date and add_to_cart died on resp.json()) ----
async def test_an_empty_answer_from_the_shop_is_reported_with_what_came_back(server):
    _answers(server, httpx.Response(200, content=b""))
    with pytest.raises(ToolError) as error:  # a ToolError, so the model reads the text and the log has no traceback
        await server.get_cart()
    message = str(error.value)
    assert "The BilkaToGo shop did not answer properly" in message
    assert "HTTP 200" in message and "empty body" in message and "try again" in message
    assert len(server.requests) == 2  # it tried twice


async def test_an_html_error_page_is_reported_with_its_status_and_start(server):
    _answers(server, _html(503))
    with pytest.raises(ToolError) as error:
        await server.get_delivery_date()
    message = str(error.value)
    assert "HTTP 503, text/html" in message and "Service temporarily unavailable" in message


async def test_a_server_error_that_clears_on_the_second_try_is_not_an_error(server):
    _answers(server, _html(502), httpx.Response(200, json=CART))
    cart = await server.get_cart()
    assert cart["lines"] == [] and len(server.requests) == 2


async def test_a_connection_failure_is_reported_too(server):
    _answers(server, httpx.ConnectError("refused"))
    with pytest.raises(ToolError, match=r"ConnectError while connecting.*try again"):
        await server.get_cart()


async def test_add_to_cart_survives_a_bad_answer_in_the_same_way(server):
    _answers(server, httpx.Response(200, content=b""))
    with pytest.raises(ToolError, match="did not answer properly"):
        await server.add_to_cart(85465, 1)


async def test_a_json_error_below_500_is_an_answer_and_is_not_retried(server):
    _answers(server, httpx.Response(200, json={"msg": "Ordren kunne ikke findes.", "code": None, "eid": 404, "uid": 42}))
    with pytest.raises(ToolError, match="kunne ikke findes"):
        await server.get_order("100000000099")
    assert len(server.requests) == 1


async def test_what_came_back_is_logged_so_the_next_failure_explains_itself(server, caplog):
    _answers(server, _html(503))
    with caplog.at_level(logging.WARNING, logger="bilkatogo"), pytest.raises(ToolError):
        await server.get_cart()
    lines = [record.getMessage() for record in caplog.records]
    assert any("The BilkaToGo shop: attempt 1 failed: HTTP 503, text/html" in line for line in lines)
    assert any("attempt 2 failed" in line for line in lines)
    assert "jwt" not in " ".join(lines)  # the session token is never logged


# ---- a refusal is not a glitch: no retry, and a cooldown so that nobody hammers it -------------------
FORBIDDEN = "<html> <head><title>403 Forbidden</title></head> <body> <center><h1>403 Forbidden</h1></center> </body> </html>"


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refusal_is_not_retried_and_says_what_it_looks_like(server, status):
    _answers(server, _html(status, FORBIDDEN))
    with pytest.raises(ToolError) as error:
        await server.get_cart()
    message = str(error.value)
    assert f"HTTP {status}, text/html" in message and "403 Forbidden" in message
    assert "blocked or rate-limited" in message and "only make it worse" in message
    assert len(server.requests) == 1  # asked once, not twice


async def test_after_a_refusal_the_shop_is_left_alone_for_a_while(server):
    _answers(server, _html(403, FORBIDDEN), httpx.Response(200, json=CART))
    with pytest.raises(ToolError, match="refusing this server's requests"):
        await server.get_cart()
    with pytest.raises(ToolError, match=r"refused this server's requests a moment ago \(HTTP 403\).*more seconds") as error:
        await server.get_delivery_date()
    assert len(server.requests) == 1  # the second call never left the server
    assert "120 more seconds" in str(error.value) or "119 more seconds" in str(error.value)


async def test_the_shop_is_asked_again_when_the_cooldown_is_over(server):
    _answers(server, _html(403, FORBIDDEN), httpx.Response(200, json=CART))
    with pytest.raises(ToolError):
        await server.get_cart()
    until, status = server._blocked["The BilkaToGo shop"]
    server._blocked["The BilkaToGo shop"] = (until - 1000, status)  # the cooldown has passed
    assert (await server.get_cart())["lines"] == []
    assert len(server.requests) == 2


async def test_a_refusal_by_the_shop_does_not_stop_the_other_services(server):
    _answers(server, _html(403, FORBIDDEN), httpx.Response(403, json={"errorCode": 403005}))
    with pytest.raises(ToolError):
        await server.get_cart()
    assert await server._exchange("some-token") is None  # the login service is a different service


async def test_a_refusal_is_logged_once_and_a_server_error_is_still_retried(server, caplog):
    _answers(server, _html(403, FORBIDDEN))
    with caplog.at_level(logging.WARNING, logger="bilkatogo"), pytest.raises(ToolError):
        await server.get_cart()
    assert [r.getMessage() for r in caplog.records if "refused, not retrying: HTTP 403" in r.getMessage()]
    _answers(server, _html(503))
    server._blocked.clear()
    with pytest.raises(ToolError, match="did not answer properly"):
        await server.get_cart()
    assert len(server.requests) == 2  # a 503 is retried


# ---- the login service and the product search -------------------------------------------------------
async def test_a_bad_answer_from_the_login_service_is_reported(server):
    _answers(server, _html(500))
    with pytest.raises(ToolError, match="The Gigya login service did not answer properly"):
        await server._exchange("some-token")


async def test_a_rejected_token_is_still_just_none(server):
    _answers(server, httpx.Response(403, json={"errorCode": 403005}))
    assert await server._exchange("some-token") is None
    assert len(server.requests) == 1  # an answer, so no retry


async def test_the_product_search_reports_a_bad_answer(server):
    _answers(server, _html(503))
    with pytest.raises(ToolError, match="The product search did not answer properly"):
        await server.search_products("mælk")


async def test_the_product_search_reports_a_refusal(server):
    _answers(server, httpx.Response(403, json={"message": "Invalid Application-ID or API key", "status": 403}))
    with pytest.raises(ToolError, match=r"refused the request \(HTTP 403\): Invalid Application-ID"):
        await server.search_products("mælk")


# ---- get_products: the shapes in which clients send a list ------------------------------------------
@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("19789,40258", ["19789", "40258"]),
        ("19789, 40258", ["19789", "40258"]),
        ("19789 40258", ["19789", "40258"]),
        ("[19789, 40258]", ["19789", "40258"]),
        ('["19789", "40258"]', ["19789", "40258"]),
        ("19789", ["19789"]),
        ([19789, "40258"], ["19789", "40258"]),
        ("", []),
    ],
)
def test_product_ids_are_understood_in_the_shapes_clients_send(server, given, expected):
    assert server._id_list(given) == expected


@pytest.mark.parametrize("bad", ["[1,", '[1, {"a": 2}]', [1, [2]], [1, None], [True]])
def test_product_ids_that_are_not_ids_get_a_message_with_an_example(server, bad):
    with pytest.raises(ToolError, match=r"list of product ids, for example \[19789"):
        server._id_list(bad)


async def test_get_products_takes_a_text_list_through_the_tool_schema(server):
    _answers(server, httpx.Response(200, json={"results": [None, None]}))
    await server.mcp.call_tool("get_products", {"product_ids": "19789,40258"})  # schema validation, not just the function
    assert server.requests[0].read().decode().count('"objectID"') == 2
