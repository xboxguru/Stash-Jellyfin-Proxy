"""Query names are case-insensitive, as in Jellyfin (ASP.NET binds them in any case)."""
from starlette.requests import Request

from api.middleware import query_param, query_values


def _request(query: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": query.encode(), "headers": []})


def test_query_param_ignores_case():
    req = _request("startTimeTicks=50")
    assert query_param(req, "StartTimeTicks") == "50"
    assert query_param(req, "starttimeticks") == "50"
    assert query_param(req, "Missing") is None
    assert query_param(req, "Missing", "") == ""


def test_query_values_keeps_repeats_across_casings():
    req = _request("Fields=Overview&fields=Path&Limit=5")
    assert query_values(req, "fields") == "Overview,Path"
    assert query_values(req, "LIMIT") == "5"
    assert query_values(req, "Missing") is None
    assert query_values(req, "Missing", "") == ""
