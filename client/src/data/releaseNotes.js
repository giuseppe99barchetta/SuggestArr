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
  id: 'job-taste-context',
  title: 'Tell the AI what you like',
  slides: [
    {
      icon: 'fa-wand-magic-sparkles',
      tone: 'brand',
      heading: 'Taste context for AI jobs',
      text: 'Recommendation jobs that use AI now have a Taste context field: describe the filmmakers, tone and moods you want, and what to avoid, in your own words.',
      points: [
        'The AI weighs it heavily alongside the watch history.',
        'Up to 2,000 characters per job; only used in AI mode.',
        'Your filters still decide what gets requested.',
      ],
    },
  ],
};
