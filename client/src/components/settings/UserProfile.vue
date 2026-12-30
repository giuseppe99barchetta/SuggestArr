<template>
  <div class="flex flex-col gap-5" data-profile-page>
    <PageHeader title="My profile" subtitle="Your account, preferences, API keys and the accounts SuggestArr learns from." />

    <div class="grid gap-5 lg:grid-cols-2">
      <div class="flex min-w-0 flex-col gap-5">
        <SectionCard icon="fas fa-user-circle" title="Account" description="The name you sign in with and your password.">
          <div class="flex items-center gap-4">
            <UserAvatar :user="profileUser" class="h-16 w-16 shrink-0 text-[4rem]" />
            <div class="min-w-0 flex-1">
              <form v-if="editingName" class="flex gap-2" @submit.prevent="saveUsername">
                <label class="sr-only" for="newUsername">New username</label>
                <input id="newUsername" ref="usernameInput" v-model="usernameForm.value" type="text" class="ui-input" maxlength="64" :disabled="isSavingUsername" @keydown.esc="cancelRename" />
                <button type="submit" class="ui-btn-primary shrink-0" :disabled="isSavingUsername || !usernameForm.value.trim() || usernameForm.value.trim() === profileUser?.username">
                  <i v-if="isSavingUsername" aria-hidden="true" class="fas fa-spinner fa-spin"></i>Save
                </button>
                <button type="button" class="ui-btn shrink-0" :disabled="isSavingUsername" @click="cancelRename">Cancel</button>
              </form>
              <div v-else class="flex min-w-0 items-center gap-1">
                <p class="m-0 truncate text-lg font-bold text-ink">{{ profileUser?.username }}</p>
                <button type="button" class="inline-flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-[8px] border-0 bg-transparent text-ink-3 hover:bg-raised hover:text-ink" aria-label="Rename" title="Rename" @click="startRename">
                  <i aria-hidden="true" class="fas fa-pen text-xs"></i>
                </button>
              </div>
              <p class="m-0 mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs text-ink-3">
                <span><i aria-hidden="true" :class="profileUser?.role === 'admin' ? 'fas fa-shield-alt' : 'fas fa-user'" class="mr-1"></i>{{ profileUser?.role === 'admin' ? 'Administrator' : 'User' }}</span>
                <span v-if="currentLink"><i aria-hidden="true" :class="providerIcon" class="mr-1"></i>Linked to {{ providerLabel }}</span>
              </p>
            </div>
          </div>
          <p v-if="usernameError" role="alert" class="ui-alert-bad mt-3">{{ usernameError }}</p>
          <p v-if="usernameSuccess" role="status" class="ui-alert-good mt-3">{{ usernameSuccess }}</p>

          <div class="mt-5 flex items-center justify-between gap-3 border-t border-edge pt-5">
            <div>
              <h3 class="m-0 text-sm font-bold text-ink">Password</h3>
              <p class="m-0 mt-0.5 text-xs text-ink-4">At least 8 characters.</p>
            </div>
            <button v-if="!passwordOpen" type="button" class="ui-btn shrink-0" @click="openPassword"><i aria-hidden="true" class="fas fa-lock"></i>Change</button>
          </div>
          <p v-if="passwordSuccess && !passwordOpen" role="status" class="ui-alert-good mt-3">{{ passwordSuccess }}</p>
          <form v-if="passwordOpen" class="mt-4 flex flex-col gap-3" @submit.prevent="savePassword">
            <label class="ui-label">Current password<input id="currentPassword" ref="currentPasswordInput" v-model="passwordForm.current" :type="showPasswords ? 'text' : 'password'" class="ui-input" autocomplete="current-password" :disabled="isSavingPassword" /></label>
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="ui-label">New password<input id="newPassword" v-model="passwordForm.new" :type="showPasswords ? 'text' : 'password'" class="ui-input" placeholder="At least 8 characters" autocomplete="new-password" :disabled="isSavingPassword" /></label>
              <label class="ui-label">Confirm new password<input id="confirmPassword" v-model="passwordForm.confirm" :type="showPasswords ? 'text' : 'password'" class="ui-input" autocomplete="new-password" :disabled="isSavingPassword" :aria-invalid="passwordMismatch" :aria-describedby="passwordMismatch ? 'password-mismatch' : null" /></label>
            </div>
            <p v-if="passwordMismatch" id="password-mismatch" class="m-0 text-xs text-bad">Passwords don't match.</p>
            <label class="flex cursor-pointer items-center gap-2 self-start text-xs text-ink-3"><input v-model="showPasswords" type="checkbox" />Show passwords</label>
            <p v-if="passwordError" role="alert" class="ui-alert-bad">{{ passwordError }}</p>
            <div class="flex gap-2">
              <button type="submit" class="ui-btn-primary" :disabled="isSavingPassword || passwordMismatch || !passwordForm.current || !passwordForm.new || !passwordForm.confirm">
                <i v-if="isSavingPassword" aria-hidden="true" class="fas fa-spinner fa-spin"></i>{{ isSavingPassword ? 'Saving…' : 'Change password' }}
              </button>
              <button type="button" class="ui-btn" :disabled="isSavingPassword" @click="closePassword">Cancel</button>
            </div>
          </form>
        </SectionCard>

        <SectionCard icon="fas fa-bell" title="Notifications" description="Choose where to receive alerts. Keep your Telegram destination saved to receive rating prompts there.">
          <form class="flex flex-col gap-3" @submit.prevent="saveNotify">
            <div role="radiogroup" aria-label="Service" class="grid grid-cols-3 gap-2">
              <label v-for="option in notifyFormats" :key="option.value" class="flex cursor-pointer items-center justify-center gap-2 rounded-ctl border px-3 py-2.5 text-sm font-semibold has-[:focus-visible]:outline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-brand-ink" :class="notify.format === option.value ? 'border-brand-ink bg-brand-soft text-brand-ink' : 'border-edge-strong text-ink-2 hover:border-ink-4'">
                <input v-model="notify.format" type="radio" name="notify-format" :value="option.value" class="sr-only" :disabled="notifyBusy" />
                <i aria-hidden="true" :class="option.icon"></i>{{ option.label }}
              </label>
            </div>
            <label class="ui-label">{{ notifyFormat.urlLabel }}
              <input v-model.trim="notify.url" type="url" class="ui-input" :placeholder="notifyFormat.placeholder" maxlength="500" required :disabled="notifyBusy" />
              <span class="text-xs font-normal text-ink-4">{{ notifyFormat.hint }}</span>
            </label>
            <BaseCheckbox v-model="notify.availability_enabled" label="Notify me when a request is ready to watch" description="Turning this off leaves rating prompts unchanged." :disabled="notifyBusy" />
            <div class="flex flex-wrap gap-2">
              <button type="submit" class="ui-btn-primary" :disabled="notifyBusy || !notify.url">Save</button>
              <template v-if="notifySaved">
                <button type="button" class="ui-btn" :disabled="notifyBusy" @click="testNotify"><i aria-hidden="true" class="fas fa-paper-plane"></i>Send test</button>
                <button type="button" class="ui-btn border-0 bg-transparent text-ink-3 hover:text-bad" :disabled="notifyBusy" @click="removeNotify">Remove destination</button>
              </template>
            </div>
            <p v-if="notifyError" role="alert" class="ui-alert-bad">{{ notifyError }}</p>
            <p v-if="notifySuccess" role="status" class="ui-alert-good">{{ notifySuccess }}</p>
          </form>
        </SectionCard>

        <SectionCard icon="fas fa-star-half-alt" title="Rate what you watch" description="Get a message a while after you finish a title, with buttons 1 to 10. One tap saves the rating.">
          <form class="flex flex-col gap-3" @submit.prevent="saveRatingPrompt">
            <div role="radiogroup" aria-label="Where to ask" class="grid grid-cols-2 gap-2">
              <label v-for="option in ratingChannels" :key="option.value" class="flex cursor-pointer items-center justify-center gap-2 rounded-ctl border px-3 py-2.5 text-sm font-semibold has-[:focus-visible]:outline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-brand-ink" :class="ratingPrompt.channel === option.value ? 'border-brand-ink bg-brand-soft text-brand-ink' : 'border-edge-strong text-ink-2 hover:border-ink-4'">
                <input v-model="ratingPrompt.channel" type="radio" name="rating-channel" :value="option.value" class="sr-only" :disabled="ratingPromptBusy" />
                <i aria-hidden="true" :class="option.icon"></i>{{ option.label }}
              </label>
            </div>
            <template v-if="ratingPrompt.channel === 'discord'">
              <label class="ui-label">Bot token
                <input v-model.trim="discordToken" type="password" autocomplete="off" class="ui-input" maxlength="120" :placeholder="ratingPrompt.discord.has_token ? 'Saved. Type a new token to replace it' : 'Bot token from the Developer Portal'" :disabled="ratingPromptBusy" />
              </label>
              <label class="ui-label">Application public key
                <input v-model.trim="ratingPrompt.discord.public_key" type="text" autocomplete="off" class="ui-input" maxlength="64" placeholder="64 hexadecimal characters" :disabled="ratingPromptBusy" />
              </label>
              <label class="ui-label">Your Discord user ID
                <input v-model.trim="ratingPrompt.discord.user_id" type="text" inputmode="numeric" autocomplete="off" class="ui-input" maxlength="20" placeholder="Turn on Developer Mode, right-click yourself, Copy User ID" :disabled="ratingPromptBusy" />
              </label>
              <label class="ui-label">Interactions Endpoint URL
                <input :value="discordEndpoint" type="text" readonly class="ui-input" @focus="$event.target.select()" />
                <span class="text-xs font-normal text-ink-4">Save these settings first, then paste this URL in the Developer Portal under General Information. Discord must be able to reach it over HTTPS. The bot must be able to message you directly.</span>
              </label>
            </template>
            <label class="flex items-center gap-2 text-sm font-semibold text-ink-2">
              <input v-model="ratingPrompt.enabled" type="checkbox" :disabled="ratingPromptBusy || !ratingPromptEditable" />
              Ask me to rate what I watched
            </label>
            <label class="ui-label">Wait this many hours after I watch it (0 to 48)
              <input v-model.number="ratingPrompt.delay_hours" type="number" min="0" max="48" step="1" class="ui-input" required :disabled="ratingPromptBusy" />
              <span class="text-xs font-normal text-ink-4">Movies are asked once; a show is asked once, not per episode. Titles you already rated are skipped. Use a bot only SuggestArr uses, in a private chat with you.</span>
            </label>
            <label class="ui-label">Ask about a show
              <select v-model="ratingPrompt.series_when" class="ui-input" :disabled="ratingPromptBusy">
                <option value="library">When I have watched every episode in the library</option>
                <option value="ended">Only once it has ended and I have watched all of it</option>
              </select>
              <span class="text-xs font-normal text-ink-4">Specials do not count. "Ended" means ended or canceled on TMDB.</span>
            </label>
            <p v-if="!ratingPrompt.available && ratingPrompt.reason" class="text-xs text-ink-3">{{ ratingPrompt.reason }}</p>
            <div class="flex flex-wrap gap-2">
              <button type="submit" class="ui-btn-primary" :disabled="ratingPromptBusy">Save</button>
              <button v-if="ratingPrompt.channel === 'discord'" type="button" class="ui-btn" :disabled="ratingPromptBusy || !ratingPrompt.discord.has_token" @click="testRatingPrompt"><i aria-hidden="true" class="fas fa-paper-plane"></i>Send test message</button>
            </div>
            <p v-if="ratingPromptError" role="alert" class="ui-alert-bad">{{ ratingPromptError }}</p>
            <p v-if="ratingPromptSuccess" role="status" class="ui-alert-good">{{ ratingPromptSuccess }}</p>
          </form>
        </SectionCard>

        <SectionCard icon="fas fa-user-friends" title="AI Search sharing" description="Let other accounts include you when they search for several people at once.">
          <div class="flex flex-col gap-2">
            <button type="button" role="switch" :aria-checked="aiSearchShareable ? 'true' : 'false'" :disabled="isSavingSharing" class="flex cursor-pointer items-center gap-3 rounded-ctl border border-edge bg-panel-2 p-3 text-left hover:border-edge-strong disabled:cursor-not-allowed disabled:opacity-60" @click="saveSharing">
              <span class="flex min-w-0 flex-1 flex-col gap-0.5">
                <span class="text-sm font-semibold text-ink">Allow others to include me in AI Search</span>
                <span class="text-xs leading-snug text-ink-4">Your recent watches and ratings (titles only) guide their picks and are sent to the AI provider. A reason shown to them may mention a title you watched or rated.</span>
              </span>
              <ToggleTrack :on="aiSearchShareable" />
            </button>
            <p v-if="sharingError" role="alert" class="ui-alert-bad">{{ sharingError }}</p>
          </div>
        </SectionCard>

        <SectionCard icon="fas fa-language" title="Title language" description="Titles and descriptions of suggestions and requests are shown in this language.">
          <form class="flex flex-col gap-3" @submit.prevent="saveLanguage">
            <div class="flex gap-2">
              <label class="sr-only" for="titleLanguage">Language</label>
              <select id="titleLanguage" v-model="languageForm.value" class="ui-input" :disabled="isSavingLanguage">
                <option v-for="option in languageChoices" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <button type="submit" class="ui-btn shrink-0" :disabled="isSavingLanguage">
                <i v-if="isSavingLanguage" aria-hidden="true" class="fas fa-spinner fa-spin"></i>{{ isSavingLanguage ? 'Saving…' : 'Save' }}
              </button>
            </div>
            <p v-if="!languageForm.value && displayLanguage" class="m-0 text-xs text-ink-4">Currently shown in {{ displayLanguageLabel }}.</p>
            <p v-if="languageError" role="alert" class="ui-alert-bad">{{ languageError }}</p>
            <p v-if="languageSuccess" role="status" class="ui-alert-good">{{ languageSuccess }}</p>
          </form>
        </SectionCard>
      </div>

      <div class="flex min-w-0 flex-col gap-5">
        <SectionCard icon="fas fa-adjust" title="Appearance" description="Saved in this browser. System follows your device's light or dark setting.">
          <div role="radiogroup" aria-label="Theme" class="grid grid-cols-3 gap-2">
            <label v-for="option in themeOptions" :key="option.value" class="flex cursor-pointer items-center justify-center gap-2 rounded-ctl border px-3 py-2.5 text-sm font-semibold has-[:focus-visible]:outline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-brand-ink" :class="themeChoice === option.value ? 'border-brand-ink bg-brand-soft text-brand-ink' : 'border-edge-strong text-ink-2 hover:border-ink-4'">
              <input v-model="themeChoice" type="radio" name="theme" :value="option.value" class="sr-only" @change="chooseTheme(option.value)" />
              <i aria-hidden="true" :class="option.icon"></i>{{ option.label }}
            </label>
          </div>
        </SectionCard>

        <SectionCard icon="fas fa-inbox" title="Requests" description="Saved in this browser.">
          <button type="button" role="switch" :aria-checked="confirmReject ? 'true' : 'false'" class="flex cursor-pointer items-center gap-3 rounded-ctl border border-edge bg-panel-2 p-3 text-left hover:border-edge-strong" @click="toggleConfirmReject">
            <span class="flex min-w-0 flex-1 flex-col gap-0.5">
              <span class="text-sm font-semibold text-ink">Confirm before rejecting</span>
              <span class="text-xs leading-snug text-ink-4">Ask before a single request is rejected from its card, the R key or a swipe. Rejecting several at once always asks.</span>
            </span>
            <ToggleTrack :on="confirmReject" />
          </button>
        </SectionCard>

        <UserAiProvider v-if="canManageAi && profileUser?.role !== 'admin'" />

        <ApiKeysPanel class="flex-1" />
      </div>
    </div>

    <SectionCard v-if="isLinkableService" icon="fas fa-link" title="Linked accounts" description="SuggestArr reads your watch history from these accounts to personalise suggestions.">
      <div class="flex flex-col gap-3">
        <div class="flex min-w-0 flex-col gap-3 rounded-ctl border border-edge bg-panel-2 p-4">
          <div class="flex items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-ctl bg-raised text-ink-2"><i aria-hidden="true" :class="providerIcon"></i></span>
            <span class="flex min-w-0 flex-1 flex-col">
              <span class="text-sm font-bold text-ink">{{ providerLabel }}</span>
              <span v-if="currentLink" class="truncate text-xs text-ink-3"><i aria-hidden="true" class="fas fa-check-circle mr-1 text-good"></i>Linked as {{ currentLink.external_username }}</span>
              <span v-else class="text-xs text-ink-4">Not linked</span>
            </span>
            <button v-if="currentLink" type="button" class="ui-btn h-9 px-3 text-[0.8125rem]" :disabled="isUnlinking || isLinking" @click="unlinkAccount">
              <i aria-hidden="true" :class="isUnlinking ? 'fas fa-spinner fa-spin' : 'fas fa-unlink'"></i>Unlink
            </button>
          </div>

          <template v-if="isPlexService || !currentLink">
            <div v-if="isPlexService" class="flex flex-col gap-3">
              <p v-if="!currentLink" class="m-0 text-[0.8125rem] text-ink-3">Sign in with Plex in a new window to link your account.</p>
              <p v-if="linkError" role="alert" class="ui-alert-bad">{{ linkError }}</p>
              <button type="button" class="self-start" :class="currentLink ? 'ui-btn' : 'ui-btn-primary'" :disabled="isLinking || isUnlinking" @click="linkPlexWithOAuth">
                <i aria-hidden="true" :class="isLinking ? 'fas fa-spinner fa-spin' : 'fas fa-link'"></i>{{ isLinking ? 'Waiting for Plex…' : currentLink ? 'Reconnect Plex account' : 'Link Plex account' }}
              </button>
            </div>

            <form v-else class="flex flex-col gap-3" @submit.prevent="linkAccount">
              <label v-if="isDirectoryBackedService" class="ui-label">
                Your {{ providerLabel }} user
                <select id="linkServerUser" v-model="selectedServerUserId" class="ui-input" :disabled="isLinking || isLoadingServerUsers">
                  <option value="" disabled>{{ isLoadingServerUsers ? `Loading ${providerLabel} users…` : 'Select your account' }}</option>
                  <option v-for="option in serverUserOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
                </select>
              </label>
              <label v-else class="ui-label">
                {{ providerLabel }} username
                <input id="linkUsername" v-model="linkForm.username" type="text" class="ui-input" autocomplete="username" :disabled="isLinking" />
              </label>
              <label class="ui-label">
                {{ providerLabel }} password
                <input id="linkPassword" v-model="linkForm.password" type="password" class="ui-input" autocomplete="current-password" :disabled="isLinking" />
              </label>
              <p v-if="linkError" role="alert" class="ui-alert-bad">{{ linkError }}</p>
              <button type="submit" class="ui-btn-primary self-start" :disabled="isLinking || !canSubmitLink">
                <i aria-hidden="true" :class="isLinking ? 'fas fa-spinner fa-spin' : 'fas fa-link'"></i>{{ isLinking ? 'Linking…' : `Link ${providerLabel} account` }}
              </button>
            </form>
          </template>
        </div>

        <div class="flex min-w-0 flex-col gap-3 rounded-ctl border border-edge bg-panel-2 p-4">
          <TraktMediaUsers mode="self" :trakt-configured="isTraktAppConfigured" />
        </div>

        <div class="flex min-w-0 flex-col gap-3 rounded-ctl border border-edge bg-panel-2 p-4">
          <SimklMediaUsers mode="self" :simkl-configured="isSimklAppConfigured" />
        </div>

        <div class="flex min-w-0 flex-col gap-3 rounded-ctl border border-edge bg-panel-2 p-4">
          <FloppyMediaUsers mode="self" :floppy-configured="isFloppyConfigured" />
        </div>
      </div>
    </SectionCard>

    <SectionCard v-if="!isLinkableService && hasProviderContext" icon="fas fa-plug" title="Linked accounts" description="No linkable media server is configured yet. An admin must set up Jellyfin, Emby or Plex in Connections first." />

    <RecapPreferences v-if="profileUser?.role === 'admin'" />
  </div>
</template>

<script>
import RecapPreferences from '@/components/recap/RecapPreferences.vue';
import PageHeader from '@/components/ui/PageHeader.vue';
import axios from 'axios';
import { useAuth } from '@/composables/useAuth';
import {
  getMediaServerUsers,
  getMyLinks,
  linkJellyfinIntegration,
  linkEmbyIntegration,
  plexOAuthPoll,
  plexOAuthStart,
  unlinkProvider,
  updateMyProfile,
  getMyNotifications,
  saveMyNotifications,
  deleteMyNotifications,
  testMyNotifications,
  getMyRatingPrompts,
  saveMyRatingPrompts,
  testMyRatingPrompts,
} from '@/api/api';
import { CHAT_FORMATS } from '@/utils/notificationFormats.js';
import { discordEndpointUrl } from '@/utils/discordEndpoint.js';
import SectionCard from '@/components/ui/SectionCard.vue';
import BaseCheckbox from '@/components/common/BaseCheckbox.vue';
import ToggleTrack from '@/components/common/ToggleTrack.vue';
import TraktMediaUsers from './TraktMediaUsers.vue';
import SimklMediaUsers from './SimklMediaUsers.vue';
import FloppyMediaUsers from './FloppyMediaUsers.vue';
import ApiKeysPanel from './ApiKeysPanel.vue';
import UserAiProvider from './UserAiProvider.vue';
import UserAvatar from '@/components/ui/UserAvatar.vue';
import { refreshUserAvatar } from '@/composables/useUserAvatar';
import { languageOptions, languagePayload } from '@/utils/titleLanguage.js';
import { readThemeChoice, setThemeChoice } from '@/utils/theme.js';
import { confirmsReject, setConfirmsReject } from '@/utils/requestApproval.js';

const PROVIDER_META = {
  jellyfin: { label: 'Jellyfin', icon: 'fas fa-server' },
  emby:     { label: 'Emby',     icon: 'fas fa-server' },
  plex:     { label: 'Plex',     icon: 'fas fa-play-circle' },
};

const DEFAULT_NOTIFICATION = { format: 'discord', url: '', availability_enabled: true };

export default {
  name: 'UserProfile',
  emits: ['profile-updated'],

  components: { PageHeader, SectionCard, BaseCheckbox, ToggleTrack, TraktMediaUsers, SimklMediaUsers, FloppyMediaUsers, ApiKeysPanel, UserAiProvider, RecapPreferences, UserAvatar },

  // The dashboard shell passes props this page does not declare.
  inheritAttrs: false,

  props: {
    currentUser: Object,
    config: Object,
    isLoading: Boolean,
  },

  setup() {
    const { currentUser: authUser, accessToken } = useAuth();
    return { authUser, accessToken };
  },

  data() {
    return {
      themeChoice: readThemeChoice(),
      confirmReject: confirmsReject(),
      notifyFormats: CHAT_FORMATS,
      notify: { ...DEFAULT_NOTIFICATION },
      notifySaved: false,
      notifyBusy: true,
      notifyError: '',
      notifySuccess: '',
      ratingChannels: [
        { value: 'telegram', label: 'Telegram', icon: 'fab fa-telegram-plane' },
        { value: 'discord', label: 'Discord', icon: 'fab fa-discord' },
      ],
      ratingPrompt: { enabled: false, delay_hours: 12, series_when: 'library', channel: 'telegram', discord: { public_key: '', user_id: '', has_token: false }, available: false, reason: '' },
      discordToken: '',
      ratingPromptBusy: false,
      ratingPromptSavedEnabled: false,
      ratingPromptError: '',
      ratingPromptSuccess: '',
      themeOptions: [
        { value: 'system', label: 'System', icon: 'fas fa-desktop' },
        { value: 'light', label: 'Light', icon: 'fas fa-sun' },
        { value: 'dark', label: 'Dark', icon: 'fas fa-moon' },
      ],
      // Account form state
      usernameForm: { value: '' },
      passwordForm: { current: '', new: '', confirm: '' },
      isSavingUsername: false,
      isSavingPassword: false,
      editingName: false,
      passwordOpen: false,
      showPasswords: false,
      usernameError: null,
      usernameSuccess: null,
      passwordError: null,
      passwordSuccess: null,

      // Linked accounts
      links: [],

      // Jellyfin / Emby users fetched from API
      serverUsers: [],
      selectedServerUserId: '',
      isLoadingServerUsers: false,

      // Provider availability for non-admin users
      configStatus: {
        selected_service: '',
        trakt_app_configured: false,
        simkl_app_configured: false,
      },

      // Credential-based link form
      linkForm: { username: '', password: '' },

      // Linking / unlinking state
      isLinking: false,
      isUnlinking: false,
      linkError: null,

      // Title language
      languages: [],
      aiSearchShareable: true,
      isSavingSharing: false,
      sharingError: null,
      languageForm: { value: '' },
      displayLanguage: '',
      isSavingLanguage: false,
      languageError: null,
      languageSuccess: null,

    };
  },

  computed: {
    // Only the "ask me" switch is gated: setup fields stay open so credentials can be saved first, and a
    // saved-on setting can always be switched off, even when the destination or link behind it is gone.
    ratingPromptEditable() {
      return this.ratingPrompt.available || this.ratingPromptSavedEnabled;
    },
    discordEndpoint() {
      return discordEndpointUrl(window.location.origin, axios.defaults.baseURL);
    },
    notifyFormat() {
      return CHAT_FORMATS.find(option => option.value === this.notify.format) || CHAT_FORMATS[0];
    },
    passwordMismatch() {
      return !!this.passwordForm.confirm && this.passwordForm.new !== this.passwordForm.confirm;
    },
    profileUser() {
      return this.currentUser || this.authUser;
    },
    canManageAi() {
      return this.profileUser?.role === 'admin' || !!this.profileUser?.can_manage_ai;
    },
    languageChoices() {
      return languageOptions(this.languages);
    },

    displayLanguageLabel() {
      const match = this.languageChoices.find(option => option.value === this.displayLanguage);
      return match ? match.label : this.displayLanguage;
    },

    selectedService() {
      return (
        this.config?.SELECTED_SERVICE
        || this.configStatus?.selected_service
        || ''
      ).toLowerCase();
    },

    isLinkableService() {
      return ['jellyfin', 'emby', 'plex'].includes(this.selectedService);
    },

    isDirectoryBackedService() {
      return ['jellyfin', 'emby'].includes(this.selectedService);
    },

    isPlexService() {
      return this.selectedService === 'plex';
    },

    hasProviderContext() {
      return this.config?.SELECTED_SERVICE !== undefined
        || this.configStatus?.selected_service !== undefined;
    },

    providerLabel() {
      return PROVIDER_META[this.selectedService]?.label || '';
    },

    providerIcon() {
      return PROVIDER_META[this.selectedService]?.icon || 'fas fa-server';
    },

    currentLink() {
      return this.links.find(l => l.provider === this.selectedService) || null;
    },

    isTraktAppConfigured() {
      return !!this.config?.TRAKT_CLIENT_ID || this.configStatus?.trakt_app_configured === true;
    },

    isFloppyConfigured() {
      return !!this.config?.FLOPPY_URL || this.configStatus?.floppy_configured === true;
    },

    isSimklAppConfigured() {
      return !!this.config?.SIMKL_CLIENT_ID || this.configStatus?.simkl_app_configured === true;
    },

    serverUserOptions() {
      return this.serverUsers.map((user) => ({
        label: user.name,
        value: user.id,
      }));
    },

    selectedServerUser() {
      // A native <select> hands back strings; Plex ids are numbers.
      return this.serverUsers.find((user) => String(user.id) === String(this.selectedServerUserId)) || null;
    },

    canSubmitLink() {
      if (this.isPlexService) {
        return true;
      }

      if (!this.linkForm.password) {
        return false;
      }

      if (this.isDirectoryBackedService) {
        return !!this.selectedServerUserId;
      }

      return !!this.linkForm.username.trim();
    },
  },

  async mounted() {
    this.loadNotify();
    this.loadRatingPrompt();
    this.loadLanguage();
    await this.loadConfigStatus();
    await this.loadLinks();
    await this.loadServerUsers();
  },

  watch: {
    selectedService: {
      immediate: false,
      async handler() {
        this.linkError = null;
        this.linkForm.username = '';
        this.linkForm.password = '';
        this.selectedServerUserId = '';
        this.serverUsers = [];
        await this.loadServerUsers();
      },
    },
  },

  methods: {
    toggleConfirmReject() {
      this.confirmReject = !this.confirmReject;
      setConfirmsReject(this.confirmReject);
    },

    chooseTheme(choice) {
      setThemeChoice(choice);
    },
    // ── Personal notifications ─────────────────────────────────────────────
    async loadNotify() {
      try {
        const { data } = await getMyNotifications();
        if (data.url) {
          this.notify = { format: data.format, url: data.url, availability_enabled: data.availability_enabled !== false };
          this.notifySaved = true;
        }
      } catch {
        // The card stays usable for setting a destination.
      } finally {
        this.notifyBusy = false;
      }
    },
    async runNotify(action, success) {
      this.notifyBusy = true;
      this.notifyError = '';
      this.notifySuccess = '';
      try {
        await action();
        this.notifySuccess = success;
      } catch (error) {
        this.notifyError = error.response?.data?.error || 'Something went wrong. Try again.';
      } finally {
        this.notifyBusy = false;
      }
    },
    saveNotify() {
      return this.runNotify(async () => {
        await saveMyNotifications(this.notify);
        this.notifySaved = true;
        await this.loadRatingPrompt();
      }, 'Saved. Use "Send test" to check it arrives.');
    },
    testNotify() {
      return this.runNotify(testMyNotifications, 'Test sent; it should arrive within a minute.');
    },
    removeNotify() {
      return this.runNotify(async () => {
        await deleteMyNotifications();
        this.notify = { ...DEFAULT_NOTIFICATION };
        this.notifySaved = false;
        await this.loadRatingPrompt();
      }, 'Destination removed.');
    },
    // ── Rating prompts ─────────────────────────────────────────────────────
    async loadRatingPrompt() {
      try {
        const { data } = await getMyRatingPrompts();
        this.ratingPrompt = data;
        this.ratingPromptSavedEnabled = data.enabled;
        this.discordToken = '';
      } catch {
        // The card stays disabled when the settings cannot be read.
      }
    },
    async testRatingPrompt() {
      this.ratingPromptBusy = true;
      this.ratingPromptError = '';
      this.ratingPromptSuccess = '';
      try {
        await testMyRatingPrompts();
        this.ratingPromptSuccess = 'Test message sent. Check your Discord DMs.';
      } catch (error) {
        this.ratingPromptError = error.response?.data?.error || 'Something went wrong. Try again.';
      } finally {
        this.ratingPromptBusy = false;
      }
    },
    async saveRatingPrompt() {
      this.ratingPromptBusy = true;
      this.ratingPromptError = '';
      this.ratingPromptSuccess = '';
      try {
        const discord = this.ratingPrompt.channel === 'discord'
          ? { public_key: this.ratingPrompt.discord.public_key, user_id: this.ratingPrompt.discord.user_id, ...(this.discordToken ? { bot_token: this.discordToken } : {}) }
          : undefined;
        await saveMyRatingPrompts({ enabled: this.ratingPrompt.enabled, delay_hours: this.ratingPrompt.delay_hours, series_when: this.ratingPrompt.series_when, channel: this.ratingPrompt.channel, discord });
        this.ratingPromptSavedEnabled = this.ratingPrompt.enabled;
        await this.loadRatingPrompt();
        this.ratingPromptSuccess = this.ratingPrompt.enabled ? 'Saved. You will be asked about titles you watch from now on.' : 'Rating prompts are off.';
      } catch (error) {
        this.ratingPromptError = error.response?.data?.error || 'Something went wrong. Try again.';
      } finally {
        this.ratingPromptBusy = false;
      }
    },
    // ── Title language ─────────────────────────────────────────────────────

    async loadLanguage() {
      try {
        const [me, list] = await Promise.allSettled([
          axios.get('/api/auth/me', { withCredentials: true, timeout: 10000 }),
          axios.get('/api/tmdb/languages', { timeout: 10000 }),
        ]);
        if (me.status === 'fulfilled') {
          this.languageForm.value = me.value.data?.language || '';
          this.displayLanguage = me.value.data?.display_language || '';
          this.aiSearchShareable = me.value.data?.ai_search_shareable !== false;
        }
        if (list.status === 'fulfilled') this.languages = list.value.data?.languages || [];
      } catch (err) {
        console.error('Failed to load title language', err);
      }
    },

    async saveSharing() {
      this.sharingError = null;
      this.isSavingSharing = true;
      const next = !this.aiSearchShareable;
      try {
        await updateMyProfile({ ai_search_shareable: next });
        this.aiSearchShareable = next;
      } catch (err) {
        this.sharingError = err.response?.data?.error || 'Could not save this setting.';
      } finally {
        this.isSavingSharing = false;
      }
    },

    async saveLanguage() {
      this.languageError = null;
      this.languageSuccess = null;
      this.isSavingLanguage = true;
      try {
        await updateMyProfile(languagePayload(this.languageForm.value));
        this.languageSuccess = 'Language saved.';
        await this.loadLanguage();
      } catch (err) {
        this.languageError = err.response?.data?.error || 'Could not save the language.';
      } finally {
        this.isSavingLanguage = false;
      }
    },

    // ── Links ──────────────────────────────────────────────────────────────

    async loadConfigStatus() {
      try {
        const res = await axios.get('/api/config/status', {
          withCredentials: true,
          timeout: 10000,
        });
        this.configStatus = res.data || { selected_service: '' };
      } catch (err) {
        console.error('Failed to load config status', err);
      }
    },

    async loadLinks(refreshAvatar = false) {
      try {
        const res = await getMyLinks();
        this.links = res.data;
        if (refreshAvatar) refreshUserAvatar(this.profileUser?.id);
        this.loadRatingPrompt(); // availability depends on the media link
      } catch (err) {
        console.error('Failed to load media links', err);
      }
    },

    async loadServerUsers() {
      if (!this.isDirectoryBackedService) {
        this.serverUsers = [];
        this.selectedServerUserId = '';
        return;
      }

      this.isLoadingServerUsers = true;
      try {
        const res = await getMediaServerUsers(this.selectedService);
        this.serverUsers = Array.isArray(res.data) ? res.data : [];
      } catch (err) {
        this.serverUsers = [];
        this.linkError = err.response?.data?.error || `Failed to load ${this.providerLabel} users`;
      } finally {
        this.isLoadingServerUsers = false;
      }
    },

    async linkAccount() {
      if (!this.canSubmitLink) return;
      this.linkError = null;
      this.isLinking = true;
      try {
        const resolvedUsername = this.isDirectoryBackedService
          ? this.selectedServerUser?.name || ''
          : this.linkForm.username.trim();
        const payload = {
          username: resolvedUsername,
          password: this.linkForm.password,
        };

        let response;
        if (this.selectedService === 'jellyfin') {
          response = await linkJellyfinIntegration(payload);
        } else if (this.selectedService === 'emby') {
          response = await linkEmbyIntegration(payload);
        }

        const linkedName = response?.data?.external_username || this.linkForm.username.trim();
        this.$toast.success(`${this.providerLabel} account linked as ${linkedName}`);
        this.linkForm.username = '';
        this.linkForm.password = '';
        this.selectedServerUserId = '';
        await this.loadLinks(true);
      } catch (err) {
        this.linkError = err.response?.data?.error || `Failed to link ${this.providerLabel} account`;
      } finally {
        this.isLinking = false;
      }
    },

    async linkPlexWithOAuth() {
      this.linkError = null;
      this.isLinking = true;
      try {
        const start = await plexOAuthStart();
        const { pin_id: pinId, auth_url: authUrl } = start.data || {};
        if (!pinId || !authUrl) {
          throw new Error('Invalid Plex OAuth response');
        }

        window.open(authUrl, 'plex-oauth', 'width=600,height=760');

        for (let attempt = 0; attempt < 60; attempt += 1) {
          await new Promise(resolve => setTimeout(resolve, 2000));
          const poll = await plexOAuthPoll(pinId);
          if (poll.data?.status === 'linked') {
            const linkedName = poll.data.external_username || 'Plex';
            this.$toast.success(`${this.providerLabel} account linked as ${linkedName}`);
            await this.loadLinks(true);
            return;
          }
        }

        this.linkError = 'Plex authorization timed out. Please try again.';
      } catch (err) {
        this.linkError = err.response?.data?.error || `Failed to link ${this.providerLabel} account`;
      } finally {
        this.isLinking = false;
      }
    },

    async unlinkAccount() {
      this.linkError = null;
      this.isUnlinking = true;
      try {
        await unlinkProvider(this.selectedService);
        this.$toast.success(`${this.providerLabel} account unlinked`);
        await this.loadLinks(true);
      } catch (err) {
        this.$toast.error(err.response?.data?.error || `Failed to unlink ${this.providerLabel}`);
      } finally {
        this.isUnlinking = false;
      }
    },

    // ── Account updates ────────────────────────────────────────────────────

    startRename() {
      this.usernameForm.value = this.profileUser?.username || '';
      this.usernameError = null;
      this.usernameSuccess = null;
      this.editingName = true;
      this.$nextTick(() => this.$refs.usernameInput?.select());
    },

    cancelRename() {
      this.editingName = false;
      this.usernameError = null;
    },

    openPassword() {
      this.passwordSuccess = null;
      this.passwordOpen = true;
      this.$nextTick(() => this.$refs.currentPasswordInput?.focus());
    },

    closePassword() {
      this.passwordOpen = false;
      this.showPasswords = false;
      this.passwordError = null;
      this.passwordForm = { current: '', new: '', confirm: '' };
    },

    async saveUsername() {
      this.usernameError = null;
      this.usernameSuccess = null;
      const newName = this.usernameForm.value.trim();
      if (!newName) return;
      this.isSavingUsername = true;
      try {
        const res = await updateMyProfile({ username: newName });
        // Update singleton auth state so the header reflects the new name immediately.
        if (this.authUser) this.authUser.username = newName;
        if (res.data.access_token) this.accessToken = res.data.access_token;
        this.$emit('profile-updated');
        this.usernameSuccess = 'Username updated.';
        this.usernameForm.value = '';
        this.editingName = false;
      } catch (err) {
        this.usernameError = err.response?.data?.error || 'Failed to update username';
      } finally {
        this.isSavingUsername = false;
      }
    },

    async savePassword() {
      this.passwordError = null;
      this.passwordSuccess = null;
      if (this.passwordForm.new !== this.passwordForm.confirm) {
        this.passwordError = 'New passwords do not match.';
        return;
      }
      this.isSavingPassword = true;
      try {
        await updateMyProfile({
          current_password: this.passwordForm.current,
          new_password: this.passwordForm.new,
        });
        this.closePassword();
        this.passwordSuccess = 'Password changed successfully.';
      } catch (err) {
        this.passwordError = err.response?.data?.error || 'Failed to change password';
      } finally {
        this.isSavingPassword = false;
      }
    },
  },
};
</script>

