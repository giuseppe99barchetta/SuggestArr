"""Reconcile plex.tv account ids with the ids a Plex server reports.

Plex exposes the same person under two different ids. Linking a profile goes
through plex.tv, which returns the global plex.tv account id, while the users
an admin picks in Services come from the server's own account list. For shared
users the two agree, but the server *owner* is a local account — id 1 — so
their plex.tv id never appears in the server list.

Everything downstream (job augmentation, request visibility, watch-tracker
links) keys off the server's id space, so a profile stored under the plex.tv id
belongs to nobody as far as those features are concerned. Mapping the id at
link time keeps a single identity per person.
"""
from typing import Callable, Optional

from api_service.config.config import load_env_vars
from api_service.config.logger_manager import LoggerManager
from api_service.services.http import sync_client as http_requests
from api_service.utils.ssrf_guard import normalize_base_url

logger = LoggerManager.get_logger(__name__)

PLEX_OWNER_ID = "1"


def _get_json(url: str, headers: dict, **kwargs):
    """Return the decoded JSON body of a GET request.

    :param url: URL to request.
    :param headers: Request headers.
    :param kwargs: Extra options for the HTTP client.
    :return: The decoded body.
    :raises Exception: If the request fails or the body is not JSON.
    """
    response = http_requests.get(url, headers=headers, **kwargs)
    response.raise_for_status()
    return response.json()


def get_plex_owner_account_id() -> Optional[str]:
    """Return the plex.tv account id of the configured server's owner.

    plex.tv lists the servers a token can reach and says who owns each one, so
    this also works for a shared user's PLEX_TOKEN as long as plex.tv accepts
    it. plex.tv may reject a token issued only for the shared server, and the
    owner is then unknown.

    :return: The owner's plex.tv id, or None when it cannot be established.
        Boot then leaves ids untouched, and linking stores the plex.tv id
        unless the caller already holds the owner's server id, in which case
        the link routes answer 503 and keep the existing link.
    """
    env = load_env_vars()
    api_url = env.get("PLEX_API_URL")
    token = env.get("PLEX_TOKEN")
    if not api_url or not token:
        return None
    headers = {
        "X-Plex-Token": token,
        "X-Plex-Client-Identifier": env.get("PLEX_CLIENT_ID") or "SuggestArr",
        "Accept": "application/json",
    }
    try:
        identity = _get_json(f"{normalize_base_url(api_url)}/identity", headers, allow_private=True)
        machine_id = identity["MediaContainer"]["machineIdentifier"]
        resources = _get_json("https://plex.tv/api/v2/resources", headers)
        server = next((r for r in resources if machine_id and r.get("clientIdentifier") == machine_id), None)
        if server is None:
            logger.warning("PLEX_TOKEN's account does not list the configured Plex server; owner unknown")
            return None
        if server.get("owned") is True:
            owner_id = _get_json("https://plex.tv/api/v2/user", headers).get("id")
        else:
            owner_id = server.get("ownerId")
        return str(owner_id) if owner_id else None
    except Exception as exc:
        logger.warning("Could not identify the Plex server owner to reconcile account ids: %s", exc)
        return None


def canonical_plex_account_id(plex_account_id: str, owner_account_id: Optional[str]) -> str:
    """Return the id the configured Plex server uses for this account.

    Names are never compared: they can change or be reused, and a wrong match
    would attach one person's watch history to another. Every user except the
    owner already carries their plex.tv id on the server.

    :param plex_account_id: The plex.tv account id of the linked account.
    :param owner_account_id: The server owner's plex.tv id, or None if unknown.
    :return: The owner's local id for the owner, otherwise ``plex_account_id``
        unchanged.
    """
    account_id = str(plex_account_id)
    return PLEX_OWNER_ID if owner_account_id and account_id == owner_account_id else account_id


def reconcile_plex_profiles(db, get_owner_account_id: Callable[[], Optional[str]]) -> int:
    """Repair Plex profiles stored under a plex.tv id the server does not use.

    Reconciliation happens when a profile is linked, but profiles created
    before that existed are still stranded, and their owners have no way to
    tell: the UI simply reports that nothing is linked. This re-points them so
    they work without anyone re-linking.

    :param db: DatabaseManager-like object.
    :param get_owner_account_id: Callable returning the server owner's plex.tv
        id, or None. Called once, and only when there is a profile to check.
    :return: Number of profiles repaired.

    Renaming the identity rather than recreating it preserves any Trakt or
    Simkl links already attached to it.
    """
    profiles = db.get_media_profiles_by_provider("plex")
    if not profiles:
        return 0

    owner_account_id = get_owner_account_id()
    if not owner_account_id:
        return 0

    # user_media_profiles is unique only on (user_id, provider), so nothing in
    # the schema stops two SuggestArr accounts from being re-pointed at one
    # Plex user. That would merge two people's requests and watch history, so
    # a target another profile already holds is left for an admin to resolve.
    claimed = {
        str(profile.get("external_user_id") or ""): profile["user_id"]
        for profile in profiles
    }

    repaired = 0
    for profile in profiles:
        stored_id = str(profile.get("external_user_id") or "")
        resolved = canonical_plex_account_id(stored_id, owner_account_id)
        if resolved == stored_id:
            continue
        owner = claimed.get(resolved)
        if owner is not None and owner != profile["user_id"]:
            logger.warning(
                "Not re-pointing the Plex profile for user id=%s to server id %s: "
                "user id=%s is already linked to it",
                profile.get("user_id"), resolved, owner,
            )
            continue
        # A destination identity created by discovery may hold tracker links of
        # its own; moving the profile anyway would hide the ones still attached
        # to the old identity.
        if not db.move_media_user_identity("plex", stored_id, resolved, user_id=profile["user_id"]):
            logger.warning(
                "Not re-pointing the Plex profile for user id=%s from %s to %s: "
                "the destination identity contains linked data",
                profile.get("user_id"), stored_id, resolved,
            )
            continue
        claimed.pop(stored_id, None)
        claimed[resolved] = profile["user_id"]
        logger.info(
            "Re-pointed Plex profile for user id=%s from %s to the server id %s",
            profile.get("user_id"), stored_id, resolved,
        )
        repaired += 1
    return repaired
