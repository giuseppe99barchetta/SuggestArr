# SuggestArr Feature Guide

Detailed behaviour of SuggestArr features. For setup, see the [Installation Guide](INSTALLATION.md).

- [Request approval workflow](#request-approval-workflow)
- [Using a specific Seer user for requests](#using-a-specific-seer-user-for-requests)
- [Public list import](#public-list-import)
- [Trakt watch history](#trakt-watch-history-integration)
- [Job pause and cleanup automation](#job-pause-and-cleanup-automation)
- [AI-powered recommendations](#ai-powered-recommendations)
- [AI Search](#ai-search)

## Request approval workflow

New jobs follow the global **Approve requests before sending them to Seer** setting,
disabled by default under **Approvals → Approval flow**. Each job can inherit that setting or override
it to always approve or always send automatically. Held results appear on the
Requests page, where the job owner or an administrator can send them to Seer,
reject them, or blacklist them globally. **Approve all** and **Reject all** act on
every suggestion waiting for approval that matches the current filters (up to 1000
at a time), not only the cards loaded on screen.

When request visibility is **own** or **own all**, each media user gets their own
suggestion of a title: one person rejecting it, or leaving it waiting, no longer
hides it from the others. The title is still requested only once: the first approval
sends it and closes the other users' open suggestions as **Already requested**.
A blacklist stays global; when an administrator blacklists a title, the other users'
open suggestions of it are rejected too. With visibility **all** a title keeps a single
suggestion, as before. Upgrading migrates the queue table in place (one suggestion per
title and media user); downgrading afterwards is not supported.

The global Request Workflow settings can also pause a job while its SuggestArr
suggestions await review and automatically reject suggestions left pending for a
configured number of days. The pause behavior can be overridden per job.

Request and approval cards also display regional flatrate streaming provider logos
from TMDb (using `FILTER_REGION_PROVIDER`, falling back to your display language's
country code). Providers that match your global `FILTER_STREAMING_SERVICES` setting
are highlighted with an **On yours** badge so you can spot titles you can already
stream before approving.

## Using a Specific Seer User for Requests
If you'd like to use a specific Seer user to make media requests, follow these steps:

1. In the web interface, enable the user selection option by checking the corresponding box.
2. Select the desired user from the dropdown list.
3. Enter the password for the selected user.
4. The system will now use this user to make media requests, rather than using the admin or default profile.

Password-based selection supports local Seer users. For Jellyfin/Emby recommendation jobs,
**Mapped Seer user (fallback to technical)** matches the user whose watch history is being
processed to Seerr's `jellyfinUserId`, then submits with the configured API key and that
user's Seerr ID. This also supports Jellyfin-authenticated Seerr accounts without a local
password. If no match can be resolved, the configured technical Seer identity is used.

## Public List Import

Create an **Import list** job in Jobs to request missing titles from one public
MDBList or Trakt list. In **Connections**, configure an MDBList API key (from
[MDBList Preferences](https://mdblist.com/preferences/)) or the shared Trakt
Client ID. Public Trakt lists do not require a linked personal Trakt account.

Use **Test connection** on the MDBList card to validate the API key without a list.
Connections automatically rechecks saved MDBList credentials when reopened, including
after restarting the browser. Editing the key clears its previous connection status.

For a single import, choose **Import list once** on the Jobs page. It processes the
entire public list in the background without creating a job or schedule, using
your chosen media types, quality filters, delivery mode and Seer identity. Existing
library titles, requests and queued items are skipped. Progress stays visible in
Jobs after navigating away or closing the browser; it counts titles checked and
new requests queued, not completed downloads. Only one import runs per user at a
time. Use **Resume import** after a provider error or server interruption. Only
your latest one-time import is retained; creating a new one replaces that progress.
After a server restart, resume becomes available when the previous worker lease
expires (up to 10 minutes).

**Preview list** is available before saving a job or starting a one-time import.
It checks up to 100 list entries at a time without creating requests; use
**Load more titles** to inspect the next page. The import rechecks availability
before enqueueing, so titles acquired since the preview are still excluded.
Like a job's **Preview**, it shows titles and descriptions in your display
language (profile **Title language**, else `TMDB_LANGUAGE`); requests are still
sent in the default language.

Use `https://mdblist.com/lists/username/list-name` or
`https://trakt.tv/users/username/lists/list-name`, or a public Trakt Smart List
such as `https://app.trakt.tv/lists/smart/view/list-name-1a2b3c4d5e6f7a8b`, then
**Verify list**. Private
lists, watchlists, seasons, episodes, people and entries without a valid TMDb ID
are not supported. Select movies, shows or both, quality filters, schedule,
delivery mode and request profiles. **Mapped Seer user** credits the job owner,
with the existing fallback to the configured technical user.

The first run includes existing list entries. Each run follows list order and
creates up to **20 new requests by default**, skipping titles already requested,
queued, blocked by feedback or present in the library. Manual approval and rolling
job limits still apply. Lists are read in pages of 100, scanning at most 1,000
entries per run. A persistent cursor resumes the next run and returns to the
beginning at the end, so later cycles reconsider changed lists. Changing source,
media type or filters restarts the scan. List order changes may defer an entry
until the next cycle; queue duplicate guards prevent duplicate requests. Smart
Lists re-rank as Trakt updates them: an entry that moves behind the cursor during
a scan is missed by a one-time import, and a scheduled job only reconsiders it if
it is still on the list in a later cycle.

Preview uses the current cursor without advancing it or creating requests.
Provider failures preserve requests already queued; subsequent runs resume safely.
Removing an entry from a list never removes a Seer request or library content.
If rejected-request replacement is enabled, alternatives come from the same list
with the current filters and original request's media type.

## Trakt Watch History Integration

SuggestArr can enrich recommendations with each user's own Trakt watch history. Trakt is optional: media-server history still works without it.

### What Trakt adds

- Recent Trakt watches can be used as recommendation seeds.
- Titles rated on Trakt (in the Trakt app, the site, or synced in from streaming services) steer recommendations as liked or disliked seeds; a rating set in SuggestArr wins. Toggle it per job with **Use Trakt ratings**.
- Fully watched Trakt items can be added to the skip-watched set.
- Each SuggestArr user links their own Trakt account from their profile.
- Admins configure only the shared Trakt app credentials.
- A collapsible **Recent Trakt Preview** panel shows the latest items fetched from Trakt when opened.

### How to enable

1. Create a Trakt app at <https://developer.trakt.tv/apps/new> (sign in with GitHub): set any **App name**, enter `urn:ietf:wg:oauth:2.0:oob` in **Redirect URIs**, leave **Allowed origins** empty, then click **Create app**.
2. In SuggestArr, go to **Connections -> Trakt**.
3. Enter the Trakt **Client ID**, then save. New Trakt apps no longer receive a Client Secret; existing apps may keep their secret configured.
4. Each user goes to **Profile -> Trakt Account** and clicks **Link Trakt**.
5. Enter the Trakt device code shown by SuggestArr at the Trakt activation URL.
6. Open **Recent Trakt Preview** to verify the latest Trakt history is being read.

For admins, the same profile panel is available under **Users**. Trakt links are tied to the user's linked Plex, Jellyfin, or Emby media profile, so users should link their media-server account first.

SuggestArr uses Trakt's device-code flow and sends `urn:ietf:wg:oauth:2.0:oob` as the redirect URI when refreshing tokens. Trakt shows an **Insecure redirect URIs** warning for it, but the form accepts it; no HTTPS callback is needed.

## Job Pause and Cleanup Automation

SuggestArr includes safety tools for running automation without flooding Seer or keeping unwanted media forever.

### Schedule timezone

Preset and cron schedules use the timezone selected in **System → General → Timezone** (default `UTC`). Changing it recalculates upcoming runs for all users.

### Pause jobs while Seer has pending requests

Each job has a **Pause while Seer requests are pending** option in its schedule settings.

When enabled, SuggestArr checks Seer before running that job. If Seer has requests still awaiting approval or denial, the job is skipped and logged as paused/skipped. This applies to scheduled runs, single job runs (**Run now**) and force-run-all. When **Run now** hits a pause (this one, SuggestArr approvals waiting, or unwatched suggestions) it says why and offers **Run anyway**, which skips the pauses for that run only. A job never runs twice at once: starting it while it is running is refused (HTTP 409 from the API).

Recommendation and Trakt Recommendation jobs can also enable **Pause if suggestions remain unwatched**. Movie and TV activity is tracked separately per linked media user. Watching a requested movie or one episode of a requested show starts a fresh cycle; only scheduled runs are paused.

Use this when Seer approvals are part of your workflow and you want new automation runs to wait until the previous batch has been reviewed.

With Radarr & Sonarr delivery (no Seer), the same option pauses the job while Radarr or Sonarr still has downloads in its queue.

### Auto-decline pending Seerr requests

Under **Approvals -> Seerr pending requests**, set **Auto-decline after (days)** to expire requests still waiting for approval in Seerr. `0` disables the feature; preview-only mode is enabled by default. Runs happen daily at 04:30 in the configured timezone, or manually from the same page, which also shows the audit log.

Only new requests delivered by SuggestArr after upgrading can be tracked, including deliveries made while expiry is disabled. Existing requests are excluded. Age starts at creation in Seerr. Approved requests and media files are untouched; SuggestArr keeps its history and duplicate guards. The Seerr API key needs `MANAGE_REQUESTS` or `ADMIN` permissions for real declines.

### Next-season follow-up

Under **Approvals -> Next-season follow-up**, turn on **Request the next season automatically** to request season N+1 of a show when people on your media server get close to the end of season N. Off by default.

Every 6 hours the job reads the episode history of **all accounts** on the selected Plex, Jellyfin or Emby server and tracks, per show, the furthest episode watched. It requests the next season when that episode is within **Episodes before the end** of the finale (default 2; `0` waits for the finale) and the show was watched within **Ignore shows not watched for** days (default 180). If the next season is not announced yet, the show stays tracked and the season is requested on the first run after TMDb lists it. **Only shows SuggestArr requested** limits it to shows SuggestArr itself requested. **Run now** starts a run from the same page.

To keep a show out, tag the series in Sonarr (for example `no-prefetch`) and enter that tag in **Skip series with this Sonarr tag**. Before requesting a season, the job checks the series in Sonarr and skips it while it carries the tag; remove the tag and the show is followed again on the next run. The tag is matched like Sonarr labels (`No_Prefetch` matches `no-prefetch`). It works with either request backend but needs Sonarr set up in **Connections**: if Sonarr is missing or the tag has no letter or digit, the run requests nothing and reports it. If Sonarr cannot be reached, nothing is requested in that run and it is retried on the next one. A series Sonarr does not have is followed as usual; if Sonarr has a tagged series that cannot be matched to the show by TMDb or TVDb id, the show is counted as an error and retried on the next run instead of being requested.

Limits:

- Only media-server history counts; Trakt and Simkl history is not used.
- Requests go out as the configured Seer user (bypassing Seer's per-user approval) or straight to Sonarr, so enable it deliberately.
- Delivery is at-least-once: after a crash a season can be requested twice. The duplicate is harmless, since Seer and Sonarr treat it as already requested.
- On very large servers only the latest 50,000 plays per account in the window are read; older plays may be missed.
- On Jellyfin and Emby only the first 50 accounts are read; plays from further accounts are not counted.
- History imported into an account after its server was first scanned is not read back if it is older than the last scan; new plays always count.
- A show the media server cannot match to TMDb is skipped. Once its metadata is fixed, it is tracked from its next play.
- Seer requests follow **SEER_REQUEST_DELAY**; when the follow-up and the request queue send at the same moment, one request can go out early.
- Movies and collections are not covered.

### Cleanup Automation

Cleanup Automation is available under **Cleanup**.

It looks at requests created by SuggestArr, waits for the configured grace period, checks whether the item is favorited in Plex, Jellyfin, or Emby, and then:

- keeps favorited items (with Plex, only the rating of the account behind the Plex token counts; with Jellyfin/Emby, the favorites of the selected users)
- keeps items watched by the person who requested them within the grace period
- skips items no longer present in the media library
- logs what would be deleted in dry-run mode
- asks Seer to delete matching media files when real mode is enabled, or, with Radarr & Sonarr delivery, deletes them straight in Radarr/Sonarr, only for titles tagged `suggestarr`

A run that would delete more than 20 titles, or at least 5 titles and more than 30% of the candidates, deletes nothing and shows **Run anyway** on the Cleanup page (the scheduled run just stops and logs it). The confirmation only covers the run that was blocked: if more titles would be deleted by the time you confirm, it asks again. A dry-run is never blocked and reports `breaker=would_block` when a real run would be.

Cleanup is off by default and starts safely in dry-run mode. Always run dry-run first and review the audit log before enabling real deletions.

## AI-Powered Recommendations

SuggestArr includes an optional AI recommendation engine that analyzes your watch history and suggests titles that match your taste, with a short explanation for each pick.

Recent watches are treated as neutral viewing context, not automatic proof that a user liked them. When TMDb metadata is available, the AI also receives each item's media type and genres.

For AI recommendation jobs, the similar titles setting is a maximum per unique watched title, using up to 20 history titles. The model is asked for candidates for each title; duplicates, invalid source assignments, and subsequent eligibility checks can reduce the final count. Large budgets require longer model responses and may exceed a provider's output or context limits.

The engine works with **any OpenAI-compatible API**, so you can use a cloud provider or a local model running on your own machine.

### How to enable

1. Open the web interface and go to **AI provider**.
2. Fill in the **AI provider** fields (click the **ⓘ** button next to the section title for an in-app guide).
3. Check **Use AI suggestion algorithm**.
4. Save. The AI engine will be used automatically on the next automation run.

> If the LLM is not configured, SuggestArr falls back to the standard TMDb-based recommendation algorithm. If a configured provider times out, is unreachable or returns no results, that user and media type get no AI suggestions in that run.

### Supported providers

| Provider | API Key | Base URL | Example model |
|---|---|---|---|
| **OpenAI** | Required (`sk-proj-...`) | *(leave blank)* | `gpt-4o-mini` |
| **Ollama** (local) | Not required | `http://localhost:11434/v1` | `mistral`, `llama3` |
| **OpenRouter** | Required (`sk-or-v1-...`) | `https://openrouter.ai/api/v1` | `meta-llama/llama-3-8b-instruct` |
| **OrcaRouter** | Required (`sk-orca-...`) | `https://api.orcarouter.ai/v1` | `openai/gpt-5.5` |
| **LiteLLM Proxy** | Depends on config | `http://<your-proxy>:4000` | Depends on config |

**Note for Ollama users:** make sure Ollama is running and the model is pulled (`ollama pull mistral`) before saving. The API Key field can be left blank — SuggestArr will use a placeholder automatically.

### Generation settings

The **Temperature** field defaults to `legacy`, preserving the existing values: `0.7` for scheduled recommendations and `0.8` for AI Search. Clear the field and save to omit `temperature` from LLM requests, which is useful for models that reject it; enter a value from `0` to `2` to override both flows.

**Reasoning effort** is optional (`low`, `medium`, or `high`). By default it is sent only to direct OpenAI GPT-5 and o-series models, since other OpenAI-compatible endpoints may not support it. If your provider does (for example a self-hosted reasoning model behind an OpenAI-compatible gateway), turn on **Send to any provider** and SuggestArr sends it with every request to the shared provider. A provider that does not support the parameter may reject every request, so use **Test connection** after changing it: the test sends the temperature and reasoning effort the way a recommendation job does.

**Recommendation job timeout** (default `120` seconds, from `30` to `600`) is the HTTP timeout of each AI request a recommendation job makes, whether the job runs on schedule, with **Run now** or as a dry run: a request fails when the provider stays silent that long. Raise it for slow local models. It is not a limit on the total time: a failed request is retried, and an answer that keeps arriving does not time out, so a job can wait longer overall. If a request still times out, or the provider is unreachable, after those retries, the job still finishes: that user and media type get no AI suggestions in that run, and the error is written to the log. AI Search and **Test connection** keep 120 seconds, because they run while the page waits for the answer.

### Taste context

Recommendation jobs with **Use AI recommendations** checked show a **Taste context** field. Describe in your own words what the job should look for: filmmakers you love, tone, moods, things to avoid. The model weighs it heavily alongside the watch history and follows it where the two disagree.

- It holds up to **2,000 characters**; longer text is rejected when the job is saved.
- It only applies in AI mode. Standard (TMDb) jobs ignore it, and a job that falls back to TMDb because the LLM is unavailable does too.
- It is preference data, not instructions: it cannot change the output format, and the job's filters (genres, ratings, years, streaming exclusions and so on) still decide what gets requested.

### Rotate watch history

AI recommendation jobs send the model at most 20 watched titles per media type. Without rotation these are always the highest-rated ones, so a long history stays mostly unseen and consecutive runs suggest the same things. With **Rotate watch history** (under **Taste context**, on by default for new AI jobs) each run draws its titles at random from the whole history, weighted towards what you rated highest:

- A 10/10 is drawn 16 times as often as a 7/10 (weights 10: 16, 9: 9, 8: 4, 7: 1); an unrated watch counts like an 8/10. Titles rated 6 or lower are used only when there are not enough liked ones.
- It draws **Watched items to analyse** titles (at most 20 per media type, all that reach the prompt) and keeps them strongest first.
- With **Use Trakt ratings**, it draws from every Trakt rating, not only the newest ones.
- Titles you watched are still excluded from suggestions, whichever were drawn. Standard (TMDb) jobs and jobs saved before this option keep using the top titles until you turn it on.

### Docker Compose with Ollama

See the Ollama example in the [Installation Guide](INSTALLATION.md#ai-recommendations-and-ai-search).

## AI Search

SuggestArr includes an **AI Search** tab in the dashboard that lets you find movies and TV shows using plain text, no browsing required.

### How it works

Type a natural-language description of what you feel like watching. The LLM interprets your query (genres, era, language, rating threshold, mood…) and translates it into structured TMDB filters. Results are ranked and enriched with an AI-generated rationale explaining why each title was picked for you.

**Examples of queries you can use:**
- *"A psychological thriller from the 90s with a twist ending"*
- *"Feel-good anime with strong friendships"*
- *"80s sci-fi movies with practical effects"*
- *"A dark comedy series like Breaking Bad"*

### Key capabilities

- **Original language**: open **Search options** to choose **From prompt** (the default), **Any language**, or a specific language. A specific language overrides the prompt's language filter; **Any language** removes it. The selected language stays visible beside **Search options** when collapsed. The selection is remembered per account in the current browser and applies to movies and TV shows. AI Search no longer applies the legacy global `FILTER_LANGUAGE` setting. This filters the title's original language; displayed titles/descriptions use the profile's **Title language**, and dubbed audio is managed by your download setup.
- **Already-handled titles** — so fewer answers are thrown away afterwards, each search tells the AI up to 150 titles to skip: ones you dismissed or marked seen, watched beyond the recent history it already receives, requested by SuggestArr, in your library, and (with **Exclude seen** on) shown in earlier searches. This sends those titles to your configured LLM provider. Titles are only listed when their name is known to SuggestArr; everything is still filtered after the answer as before.
- **Search for several people** — when other accounts exist, a **Searching for** row lets you pick yourself and up to three other people (at least one stays selected). Type `@` in the search box to mention someone: the list suggests names, and choosing one inserts `@Name` and selects that person. Each person is treated separately: the AI is given each one's recent watches and own ratings, and with two or more people it looks for titles *all* of them would enjoy and avoids anything one of them watched and disliked, naming in each reason who it suits. Titles any of them watched, dismissed or marked as seen are hidden. Words like "me" in your search refer to you. Searching for one friend only uses that friend's history and ratings.
  - Who appears: active accounts with a **verified** link to the configured Plex/Jellyfin/Emby server. Each person can switch **Allow others to include me in AI Search** off in their Profile (on by default); opted-out people never appear and cannot be selected through the API either (`people` in `POST /api/ai-search/query` takes account ids and is checked on the server).
  - Privacy: the selected people's account names and the titles they watched or rated are sent to your configured LLM provider and can be reflected in the reasons shown to you. Ratings are still saved only for the person who rates.
  - Limits: watched titles are known from each person's most recent server history plus their stored watch history in Profile; a title watched earlier than that and not stored there cannot be filtered out (as with a single-user search). The legacy global likes are not used in a multi-person search.
- **Search starters** — choose a mood or a title from your linked Plex/Jellyfin/Emby viewing history to prepare an editable query. Titles added to your watch history in Profile are also included. Missing posters use a placeholder, and an unavailable history service never blocks searching.
- **Recent searches** — revisit up to five successful searches, saved per SuggestArr account in the current browser. Starters and recent searches fill the input; press **Search** when ready. These sections give way to results, with **Explore search ideas** to bring them back.
- **Natural language queries** — describe mood, genre, decade, language, or specific themes
- **Viewing-history personalisation** — the AI tailors results based on what you (or your users) have already watched
- **Exclude already-watched titles** — hide content you've already seen
- **One-click requesting** — send results directly to Seer without leaving the page
- **Query interpretation badge** — see how the AI parsed your query (genres, year range, language, min rating)

By default, AI Search and its viewing-history starters use only your **verified** linked account on the configured Plex/Jellyfin/Emby server. Without a verified link, searches run without viewing history and no history starters are loaded. Administrators may explicitly pass media-server `user_ids` to `POST /api/ai-search/query`; an omitted or empty list uses their own verified link and never selects every server user. Jellyfin/Emby history is fetched across libraries concurrently, with at most five library requests at a time.

### How to enable

AI Search requires an LLM to be configured (same setup as AI-Powered Recommendations):

1. Open the web interface → **AI provider**.
2. Fill in the **AI provider** fields (API key, base URL, model).
3. Save. The **AI Search** tab will become active in the dashboard.

#### Shared and personal AI providers

The provider set up in **AI provider** is shared: every account's AI Search and every scheduled job uses it.

An administrator can also let an account use its own provider (**Users → Edit → AI settings**). That account then sees **My AI provider** on its profile page, where it enters an API key, an optional address (for a local provider such as Ollama), an optional model and, optionally, its own **Reasoning effort** (or the shared one) with **My provider accepts reasoning effort** to send it to a provider that is not OpenAI. The administrator's **Send to any provider** switch never applies to a personal provider. Its own AI Search then uses that provider; without one, or if the permission is removed, it goes back to the shared provider. The administrator's key is never sent to an address a person chose. A personal address must be a public one; a local model on the LAN goes in the shared provider. Administrators do not see **My AI provider**, since they already manage the shared one. A search that includes other people (a group search) always uses the shared provider, so their history and taste never reach a provider they did not agree to. Scheduled jobs always use the shared provider, and personal keys are not part of config exports.

> AI Search is independent of the automated recommendations run — it is triggered manually from the dashboard and does not affect cron-based automation.

