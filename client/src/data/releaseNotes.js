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
  id: 'finished-shows',
  title: 'Ratings for finished shows and safer Plex linking',
  slides: [
    {
      icon: 'fa-star',
      tone: 'brand',
      heading: 'Rate a show once you finish it',
      text: 'Rating prompts for a show now wait until you have watched every episode in your library.',
      points: [
        'In My profile, "Ask about a show" can also wait until the show has ended.',
        'Specials do not count.',
        'On Plex, only the server owner is asked about shows.',
      ],
    },
    {
      icon: 'fa-shield-alt',
      tone: 'caution',
      heading: 'Check your linked Plex accounts',
      text: 'Plex account linking is stricter. Links already saved are not corrected automatically.',
      points: [
        'Only the server owner should have Plex id 1.',
        'To link again, use "Reconnect Plex account" instead of unlinking first.',
        'Check the Trakt, Simkl and Floppy connections of the users involved.',
      ],
      adminOnly: true,
    },
  ],
};
