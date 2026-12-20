import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const source = readFileSync(new URL('./RequestWorkflowPanel.vue', import.meta.url), 'utf8');
const settings = readFileSync(
  new URL('./HomePage.vue', import.meta.url), 'utf8');

// `confirmAction(` also appears in the template, so anchor on the script-block form.
const markSeen = source.slice(source.indexOf('async markSeen('), source.indexOf('async decideOne('));

test('pending cards here offer the same seen/watching-elsewhere menu as the other UI', () => {
  assert.match(source, /aria-label="Seen it or watching elsewhere"/);
  assert.match(source, /@click\.stop="openSeen\(item\)"/);
});

test('the eye button opens the inline menu and routes to the star picker only when Trakt rating is on', () => {
  const openMethod = source.slice(source.indexOf('openSeen(item) {'), source.indexOf('openSeenRating(item) {'));
  assert.match(openMethod, /this\.seenMenuId = item\.id;/);
  const ratingMethod = source.slice(source.indexOf('openSeenRating(item) {'), source.indexOf('async saveSeenRating('));
  assert.match(ratingMethod, /this\.seenMenuId = null;\s*this\.seenRatingItem = item;/);
  const menuBlock = source.slice(source.indexOf('seenMenuId === item.id'), source.indexOf("v-else-if=\"item.status === 'awaiting_approval'\""));
  assert.match(menuBlock, /v-if="seenRatingMode"/);
  assert.match(menuBlock, /aria-label="Seen it \(rate on Trakt\)"/);
  assert.match(menuBlock, /@click\.stop="openSeenRating\(item\)"/);
  assert.match(menuBlock, /aria-label="Watching on another platform"/);
  assert.match(menuBlock, /@click\.stop="markWatchingElsewhere\(item\)"/);
  assert.match(source, /<SeenRatingDialog v-if="seenRatingItem"/);
});

test('both pending UIs read their options from the shared module', () => {
  for (const file of [source, settings]) {
    assert.match(file, /from '@\/utils\/suggestionFeedback\.js'/);
    assert.match(file, /seenOptions: SEEN_OPTIONS/);
    assert.match(file, /watchingElsewhereOption: WATCHING_ELSEWHERE_OPTION/);
  }
});

test('rating a card does not also open the detail view', () => {
  // The <article> carries @click="openItem(item)", so every action must stop propagation.
  const actions = source.slice(source.indexOf('seenMenuId === item.id'), source.indexOf('media-card-body'));
  for (const handler of actions.match(/@click[.\w]*="(markSeen|openSeenRating|markWatchingElsewhere|seenMenuId)[^"]*"/g) || []) {
    assert.match(handler, /@click\.stop=/);
  }
});

test('marking a suggestion seen saves feedback before clearing the card', () => {
  const feedbackCall = markSeen.indexOf('saveSeenFeedback(');
  const rejectCall = markSeen.indexOf("this.decideOne('reject'");
  assert.ok(feedbackCall > -1, 'markSeen should save feedback');
  assert.ok(rejectCall > -1, 'markSeen should clear the pending card');
  assert.ok(feedbackCall < rejectCall, 'feedback must be saved before the request is rejected');
});

test('a failed feedback save leaves the suggestion in the queue', () => {
  assert.match(markSeen, /catch \(error\)[\s\S]*?return false;/);
  assert.match(markSeen, /return true;/);
});

test('a failed save keeps the star picker open with its choices', () => {
  const method = source.slice(source.indexOf('async saveSeenRating('), source.indexOf('async decideOne('));
  assert.match(method, /if \(await this\.markSeen\([^)]*\)[^)]*\)\) \{\s*this\.seenRatingItem = null;\s*\}/);
});

test('switching to bulk mode closes an open rating row', () => {
  assert.match(source, /bulkMode\(value\) \{[^}]*this\.seenMenuId = null;[^}]*\}/);
  assert.match(source, /bulkMode\(value\) \{[^}]*this\.seenRatingItem = null;[^}]*\}/);
});


test('approve all and reject all appear only on the approval queue outside bulk mode', () => {
  assert.match(source, /<div v-if="!bulkMode && status === 'awaiting_approval' && total > 0"/);
  assert.match(source, /@click="confirmAll\('approve'\)"[^>]*>.*Approve all \(\{\{ total \}\}\)/);
  assert.match(source, /@click="confirmAll\('reject'\)"[^>]*>.*Reject all \(\{\{ total \}\}\)/);
});

test('acting on all uses one server snapshot and drops it when the filters changed', () => {
  const method = source.slice(source.indexOf('async confirmAll('), source.indexOf('observeLoadMore() {'));
  assert.match(method, /\/api\/automation\/requests\/workflow\/pending/);
  assert.match(method, /!== filters \|\| this\.bulkMode \|\| this\.confirmation \|\| this\.seenRatingItem\) return;/);
  assert.match(method, /this\.confirmAction\(action, items,/);
  assert.match(source, /confirmAction\(action, items = this\.selectedItems, note = ''\) \{/);
});

test('a page-one reload is never skipped and superseded list responses are dropped', () => {
  const method = source.slice(source.indexOf('async load('), source.indexOf('observeLoadMore() {'));
  assert.match(method, /if \(this\.loading && page !== 1\) return;/);
  assert.match(method, /if \(seq !== this\.loadSeq\) return;/);
});

test('decisions go out in chunks and the dialog cannot be dismissed meanwhile', () => {
  const method = source.slice(source.indexOf('async decide('), source.indexOf('async runJob('));
  assert.match(method, /for \(const chunk of chunkIds\(ids\)\)/);
  assert.ok(method.indexOf('this.confirmation.items') < method.indexOf('await'), 'confirmation is read before any await');
  assert.match(source, /<AppDialog v-if="confirmation"[^>]*:busy="actionLoading"/);
  assert.match(source, /:disabled="actionLoading" @click="confirmation = null">Cancel</);
  const dialog = readFileSync(new URL('./ui/AppDialog.vue', import.meta.url), 'utf8');
  assert.match(dialog, /@cancel="busy && \$event\.preventDefault\(\)"/);
  assert.match(dialog, /if \(!this\.busy\) this\.\$refs\.dialog\.close\(\);/);
});

test('watching-elsewhere in both menu modes stops propagation and saves feedback first', () => {
  const menuBlock = source.slice(source.indexOf('seenMenuId === item.id'), source.indexOf("v-else-if=\"item.status === 'awaiting_approval'\""));
  const elsewhereMatches = menuBlock.match(/@click\.stop="markWatchingElsewhere\(item\)"/g) || [];
  assert.equal(elsewhereMatches.length, 2, 'watching elsewhere must appear in both Trakt and non-Trakt menus');
  const method = source.slice(source.indexOf('async markWatchingElsewhere('), source.indexOf('openSeen(item) {'));
  const feedbackCall = method.indexOf('saveWatchingElsewhereFeedback(');
  const rejectCall = method.indexOf("this.decideOne('reject'");
  assert.ok(feedbackCall > -1);
  assert.ok(rejectCall > -1);
  assert.ok(feedbackCall < rejectCall);
  assert.match(method, /this\.seenMenuId = null;/);
  assert.match(method, /catch \(error\)[\s\S]*?return false;/);
});

test('suggestions closed for another user have a readable label and filter', () => {
  assert.match(source, /already_requested: 'Already requested'/);
  assert.match(source, /\{ value: 'already_requested', label: 'Already requested' \}/);
});
