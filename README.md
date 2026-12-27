<div align="center">

## 🚀 SuggestArr - Media Automation Made Simple

![SuggestArr: recommendations from what you watch, sent to Seer](docs/assets/suggestarr-hero.png)

[![CI](https://img.shields.io/github/actions/workflow/status/giuseppe99barchetta/SuggestArr/ci.yml?branch=nightly&label=CI&logo=github&style=flat)](https://github.com/giuseppe99barchetta/SuggestArr/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/giuseppe99barchetta/SuggestArr?style=flat)](https://github.com/giuseppe99barchetta/SuggestArr/releases)
[![Stars](https://img.shields.io/github/stars/giuseppe99barchetta/SuggestArr?style=flat)](https://github.com/giuseppe99barchetta/SuggestArr/stargazers)
[![License: MIT](https://img.shields.io/github/license/giuseppe99barchetta/SuggestArr?style=flat)](LICENSE.md)
[![Platforms](https://img.shields.io/badge/platforms-linux%2Famd64%20%7C%20linux%2Farm64-blue?logo=linux&style=flat)](docs/INSTALLATION.md)
[![Docker Pulls](https://img.shields.io/docker/pulls/ciuse99/suggestarr?label=Docker%20Pulls&logo=docker&style=flat)](https://hub.docker.com/r/ciuse99/suggestarr)
[![Discord](https://img.shields.io/badge/Discord-join-5865F2?logo=discord&logoColor=white&style=flat)](https://discord.gg/JXwFd3PnXY)

**Recommendations from what you watch on Jellyfin, Plex or Emby, requested automatically through Seer, Radarr or Sonarr.**

[Docs](https://giuseppe99barchetta.github.io/SuggestArr/) · [Installation](docs/INSTALLATION.md) · [Features](docs/FEATURES.md) · [Discord](https://discord.gg/JXwFd3PnXY) · [Releases](https://github.com/giuseppe99barchetta/SuggestArr/releases)
</div>

SuggestArr automates media recommendations and download requests based on what you watch on **Jellyfin**, **Plex** or **Emby**. It takes recently watched content, finds similar titles through TMDb (or an AI model), and requests them through **Seer** or straight to **Radarr** and **Sonarr**.

## Why SuggestArr

- **Starts from what you watch**: recommendations come from your Jellyfin, Plex or Emby history (plus optional Trakt, Simkl and Floppy).
- **Multi-user, with approval**: per-user suggestions, and optional approval before anything is requested.
- **TMDb or AI**: similar titles from TMDb, or from any OpenAI-compatible LLM, including a local one such as Ollama.
- **Self-hosted**: runs in your Docker, with SQLite, PostgreSQL or MySQL.
- **Your data stays yours**: it connects only to the services you configure: your media server, Seer, TMDb, and optionally Trakt, Simkl or an LLM.

## Features

- **Jellyfin, Plex and Emby** as watch-history sources, plus optional per-user **Trakt**, **Simkl** and **Floppy** history and [imported watch history](docs/WATCH_HISTORY_IMPORT.md) (CSV or manual TMDb titles with ratings).
- **Recommendations** from TMDb, or from any OpenAI-compatible LLM (OpenAI, Ollama, OpenRouter, LiteLLM…) with a short reason for each pick.
- **AI Search**: describe what you want to watch in plain language and request results in one click. Optional [AAR anime discovery](docs/AAR_DISCOVERY.md) supports plot search and seed-based recommendations with your own key and no LLM requirement.
- **Public list import** from MDBList or Trakt, as a scheduled job or a single import.
- **Request control**: optional approval before anything is requested, pause jobs while requests or downloads are still pending or suggestions are still unwatched, auto-decline stale Seerr requests (Seer only).
- **Cleanup automation**: remove old SuggestArr requests that nobody added to favorites, with their media files, through Seer or in Radarr and Sonarr (off and dry-run by default).
- **Next-season follow-up**: optionally request the next season of a show when people on your media server near the end of the current one (off by default, [details](docs/FEATURES.md#next-season-follow-up)).
- **Filters**: skip content already on streaming services in your country, plus quality and per-user filters.
- **Web interface** for setup, scheduling, users, requests and live logs, with connection tests during setup.
- **Recaps and milestones** you can share ([details](docs/RECAP.md)).
- **One-tap rating prompts** on Telegram or Discord after you watch something, even with [availability alerts turned off](docs/RATING_PROMPTS.md#keep-only-rating-prompts).
- **SQLite, PostgreSQL or MySQL** database.
- **Public REST API** with Swagger UI.

See the [Feature Guide](docs/FEATURES.md) for how each feature works.

## Screenshots

<table>
<tr>
<td width="50%"><b>Home</b><br><img src="docs/assets/screenshots/home.png" alt="Home dashboard with request stats, recap and suggestions awaiting approval"></td>
<td width="50%"><b>Requests</b><br><img src="docs/assets/screenshots/requests.png" alt="Requests sent to Seer, with posters and availability"></td>
</tr>
<tr>
<td width="50%"><b>AI Search</b><br><img src="docs/assets/screenshots/ai-search.png" alt="AI Search results for a plain-language request"></td>
<td width="50%"><b>Jobs</b><br><img src="docs/assets/screenshots/jobs.png" alt="Scheduled jobs and their recent runs"></td>
</tr>
</table>

Users in these screenshots are fictional; titles, ratings and posters come from [TMDb](https://www.themoviedb.org/). This product uses the TMDB API but is not endorsed or certified by TMDB. Regenerate them with `cd client && TMDB_API_KEY=... npm run screenshots` (without a key, placeholder titles are used).

## Requirements

- **Docker** (recommended) or Python 3
- A **[TMDb API key](https://www.themoviedb.org/documentation/api)**
- **[Jellyfin](https://jellyfin.org/)**, **[Plex](https://www.plex.tv/)** or **[Emby](https://emby.media/)**
- **[Seer](https://github.com/seerr-team/seerr)**, or **Radarr v5+** and **Sonarr v4+** for direct requests
- Optional: PostgreSQL/MySQL, an OpenAI-compatible LLM, a [Trakt app](https://developer.trakt.tv/apps/new), a [Simkl app](https://simkl.com/settings/developer/), a [Floppy](https://github.com/dannyvfilms/Floppy) instance (set its URL in Connections, then each user pastes an app token with the `watchlist:read` scope, created in Floppy under Settings → Integrations → App tokens)

## Quick start

```yaml
services:
  suggestarr:
    image: ciuse99/suggestarr:latest   # also ghcr.io/giuseppe99barchetta/suggestarr:latest
    container_name: SuggestArr
    restart: always
    ports:
      - "${SUGGESTARR_PORT:-5000}:${SUGGESTARR_PORT:-5000}"
    volumes:
      - ./config_files:/app/config/config_files
    environment:
      - LOG_LEVEL=${LOG_LEVEL:-info}           # optional
      - SUGGESTARR_PORT=${SUGGESTARR_PORT:-5000} # optional
```

```bash
docker compose up -d
```

Then open http://localhost:5000 and follow the setup wizard.

**TrueNAS SCALE**: SuggestArr is in the [community catalog](https://apps.truenas.com/catalog/suggestarr_community/). Open **Apps → Discover Apps**, search for *SuggestArr* and install it.

**Unraid**: open the **Apps** tab (Community Applications), search for *SuggestArr* and install it. An official template is also available in [`unraid/template.xml`](unraid/template.xml).

For TrueNAS and Unraid details, source install, reverse proxy, authentication, backups and recommended settings, see the [Installation Guide](docs/INSTALLATION.md).

## Public API

External integrations use the stable API at `/api/v1` (endpoints under `/api/*` are internal). Swagger UI is at `http://localhost:5000/docs` (or `/<SUBPATH>/docs`), and the OpenAPI document at `/api/v1/openapi.json` and `/api/v1/openapi.yaml`. See the [API guide](docs/API.md).

## Support SuggestArr ❤️

SuggestArr is free, open source and built in my spare time. If it saves you time or helps you find something great to watch, a small donation helps me keep improving it.

<a href="https://ko-fi.com/ciuse99"><img src="https://img.shields.io/badge/Ko--fi-Support-FF5E5B?logo=ko-fi&logoColor=white&style=for-the-badge" alt="Support on Ko-fi"></a>
<a href="https://buymeacoffee.com/suggestarr"><img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support-FFDD00?logo=buy-me-a-coffee&logoColor=black&style=for-the-badge" alt="Buy Me a Coffee"></a>

You can also help without donating: star the repo ⭐, report bugs, or share SuggestArr with other Plex, Jellyfin and Emby users.

## Community and contributing

Questions, ideas and help on [Discord](https://discord.gg/JXwFd3PnXY). Issues and pull requests are welcome. Please follow the [Code of Conduct](CODE_OF_CONDUCT.md); see also [Accessibility](ACCESSIBILITY.md) and [Security](SECURITY.md).

## License

MIT
