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
  id: 'followup-exclude-tag',
  title: 'More control over what gets requested',
  slides: [
    {
      icon: 'fa-tag',
      tone: 'brand',
      heading: 'Skip shows by Sonarr tag',
      text: 'Next-season follow-up can now skip series that carry a Sonarr tag you choose, such as no-prefetch.',
      points: [
        'Set the tag under Approvals, Next-season follow-up.',
        'Needs Sonarr set up in Connections, with either request backend.',
        'Remove the tag and the show is followed again on the next run.',
      ],
      adminOnly: true,
    },
    {
      icon: 'fa-list',
      tone: 'brand',
      heading: 'Trakt Smart Lists',
      text: 'You can now import a public Trakt Smart List once or on a schedule, just like a regular list.',
      points: [
        'Paste an app.trakt.tv/lists/smart/view/ link and verify it.',
        'A scheduled job checks the list again on every run.',
        'Smart Lists must be public.',
      ],
    },
    {
      icon: 'fa-tv',
      tone: 'brand',
      heading: 'Streaming badges on request cards',
      text: 'Request and approval cards now show flatrate streaming provider logos for your region.',
      points: [
        'Uses your configured watch region, or falls back to your display language.',
        'Highlights providers matching your global excluded streaming services with "On yours".',
        'Helps you spot titles you can already stream before approving.',
      ],
    },
    {
      icon: 'fa-external-link-alt',
      tone: 'good',
      heading: 'Dismiss as watching elsewhere',
      text: 'The eye menu on pending suggestion cards now lets you dismiss titles you plan to watch on another streaming service.',
      points: [
        'Clears the card without sending a download request to Seer, Radarr, or Sonarr.',
        'Stops SuggestArr from re-suggesting it while keeping a light positive taste signal.',
        'Never marks the title as watched or syncs plays to Trakt.',
      ],
    },
  ],
};
