/** Every past release note, on GitHub. */
export const RELEASES_URL = 'https://github.com/giuseppe99barchetta/SuggestArr/releases';

/**
 * Release note shown once in the dashboard "What's new" popup.
 *
 * Only the upcoming release lives here: what goes from `nightly` to `main`. While it is unreleased,
 * keep adding slides to this object. Once it has shipped on `main` (CI warns when you touch a note that
 * `main` already has), the next new feature or substantial change replaces it: empty `slides` and change
 * `id`, so everyone sees the popup once more. Older notes stay on the GitHub releases page.
 *
 *  1. `id` is stable, never the version number: nightly builds carry the previous release's version,
 *     and the Docker workflow only assigns versions on `main`.
 *  2. One slide per change, 4 or 5 at most: a FontAwesome `icon` (e.g. 'fa-route'), a `tone`
 *     ('brand' | 'good' | 'caution'), a short `heading`, one or two sentences of `text` on what changed,
 *     and up to 3 short `points` on what it means for the reader. `adminOnly` slides are hidden from
 *     non-admin users.
 */
export const WHATS_NEW = {
  id: 'plex-watchlist',
  title: 'Suggestions without the download',
  slides: [
    {
      icon: 'fa-bookmark',
      tone: 'brand',
      heading: 'Deliver to your Plex watchlist',
      text: 'A fourth request backend adds suggestions to your Plex account\'s watchlist instead of downloading them. They show up on every client and server signed into the account, and nothing reaches Radarr, Sonarr or Seer.',
      points: [
        'Choose it under Connections, Request backend. Needs only a Plex token.',
        'Requests already waiting for approval keep the backend they were queued with.',
        'Seer-only options, such as auto-decline of pending requests, are hidden.',
      ],
    },
  ],
};
