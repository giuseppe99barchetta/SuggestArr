import axios from 'axios';

axios.defaults.withCredentials = true;

// Function to test the TMDB API key via the backend proxy (key never exposed client-side)
export const testTmdbApi = (apiKey) => {
    return axios.post('/api/tmdb/test', { api_key: apiKey });
};

// Function to test the OMDb API key (IMDB ratings integration)
export const testOmdbApi = (apiKey) => {
    return axios.post('/api/omdb/test', { api_key: apiKey });
};

export const testMdblistApi = (apiKey) => {
    return axios.post('/api/mdblist/test', { api_key: apiKey });
};

// Test a Radarr/Sonarr connection: { service } uses the saved credentials, or pass URL + key
export const testArrApi = (payload) => {
    return axios.post('/api/arr/test', payload);
};

// Quality profiles, root folders and tags of a Radarr/Sonarr instance (same payload as testArrApi)
export const getArrOptionsApi = (payload) => {
    return axios.post('/api/arr/options', payload);
};

// Options of a saved Radarr/Sonarr instance, for job owners (no credential overrides)
export const getSavedArrOptionsApi = (service) => {
    return axios.get('/api/arr/options', { params: { service } });
};

// Function to test Jellyfin configuration
export const testJellyfinApi = (url, token) => {
    return axios.post('/api/jellyfin/test', { JELLYFIN_API_URL: url, JELLYFIN_TOKEN: token });
};

// Function to test the Seer configuration and fetch users
export const testSeerApi = (payload = null) => {
    if (payload) {
        return axios.post('/api/seer/get_users', payload);
    }
    return axios.get('/api/seer/get_users');
};

// Function to authenticate a user in Seer
export const authenticateUser = (url, token, userName, password) => {
    return axios.post('/api/seer/login', {
        SEER_API_URL: url,
        SEER_TOKEN: token,
        SEER_USER_NAME: userName,
        SEER_PASSWORD: password
    });
};

// Function to fetch Jellyfin libraries
export function fetchJellyfinLibraries(payload) {
    return axios.post('/api/jellyfin/libraries', payload);
}

// Function to fetch Jellyfin Users
export function fetchJellyfinUsers(payload) {
    return axios.post('/api/jellyfin/users', payload);
}

// Function to fetch Plex libraries
export function fetchPlexLibraries(payload) {
    return axios.post('/api/plex/libraries', payload);
}

// Function to fetch Plex Users
export function fetchPlexUsers(payload) {
    return axios.post('/api/plex/users', payload);
}

// Function to fetch Radarr servers from Seer for anime profile configuration
export const fetchRadarrServers = (payload = null) => {
    if (payload) {
        return axios.post('/api/seer/radarr-servers', payload);
    }
    return axios.get('/api/seer/radarr-servers');
};

// Function to fetch Sonarr servers from Seer for anime profile configuration
export const fetchSonarrServers = (payload = null) => {
    if (payload) {
        return axios.post('/api/seer/sonarr-servers', payload);
    }
    return axios.get('/api/seer/sonarr-servers');
};

// AI Search: semantic content search powered by LLM + TMDB
export const aiSearchPeople = () => axios.get('/api/ai-search/people');

// `people` are SuggestArr account ids the search is for; empty keeps the single-user search.
export const aiSearch = (query, mediaType = 'movie', userIds = [], maxResults = 12, useHistory = true, excludeWatched = true, excludeSeen = false, originalLanguage = 'auto', people = []) => {
    return axios.post('/api/ai-search/query', {
        ...(people.length ? { people } : {}),
        query,
        media_type: mediaType,
        user_ids: userIds,
        max_results: maxResults,
        use_history: useHistory,
        exclude_watched: excludeWatched,
        exclude_seen: excludeSeen,
        original_language: originalLanguage,
    });
};

// AI Search: clear already-recommended history
export const aiSearchSeenClear = (mediaType = null) => {
    return axios.delete('/api/ai-search/seen', {
        data: mediaType ? { media_type: mediaType } : {},
    });
};

// AI Search: recent searches, kept per account on the server
export const aiSearchHistory = () => axios.get('/api/ai-search/history');
export const aiSearchHistoryImport = (queries) => axios.post('/api/ai-search/history', { queries });
export const aiSearchHistoryClear = () => axios.delete('/api/ai-search/history');

// AI Search: fetch requests made via AI Search
export const getAiSearchRequests = (page = 1, perPage = 12, sortBy = 'date-desc') => {
    return axios.get('/api/automation/requests/ai-search', {
        params: { page, per_page: perPage, sort_by: sortBy },
    });
};

// AI Search: request a specific TMDB item via Seer
export const aiSearchRequest = (tmdbId, mediaType, rationale = '', metadata = {}, searchQuery = '') => {
    return axios.post('/api/ai-search/request', {
        tmdb_id: tmdbId,
        media_type: mediaType,
        rationale,
        metadata,
        search_query: searchQuery,
    });
};

// AI Search: like/dislike feedback
export const aiSearchFeedbackList = () => {
    return axios.get('/api/ai-search/feedback');
};

export const aiSearchFeedbackSet = (tmdbId, mediaType, feedback, title = null, year = null, reasonType = null) => {
    return axios.post('/api/ai-search/feedback', {
        tmdb_id: tmdbId,
        media_type: mediaType,
        feedback,
        title,
        year,
        reason_type: reasonType,
    });
};

export const aiSearchFeedbackDelete = (tmdbId, mediaType) => {
    return axios.delete('/api/ai-search/feedback', {
        data: { tmdb_id: tmdbId, media_type: mediaType },
    });
};

// AI Search: check whether LLM is configured and AI search is available
export const aiSearchStatus = () => {
    return axios.get('/api/ai-search/status');
};

export const aiSearchInspiration = () => axios.get('/api/ai-search/inspiration');

export const aiSearchLanguages = () => axios.get('/api/tmdb/languages', { timeout: 10000 });

// Trakt OAuth device flow (admin, media-user scoped). App credentials are admin
// settings; account tokens are stored per media-server user (provider + id).
export const listTraktMediaUsers = () => axios.get('/api/trakt/media-users');

export const startMediaUserTraktDeviceCode = (provider, externalUserId, credentials = {}) =>
    axios.post(`/api/trakt/media-users/${provider}/${encodeURIComponent(externalUserId)}/device/code`, credentials);

export const pollMediaUserTraktDeviceToken = (provider, externalUserId, deviceCode, credentials = {}) =>
    axios.post(`/api/trakt/media-users/${provider}/${encodeURIComponent(externalUserId)}/device/token`, { ...credentials, device_code: deviceCode });

export const unlinkMediaUserTrakt = (provider, externalUserId) =>
    axios.delete(`/api/trakt/media-users/${provider}/${encodeURIComponent(externalUserId)}`);

export const previewMediaUserTraktRecent = (provider, externalUserId, limit = 10) =>
    axios.get(`/api/trakt/media-users/${provider}/${encodeURIComponent(externalUserId)}/recent`, { params: { limit } });

export const updateTraktSource = (provider, externalUserId, payload) =>
    axios.put(`/api/trakt/sources/${provider}/${encodeURIComponent(externalUserId)}`, payload);

export const getMyTraktStatus = () => axios.get('/api/trakt/me');

export const listTraktJobUsers = async (role) => {
    const response = role === 'user' ? await getMyTraktStatus() : await listTraktMediaUsers();
    return response.data?.media_users || (response.data?.media_user ? [response.data.media_user] : []);
};

export const startMyTraktDeviceCode = () => axios.post('/api/trakt/me/device/code');

export const pollMyTraktDeviceToken = (deviceCode) =>
    axios.post('/api/trakt/me/device/token', { device_code: deviceCode });

export const unlinkMyTrakt = () => axios.delete('/api/trakt/me');

export const previewMyTraktRecent = (limit = 10) =>
    axios.get('/api/trakt/me/recent', { params: { limit } });

// Persistent watch-history seeds imported from CSV or added manually.
// `user` lets an admin act on another media profile; omit it for your own.
const asMediaUser = (user) => (user ? { params: { user } } : {});
export const listMyWatchedMedia = (user) => axios.get('/api/watched-history/me', asMediaUser(user));
export const syncMyWatchedMedia = (user) => axios.post('/api/watched-history/me/sync', null, asMediaUser(user));
export const importMyWatchedMedia = (file, user) => {
    const data = new FormData();
    data.append('file', file);
    return axios.post('/api/watched-history/me/import', data, asMediaUser(user));
};
export const searchMyWatchedMedia = (query, mediaType = 'both') =>
    axios.get('/api/watched-history/me/search', { params: { query, media_type: mediaType } });
export const addMyWatchedMedia = (item, user) => axios.post('/api/watched-history/me', item, asMediaUser(user));
export const updateMyWatchedMedia = (itemId, changes, user) => axios.patch(`/api/watched-history/me/${itemId}`, changes, asMediaUser(user));
export const deleteMyWatchedMedia = (itemId, user) => axios.delete(`/api/watched-history/me/${itemId}`, asMediaUser(user));


// Simkl AUTH V2 device flow (admin, media-user scoped). No credentials are sent
// from the browser: the server reads the client ID from config and holds the
// private device code against the requesting identity, so the poll body is
// empty and a caller cannot complete a code it did not request.
export const listSimklMediaUsers = () => axios.get('/api/simkl/media-users');

export const startMediaUserSimklPinCode = (provider, externalUserId) =>
    axios.post(`/api/simkl/media-users/${provider}/${encodeURIComponent(externalUserId)}/pin/code`);

export const pollMediaUserSimklPinToken = (provider, externalUserId) =>
    axios.post(`/api/simkl/media-users/${provider}/${encodeURIComponent(externalUserId)}/pin/token`);

export const cancelMediaUserSimklPin = (provider, externalUserId) =>
    axios.delete(`/api/simkl/media-users/${provider}/${encodeURIComponent(externalUserId)}/pin`);

export const unlinkMediaUserSimkl = (provider, externalUserId) =>
    axios.delete(`/api/simkl/media-users/${provider}/${encodeURIComponent(externalUserId)}`);

export const previewMediaUserSimklRecent = (provider, externalUserId, limit = 10) =>
    axios.get(`/api/simkl/media-users/${provider}/${encodeURIComponent(externalUserId)}/recent`, { params: { limit } });

export const updateSimklSource = (provider, externalUserId, payload) =>
    axios.put(`/api/simkl/sources/${provider}/${encodeURIComponent(externalUserId)}`, payload);

export const getMySimklStatus = () => axios.get('/api/simkl/me');

export const listSimklJobUsers = async (role) => {
    const response = role === 'user' ? await getMySimklStatus() : await listSimklMediaUsers();
    return response.data?.media_users || (response.data?.media_user ? [response.data.media_user] : []);
};

export const startMySimklPinCode = () => axios.post('/api/simkl/me/pin/code');

export const pollMySimklPinToken = () => axios.post('/api/simkl/me/pin/token');

export const cancelMySimklPin = () => axios.delete('/api/simkl/me/pin');

export const unlinkMySimkl = () => axios.delete('/api/simkl/me');

export const previewMySimklRecent = (limit = 10) =>
    axios.get('/api/simkl/me/recent', { params: { limit } });


// Cleanup automation
export const getCleanupSettings = () => axios.get('/api/cleanup/settings');
export const setCleanupSettings = (payload) => axios.post('/api/cleanup/settings', payload);
export const runCleanupNow = (dryRun = null, confirmLarge = false) => axios.post('/api/cleanup/run', {
  ...(dryRun === null ? {} : { dry_run: dryRun }),
  ...(confirmLarge ? { confirm_large: true } : {}),
});
export const getCleanupLog = (limit = 100) => axios.get('/api/cleanup/log', { params: { limit } });

// Config export: download a configuration snapshot (admin only)
export const exportConfig = (includeSecrets = false) => {
    return axios.get('/api/config/export', {
        responseType: 'json',
        params: { include_secrets: includeSecrets ? 'true' : 'false' },
    });
};

// Config import: restore a configuration snapshot (admin only)
export const importConfig = (snapshot) => {
    return axios.post('/api/config/import', snapshot);
};

// User management (admin only)
export const getUsers = () => axios.get('/api/users');
export const createUserAdmin = (data) => axios.post('/api/users', data);
export const updateUser = (id, data) => axios.patch(`/api/users/${id}`, data);
export const updateUserPermissions = (id, data) =>
    axios.post(`/api/users/${id}/permissions`, data, { withCredentials: true });
export const deleteUser = (id) => axios.delete(`/api/users/${id}`);
export const adminLinkProvider = (id, provider, data) =>
    axios.post(`/api/users/${id}/link/${provider}`, data);

// Media profile linking (any authenticated user)
export const getMyLinks = () => axios.get('/api/users/me/links');
export const getMediaServerUsers = (provider) => axios.get(`/api/users/me/link/${provider}/users`);
export const unlinkProvider = (provider) => axios.delete(`/api/users/me/link/${provider}`);
export const plexOAuthStart = () => axios.get('/api/users/me/link/plex/oauth-start');
export const plexOAuthPoll = (pinId) => axios.post('/api/users/me/link/plex/oauth-poll', { pin_id: pinId });

// Credential-based self-linking for media integrations
export const linkJellyfinIntegration = (data) => axios.post('/api/integrations/jellyfin/link', data);
export const linkEmbyIntegration = (data) => axios.post('/api/integrations/emby/link', data);
export const linkPlexIntegration = (data) => axios.post('/api/integrations/plex/link', data);

// Own profile update (any authenticated user)
export const updateMyProfile = (data) => axios.patch('/api/auth/me', data);
// Own AI provider (administrators and accounts allowed to manage AI)
export const getMyAiProvider = () => axios.get('/api/config/openai/user');
export const saveMyAiProvider = (data) => axios.post('/api/config/openai/user', data);
export const deleteMyAiProvider = () => axios.delete('/api/config/openai/user');
export const getApiKeys = () => axios.get('/api/auth/api-keys');
export const createApiKey = (data) => axios.post('/api/auth/api-keys', data);
export const revokeApiKey = (id) => axios.delete(`/api/auth/api-keys/${id}`);

// Outbound webhooks (admin only)
export const getWebhooks = () => axios.get('/api/v1/webhooks');
export const createWebhook = (data) => axios.post('/api/v1/webhooks', data);
// Personal notification destination and availability preference for the signed-in user
export const getMyNotifications = () => axios.get('/api/users/me/notifications');
export const saveMyNotifications = (data) => axios.put('/api/users/me/notifications', data);
export const deleteMyNotifications = () => axios.delete('/api/users/me/notifications');
export const testMyNotifications = () => axios.post('/api/users/me/notifications/test');
export const getMyRatingPrompts = () => axios.get('/api/users/me/rating-prompts');
export const saveMyRatingPrompts = (data) => axios.put('/api/users/me/rating-prompts', data);
export const testMyRatingPrompts = () => axios.post('/api/users/me/rating-prompts/test');
export const deleteWebhook = (id) => axios.delete(`/api/v1/webhooks/${id}`);
export const getWebhookSettings = () => axios.get('/api/v1/webhooks/settings');
export const updateWebhookSettings = (allowed_hosts) => axios.put('/api/v1/webhooks/settings', { allowed_hosts });
export const getWebhookDeliveries = () => axios.get('/api/v1/webhooks/deliveries');
export const retryWebhookDelivery = (id) => axios.post(`/api/v1/webhooks/deliveries/${id}/retry`);

// Seerr pending-request expiry (admin only)
export const runRequestExpiry = (dry_run) => axios.post('/api/automation/requests/expiry/run', { dry_run });
export const getRequestExpiryLog = (limit = 100) => axios.get('/api/automation/requests/expiry/log', { params: { limit } });
export const runRequestReplacements = () => axios.post('/api/automation/requests/replacements/run');
export const getRequestReplacementLog = () => axios.get('/api/automation/requests/replacements/log');
export const runSeasonFollowup = () => axios.post('/api/automation/season-followup/run');

// Floppy: a per-user app token (verified server-side, never returned by the API).
export const listFloppyMediaUsers = () => axios.get('/api/floppy/media-users');

export const getMyFloppyStatus = () => axios.get('/api/floppy/me');

export const saveMediaUserFloppyToken = (provider, externalUserId, token) =>
    axios.put(`/api/floppy/media-users/${provider}/${encodeURIComponent(externalUserId)}`, { token });

export const saveMyFloppyToken = (token) => axios.put('/api/floppy/me', { token });

export const unlinkMediaUserFloppy = (provider, externalUserId) =>
    axios.delete(`/api/floppy/media-users/${provider}/${encodeURIComponent(externalUserId)}`);

export const unlinkMyFloppy = () => axios.delete('/api/floppy/me');

export const aarDiscover = (payload, signal) => axios.post('/api/ai-search/aar', payload, { signal, timeout: 90000 });
