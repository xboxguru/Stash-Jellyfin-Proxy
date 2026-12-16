"""1-2 character search terms return nothing without querying Stash."""
from unittest.mock import AsyncMock, patch

import pytest

from api.library_routes import search_term_too_short


@pytest.mark.parametrize("term,short", [("", False), ("   ", False), ("a", True), ("ab", True),
                                        (" ab ", True), ("abc", False), ("300", False), ("Saw", False)])
def test_search_term_too_short(term, short):
    assert search_term_too_short(term) is short


def test_short_item_search_skips_stash(client):
    fetch = AsyncMock(return_value={"scenes": [], "count": 0})
    gql = AsyncMock(return_value={})
    with patch("core.stash_client.fetch_scenes", new=fetch), patch("core.stash_client.call_graphql", new=gql):
        r = client.get("/Items?SearchTerm=ab&IncludeItemTypes=Movie&Recursive=true")
    assert r.status_code == 200
    assert r.json() == {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}
    fetch.assert_not_called()
    gql.assert_not_called()


def test_short_search_hints_skip_stash(client):
    tags = AsyncMock(return_value=[{"id": "1", "name": "ab"}])
    with patch("core.stash_client.get_all_tags", new=tags):
        r = client.get("/Search/Hints?SearchTerm=a")
    assert r.json() == {"SearchHints": [], "TotalRecordCount": 0}
    tags.assert_not_called()


def test_three_letter_search_runs(client):
    fetch = AsyncMock(return_value={"scenes": [], "count": 0})
    with patch("core.stash_client.fetch_scenes", new=fetch), \
         patch("core.stash_client.call_graphql", new=AsyncMock(return_value={})):
        client.get("/Items?SearchTerm=abc&IncludeItemTypes=Movie&Recursive=true")
    fetch.assert_called()
