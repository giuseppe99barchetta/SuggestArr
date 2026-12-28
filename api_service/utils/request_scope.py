"""Who may see and decide which suggestions.

Answered once for every blueprint that lists or decides suggestions (the
workflow routes, the public API, the legacy job routes):

* Visibility — ``REQUEST_VISIBILITY``:
    ``all``      everyone sees every request (the default),
    ``own``      regular users see only requests from their linked media
                 accounts, admins still see everything,
    ``own_all``  admins are limited as well.  Admin rights stay as they are;
                 only the request views are narrowed.

* Ownership — ``pending_requests.owner_id``, fixed when the suggestion is
  queued (see ``DatabaseManager.resolve_suggestion_owner``): the owner of the
  job, or for a job without an owner the SuggestArr user with a *verified*
  link to the media user whose history produced it.  A self-selected link
  proves nothing and never grants ownership.  Suggestions nobody could be
  resolved for stay unassigned (``owner_id`` NULL).

  Regular users decide only what they own.  Admins decide everything, except
  under ``own_all``, where they decide what they own plus the unassigned
  suggestions — otherwise those could never be approved by anyone.
"""
from dataclasses import dataclass
from typing import List, Optional

VISIBILITY_MODES = ('all', 'own', 'own_all')


@dataclass(frozen=True)
class SuggestionScope:
    """
    The rows of ``pending_requests`` a user may list and decide.

    Attributes:
        owner_id:           Restrict to this owner, or None for no owner filter.
        include_unassigned: Also include rows without an owner.
        media_user_ids:     Restrict to rows from these media users, or None.
                            An empty list matches nothing.
    """
    owner_id: Optional[int]
    include_unassigned: bool
    media_user_ids: Optional[List[str]]
    # Public list jobs have an owner but no linked media account to filter by.
    include_owned_list_imports: bool = False


def visibility_mode(env):
    """Return the configured visibility mode, falling back to ``all``."""
    value = (env or {}).get('REQUEST_VISIBILITY', 'all')
    return value if value in VISIBILITY_MODES else 'all'


def _is_admin(user):
    return (user or {}).get('role') == 'admin'


def is_restricted(user, env):
    """True when this user sees only requests from their own linked accounts."""
    mode = visibility_mode(env)
    if mode == 'own_all':
        return True
    return mode == 'own' and not _is_admin(user)


def linked_media_user_ids(db, user):
    """External media-user ids linked to this SuggestArr user, as strings."""
    return [str(profile['external_user_id']) for profile in db.get_user_media_profiles(int(user['id']))]


def scan_user_ids(db, user, requested):
    """
    Media-user ids whose history a job or search run for this user may read.

    Admins and ownerless jobs keep the ids they asked for (empty = everyone).
    Anyone else only ever reaches their own linked accounts, so their jobs and
    searches never read another person's history or request in their name.

    Args:
        db:        Database manager (for the user's linked media accounts).
        user:      The account the work runs for, or None for ownerless jobs.
        requested: Ids the job or request asked for; empty means "all".

    Returns:
        list[str] | None: None means every user (admins and ownerless jobs
        that asked for no one in particular). Otherwise the ids to use; for a
        regular user an empty request becomes all of their own ids, and an
        empty list means nobody.
    """
    requested = [str(uid) for uid in (requested or [])]
    if not user or _is_admin(user):
        return requested or None
    own = linked_media_user_ids(db, user)
    return [uid for uid in requested if uid in own] if requested else own


def visible_request_user_ids(db, user, env, selected=''):
    """
    Media-user ids whose requests this user may see.

    Returns:
        None for no restriction, otherwise a list (possibly empty, which
        matches nothing).  A selected id narrows the result, but never widens
        a restricted user beyond their own accounts.
    """
    selected = (selected or '').strip()
    if not is_restricted(user, env):
        return [selected] if selected else None
    linked = linked_media_user_ids(db, user)
    return [selected] if selected and selected in linked else linked


def visible_ai_identity_ids(db, user, env, selected=''):
    """
    Media identities whose AI Search requests this user may see.

    Same rule as :func:`visible_request_user_ids`, except that a restricted user
    only reaches accounts they proved to be theirs: the rows hold what a person
    typed, and a self-selected link proves nothing.

    Returns:
        None for no restriction, otherwise a list of ``media_user_identities``
        ids (possibly empty, which matches nothing).
    """
    selected = (selected or '').strip()
    if not is_restricted(user, env):
        if not selected:
            return None
        return [row['id'] for row in db.get_all_media_user_identities() if str(row['external_user_id']) == selected]
    accounts = {(profile['provider'], str(profile['external_user_id']))
                for profile in db.get_user_media_profiles(int(user['id'])) if profile.get('verified')}
    accounts = {account for account in accounts if account[1] == selected} or accounts
    return [row['id'] for row in db.get_all_media_user_identities()
            if (row['provider'], str(row['external_user_id'])) in accounts]


def suggestion_scope(db, user, env, selected=''):
    """
    Build the scope for listing and deciding suggestions.

    Args:
        db:       Database manager (for the user's linked media accounts).
        user:     The authenticated user (``g.current_user``).
        env:      Runtime configuration.
        selected: Optional media-user id to narrow the list to.

    Returns:
        SuggestionScope
    """
    if _is_admin(user):
        selected = (selected or '').strip()
        media_user_ids = [selected] if selected else None
        if visibility_mode(env) == 'own_all':
            # Ownership decides for an admin here, not the media account a
            # suggestion came from: an unassigned suggestion from someone
            # else's history must stay reachable.
            return SuggestionScope(int(user['id']), True, media_user_ids)
        return SuggestionScope(None, False, media_user_ids)
    return SuggestionScope(int(user['id']), False, visible_request_user_ids(db, user, env, selected),
                           include_owned_list_imports=not (selected or '').strip())
