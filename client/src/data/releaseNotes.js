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
      heading: 'Smart Lists and country filters',
      text: 'Jobs can now import a public Trakt Smart List, and keep or skip titles by their country of origin.',
      points: [
        'Paste a public app.trakt.tv/lists/smart/view/ link and verify it, once or on a schedule.',
        'Pick countries under Quality filters, e.g. UK and Irish titles only, or no US titles.',
        'The country is the one TMDb lists as the title\'s origin.',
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
      icon: 'fa-bolt',
      tone: 'good',
      heading: 'Faster decisions on suggestions',
      text: 'The eye menu on suggestion cards can now dismiss a title you will watch on another service, and the reject confirmation has a "Don\'t ask again" option.',
      points: [
        'Watching elsewhere is never downloaded, sent to Trakt or suggested again.',
        'Turn the reject confirmation back on in My profile, under Requests.',
        'Rejecting several requests at once still asks first.',
      ],
    },
    {
      icon: 'fa-brain',
      tone: 'brand',
      heading: 'Better AI recommendation jobs',
      text: 'Each run can draw a fresh slice of your watch history, and reasoning effort can now reach any OpenAI-compatible provider that supports it.',
      points: [
        'Rotate watch history favours your top-rated titles without always sending the same ones.',
        'Turn on Send to any provider under AI provider, Advanced AI settings.',
        'Raise the job timeout for slow local models.',
      ],
    },
  ],
};
