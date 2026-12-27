<template>
  <details class="rounded-card border border-edge bg-panel p-4" @toggle="onToggle">
    <summary class="cursor-pointer font-semibold text-ink">Anime discovery with AAR</summary>
    <p class="my-3 text-sm text-ink-3">
      Search by story or mood, or get recommendations from titles you choose. This uses your own AAR key.
      Your description or explicit seeds go through this SuggestArr server to AAR only after submission.
      Viewing history is not uploaded. The key stays in page memory and is not saved to configuration.
      <a href="https://aarecords.tech/signup" target="_blank" rel="noopener noreferrer" class="text-brand-ink underline">Register for a free API key</a>
      (daily quotas apply).
      <a href="https://aarecords.tech/pricing" target="_blank" rel="noopener noreferrer" class="text-brand-ink underline">Quotas</a>
      · <a href="https://aarecords.tech/privacy" target="_blank" rel="noopener noreferrer" class="text-brand-ink underline">Privacy</a>
    </p>
    <form class="flex flex-col gap-3" @submit.prevent="run">
      <label class="ui-label">AAR API key<input v-model="key" class="ui-input" type="password" autocomplete="off" required @input="reset" /></label>
      <label class="ui-label">Discovery mode
        <select v-model="mode" class="ui-input" :disabled="busy || props.disabled" @change="reset"><option value="search">Search by meaning</option><option value="recommend">Recommendations</option></select>
      </label>
      <label v-if="mode === 'search'" class="ui-label">Describe an anime
        <textarea v-model="query" class="ui-input" rows="3" maxlength="500" :disabled="busy || props.disabled" required />
      </label>
      <label v-else class="ui-label">One to five titles or IDs, separated by commas
        <input v-model="seeds" class="ui-input" placeholder="Steins;Gate, al:1" :disabled="busy || props.disabled" required />
      </label>
      <div class="flex flex-wrap gap-2">
        <button type="submit" class="ui-btn-primary" :disabled="busy || props.disabled || !key.trim()">{{ busy ? 'Loading…' : mode === 'search' ? 'Search anime' : 'Recommend anime' }}</button>
        <button v-if="busy" type="button" class="ui-btn" @click="cancel">Cancel</button>
        <button v-if="key" type="button" class="ui-btn" @click="forget">Forget key</button>
      </div>
    </form>
    <p v-if="error" role="alert" class="ui-alert-bad mt-3">{{ error }}</p>
    <p class="mb-0 mt-3 text-xs text-ink-4">Results follow your local SuggestArr filters and can be requested after review. Your TMDb integration is required. An LLM provider is optional.</p>
  </details>
</template>

<script setup>
import { ref, onBeforeUnmount } from 'vue';
import { aarDiscover } from '@/api/api.js';

const props = defineProps({ disabled: Boolean });

const emit = defineEmits(['results', 'busy']);
const key = ref('');
const query = ref('');
const seeds = ref('');
const mode = ref('search');
const busy = ref(false);
const error = ref('');
let active;

function cancel() {
  active?.abort();
  active = undefined;
  busy.value = false;
  emit('busy', false);
}
function reset() {
  cancel();
  error.value = '';
}
function forget() {
  reset();
  key.value = '';
}
function onToggle(event) {
  if (!event.target.open) cancel();
}
async function run() {
  if (busy.value || props.disabled) return;
  const controller = new AbortController();
  active = controller;
  busy.value = true;
  emit('busy', true);
  error.value = '';
  try {
    const response = await aarDiscover({
      api_key: key.value.trim(),
      ...(mode.value === 'search' ? { query: query.value.trim() } : { seed_ids: seeds.value.split(',').map(s => s.trim()) }),
    }, controller.signal);
    if (active === controller) emit('results', response.data);
  } catch (cause) {
    if (active === controller) error.value = cause.response?.data?.message || 'Could not complete AAR discovery.';
  } finally {
    if (active === controller) {
      active = undefined;
      busy.value = false;
      emit('busy', false);
    }
  }
}
onBeforeUnmount(cancel);
</script>
