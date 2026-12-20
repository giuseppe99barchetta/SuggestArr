"""MediaUserFloppyAugmentor: seeds, exclusions and failure isolation."""
import asyncio
from unittest.mock import MagicMock, patch

from api_service.services.floppy.floppy_client import FloppyAuthError, FloppyError
from api_service.services.floppy.media_user_augmentor import MediaUserFloppyAugmentor

ROWS = {
    "movie": [
        {"tmdb_id": "550", "media_type": "movie", "title": "A", "year": 1999, "status": 3, "watched_at": 100},
        {"tmdb_id": "1", "media_type": "movie", "title": "Dropped", "year": 2000, "status": 4, "watched_at": 900},
        {"tmdb_id": "2", "media_type": "movie", "title": "B", "year": 2001, "status": 3, "watched_at": 300},
    ],
    "tv": [{"tmdb_id": "70", "media_type": "tv", "title": "S", "year": 2010, "status": 3, "watched_at": 200}],
}


CALLS = []


def factory(error=None):
    class Fake:
        def __init__(self, url, token):
            CALLS.append((url, token))
            self.token = token

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def iter_finished(self, kind):
            if error:
                raise error
            return ROWS[kind]
    return Fake


def make(link=None, error=None, max_content=10):
    db = MagicMock()
    db.get_floppy_account_link.return_value = link if link is not None else {
        "status": "connected", "access_token": "tok", "floppy_url": "http://f"}
    return MediaUserFloppyAugmentor("http://f", db=db, logger=MagicMock(), max_content=max_content,
                                    client_factory=factory(error)), db


def run(aug):
    return asyncio.run(aug.augment(1))


def test_completed_are_seeds_newest_first_and_dropped_only_excluded():
    aug, db = make()
    res = run(aug)
    assert [s["tmdb_id"] for s in res.seed_items] == ["2", "70", "550"]
    assert res.seed_items[0] == {"tmdb_id": "2", "media_type": "movie", "title": "B", "year": 2001, "watched_at": 300}
    assert res.watched_ids == {"movie": {"550", "1", "2"}, "tv": {"70"}}
    db.mark_floppy_account_link.assert_called_with(1, "connected", None, synced=True)


def test_seeds_are_truncated_to_max_content():
    res = run(make(max_content=2)[0])
    assert [s["tmdb_id"] for s in res.seed_items] == ["2", "70"]
    assert len(res.watched_ids["movie"]) == 3


def test_no_link_or_needs_reauth_means_no_call():
    for link in (None, {"status": "needs_reauth", "access_token": "t"}):
        aug, db = make(link=link)
        db.get_floppy_account_link.return_value = link
        assert run(aug) is None
        db.mark_floppy_account_link.assert_not_called()


def test_auth_error_marks_needs_reauth():
    aug, db = make(error=FloppyAuthError("x"))
    assert run(aug) is None
    db.mark_floppy_account_link.assert_called_once_with(1, "needs_reauth", "Floppy rejected the token", synced=False)


def test_other_error_keeps_connected_with_generic_message():
    aug, db = make(error=FloppyError("boom http://secret"))
    assert run(aug) is None
    args = db.mark_floppy_account_link.call_args
    assert args.args[1:3] == ("connected", "Could not read Floppy watch history")


def test_from_env():
    assert MediaUserFloppyAugmentor.from_env({}) is None
    assert MediaUserFloppyAugmentor.from_env({"FLOPPY_URL": "ftp://x"}) is None
    assert MediaUserFloppyAugmentor.from_env({"FLOPPY_URL": " http://floppy.lan:8000/ "}).base_url == "http://floppy.lan:8000"


@patch("api_service.services.floppy.media_user_augmentor.DatabaseManager", MagicMock())
def test_a_token_is_never_sent_to_a_floppy_url_other_than_the_one_it_was_linked_for():
    """FLOPPY_URL moved from A to B (edit, import, or off then on): B must get no request."""
    for saved in ("http://floppy-a", None):
        CALLS.clear()
        db = MagicMock()
        db.get_floppy_account_link.return_value = {"status": "connected", "access_token": "tok-a", "floppy_url": saved}
        aug = MediaUserFloppyAugmentor.from_env({"FLOPPY_URL": "http://floppy-b"})
        aug.db, aug._client_factory = db, factory()
        assert run(aug) is None
        assert CALLS == []
        assert db.mark_floppy_account_link.call_args.args[1] == "needs_reauth"
    # Same server, different spelling: still the same normalized URL, so it is used.
    CALLS.clear()
    db.get_floppy_account_link.return_value = {"status": "connected", "access_token": "tok-b", "floppy_url": "http://floppy-b"}
    aug = MediaUserFloppyAugmentor.from_env({"FLOPPY_URL": "HTTP://Floppy-B/"})
    aug.db, aug._client_factory = db, factory()
    assert run(aug) is not None and CALLS == [("http://floppy-b", "tok-b")]
