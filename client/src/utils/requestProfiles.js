// Choosing a request profile (server, quality profile, root folder) while
// approving a suggestion. Shared by every place that can approve — the
// Requests page and the dashboard — so the rules live once.

import { deliveryCounts } from './deliveryTarget.js';
import { deliversViaSeer, deliversViaWatchlist } from './requestBackend.js';

const MEDIA_TYPES = ['movie', 'tv'];

// Jellyseerr numbers its first server 0, so "not chosen" must mean empty or
// missing — never merely falsy.
export function isChosen(value) {
  return value !== '' && value !== null && value !== undefined;
}

export function hasServers(servers) {
  return Boolean(servers) && ((servers.movie || []).length > 0 || (servers.tv || []).length > 0);
}

// Whether approving must ask first.  Only a server list that has LOADED and is
// empty lets approving stay a single click.  While it is still loading
// (null), or when a lookup failed, the dialog opens anyway: a silent approval
// would send the item with a profile nobody chose, and that cannot be taken
// back.
export function approvalNeedsDialog(servers) {
  if (!servers || servers.failed) return true;
  return hasServers(servers);
}

// Only rows delivered by Seer take a Seer profile. For rows going straight to Radarr/Sonarr
// there is nothing to choose (they use the job's or Connections' profile), so they are treated
// like a loaded, empty server list: no dialog, and no "could not be loaded" notice without Seer.
export function serversForItems(servers, items) {
  return deliveryCounts(items).seer ? servers : { movie: [], tv: [], failed: false };
}

// What the dialog says when there is nothing (yet) to choose from.
export function approvalProfileNotice(servers) {
  if (!servers) return 'Loading quality profiles…';
  if (servers.failed) return 'Quality profiles could not be loaded. Sending now uses the profile the job or Jellyseerr would pick.';
  return '';
}

// The choice that follows from picking a server: is4k and the language profile
// are read off it rather than asked for (same as the job dialog), and a server
// with a single root folder has nothing to ask about the folder either.
export function choiceForServer(server, serverId = server?.id) {
  const folders = server?.rootFolders || [];
  return {
    serverId: serverId ?? '',
    profileId: '',
    rootFolder: folders.length === 1 ? folders[0].path : '',
    is4k: server?.is4k === true,
    languageProfileId: server?.activeLanguageProfileId ?? '',
  };
}

// With exactly one server for a media type there is nothing to decide, so it is
// filled in and only the quality profile is left to choose.  Two or more, and
// the person picks — a guess there could send a film to the wrong Radarr.
export function defaultChoice(serverList) {
  return (serverList || []).length === 1 ? choiceForServer(serverList[0]) : {};
}

export function mediaTypesOf(items) {
  return [...new Set((items || []).map(item => item?.media_type).filter(Boolean))];
}

// Only the media types actually being approved, and only when Jellyseerr has a
// server for them.
export function profileTypes(mediaTypes, servers) {
  return MEDIA_TYPES.filter(type => (mediaTypes || []).includes(type) && ((servers || {})[type] || []).length > 0);
}

// Only complete triples are sent: serverId, profileId and rootFolder mean
// nothing apart, and the API refuses a partial one with 400. is4k and the
// language profile were read off the server when it was chosen.
export function buildProfilePayload(types, chosen) {
  const profile = {};
  for (const type of types || []) {
    const choice = (chosen || {})[type] || {};
    if (!isChosen(choice.serverId) || !isChosen(choice.profileId) || !choice.rootFolder) continue;
    profile[type] = {
      serverId: Number(choice.serverId),
      profileId: Number(choice.profileId),
      rootFolder: choice.rootFolder,
      is4k: choice.is4k === true,
    };
    if (isChosen(choice.languageProfileId)) profile[type].languageProfileId = Number(choice.languageProfileId);
  }
  return Object.keys(profile).length ? profile : null;
}

// Radarr and Sonarr servers as Jellyseerr reports them.  Each list is loaded
// on its own: one failing lookup must not hide the other.  `failed` tells a
// lookup that went wrong apart from a server that is simply not configured.
export async function loadSeerServers(http) {
  const [radarr, sonarr] = await Promise.allSettled([http.get('/api/seer/radarr-servers'), http.get('/api/seer/sonarr-servers')]);
  const servers = result => (result.status === 'fulfilled' ? result.value?.data?.servers || [] : []);
  return {
    movie: servers(radarr),
    tv: servers(sonarr),
    failed: radarr.status === 'rejected' || sonarr.status === 'rejected',
  };
}

// A job's per-type profile has two shapes: with serverId it names a Seer server; without it,
// direct Radarr/Sonarr delivery applies its profileId / rootFolder / tags. The shape the active
// backend does not use is passed through exactly as stored, so switching back finds it intact.
export function jobProfilePayload(profile, backend) {
  const p = profile || {};
  const forSeer = isChosen(p.serverId);
  const storedAsIs = forSeer || (isChosen(p.profileId) && p.rootFolder) ? { ...p } : {};
  // A backend with no quality profiles of its own (the Plex watchlist) applies neither shape,
  // so both are kept exactly as stored and are found intact after switching back.
  if (deliversViaWatchlist(backend)) return storedAsIs;
  if (forSeer !== deliversViaSeer(backend)) {
    return storedAsIs;
  }
  if (!isChosen(p.profileId) || !p.rootFolder) return {};
  if (!forSeer) {
    return { profileId: Number(p.profileId), rootFolder: p.rootFolder, ...(p.tags?.length ? { tags: p.tags.map(Number) } : {}) };
  }
  return {
    serverId: Number(p.serverId), profileId: Number(p.profileId), rootFolder: p.rootFolder, is4k: p.is4k === true,
    ...(isChosen(p.languageProfileId) ? { languageProfileId: Number(p.languageProfileId) } : {}),
  };
}

// A Radarr/Sonarr job profile with a quality profile but no root folder would be dropped on save,
// leaving the job on the default profile without a word: the dialog refuses to save it instead.
export function incompleteArrJobProfile(profile) {
  const p = profile || {};
  return !isChosen(p.serverId) && isChosen(p.profileId) && !p.rootFolder;
}

// Whether a job profile is a custom choice for the active backend (drives the summary and the open state).
export function hasJobProfile(profile, backend) {
  const p = profile || {};
  if (deliversViaWatchlist(backend)) return false;  // the watchlist has no profile to choose
  return deliversViaSeer(backend) ? isChosen(p.serverId) : !isChosen(p.serverId) && isChosen(p.profileId);
}
