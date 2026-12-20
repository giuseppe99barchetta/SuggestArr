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
      icon: 'fa-floppy-disk',
      tone: 'brand',
      heading: 'Floppy as a history source',
      text: 'Floppy can now feed your watch history, next to Plex, Jellyfin, Emby and the rest.',
      points: [
        'The admin sets the Floppy URL under Connections.',
        'Each user adds their own personal token in their profile.',
        'A token stays tied to the URL it was verified against.',
      ],
    },
    {
      icon: 'fa-users',
      tone: 'caution',
      heading: 'Suggestions tracked per user',
      text: 'With "Users see their own" or "Everyone sees their own" under Who sees what, every user now gets their own suggestion, and the first approval closes the others as "Already requested".',
      points: [
        'Nothing changes with "Everyone sees everything".',
        'New job setting "Pending per user" caps suggestions awaiting approval; 0 is unlimited.',
        'The database migration cannot be reversed, so back up first.',
      ],
      adminOnly: true,
    },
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
      heading: 'Smarter jobs',
      text: 'Jobs can import a public Trakt Smart List and filter by country of origin, and AI jobs can draw a fresh slice of watch history each run.',
      points: [
        'Paste a public app.trakt.tv/lists/smart/view/ link, and pick countries under Quality filters.',
        'Rotate watch history favours your top-rated titles without always sending the same ones.',
        'Turn on Send to any provider under AI provider to pass reasoning effort on.',
      ],
    },
    {
      icon: 'fa-bolt',
      tone: 'good',
      heading: 'Faster decisions on suggestions',
      text: 'Request cards show flatrate streaming logos for your region, and the eye menu can dismiss a title you will watch elsewhere.',
      points: [
        '"On yours" marks providers matching your excluded streaming services.',
        'Watching elsewhere is never downloaded, sent to Trakt or suggested again.',
        'Turn the reject confirmation back on in My profile, under Requests.',
      ],
    },
  ],
};
