<template>
  <div
    v-if="summary.visible.length"
    class="mt-1 flex flex-wrap items-center gap-1"
    :title="tooltipText"
    :aria-label="tooltipText"
  >
    <img
      v-for="provider in summary.visible"
      :key="provider.id || provider.name"
      :src="`https://image.tmdb.org/t/p/w45${provider.logo_path}`"
      :alt="provider.name"
      :title="provider.name"
      loading="lazy"
      class="h-5 w-5 rounded-md object-cover"
      :class="isConfigured(provider) ? 'ring-1 ring-caution' : ''"
    />
    <span
      v-if="summary.overflowCount > 0"
      class="rounded-md bg-raised px-1.5 py-0.5 text-[0.625rem] font-semibold text-ink-3"
    >+{{ summary.overflowCount }}</span>
    <span
      v-if="summary.matchedConfigured.length"
      title="Matches your global streaming services setting"
      class="rounded-md bg-caution/15 px-1.5 py-0.5 text-[0.625rem] font-semibold text-caution"
    >On yours</span>
  </div>
</template>

<script>
import { summarizeCardWatchProviders } from '@/api/tmdbApi.js';

/**
 * Compact row of regional flatrate streaming logos for media cards.
 * Highlights providers that match the user's configured streaming services.
 */
export default {
  name: 'StreamingProviderBadges',
  props: {
    providers: { type: Array, default: () => [] },
    configuredIds: { type: Array, default: () => [] },
    region: { type: String, default: '' },
  },
  computed: {
    summary() {
      return summarizeCardWatchProviders(this.providers, this.configuredIds);
    },
    tooltipText() {
      if (!this.summary.label) return '';
      return this.region
        ? `Stream on ${this.summary.label} (${this.region})`
        : `Stream on ${this.summary.label}`;
    },
  },
  methods: {
    isConfigured(provider) {
      return this.summary.matchedConfigured.some(
        match => match.id === provider.id && match.name === provider.name,
      );
    },
  },
};
</script>
