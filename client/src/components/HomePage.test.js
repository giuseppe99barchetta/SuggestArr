import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const source = readFileSync(new URL('./HomePage.vue', import.meta.url), 'utf8');

test('pending cards offer a seen/watching-elsewhere menu beside approve and reject', () => {
  assert.match(source, /aria-label="Seen it or watching elsewhere"/);
  assert.match(source, /@click="openSeen\(request\)"/);
});

test('the eye button opens the inline menu and routes to the star picker only when Trakt rating is on', () => {
  const openMethod = source.slice(source.indexOf('openSeen(request) {'), source.indexOf('openSeenRating(request) {'));
  assert.match(openMethod, /this\.seenMenuId = request\.id;/);
  const ratingMethod = source.slice(source.indexOf('openSeenRating(request) {'), source.indexOf('async saveSeenRating('));
  assert.match(ratingMethod, /this\.seenMenuId = null;\s*this\.seenRatingItem = request;/);
  const menuBlock = source.slice(source.indexOf('seenMenuId === request.id'), source.indexOf('aria-label="Approve request"'));
  assert.match(menuBlock, /v-if="seenRatingMode"/);
  assert.match(menuBlock, /aria-label="Seen it \(rate on Trakt\)"/);
  assert.match(menuBlock, /@click="openSeenRating\(request\)"/);
  assert.match(menuBlock, /aria-label="Watching on another platform"/);
  assert.match(menuBlock, /@click="markWatchingElsewhere\(request\)"/);
  assert.match(source, /loadSeenRatingMode\(axios\)/);
  assert.match(source, /<SeenRatingDialog v-if="seenRatingItem"/);
});

test('a star rating is saved through the same markSeen path as the icons', () => {
  const method = source.slice(source.indexOf('async saveSeenRating('), source.indexOf('async decidePending('));
  assert.match(method, /this\.markSeen\(request, ratedSeenOption\(rating\), \{ rating, markWatched \}\)/);
});

test('a failed save keeps the star picker open with its choices', () => {
  const method = source.slice(source.indexOf('async saveSeenRating('), source.indexOf('async decidePending('));
  assert.match(method, /if \(await this\.markSeen\([^)]*\)[^)]*\)\) \{\s*this\.seenRatingItem = null;\s*\}/);
  assert.doesNotMatch(method.replace(/if \(await[\s\S]*?\}\s*\}/, ''), /seenRatingItem = null/);
});

test('the rating options come from the shared module, not a local copy', () => {
  // Both pending UIs must offer the same actions; duplicating the list is how they drift.
  assert.match(source, /import \{ SEEN_OPTIONS, WATCHING_ELSEWHERE_OPTION, loadSeenRatingMode, ratedSeenOption, saveSeenFeedback, saveWatchingElsewhereFeedback \} from '@\/utils\/suggestionFeedback\.js'/);
  assert.match(source, /seenOptions: SEEN_OPTIONS/);
  assert.match(source, /watchingElsewhereOption: WATCHING_ELSEWHERE_OPTION/);
});

test('marking a suggestion seen saves feedback before clearing the card', () => {
  const method = source.slice(source.indexOf('async markSeen('), source.indexOf('async decidePending('));
  const feedbackCall = method.indexOf('saveSeenFeedback(');
  const rejectCall = method.indexOf("this.decidePending('reject'");
  assert.ok(feedbackCall > -1, 'markSeen should save feedback');
  assert.ok(rejectCall > -1, 'markSeen should clear the pending card');
  assert.ok(feedbackCall < rejectCall, 'feedback must be saved before the request is rejected');
});

test('a failed feedback save leaves the suggestion in the queue', () => {
  const method = source.slice(source.indexOf('async markSeen('), source.indexOf('async decidePending('));
  assert.match(method, /catch \(error\)[\s\S]*?return false;/);
  assert.match(method, /return true;/);
});

test('a failed load of recent requests says so instead of showing the empty state', () => {
  assert.match(source, /<p v-else-if="recentError" role="alert"/);
  assert.match(source, /recentError" role="alert"[\s\S]*?Try again[\s\S]*?v-else-if="!recentShown\.length"/);
  const method = source.slice(source.indexOf('async loadRecentRequests('), source.indexOf('async loadReadyToWatch('));
  assert.match(method, /this\.recentError = false;/);
  assert.match(method, /catch \(error\) \{[\s\S]*this\.recentError = true;/);
});

test('watching-elsewhere in both menu modes saves feedback before clearing the card', () => {
  const menuBlock = source.slice(source.indexOf('seenMenuId === request.id'), source.indexOf('aria-label="Approve request"'));
  const elsewhereMatches = menuBlock.match(/@click="markWatchingElsewhere\(request\)"/g) || [];
  assert.equal(elsewhereMatches.length, 2, 'watching elsewhere must appear in both Trakt and non-Trakt menus');
  const method = source.slice(source.indexOf('async markWatchingElsewhere('), source.indexOf('openSeen(request) {'));
  const feedbackCall = method.indexOf('saveWatchingElsewhereFeedback(');
  const rejectCall = method.indexOf("this.decidePending('reject'");
  assert.ok(feedbackCall > -1);
  assert.ok(rejectCall > -1);
  assert.ok(feedbackCall < rejectCall);
  assert.match(method, /this\.seenMenuId = null;/);
  assert.match(method, /catch \(error\)[\s\S]*?return false;/);
});
