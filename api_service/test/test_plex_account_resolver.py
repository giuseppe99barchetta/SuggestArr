"""Tests for reconciling plex.tv account ids with a Plex server's own ids.

Plex reports the server owner as a local account (typically id 1) while
plex.tv OAuth returns their global account id. A profile stored under the
plex.tv id matches no monitored user, so watch-tracker links attached to it
silently contribute nothing.

Strategy: the mapping and the owner lookup are covered without a network; the repair path
runs against a real temp SQLite database so the claim that Simkl and Trakt
links survive the rename is actually exercised rather than mocked.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import logging
logging.disable(logging.CRITICAL)

from api_service.services.plex.account_resolver import (
    canonical_plex_account_id,
    get_plex_owner_account_id,
    reconcile_plex_profiles,
)
from api_service.services.http.sync_client import BufferedResponse


# The owner is local account 1 on their server; this is their plex.tv id.
OWNER_ID = "14621895"


class TestCanonicalPlexAccountId(unittest.TestCase):

    def test_owner_plex_tv_id_maps_to_their_local_account(self):
        self.assertEqual(canonical_plex_account_id("14621895", OWNER_ID), "1")
        self.assertEqual(canonical_plex_account_id(14621895, OWNER_ID), "1")

    def test_any_other_account_keeps_its_plex_tv_id(self):
        self.assertEqual(canonical_plex_account_id("3502706", OWNER_ID), "3502706")

    def test_an_unknown_owner_changes_nothing(self):
        self.assertEqual(canonical_plex_account_id("14621895", None), "14621895")
        self.assertEqual(canonical_plex_account_id("", None), "")


def _reply(body, status=200):
    return BufferedResponse(status, json.dumps(body).encode())


class TestGetPlexOwnerAccountId(unittest.TestCase):

    ENV = {"PLEX_API_URL": "http://plex.local:32400/", "PLEX_TOKEN": "tok", "PLEX_CLIENT_ID": "cid"}
    IDENTITY = "http://plex.local:32400/identity"
    RESOURCES = "https://plex.tv/api/v2/resources"
    USER = "https://plex.tv/api/v2/user"

    def _owner(self, resources, env=None, **overrides):
        """Resolve the owner against canned replies; an exception stands for a failed request."""
        replies = {
            self.IDENTITY: _reply({"MediaContainer": {"machineIdentifier": "this-server"}}),
            self.RESOURCES: _reply(resources),
            self.USER: _reply({"id": 14621895, "username": "Wirewraith"}),
            **{getattr(self, name): reply for name, reply in overrides.items()},
        }
        self.requests = []

        def get(url, **kwargs):
            self.requests.append((url, kwargs))
            if isinstance(replies[url], Exception):
                raise replies[url]
            return replies[url]

        module = "api_service.services.plex.account_resolver"
        with patch(f"{module}.load_env_vars", return_value=self.ENV if env is None else env), \
             patch(f"{module}.http_requests.get", side_effect=get):
            return get_plex_owner_account_id()

    OWNED = {"clientIdentifier": "this-server", "owned": True, "ownerId": None}
    SHARED = {"clientIdentifier": "this-server", "owned": False, "ownerId": 555}
    OTHER = {"clientIdentifier": "another-server", "owned": True, "ownerId": None}

    def test_the_owners_token_resolves_to_its_own_account(self):
        self.assertEqual(self._owner([self.OTHER, self.OWNED]), "14621895")
        for _, kwargs in self.requests:
            self.assertEqual(kwargs["headers"]["X-Plex-Token"], "tok")
            self.assertEqual(kwargs["headers"]["X-Plex-Client-Identifier"], "cid")

    def test_a_shared_users_token_resolves_to_the_servers_owner(self):
        # The token's account owns another server, which must not count here.
        self.assertEqual(self._owner([self.OTHER, self.SHARED]), "555")
        self.assertNotIn(self.USER, [url for url, _ in self.requests])

    def test_a_shared_server_without_an_owner_id_is_unknown(self):
        self.assertIsNone(self._owner([{**self.SHARED, "ownerId": None}]))

    def test_a_token_that_cannot_see_the_server_is_unknown(self):
        self.assertIsNone(self._owner([self.OTHER]))
        self.assertIsNone(self._owner([]))

    def test_a_server_without_an_identifier_is_unknown(self):
        self.assertIsNone(self._owner(
            [{"owned": True}], IDENTITY=_reply({"MediaContainer": {"machineIdentifier": None}})))

    def test_any_failed_request_is_unknown(self):
        for name in ("IDENTITY", "RESOURCES", "USER"):
            for failure in (OSError("unreachable"), _reply({"errors": []}, 401), _reply(None)):
                with self.subTest(name=name, failure=failure):
                    self.assertIsNone(self._owner([self.OWNED], **{name: failure}))

    def test_nothing_is_requested_without_a_configured_server(self):
        self.assertIsNone(self._owner([self.OWNED], env={"PLEX_TOKEN": "tok"}))
        self.assertIsNone(self._owner([self.OWNED], env={"PLEX_API_URL": "http://plex.local"}))
        self.assertEqual(self.requests, [])


class _DBBase(unittest.TestCase):
    """Fresh temp-file SQLite database per test, as elsewhere in the suite."""

    def setUp(self):
        import api_service.db.database_manager as dm_mod

        dm_mod.DatabaseManager._instance = None
        fd, self._db_file = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self._path_patch = patch.object(dm_mod, 'DB_PATH', self._db_file)
        self._path_patch.start()
        self._env_patch = patch(
            'api_service.db.database_manager.load_env_vars',
            return_value={'DB_TYPE': 'sqlite'},
        )
        self._env_patch.start()

        from api_service.db.database_manager import DatabaseManager
        self.db = DatabaseManager()

    def tearDown(self):
        import api_service.db.database_manager as dm_mod
        dm_mod.DatabaseManager._instance = None
        self._path_patch.stop()
        self._env_patch.stop()
        try:
            os.unlink(self._db_file)
        except FileNotFoundError:
            pass

    def _user(self, username='wire'):
        return self.db.create_auth_user(username, 'dummy_hash', role='admin')

    def _link_simkl(self, identity_id, username='wire_simkl'):
        return self.db.upsert_simkl_account_link(
            media_user_identity_id=identity_id,
            simkl_user_id='s1',
            simkl_username=username,
            status='connected',
        )


class TestMoveMediaUserIdentity(_DBBase):

    def test_move_keeps_the_row_and_its_links(self):
        identity = self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        self._link_simkl(identity['id'])

        self.assertTrue(self.db.move_media_user_identity('plex', '14621895', '1'))

        moved = self.db.get_media_user_identity('plex', '1')
        self.assertEqual(moved['id'], identity['id'])
        self.assertEqual(moved['external_username'], 'Wirewraith')
        self.assertTrue(self.db.get_simkl_account_link(identity['id'])['connected'])
        with self.assertRaises(ValueError):
            self.db.get_media_user_identity('plex', '14621895')

    def test_a_target_with_linked_data_is_not_clobbered(self):
        # Merging would have to discard one of two sets of tracker links, so
        # the move declines instead.
        old = self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        target = self.db.upsert_media_user_identity('plex', '1', 'Someone Else')
        self._link_simkl(target['id'])
        uid = self._user()
        self.db.create_user_media_profile(uid, 'plex', '14621895', 'Wirewraith')

        self.assertFalse(self.db.move_media_user_identity('plex', '14621895', '1', user_id=uid))

        self.assertEqual(self.db.get_media_user_identity('plex', '1')['id'], target['id'])
        self.assertEqual(self.db.get_media_user_identity('plex', '14621895')['id'], old['id'])
        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '14621895')

    def test_an_empty_target_is_absorbed(self):
        old = self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        self.db.upsert_media_user_identity('plex', '1', 'Wirewraith')

        self.assertTrue(self.db.move_media_user_identity('plex', '14621895', '1'))
        self.assertEqual(self.db.get_media_user_identity('plex', '1')['id'], old['id'])

    def test_the_profile_moves_with_the_identity_and_keeps_its_token(self):
        # The full profile upsert rewrites every column, so using it here
        # would blank the Plex token and break server-side calls.
        uid = self._user()
        self.db.create_user_media_profile(uid, 'plex', '14621895', 'Wirewraith', access_token='tok')
        self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')

        self.assertTrue(self.db.move_media_user_identity('plex', '14621895', '1', user_id=uid))

        self.assertEqual(self.db.get_user_media_profile_token(uid, 'plex'), 'tok')
        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1')

    def test_moving_a_missing_identity_still_repoints_the_profile(self):
        uid = self._user()
        self.db.create_user_media_profile(uid, 'plex', '14621895', 'Wirewraith')

        self.assertTrue(self.db.move_media_user_identity('plex', '14621895', '1', user_id=uid))
        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1')

    def test_other_providers_are_untouched(self):
        jelly = self.db.upsert_media_user_identity('jellyfin', '14621895', 'Wirewraith')
        self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        self.db.move_media_user_identity('plex', '14621895', '1')
        self.assertEqual(
            self.db.get_media_user_identity('jellyfin', '14621895')['id'], jelly['id'],
        )

    def test_profiles_are_listed_per_provider_without_tokens(self):
        uid = self._user()
        self.db.create_user_media_profile(uid, 'plex', '14621895', 'Wirewraith', access_token='tok')
        self.db.create_user_media_profile(uid, 'jellyfin', 'jf-1', 'Wire')

        rows = self.db.get_media_profiles_by_provider('plex')

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['external_user_id'], '14621895')
        self.assertNotIn('access_token', rows[0])


class TestReconcilePlexProfiles(_DBBase):

    def _stranded_profile(self):
        uid = self._user()
        self.db.create_user_media_profile(
            uid, 'plex', '14621895', 'Wirewraith', access_token='tok',
        )
        identity = self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        self._link_simkl(identity['id'])
        return uid, identity

    def test_a_stranded_profile_is_repaired(self):
        uid, _ = self._stranded_profile()

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)

        self.assertEqual(
            self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1',
        )

    def test_the_simkl_link_follows_the_repair(self):
        # The point of the repair: the job looks up plex/1, and the link that
        # used to hang off the plex.tv id must be found there.
        self._stranded_profile()
        reconcile_plex_profiles(self.db, lambda: OWNER_ID)

        identity = self.db.get_media_user_identity('plex', '1')
        self.assertTrue(self.db.get_simkl_account_link(identity['id'])['connected'])

    def test_repair_keeps_the_access_token(self):
        uid, _ = self._stranded_profile()
        reconcile_plex_profiles(self.db, lambda: OWNER_ID)
        self.assertEqual(self.db.get_user_media_profile_token(uid, 'plex'), 'tok')

    def test_an_empty_unclaimed_target_is_absorbed_before_repair(self):
        uid, old_identity = self._stranded_profile()
        self.db.upsert_media_user_identity('plex', '1', 'Wirewraith')

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)
        self.assertEqual(
            self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1',
        )
        self.assertEqual(
            self.db.get_media_user_identity('plex', '1')['id'], old_identity['id'],
        )
        self.assertTrue(self.db.get_simkl_account_link(old_identity['id'])['connected'])

    def test_an_already_correct_profile_is_left_alone(self):
        uid = self._user()
        self.db.create_user_media_profile(uid, 'plex', '3502706', 'somepotato')

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 0)

        self.assertEqual(
            self.db.get_user_media_profiles(uid)[0]['external_user_id'], '3502706',
        )

    def test_the_owners_name_on_another_account_is_not_repointed(self):
        uid = self._user()
        self.db.create_user_media_profile(
            uid, 'plex', '77777777', 'Wirewraith', access_token='tok', verified=True,
        )

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 0)

        self.assertEqual(
            self.db.get_user_media_profiles(uid)[0]['external_user_id'], '77777777',
        )

    def test_an_unknown_owner_changes_nothing(self):
        uid, _ = self._stranded_profile()

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: None), 0)

        self.assertEqual(
            self.db.get_user_media_profiles(uid)[0]['external_user_id'], '14621895',
        )

    def test_the_owner_is_not_looked_up_when_no_plex_profiles_exist(self):
        # Keeps boot free of a pointless network call on Jellyfin or Emby
        # installs.
        uid = self._user()
        self.db.create_user_media_profile(uid, 'jellyfin', 'jf-1', 'Wire')

        calls = []

        def lookup():
            calls.append(1)
            return OWNER_ID

        self.assertEqual(reconcile_plex_profiles(self.db, lookup), 0)
        self.assertEqual(calls, [])

    def test_the_owner_is_looked_up_once_for_many_profiles(self):
        for index in range(3):
            uid = self._user(f'user{index}')
            self.db.create_user_media_profile(uid, 'plex', f'unknown-{index}', f'user{index}')

        calls = []

        def lookup():
            calls.append(1)
            return OWNER_ID

        reconcile_plex_profiles(self.db, lookup)
        self.assertEqual(len(calls), 1)

    def test_repair_is_idempotent(self):
        self._stranded_profile()
        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)
        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 0)

    def test_a_failed_profile_update_rolls_back_the_identity_move(self):
        """A failure mid-migration must not leave identity and profile apart."""
        import sqlite3
        uid, identity = self._stranded_profile()
        self._fail_profile_updates()

        with self.assertRaises(sqlite3.DatabaseError):
            reconcile_plex_profiles(self.db, lambda: OWNER_ID)

        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '14621895')
        self.assertEqual(self.db.get_media_user_identity('plex', '14621895')['id'], identity['id'])

        # Once the failure clears, the next run completes the repair.
        self._allow_profile_updates()
        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)
        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1')
        self.assertTrue(
            self.db.get_simkl_account_link(
                self.db.get_media_user_identity('plex', '1')['id'])['connected'],
        )

    def test_a_half_moved_profile_is_recovered(self):
        """Identity already on the server id, profile still on the plex.tv id."""
        uid, identity = self._stranded_profile()
        with self.db.get_connection() as conn:
            conn.execute(
                "UPDATE media_user_identities SET external_user_id = '1' WHERE id = ?",
                (identity['id'],),
            )
            conn.commit()

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)
        self.assertEqual(self.db.get_user_media_profiles(uid)[0]['external_user_id'], '1')

    def _fail_profile_updates(self):
        with self.db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_profile_update BEFORE UPDATE ON user_media_profiles "
                "BEGIN SELECT RAISE(ABORT, 'forced profile update failure'); END"
            )
            conn.commit()

    def _allow_profile_updates(self):
        with self.db.get_connection() as conn:
            conn.execute("DROP TRIGGER fail_profile_update")
            conn.commit()


class TestReconcileCollisions(_DBBase):
    """Two profiles must never be re-pointed at one Plex user.

    user_media_profiles is unique only on (user_id, provider), so nothing in
    the schema prevents it. Merging two people's requests and watch history is
    worse than leaving an id that resolves to nothing, so a contested target is
    skipped.
    """

    _seq = 0

    def _profile(self, plex_username, external_id):
        """A new SuggestArr account linked to the given Plex account."""
        TestReconcileCollisions._seq += 1
        uid = self._user(f'account{TestReconcileCollisions._seq}')
        self.db.create_user_media_profile(uid, 'plex', external_id, plex_username)
        return uid

    def test_a_target_another_profile_already_holds_is_left_alone(self):
        holder = self._profile('Wirewraith', '1')
        contender = self._profile('Wirewraith', '14621895')

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 0)

        self.assertEqual(
            self.db.get_user_media_profiles(holder)[0]['external_user_id'], '1',
        )
        self.assertEqual(
            self.db.get_user_media_profiles(contender)[0]['external_user_id'], '14621895',
        )

    def test_two_stranded_profiles_cannot_both_claim_one_server_id(self):
        first = self._profile('Wirewraith', '14621895')
        second = self._profile('Wirewraith', '14621895')

        self.assertEqual(reconcile_plex_profiles(self.db, lambda: OWNER_ID), 1)

        stored = {
            self.db.get_user_media_profiles(first)[0]['external_user_id'],
            self.db.get_user_media_profiles(second)[0]['external_user_id'],
        }
        self.assertEqual(stored, {'1', '14621895'})

    def test_the_losers_identity_and_tracker_links_are_left_where_they_were(self):
        """Declining the repair must not half-move the loser's identity."""
        self._profile('Someone', '1')
        loser = self._profile('Wirewraith', '14621895')
        identity = self.db.upsert_media_user_identity('plex', '14621895', 'Wirewraith')
        self._link_simkl(identity['id'])

        reconcile_plex_profiles(self.db, lambda: OWNER_ID)

        self.assertEqual(
            self.db.get_user_media_profiles(loser)[0]['external_user_id'], '14621895',
        )
        still_there = self.db.get_media_user_identity('plex', '14621895')
        self.assertEqual(still_there['id'], identity['id'])
        self.assertTrue(self.db.get_simkl_account_link(identity['id'])['connected'])


if __name__ == '__main__':
    unittest.main()
