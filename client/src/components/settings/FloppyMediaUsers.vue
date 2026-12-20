<template>
  <div class="flex flex-col gap-3">
    <p v-if="isSelfMode" class="m-0 text-[0.85rem] leading-normal text-ink-4">
      Titles you finished in Floppy seed your suggestions and are skipped; dropped ones are only skipped.
    </p>
    <h3 v-else class="m-0 text-[0.8125rem] font-semibold text-ink-2">Linked users</h3>

    <p v-if="!floppyConfigured" :class="emptyClass">
      <i aria-hidden="true" class="fas fa-info-circle"></i>
      Floppy is not configured. {{ isSelfMode ? 'Ask an admin to set the Floppy URL in Connections.' : 'Set and save the Floppy URL first.' }}
    </p>

    <template v-else>
      <p v-if="loadError" class="ui-alert-bad flex items-center gap-2" role="alert">
        <i aria-hidden="true" class="fas fa-exclamation-triangle text-bad"></i>{{ loadError }}
      </p>
      <p v-if="isLoading" :class="emptyClass">
        <i aria-hidden="true" class="fas fa-spinner fa-spin"></i> Loading media users…
      </p>
      <p v-else-if="mediaUsers.length === 0 && !loadError" :class="emptyClass">
        <i aria-hidden="true" class="fas fa-users-slash"></i>
        {{ isSelfMode ? 'Link your media server account first.' : 'No media users selected. Choose users in the Connections configuration first.' }}
      </p>

      <ul v-else class="m-0 flex list-none flex-col gap-2 p-0">
        <li v-for="user in mediaUsers" :key="rowKey(user)" class="flex flex-col gap-3 rounded-ctl border border-edge bg-white/3 px-4 py-3">
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="flex min-w-0 flex-col">
              <span class="truncate text-[0.9rem] font-semibold text-ink"><i v-if="isSelfMode" aria-hidden="true" class="fas fa-floppy-disk mr-2 text-ink-3"></i>{{ isSelfMode ? 'Floppy' : (user.external_username || user.external_user_id) }}</span>
              <span class="text-xs" :class="needsReauth(user) ? 'text-caution' : (user.floppy?.connected ? 'text-ink-3' : 'text-ink-4')">
                <i v-if="needsReauth(user)" aria-hidden="true" class="fas fa-triangle-exclamation mr-1"></i>
                <i v-else-if="user.floppy?.connected" aria-hidden="true" class="fas fa-check-circle mr-1 text-good"></i>{{ statusLabel(user) }}
              </span>
              <span v-if="user.floppy?.last_error" class="text-xs text-caution">{{ user.floppy.last_error }}</span>
            </div>
            <div v-if="editingKey !== rowKey(user)" class="flex shrink-0 items-center gap-2">
              <button type="button" class="ui-btn h-9" :class="{ 'border-caution text-caution': needsReauth(user) }" @click="startEdit(user)">
                <i aria-hidden="true" class="fas fa-link"></i>{{ user.floppy?.status ? 'Replace token' : 'Link Floppy' }}
              </button>
              <button v-if="user.floppy?.status" type="button" class="ui-btn h-9" :disabled="busy" @click="unlink(user)">
                <i aria-hidden="true" class="fas fa-unlink"></i>Unlink
              </button>
            </div>
          </div>

          <form v-if="editingKey === rowKey(user)" class="flex flex-col gap-1.5" novalidate @submit.prevent="save(user)">
            <label :for="`floppy-token-${uid}`" class="text-[0.8125rem] font-semibold text-ink-2">Floppy app token</label>
            <div class="flex flex-wrap items-center gap-2">
              <input
                :id="`floppy-token-${uid}`"
                ref="tokenInput"
                v-model="token"
                type="password"
                name="floppy-token"
                autocomplete="new-password"
                autocapitalize="none"
                spellcheck="false"
                required
                class="ui-input min-w-0 flex-1 basis-44"
                :aria-invalid="saveError ? 'true' : null"
                :aria-describedby="saveError ? `floppy-err-${uid}` : `floppy-help-${uid}`"
                :disabled="busy"
              />
              <button type="submit" class="ui-btn-primary h-9" :disabled="busy">
                <i v-if="busy" aria-hidden="true" class="fas fa-spinner fa-spin"></i>Save
              </button>
              <button type="button" class="ui-btn h-9" :disabled="busy" @click="cancelEdit">Cancel</button>
            </div>
            <small :id="`floppy-help-${uid}`" class="text-xs text-ink-4">Needs the <code>watchlist:read</code> scope. It is checked against Floppy before it is saved.</small>
            <p v-if="saveError" :id="`floppy-err-${uid}`" class="ui-alert-bad m-0 flex items-center gap-2" role="alert">
              <i aria-hidden="true" class="fas fa-exclamation-triangle text-bad"></i>{{ saveError }}
            </p>
          </form>
        </li>
      </ul>
    </template>
  </div>
</template>

<script>
import {
  listFloppyMediaUsers,
  getMyFloppyStatus,
  saveMediaUserFloppyToken,
  saveMyFloppyToken,
  unlinkMediaUserFloppy,
  unlinkMyFloppy,
} from '@/api/api';

let nextId = 0;

/** Per-user Floppy token: admin lists every selected media user, self mode only the caller. */
export default {
  name: 'FloppyMediaUsers',
  props: {
    mode: { type: String, default: 'admin', validator: value => ['admin', 'self'].includes(value) },
    floppyConfigured: { type: Boolean, default: true },
  },
  data() {
    return {
      uid: nextId++,
      mediaUsers: [],
      isLoading: false,
      loadError: null,
      editingKey: '',
      token: '',
      busy: false,
      saveError: null,
      emptyClass: 'm-0 flex items-center gap-2 rounded-ctl bg-white/3 p-3 text-[0.85rem] text-ink-4',
    };
  },
  computed: {
    isSelfMode() {
      return this.mode === 'self';
    },
  },
  watch: {
    floppyConfigured: { immediate: true, handler(on) { if (on) this.load(); } },
  },
  methods: {
    rowKey(user) {
      return `${user.provider}:${user.external_user_id}`;
    },
    needsReauth(user) {
      return user.floppy?.status === 'needs_reauth';
    },
    statusLabel(user) {
      if (this.needsReauth(user)) return 'Token rejected by Floppy — replace it';
      return user.floppy?.connected ? 'Linked' : 'Not linked';
    },
    async load() {
      this.isLoading = true;
      this.loadError = null;
      try {
        const { data } = this.isSelfMode ? await getMyFloppyStatus() : await listFloppyMediaUsers();
        this.mediaUsers = data.media_users || (data.floppy ? [{ provider: 'me', external_user_id: 'me', floppy: data.floppy }] : []);
      } catch (error) {
        this.mediaUsers = [];
        // A 404 in self mode just means no media account is linked yet.
        if (error.response?.status !== 404) this.loadError = error.response?.data?.message || 'Could not load Floppy status';
      } finally {
        this.isLoading = false;
      }
    },
    startEdit(user) {
      this.editingKey = this.rowKey(user);
      this.token = '';
      this.saveError = null;
      this.$nextTick(() => this.$refs.tokenInput?.[0]?.focus());
    },
    cancelEdit() {
      this.editingKey = '';
      this.token = '';
      this.saveError = null;
    },
    async save(user) {
      if (!this.token.trim()) {
        this.saveError = 'Enter the Floppy app token.';
        return;
      }
      this.busy = true;
      this.saveError = null;
      try {
        if (this.isSelfMode) await saveMyFloppyToken(this.token.trim());
        else await saveMediaUserFloppyToken(user.provider, user.external_user_id, this.token.trim());
        this.cancelEdit();
        await this.load();
      } catch (error) {
        this.saveError = error.response?.data?.message || 'Could not save the token';
      } finally {
        this.busy = false;
      }
    },
    async unlink(user) {
      this.busy = true;
      try {
        if (this.isSelfMode) await unlinkMyFloppy();
        else await unlinkMediaUserFloppy(user.provider, user.external_user_id);
        await this.load();
      } catch (error) {
        this.loadError = error.response?.data?.message || 'Could not unlink Floppy';
      } finally {
        this.busy = false;
      }
    },
  },
};
</script>
