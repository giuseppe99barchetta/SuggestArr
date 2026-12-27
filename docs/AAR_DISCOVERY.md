# Optional AAR anime discovery

On **AI Search**, expand **Anime discovery with AAR**. Enter your own API key from https://aarecords.tech/dashboard. Register at https://aarecords.tech/signup for a free tier with daily quotas. See https://aarecords.tech/pricing for current limits.

Search by a story or mood, or select Recommendations and enter one to five anime titles or public IDs separated by commas. Examples are `Steins;Gate`, `mal:9253`, and `al:1`.

AAR supplies safe-for-work anime candidates. The existing local filtering, typed TMDb metadata lookup, result cards, feedback exclusions, and request controls are reused. Other entries in the seed franchises are suppressed. No requests are sent automatically to Seer, Radarr, or Sonarr. An LLM provider is not required. Your existing TMDb integration is required.

Only the text or seeds explicitly submitted are sent to AAR. No viewing history, personal taste profile, or list credentials are sent. The key is held in browser memory, sent to your SuggestArr backend over the existing authenticated connection, and used for this AAR request. It is not saved to settings, exports, or search history. Use HTTPS when accessing your server. Closing the page or Forget key clears the browser's copy. AAR is an external service operated by this contribution's author. See https://aarecords.tech/privacy.

Both movie and TV pipelines share one candidate fetch, so selecting both does not double the AAR quota use. Sequential API calls wait 1.05 seconds after completion. Requests have timeouts, reject redirects, and do not retry automatically.

Works without a usable TMDb ID are omitted. When AAR does not supply an explicit TMDb media type, only clear TV/TV_SHORT and MOVIE formats are mapped. Ambiguous OVA, ONA and special mappings are omitted. Local filters may produce fewer than twelve results. This panel does not personalise by viewing history.
