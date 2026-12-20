<template>
  <div :class="'min-w-0 px-5 py-4 max-sm:px-4'">
    <ServiceCardHeader icon="fas fa-floppy-disk" title="Floppy" description="Adds Floppy watch history to recommendation jobs. Each user links their own app token." :status="getFloppyStatus" :status-text="getFloppyStatusText" :folded="isFolded(getFloppyStatus)" @toggle="editing = !editing" />
    <div v-show="!isFolded(getFloppyStatus)">
      <div class="min-w-0">
        <div class="mb-4 flex flex-col gap-1.5 last:mb-0 [&>label]:text-[0.8125rem] [&>label]:font-semibold [&>label]:text-ink-2">
          <label for="floppyUrl">Floppy URL</label>
          <input
            id="floppyUrl"
            v-model="localConfig.FLOPPY_URL"
            type="url"
            inputmode="url"
            autocomplete="url"
            autocapitalize="none"
            spellcheck="false"
            placeholder="http://floppy.local:8000"
            class="ui-input"
            aria-describedby="floppyUrlHelp"
            :disabled="isLoading"
          />
          <small id="floppyUrlHelp" class="text-xs leading-normal text-ink-4">
            Base URL of your Floppy instance. Save it, then link a token below (or from the user profile). Create the token in Floppy under <strong>Settings → Integrations → App tokens</strong> with the <code>watchlist:read</code> scope.
          </small>
        </div>
        <FloppyMediaUsers v-if="savedUrl" mode="admin" :key="savedUrl" />
      </div>
    </div>
  </div>
</template>

<script>
import ServiceCardHeader from '../ServiceCardHeader.vue';
import FloppyMediaUsers from '../FloppyMediaUsers.vue';
import serviceCard from './serviceCard.js';

/** Floppy base URL (admin); per-user tokens are linked with FloppyMediaUsers. */
export default {
  name: 'FloppyCard',
  mixins: [serviceCard],
  components: { ServiceCardHeader, FloppyMediaUsers },
  computed: {
    // The routes read the saved URL, so the user list only makes sense once it is saved.
    savedUrl() {
      return this.services.originalConfig?.FLOPPY_URL || '';
    },
    getFloppyStatus() {
      return this.savedUrl ? 'status-connected' : 'status-disconnected';
    },
    getFloppyStatusText() {
      return this.savedUrl ? 'Configured' : 'Not set';
    },
  },
};
</script>
