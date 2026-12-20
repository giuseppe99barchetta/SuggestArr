"""FloppyClient against fake HTTP responses shaped like Floppy's OpenAPI contract
(listTrackedMediaByType / SyncMediaEnvelope)."""
import asyncio
from unittest.mock import patch

import aiohttp
import pytest

from api_service.services.floppy.floppy_client import (
    MAX_PAGES, FloppyAuthError, FloppyClient, FloppyError,
)


class Resp:
    def __init__(self, status=200, payload=None):
        self.status, self._payload = status, payload or {}

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Session:
    closed = False

    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        pass


def row(status=3, source="tmdb", media_id="550", ids=None, progressed="2026-12-01T10:00:00Z",
        updated="2026-11-01T10:00:00Z", title="Fight Club", released="1999-10-15T00:00:00Z"):
    return {"status": status, "progressed_at": progressed, "updated_at": updated,
            "item": {"source": source, "media_id": media_id, "ids": ids or {}, "title": title,
                     "release_datetime": released, "media_type": "movie"}}


def page(rows, nxt=None):
    return Resp(payload={"pagination": {"total": len(rows), "limit": 200, "offset": 0,
                                        "next": nxt, "previous": None}, "results": rows})


def client(responses):
    return FloppyClient("http://floppy.lan:8000/", "secret-tok", session=Session(responses))


def run(coro):
    return asyncio.run(coro)


def test_maps_tmdb_ids_skips_others_and_sends_contract_query():
    c = client([page([
        row(),
        row(source="mal", media_id="9", ids={"tmdb": 27205}, title="Via ids", progressed=None),
        row(source="mal", media_id="9", ids={}, title="No tmdb"),
        row(status=4, media_id="7", title="Dropped one"),
    ])])
    out = run(c.iter_finished("movie"))
    assert {(r["tmdb_id"], r["status"]) for r in out} == {("550", 3), ("7", 4), ("27205", 3)}
    assert "No tmdb" not in [r["title"] for r in out]
    first = out[0]
    assert first["year"] == 1999 and first["media_type"] == "movie" and first["watched_at"] > 0
    url, kw = c.session.calls[0]
    assert url == "http://floppy.lan:8000/api/v1/media/movie/"
    assert ("status", 3) in kw["params"] and ("status", 4) in kw["params"]
    assert ("representation", "sync") in kw["params"]
    assert kw["headers"]["Authorization"] == "Bearer secret-tok"


def test_result_is_sorted_newest_first_whatever_floppy_returns():
    c = client([page([row(media_id="1", progressed="2026-01-01T00:00:00Z"),
                      row(media_id="2", progressed="2026-12-01T00:00:00Z")])])
    assert [r["tmdb_id"] for r in run(c.iter_finished("movie"))] == ["2", "1"]


def test_follows_next_pages():
    c = client([page([row(media_id="1")], nxt="http://x/?offset=200"), page([row(media_id="2")])])
    assert {r["tmdb_id"] for r in run(c.iter_finished("movie"))} == {"1", "2"}
    assert [kw["params"][-1] for _, kw in c.session.calls] == [("offset", 0), ("offset", 200)]


def test_stops_at_page_cap():
    c = client([page([row(media_id=str(i))], nxt="more") for i in range(MAX_PAGES + 3)])
    assert len(run(c.iter_finished("movie"))) == MAX_PAGES
    assert len(c.session.calls) == MAX_PAGES


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure(status):
    with pytest.raises(FloppyAuthError):
        run(client([Resp(status)]).iter_finished("movie"))


@pytest.mark.parametrize("failure", [Resp(500), asyncio.TimeoutError(), aiohttp.ClientError("http://floppy.lan secret-tok")])
def test_other_failures_are_floppy_errors_without_leaking_the_token(failure):
    with pytest.raises(FloppyError) as exc:
        run(client([failure]).iter_finished("movie"))
    assert not isinstance(exc.value, FloppyAuthError) and "secret-tok" not in str(exc.value)


def test_verify_reads_one_row():
    c = client([page([])])
    run(c.verify())
    assert ("limit", 1) in c.session.calls[0][1]["params"]


def test_requests_to_another_host_are_blocked_by_the_guarded_session():
    from api_service.services.http.guarded_session import GuardedSession, OutboundHTTPError

    async def go():
        async with GuardedSession(private_urls=("http://floppy.lan:8000",),
                                  allowed_urls=("http://floppy.lan:8000",)) as s:
            async with s.get("http://evil.example/api"):
                pass
    with pytest.raises(OutboundHTTPError):
        run(go())
    c = FloppyClient("http://floppy.lan:8000", "t")
    assert c.guard_outbound and c.allowed_urls == ("http://floppy.lan:8000",)
