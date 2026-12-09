<template>
  <div data-testid="request-backend-choice" role="radiogroup" aria-label="Request backend" class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
    <button
      v-for="option in options"
      :key="option.value"
      type="button"
      role="radio"
      :aria-checked="current === option.value"
      :disabled="disabled || !!option.unavailable"
      :title="option.unavailable || null"
      class="relative flex min-w-0 flex-col gap-1.5 rounded-xl border-2 p-4 text-left transition duration-200"
      :class="[option.unavailable ? 'cursor-not-allowed border-edge bg-panel opacity-60' : 'cursor-pointer',
               current === option.value ? 'border-brand bg-brand/6 shadow-[0_0_0_3px] shadow-brand/25'
               : option.unavailable ? '' : 'border-edge bg-panel hover:border-brand-ink']"
      @click="select(option)"
    >
      <span class="flex items-center gap-2 text-[0.95rem] font-semibold text-ink">
        <i aria-hidden="true" :class="option.icon"></i>{{ option.label }}
        <i v-if="current === option.value" aria-hidden="true" class="fas fa-check-circle ml-auto text-good"></i>
      </span>
      <span class="text-[0.82rem] leading-normal text-ink-3">{{ option.unavailable || option.description }}</span>
    </button>
  </div>
</template>

<script>
/**
 * Picks where requests are delivered: Seer, straight to Radarr/Sonarr, both
 * (Seer requests, Radarr/Sonarr as an extra library check), or the Plex account's
 * watchlist, which downloads nothing at all.
 * Works with `v-model` (dashboard) and with the setup wizard's `config` + `update-config` pair.
 */
export const REQUEST_BACKENDS = [
  { value: 'seer', label: 'Seer', icon: 'fas fa-inbox',
    description: 'Requests go through Seer: its users and approvals, and auto-decline of requests still pending there.' },
  { value: 'arr', label: 'Radarr & Sonarr', icon: 'fas fa-bolt',
    description: 'Titles are added straight to Radarr and Sonarr, tagged suggestarr. No Seer needed; only auto-decline of pending Seer requests is not available.' },
  { value: 'both', label: 'Both', icon: 'fas fa-layer-group',
    description: 'Seer keeps handling requests; Radarr and Sonarr also tell SuggestArr what you already own.' },
  { value: 'plex_watchlist', label: 'Plex watchlist', icon: 'fas fa-bookmark',
    description: 'Nothing is downloaded. Titles are added to your Plex account watchlist, so they appear on every client and server signed into it. Needs no Seer, Radarr or Sonarr.' },
];

export default {
  name: 'RequestBackendChoice',
  inheritAttrs: false, // the wizard passes generic step props this component does not use
  props: {
    modelValue: { type: String, default: null },
    config: { type: Object, default: null },
    disabled: { type: Boolean, default: false },
    /** The chosen media service, for backends that only work with one of them. */
    selectedService: { type: String, default: '' },
  },
  emits: ['update:modelValue', 'update-config'],
  computed: {
    current() {
      return this.modelValue || this.config?.REQUEST_BACKEND || 'seer';
    },
    mediaService() {
      return String(this.selectedService || this.config?.SELECTED_SERVICE || '').toLowerCase();
    },
    /**
     * The watchlist belongs to a Plex account, so it needs Plex as the media service. Offering it
     * with Jellyfin or Emby would only fail on save, where validate_request_backend asks for a
     * Plex token. Before a service is chosen nothing is ruled out.
     */
    options() {
      return REQUEST_BACKENDS.map(option => (
        option.value === 'plex_watchlist' && this.mediaService && this.mediaService !== 'plex'
          ? { ...option, unavailable: 'Needs Plex as the media service: the watchlist belongs to a Plex account.' }
          : option));
    },
  },
  mounted() {
    // Make the (default) choice part of the wizard's config so it is saved explicitly.
    if (this.config && !this.config.REQUEST_BACKEND) this.$emit('update-config', 'REQUEST_BACKEND', 'seer');
  },
  methods: {
    select(option) {
      if (option.unavailable) return;
      this.$emit('update:modelValue', option.value);
      this.$emit('update-config', 'REQUEST_BACKEND', option.value);
    },
  },
};
</script>
