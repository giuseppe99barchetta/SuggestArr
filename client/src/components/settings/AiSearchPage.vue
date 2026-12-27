<template>
  <div class="flex flex-col gap-6">
    <PageHeader title="AI Search" subtitle="Search with your AI provider and viewing history, or use optional AAR anime discovery." />

    <AarDiscoveryPanel :disabled="isSearching" @busy="aarSearching = $event" @results="applyAarResults" />

    <div v-if="!llmAvailable" role="alert" class="flex flex-wrap items-center gap-3 rounded-card border border-caution/40 bg-caution/10 px-4 py-3.5">
      <i aria-hidden="true" class="fas fa-exclamation-triangle text-caution"></i>
      <p class="m-0 flex-[1_1_280px] text-sm text-ink-2"><strong class="text-ink">No AI provider configured.</strong> Add one for the history-aware search below, or use AAR anime discovery above with your own key.</p>
      <router-link :to="{ name: 'DashboardTab', params: { tab: 'ai_provider' } }" class="inline-flex h-9 items-center rounded-[8px] bg-caution px-3.5 text-[0.8125rem] font-bold text-on-caution no-underline hover:text-on-caution">Set up AI provider</router-link>
    </div>

    <form class="flex flex-col gap-4 rounded-card border border-edge bg-panel p-4 sm:p-5" :class="{ 'opacity-90': !llmAvailable }" @submit.prevent="runSearch">
      <label class="flex flex-col gap-1.5">
        <span class="sr-only">What do you want to watch?</span>
        <div class="relative">
          <textarea
            ref="queryInput"
            v-model="query"
            :disabled="!llmAvailable || isSearching || aarSearching"
            rows="3"
            :placeholder="showPeoplePicker ? 'A comedy we would both enjoy… type @ to mention someone' : 'A psychological thriller from the 90s with a twist ending… or feel-good anime about friendship'"
            :role="showPeoplePicker ? 'combobox' : null"
            :aria-autocomplete="showPeoplePicker ? 'list' : null"
            :aria-expanded="showPeoplePicker ? (mentionOptions.length ? 'true' : 'false') : null"
            :aria-controls="showPeoplePicker ? 'aiMentionList' : null"
            :aria-activedescendant="mentionOptions.length ? 'aiMention' + mentionOptions[mentionIndex].id : null"
            class="w-full resize-y rounded-ctl border border-edge-strong bg-canvas px-4 py-3 text-[0.9375rem] leading-relaxed text-ink placeholder:text-ink-4 focus:border-brand-ink disabled:cursor-not-allowed"
            @keydown="onQueryKeydown"
            @keyup="onQueryKeyup"
            @input="updateMention"
            @click="updateMention"
            @blur="mention = null"
          ></textarea>
          <ul v-if="mentionOptions.length" id="aiMentionList" role="listbox" aria-label="People" class="absolute inset-x-0 top-full z-10 m-0 mt-1 max-h-48 list-none overflow-auto rounded-ctl border border-edge-strong bg-panel p-1 shadow-lg">
            <li
              v-for="(person, index) in mentionOptions"
              :id="'aiMention' + person.id"
              :key="person.id"
              role="option"
              :aria-selected="index === mentionIndex ? 'true' : 'false'"
              class="cursor-pointer rounded-[8px] px-3 py-2 text-sm text-ink"
              :class="index === mentionIndex ? 'bg-brand-soft text-brand-ink' : 'hover:bg-raised'"
              @mousedown.prevent="chooseMention(person)"
            >{{ person.name }}<span v-if="person.self" class="ml-1.5 text-xs text-ink-4">(you)</span></li>
          </ul>
        </div>
        <span class="self-end text-xs text-ink-4">Enter to search · Shift + Enter for a new line</span>
      </label>

      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-3">
        <div role="radiogroup" aria-label="Media type" class="flex rounded-ctl border border-edge-strong bg-canvas p-1">
          <button
            v-for="option in mediaTypeOptions"
            :key="option.value"
            type="button"
            role="radio"
            :aria-checked="mediaType === option.value ? 'true' : 'false'"
            :disabled="isSearching"
            class="inline-flex h-9 cursor-pointer items-center gap-2 rounded-[8px] border-0 px-3.5 text-[0.8125rem] font-semibold"
            :class="mediaType === option.value ? 'bg-raised text-ink' : 'bg-transparent text-ink-3 hover:text-ink'"
            @click="mediaType = option.value"
          >
            <i aria-hidden="true" :class="option.icon"></i>{{ option.label }}
          </button>
        </div>
        <template v-if="showPeoplePicker">
        <div role="group" aria-labelledby="aiPeopleLabel" class="flex flex-wrap items-center gap-1 rounded-ctl border border-edge-strong bg-canvas p-1">
          <span id="aiPeopleLabel" class="inline-flex h-9 items-center gap-2 px-2.5 text-[0.8125rem] font-semibold text-ink-4"><i aria-hidden="true" class="fas fa-user-friends"></i>For</span>
          <button
            v-for="person in people"
            :key="person.id"
            type="button"
            :aria-pressed="isPersonSelected(person.id) ? 'true' : 'false'"
            :disabled="isSearching || (!isPersonSelected(person.id) && selectedPeople.length >= maxPeople)"
            class="inline-flex h-9 cursor-pointer items-center gap-2 rounded-[8px] border-0 px-3.5 text-[0.8125rem] font-semibold disabled:cursor-not-allowed disabled:opacity-50"
            :class="isPersonSelected(person.id) ? 'bg-raised text-ink' : 'bg-transparent text-ink-3 hover:text-ink'"
            @click="togglePerson(person.id)"
          >
            <i aria-hidden="true" :class="isPersonSelected(person.id) ? 'fas fa-check text-brand-ink' : 'fas fa-plus'" class="text-[0.6875rem]"></i>{{ person.self ? 'You' : person.name }}
          </button>
        </div>
        <p role="status" aria-live="polite" class="m-0 text-xs text-ink-4">{{ peopleHint }}</p>
        </template>
        </div>
        <button type="submit" class="inline-flex h-[42px] cursor-pointer items-center gap-2 rounded-ctl border-0 bg-brand px-5 text-sm font-bold text-white disabled:cursor-not-allowed disabled:opacity-50" :disabled="!llmAvailable || isSearching || aarSearching || !query.trim()">
          <i aria-hidden="true" :class="isSearching ? 'fas fa-spinner fa-spin' : 'fas fa-magic'"></i>{{ isSearching ? 'Searching…' : 'Search' }}
        </button>
      </div>
      <details class="group border-t border-edge pt-3">
        <summary class="flex cursor-pointer list-none items-center gap-2 text-sm font-semibold text-ink-3 hover:text-ink">
          <i aria-hidden="true" class="fas fa-chevron-right text-xs transition-transform group-open:rotate-90"></i><span>Search options</span>
          <span v-if="originalLanguage !== 'auto'" class="ml-auto inline-flex min-w-0 max-w-[50%] items-center gap-1.5 rounded-full border border-brand-ink/20 bg-brand-soft/40 px-2.5 py-1 text-xs font-medium text-brand-ink">
            <i aria-hidden="true" class="fas fa-globe shrink-0"></i><span class="truncate">{{ originalLanguageLabel }}</span>
          </span>
        </summary>
        <div class="mt-4 grid gap-3 rounded-ctl border border-edge bg-panel-2 p-3.5 sm:grid-cols-[minmax(0,1fr)_minmax(12rem,18rem)] sm:items-center">
          <label for="aiOriginalLanguage" class="flex items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-ctl bg-brand-soft/50 text-brand-ink"><i aria-hidden="true" class="fas fa-globe"></i></span>
            <span class="flex min-w-0 flex-col gap-1">
              <span id="aiOriginalLanguageLabel" class="text-sm font-semibold text-ink">Original language</span>
              <span id="aiOriginalLanguageHint" class="text-xs leading-relaxed text-ink-4">Choose a title's original language, or let your prompt decide.</span>
            </span>
          </label>
          <div class="flex min-w-0 flex-col gap-2">
            <select id="aiOriginalLanguage" v-model="originalLanguage" class="ui-input" :disabled="!llmAvailable || isSearching || aarSearching || isLoadingLanguages" aria-labelledby="aiOriginalLanguageLabel" aria-describedby="aiOriginalLanguageHint">
              <option value="auto">From prompt</option>
              <option value="any">Any language</option>
              <option v-for="option in originalLanguageOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <p v-if="languageError" role="alert" class="m-0 text-xs text-caution">Could not load languages. <button type="button" class="cursor-pointer border-0 bg-transparent p-0 text-inherit underline" @click="loadLanguages">Try again</button></p>
          </div>
        </div>
        <div class="mt-3 grid gap-2 sm:grid-cols-2">
          <button
            v-for="toggle in toggles"
            :key="toggle.key"
            type="button"
            role="switch"
            :aria-checked="$data[toggle.key] ? 'true' : 'false'"
            class="flex cursor-pointer items-center gap-3 rounded-ctl border border-edge bg-panel-2 p-3 text-left hover:border-edge-strong"
            @click="toggleOption(toggle.key)"
          >
            <span class="flex min-w-0 flex-1 flex-col gap-0.5">
              <span class="text-sm font-semibold text-ink">{{ toggle.title }}</span>
              <span class="text-xs leading-snug text-ink-4">{{ toggle.hint }}</span>
            </span>
            <ToggleTrack :on="!!($data[toggle.key])" />
          </button>
          <label class="flex items-center gap-3 rounded-ctl border border-edge bg-panel-2 p-3">
            <span class="flex min-w-0 flex-1 flex-col gap-0.5">
              <span class="text-sm font-semibold text-ink">Max results</span>
              <span class="text-xs leading-snug text-ink-4">Between 4 and 24</span>
            </span>
            <input v-model.number="maxResults" type="number" min="4" max="24" step="4" :disabled="isSearching" class="h-9 w-20 rounded-[8px] border border-edge-strong bg-canvas px-2.5 text-sm text-ink" />
          </label>
        </div>
        <div class="mt-3 flex flex-wrap items-center gap-3">
          <button type="button" class="inline-flex h-9 cursor-pointer items-center gap-2 rounded-[8px] border border-edge-strong bg-transparent px-3 text-[0.8125rem] font-semibold text-ink-2 hover:text-bad disabled:opacity-50" :disabled="isResettingSeen" @click="resetSeen">
            <i aria-hidden="true" :class="isResettingSeen ? 'fas fa-spinner fa-spin' : 'fas fa-trash-alt'"></i>{{ isResettingSeen ? 'Clearing…' : 'Clear recommendation history' }}
          </button>
          <span class="text-xs text-ink-4">Lets titles from earlier AI searches show up again.</span>
        </div>
      </details>
    </form>

    <div v-if="queryInterpretation && hasInterpretation" class="flex flex-wrap items-center gap-2 text-[0.8125rem]">
      <span class="font-semibold text-ink-3"><i aria-hidden="true" class="fas fa-brain mr-1.5 text-brand-ink"></i>Understood as</span>
      <span v-if="interpGenres" class="rounded-full bg-raised px-3 py-1 text-ink-2">{{ interpGenres }}</span>
      <span v-if="interpYears" class="rounded-full bg-raised px-3 py-1 text-ink-2">{{ interpYears }}</span>
      <span v-if="interpLang" class="rounded-full bg-raised px-3 py-1 text-ink-2">{{ interpLang.toUpperCase() }}</span>
      <span v-if="interpMinRating" class="rounded-full bg-raised px-3 py-1 text-ink-2"><i aria-hidden="true" class="fas fa-star mr-1 text-caution"></i>{{ interpMinRating }}+</span>
    </div>

    <p v-if="errorMessage" role="alert" class="m-0 rounded-card border border-bad/40 bg-bad/10 px-4 py-3 text-sm text-ink-2"><i aria-hidden="true" class="fas fa-exclamation-circle mr-2 text-bad"></i>{{ errorMessage }}</p>

    <MediaGridSkeleton v-if="isSearching" :count="Math.min(maxResults, 12)" label="Searching…" />

    <section v-else-if="results.length > 0" class="flex flex-col gap-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <h2 class="m-0 text-[1.1875rem] font-bold text-ink">{{ results.length }} {{ results.length === 1 ? 'match' : 'matches' }}</h2>
        <button type="button" class="ui-btn h-9 text-xs" @click="browseIdeas"><i aria-hidden="true" class="fas fa-compass"></i>Explore search ideas</button>
      </div>
      <div class="grid grid-cols-[repeat(auto-fill,minmax(168px,1fr))] gap-4">
        <MediaCard
          v-for="item in results"
          :key="item.id + '-' + item.media_type"
          :title="item.title"
          :poster="item.poster_path || ''"
          :badge="item.source === 'ai_suggestion' ? 'AI pick' : (item.media_type === 'tv' ? 'TV' : 'Movie')"
          :tone="item.source === 'ai_suggestion' ? 'brand' : 'neutral'"
          :placeholder-icon="item.media_type === 'tv' ? 'fas fa-tv' : 'fas fa-film'"
          @open="openModal(item)"
        >
          <span class="text-xs font-semibold text-ink-2">
            {{ item.media_type === 'tv' ? 'TV' : 'Movie' }}<template v-if="releaseYear(item)"> · {{ releaseYear(item) }}</template><template v-if="item.rating"> · <i aria-hidden="true" class="fas fa-star text-caution"></i> {{ Number(item.rating).toFixed(1) }}</template>
          </span>
          <template #actions>
            <button
              type="button"
              class="h-9 flex-1 cursor-pointer rounded-[8px] border-0 text-[0.8125rem] font-bold disabled:cursor-default"
              :class="requestButtonTone(item)"
              :disabled="isRequested(item) || isRequesting(item)"
              @click="requestItem(item)"
            >
              <i aria-hidden="true" :class="requestButtonIcon(item)" class="mr-1"></i>{{ requestButtonLabel(item) }}
            </button>
            <button type="button" class="h-9 w-9 cursor-pointer rounded-[8px] border hover:text-good" :class="feedbackOf(item) === 'interested' ? 'border-good bg-good/15 text-good' : 'border-edge-strong bg-transparent text-ink-3'" :aria-pressed="feedbackOf(item) === 'interested' ? 'true' : 'false'" aria-label="Interested" title="Interested" @click="toggleFeedback(item, 'interested')"><i aria-hidden="true" class="fas fa-thumbs-up"></i></button>
            <button type="button" class="h-9 w-9 cursor-pointer rounded-[8px] border hover:text-bad" :class="feedbackOf(item) === 'not_interested' ? 'border-bad bg-bad/15 text-bad' : 'border-edge-strong bg-transparent text-ink-3'" :aria-pressed="feedbackOf(item) === 'not_interested' ? 'true' : 'false'" aria-label="Not interested" title="Not interested" @click="toggleFeedback(item, 'not_interested')"><i aria-hidden="true" class="fas fa-thumbs-down"></i></button>
          </template>
        </MediaCard>
      </div>
    </section>

    <div v-else-if="hasSearched" class="flex flex-col items-center gap-2 rounded-card border border-dashed border-edge-strong px-6 py-14 text-center">
      <i aria-hidden="true" class="fas fa-search text-4xl text-ink-4"></i>
      <h2 class="m-0 text-lg font-bold text-ink">No matches</h2>
      <p class="m-0 max-w-md text-sm text-ink-3">Try describing it differently, widen the media type, or relax the search options.</p>
      <button type="button" class="ui-btn mt-2" @click="browseIdeas">Explore search ideas</button>
    </div>

    <div v-else-if="llmAvailable" class="flex flex-col gap-8">
      <section aria-labelledby="moods-title" class="flex flex-col gap-3">
        <div>
          <h2 id="moods-title" class="m-0 text-lg font-bold text-ink">Set the mood</h2>
          <p class="m-0 mt-1 text-sm text-ink-3">Pick a feeling. Make the search your own.</p>
        </div>
        <div class="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-5">
          <button v-for="mood in moods" :key="mood.label" type="button" class="group flex cursor-pointer flex-col items-start gap-3 rounded-card border border-edge bg-panel p-4 text-left transition-colors hover:border-brand-ink hover:bg-brand-soft/20 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-ink" @click="prepareSearch(mood.query)">
            <span class="flex h-10 w-10 items-center justify-center rounded-ctl bg-brand-soft/50 text-lg text-brand-ink"><i aria-hidden="true" :class="mood.icon"></i></span>
            <span><span class="block text-sm font-bold text-ink">{{ mood.label }}</span><span class="mt-1 block text-xs leading-relaxed text-ink-3">{{ mood.hint }}</span></span>
          </button>
        </div>
      </section>

      <section aria-labelledby="inspiration-title" class="flex flex-col gap-3">
        <div class="flex flex-wrap items-end justify-between gap-2">
          <div>
            <h2 id="inspiration-title" class="m-0 text-lg font-bold text-ink">Inspired by what you watch</h2>
            <p class="m-0 mt-1 text-sm text-ink-3">Start with a familiar favourite and find your next one.</p>
          </div>
          <span v-if="inspiration.length" class="text-xs text-ink-4">Pick a title to build your search</span>
        </div>
        <div v-if="isLoadingInspiration" role="status" class="grid grid-cols-3 gap-3 sm:grid-cols-6">
          <span class="sr-only">Loading your watched titles</span>
          <div v-for="i in 6" :key="i" class="aspect-[2/3] animate-pulse rounded-card bg-panel"></div>
        </div>
        <div v-else-if="inspiration.length" class="grid grid-cols-3 gap-3 sm:grid-cols-6">
          <button v-for="item in inspiration" :key="`${item.media_type}:${item.title}`" type="button" :aria-label="`Find more like ${item.title}`" class="group flex min-w-0 cursor-pointer flex-col overflow-hidden rounded-card border border-edge bg-panel p-0 text-left transition-colors hover:border-brand-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-ink" @click="prepareFromTitle(item)">
            <span class="relative block aspect-[2/3] w-full overflow-hidden bg-raised">
              <img v-if="item.poster_path && !failedPosters.includes(item.poster_path)" :src="item.poster_path" alt="" loading="lazy" class="absolute inset-0 h-full w-full object-cover transition-transform group-hover:scale-105" @error="failedPosters.push(item.poster_path)" />
              <span v-else class="absolute inset-0 flex items-center justify-center text-3xl text-ink-4"><i aria-hidden="true" :class="item.media_type === 'tv' ? 'fas fa-tv' : 'fas fa-film'"></i></span>
              <span class="absolute bottom-2 right-2 flex h-8 w-8 items-center justify-center rounded-full bg-canvas/90 text-brand-ink"><i aria-hidden="true" class="fas fa-magic"></i></span>
            </span>
            <span class="flex flex-col gap-1 p-3"><span class="line-clamp-2 text-sm font-bold leading-snug text-ink">{{ item.title }}</span><span class="text-xs text-ink-3">{{ item.media_type === 'tv' ? 'TV show' : 'Movie' }}<template v-if="item.year"> · {{ item.year }}</template></span></span>
          </button>
        </div>
        <div v-else class="flex flex-wrap items-center gap-4 rounded-card border border-dashed border-edge-strong bg-panel/50 p-5">
          <span class="flex h-12 w-12 shrink-0 items-center justify-center rounded-card bg-brand-soft/50 text-xl text-brand-ink"><i aria-hidden="true" class="fas fa-film"></i></span>
          <div class="flex-[1_1_220px]">
            <h3 class="m-0 text-sm font-bold text-ink">{{ inspirationError ? 'Your watch history is taking a break' : 'Your favourites belong here' }}</h3>
            <p class="m-0 mt-1 text-sm text-ink-3">{{ inspirationError ? 'You can still search by mood or describe what you want to watch.' : 'Link your media account in Profile, or add watched titles there, to get personal starting points.' }}</p>
          </div>
          <button v-if="inspirationError" type="button" class="ui-btn" @click="loadInspiration">Try again</button>
          <router-link v-else :to="{ name: 'DashboardTab', params: { tab: 'profile' } }" class="ui-btn">Open profile<i aria-hidden="true" class="fas fa-arrow-right text-xs"></i></router-link>
        </div>
      </section>

      <section v-if="recentSearches.length" aria-labelledby="recent-searches-title" class="flex flex-col gap-3">
        <div class="flex items-center justify-between gap-3">
          <div>
            <h2 id="recent-searches-title" class="m-0 text-lg font-bold text-ink">Recent searches</h2>
            <p class="m-0 mt-1 text-sm text-ink-3">Pick up where your curiosity left off.</p>
          </div>
          <button type="button" class="ui-btn h-9 px-3 text-xs" @click="clearHistory">Clear recent searches</button>
        </div>
        <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <button v-for="search in recentSearches" :key="search" type="button" class="flex min-w-0 cursor-pointer items-center gap-3 rounded-card border border-edge bg-panel p-4 text-left hover:border-brand-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-ink" @click="prepareSearch(search)">
            <i aria-hidden="true" class="fas fa-history shrink-0 text-brand-ink"></i><span class="line-clamp-2 min-w-0 flex-1 text-sm text-ink-2">{{ search }}</span><i aria-hidden="true" class="fas fa-arrow-up shrink-0 text-xs text-ink-4"></i>
          </button>
        </div>
      </section>
    </div>

    <MediaDetailsModal
      v-if="selectedItem"
      :item="selectedItem"
      :placeholder-icon="selectedItem.media_type === 'tv' ? 'fas fa-tv' : 'fas fa-film'"
      rationale-title="Why the AI picked this"
      @close="closeModal"
    >
      <template #badges>
        <span v-if="selectedItem.votes" class="rounded-md bg-raised px-2 py-1 text-ink-2">{{ formatVotes(selectedItem.votes) }} votes</span>
        <span v-if="selectedItem.original_language" class="rounded-md bg-raised px-2 py-1 text-ink-2"><i aria-hidden="true" class="fas fa-globe"></i> {{ selectedItem.original_language.toUpperCase() }}</span>
      </template>
      <template #actions>
        <div class="flex gap-1.5">
          <button
            type="button"
            class="h-10 cursor-pointer rounded-ctl border-0 px-4 text-sm font-bold disabled:cursor-default"
            :class="requestButtonTone(selectedItem)"
            :disabled="isRequested(selectedItem) || isRequesting(selectedItem)"
            @click="requestItem(selectedItem)"
          >
            <i aria-hidden="true" :class="requestButtonIcon(selectedItem)" class="mr-1"></i>{{ requestButtonLabel(selectedItem) }}
          </button>
        </div>
      </template>

      <section aria-labelledby="ai-feedback-title" class="flex flex-col gap-3">
        <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
          <h3 id="ai-feedback-title" class="m-0 text-sm font-semibold text-ink-3">Good pick?</h3>
          <div role="group" aria-labelledby="ai-feedback-title" class="flex flex-wrap gap-1.5">
            <button
              v-for="option in visibleFeedbackOptions"
              :key="option.value"
              type="button"
              class="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-full border px-3 text-[0.8125rem] font-semibold disabled:opacity-50"
              :class="feedbackOf(selectedItem) === option.value ? 'border-brand-ink bg-brand-soft text-brand-ink' : 'border-edge-strong bg-transparent text-ink-2 hover:border-ink-4'"
              :aria-pressed="(feedbackOf(selectedItem) === option.value).toString()"
              :disabled="feedbackSaving"
              @click="toggleFeedback(selectedItem, option.value, { inModal: true })"
            >
              <span aria-hidden="true">{{ option.emoji }}</span>{{ option.label }}
            </button>
            <button v-if="!feedbackExpanded" type="button" class="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-full border-0 bg-transparent px-2 text-[0.8125rem] font-semibold text-ink-4 hover:text-ink" @click="feedbackExpanded = true">
              More <i aria-hidden="true" class="fas fa-chevron-down text-[0.625rem]"></i>
            </button>
          </div>
          <p class="m-0 basis-full text-xs text-ink-4">Your answers steer future AI Search results and recommendations.</p>
        </div>
        <div v-if="feedbackOf(selectedItem)" class="flex flex-wrap items-center gap-x-3 gap-y-2">
          <p id="ai-feedback-reason" class="m-0 text-xs font-semibold text-ink-4">Mostly because of <span class="font-normal">(optional)</span></p>
          <div role="group" aria-labelledby="ai-feedback-reason" class="flex flex-wrap gap-1.5">
            <button
              v-for="reason in feedbackReasons"
              :key="reason.value"
              type="button"
              class="h-7 cursor-pointer rounded-full border px-2.5 text-xs font-semibold disabled:opacity-50"
              :class="reasonOf(selectedItem) === reason.value ? 'border-brand-ink bg-brand-soft text-brand-ink' : 'border-edge bg-transparent text-ink-3 hover:border-ink-4'"
              :aria-pressed="(reasonOf(selectedItem) === reason.value).toString()"
              :disabled="feedbackSaving"
              @click="setFeedbackReason(selectedItem, reason.value)"
            >
              {{ reason.label }}
            </button>
          </div>
        </div>
      </section>
    </MediaDetailsModal>
  </div>
</template>

<script>
import AarDiscoveryPanel from './AarDiscoveryPanel.vue';
import ToggleTrack from '@/components/common/ToggleTrack.vue';
import PageHeader from '@/components/ui/PageHeader.vue';
import MediaCard from '@/components/ui/MediaCard.vue';
import MediaGridSkeleton from '@/components/ui/MediaGridSkeleton.vue';
import MediaDetailsModal from '@/components/MediaDetailsModal.vue';
import { aiSearch, aiSearchPeople, aiSearchRequest, aiSearchStatus, aiSearchInspiration, aiSearchLanguages, aiSearchFeedbackList, aiSearchFeedbackSet, aiSearchFeedbackDelete, aiSearchSeenClear, aiSearchHistory, aiSearchHistoryImport, aiSearchHistoryClear } from '@/api/api.js';
import { useAuth } from '@/composables/useAuth.js';
import { languageOptions } from '@/utils/titleLanguage.js';
import { FEEDBACK_REASONS, visibleFeedbackOptions } from '@/utils/suggestionFeedback.js';
import { LIMIT_MESSAGE, MAX_PEOPLE, addSelected, applyMention, filterPeople, findMentionQuery, toggleSelected } from '@/utils/aiSearchMentions.js';
import { readStorage, writeStorage, removeStorage } from '@/utils/storage.js';

// Answers that mean "not this one": the card leaves the results once they are chosen.
const HIDING_FEEDBACK = ['not_interested', 'already_seen', 'seen_liked', 'seen_disliked', 'too_similar', 'watching_elsewhere'];

const MEDIA_TYPE_OPTIONS = [
  { value: 'movie', label: 'Movies', icon: 'fas fa-film' },
  { value: 'tv', label: 'TV shows', icon: 'fas fa-tv' },
  { value: 'both', label: 'Both', icon: 'fas fa-layer-group' },
];

const TOGGLES = [
  { key: 'useHistory', title: 'Use viewing history', hint: "Personalise results with what you've already watched" },
  { key: 'excludeWatched', title: 'Exclude already watched', hint: "Hide titles you've already seen" },
  { key: 'excludeSeen', title: 'Hide earlier AI picks', hint: 'Skip titles from previous AI searches' },
];

const MOODS = [
  { label: 'Feel-good', hint: 'A little lighter, a little happier', icon: 'fas fa-sun', query: 'Something uplifting and feel-good, with warm characters and a hopeful ending' },
  { label: 'Adrenaline', hint: 'Keep me on the edge of my seat', icon: 'fas fa-bolt', query: 'A gripping, fast-paced adventure with high stakes and plenty of suspense' },
  { label: 'A good mystery', hint: 'Give me something to figure out', icon: 'fas fa-search', query: 'A clever mystery with intriguing clues and an unexpected twist, without revealing the ending' },
  { label: 'In my feelings', hint: 'Stories that stay with you', icon: 'fas fa-heart', query: 'An emotionally moving story with complex characters and meaningful relationships' },
  { label: 'Family time', hint: 'Share a story, share some popcorn', icon: 'fas fa-home', query: 'Something family-friendly for adults and children to enjoy together, without graphic violence or adult themes' },
];

function readRecentSearches(key) {
  try {
    const saved = JSON.parse(readStorage(key) || '[]');
    return Array.isArray(saved) ? [...new Set(saved.filter(item => typeof item === 'string' && item.trim()))].slice(0, 5) : [];
  } catch {
    return [];
  }
}

function readOriginalLanguage(key) {
  try {
    const saved = readStorage(key);
    return saved === 'any' || /^[a-z]{2}$/.test(saved || '') ? saved : 'auto';
  } catch {
    return 'auto';
  }
}

export default {
  name: 'AiSearchPage',
  components: { AarDiscoveryPanel, ToggleTrack, PageHeader, MediaCard, MediaGridSkeleton, MediaDetailsModal },
  // The dashboard shell passes settings props to every tab; this page does not use them.
  inheritAttrs: false,

  data() {
    const userId = useAuth().currentUser.value?.id;
    const historyKey = `suggestarr_ai_search_history:${userId ?? 'local'}`;
    const languageKey = `suggestarr_ai_search_language:${userId ?? 'local'}`;
    return {
      query: '',
      // Who the search is for: everyone listed here may be mentioned with @ or picked as a chip.
      people: [],
      selectedPeople: [],
      peopleNotice: '',
      maxPeople: MAX_PEOPLE,
      mention: null,
      mentionIndex: 0,
      mediaTypeOptions: MEDIA_TYPE_OPTIONS,
      toggles: TOGGLES,
      moods: MOODS,
      inspiration: [],
      isLoadingInspiration: true,
      inspirationError: false,
      failedPosters: [],
      mediaType: 'movie',
      languageKey,
      originalLanguage: readOriginalLanguage(languageKey),
      languages: [],
      isLoadingLanguages: true,
      languageError: false,
      isSearching: false,
      aarSearching: false,
      hasSearched: false,
      results: [],
      queryInterpretation: null,
      errorMessage: '',
      llmAvailable: true,
      requestedIds: new Set(),
      requestingIds: new Set(),
      // Item detail modal
      selectedItem: null,
      // Advanced options
      showAdvanced: false,
      useHistory: true,
      excludeWatched: true,
      maxResults: 12,
      feedbackMap: {},
      feedbackExpanded: false,
      feedbackSaving: false,
      feedbackReasons: FEEDBACK_REASONS,
      excludeSeen: readStorage('suggestarr_ai_exclude_seen') === 'true',
      isResettingSeen: false,
      // Recent searches live on the server; historyKey only finds older browser-stored ones to import.
      historyKey,
      recentSearches: [],
    };
  },

  watch: {
    originalLanguage(value) {
      writeStorage(this.languageKey, value);
    },
    excludeSeen(val) {
      writeStorage('suggestarr_ai_exclude_seen', JSON.stringify(!!val));
    },
  },

  computed: {
    showPeoplePicker() {
      return this.people.length > 1;
    },
    mentionOptions() {
      return this.mention && this.showPeoplePicker && !this.isSearching ? filterPeople(this.people, this.mention.query) : [];
    },
    peopleHint() {
      if (this.peopleNotice) return this.peopleNotice;
      return this.selectedPeople.length >= this.maxPeople ? LIMIT_MESSAGE : '';
    },
    visibleFeedbackOptions() {
      return visibleFeedbackOptions(this.feedbackExpanded, this.feedbackOf(this.selectedItem || {}));
    },
    originalLanguageLabel() {
      if (this.originalLanguage === 'any') return 'Any language';
      return this.originalLanguageOptions.find(option => option.value === this.originalLanguage)?.label || this.originalLanguage.toUpperCase();
    },
    originalLanguageOptions() {
      const options = languageOptions(this.languages).filter(option => option.value);
      if (/^[a-z]{2}$/.test(this.originalLanguage) && !options.some(option => option.value === this.originalLanguage)) {
        options.push({ value: this.originalLanguage, label: this.originalLanguage.toUpperCase() });
      }
      return options;
    },
    hasInterpretation() {
      const qi = this.queryInterpretation;
      if (!qi) return false;
      // For 'both' media type, interpretation is { movie: {...}, tv: {...} }
      const params = qi.genres !== undefined ? qi : (qi.movie || qi.tv || {});
      return (
        (params.genres && params.genres.length > 0) ||
        params.year_from ||
        params.year_to ||
        params.original_language ||
        params.min_rating != null
      );
    },

    interpParams() {
      const qi = this.queryInterpretation;
      if (!qi) return {};
      return qi.genres !== undefined ? qi : (qi.movie || qi.tv || {});
    },

    interpGenres() {
      const g = this.interpParams.genres;
      return g && g.length > 0 ? g.join(', ') : null;
    },

    interpYears() {
      const { year_from, year_to } = this.interpParams;
      if (year_from && year_to) return `${year_from}–${year_to}`;
      if (year_from) return `from ${year_from}`;
      if (year_to) return `until ${year_to}`;
      return null;
    },

    interpLang() {
      return this.interpParams.original_language || null;
    },

    interpMinRating() {
      const r = this.interpParams.min_rating;
      return r != null ? Number(r).toFixed(1) : null;
    },
  },

  methods: {

    async loadLanguages() {
      this.isLoadingLanguages = true;
      this.languageError = false;
      try {
        const { data } = await aiSearchLanguages();
        this.languages = data.languages || [];
      } catch {
        this.languageError = true;
      } finally {
        this.isLoadingLanguages = false;
      }
    },

    async loadInspiration() {
      this.isLoadingInspiration = true;
      this.inspirationError = false;
      try {
        const { data } = await aiSearchInspiration();
        this.inspiration = data.items || [];
      } catch {
        this.inspirationError = true;
      } finally {
        this.isLoadingInspiration = false;
      }
    },

    prepareSearch(query) {
      if (this.isSearching || !this.llmAvailable) return;
      this.query = query;
      this.$nextTick(() => this.$refs.queryInput?.focus());
    },

    prepareFromTitle(item) {
      this.mediaType = item.media_type;
      const year = item.year ? ` (${item.year})` : '';
      this.prepareSearch(`Something like "${item.title}"${year}, with a similar atmosphere and storytelling, but a fresh story`);
    },

    browseIdeas() {
      this.hasSearched = false;
      this.results = [];
      this.queryInterpretation = null;
      this.errorMessage = '';
    },

    async resetSeen() {
      if (this.isResettingSeen) return;
      this.isResettingSeen = true;
      try {
        await aiSearchSeenClear();
      } catch (err) {
        const msg = err.response?.data?.message || err.message || 'Failed to clear history.';
        this.errorMessage = msg;
      } finally {
        this.isResettingSeen = false;
      }
    },

    reasonOf(item) {
      return this.feedbackMap[item.media_type + ':' + item.id]?.reason_type || null;
    },

    feedbackOf(item) {
      return this.feedbackMap[item.media_type + ':' + item.id]?.feedback || null;
    },

    /** Take a rated-away title out of the results. */
    dropResult(item) {
      this.results = this.results.filter(r => !(r.id === item.id && r.media_type === item.media_type));
    },

    /**
     * Save, change or clear (same answer twice) the user's answer for a result.
     * Hiding answers drop the card straight away from the grid; from the modal they wait
     * until it closes so the reason chips can still be picked.
     */
    async toggleFeedback(item, kind, { inModal = false } = {}) {
      const key = item.media_type + ':' + item.id;
      const current = this.feedbackMap[key] || null;
      this.feedbackSaving = true;
      try {
        if (current?.feedback === kind) {
          await aiSearchFeedbackDelete(item.id, item.media_type);
          const next = { ...this.feedbackMap };
          delete next[key];
          this.feedbackMap = next;
        } else {
          const year = this.releaseYear(item);
          await aiSearchFeedbackSet(item.id, item.media_type, kind, item.title || null, year ? Number(year) : null);
          this.feedbackMap = { ...this.feedbackMap, [key]: { feedback: kind, reason_type: null } };
          if (!inModal && HIDING_FEEDBACK.includes(kind)) {
            this.dropResult(item);
            if (this.selectedItem?.id === item.id && this.selectedItem.media_type === item.media_type) this.closeModal();
          }
        }
      } catch (err) {
        this.errorMessage = err.response?.data?.message || err.message || 'Failed to save feedback.';
      } finally {
        this.feedbackSaving = false;
      }
    },

    /** Add or remove the optional "mostly because of" reason on the saved answer. */
    async setFeedbackReason(item, reasonType) {
      const key = item.media_type + ':' + item.id;
      const current = this.feedbackMap[key];
      if (!current) return;
      const next = current.reason_type === reasonType ? null : reasonType;
      this.feedbackSaving = true;
      try {
        const year = this.releaseYear(item);
        await aiSearchFeedbackSet(item.id, item.media_type, current.feedback, item.title || null, year ? Number(year) : null, next);
        this.feedbackMap = { ...this.feedbackMap, [key]: { ...current, reason_type: next } };
      } catch (err) {
        this.errorMessage = err.response?.data?.message || err.message || 'Failed to save feedback.';
      } finally {
        this.feedbackSaving = false;
      }
    },

    async loadFeedback() {
      try {
        const res = await aiSearchFeedbackList();
        const map = {};
        for (const row of res.data.feedback || []) {
          map[row.media_type + ':' + row.tmdb_id] = { feedback: row.feedback, reason_type: row.reason_type || null };
        }
        this.feedbackMap = map;
      } catch {
        // non-fatal
      }
    },

    async checkLlmStatus() {
      try {
        const res = await aiSearchStatus();
        this.llmAvailable = res.data.available;
      } catch {
        this.llmAvailable = false;
      }
    },

    async loadPeople() {
      try {
        const res = await aiSearchPeople();
        this.people = res.data?.people || [];
      } catch {
        this.people = []; // the page works as a single-person search without the picker
      }
      const own = this.people.find(person => person.self);
      const stillThere = this.selectedPeople.filter(id => this.people.some(person => person.id === id));
      this.selectedPeople = stillThere.length ? stillThere : own ? [own.id] : [];
    },

    isPersonSelected(id) {
      return this.selectedPeople.includes(id);
    },

    togglePerson(id) {
      const { ids, reason } = toggleSelected(this.selectedPeople, id, this.maxPeople);
      this.selectedPeople = ids;
      this.peopleNotice = reason === 'last' ? 'Keep at least one person selected.' : reason === 'limit' ? LIMIT_MESSAGE : '';
    },

    // The "@name" being typed at the caret opens the suggestion list.
    updateMention() {
      const field = this.$refs.queryInput;
      this.mention = this.showPeoplePicker && field ? findMentionQuery(field.value, field.selectionStart) : null;
      this.mentionIndex = 0;
    },

    onQueryKeyup(event) {
      if (['ArrowUp', 'ArrowDown', 'Enter', 'Tab', 'Escape'].includes(event.key)) return;
      this.updateMention();
    },

    onQueryKeydown(event) {
      if (event.isComposing) return;
      const options = this.mentionOptions;
      if (options.length) {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          const step = event.key === 'ArrowDown' ? 1 : options.length - 1;
          this.mentionIndex = (this.mentionIndex + step) % options.length;
          return;
        }
        if ((event.key === 'Enter' && !event.shiftKey) || event.key === 'Tab') {
          event.preventDefault();
          this.chooseMention(options[this.mentionIndex]);
          return;
        }
        if (event.key === 'Escape') {
          event.preventDefault();
          this.mention = null;
          return;
        }
      }
      if (event.key === 'Enter' && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
        event.preventDefault();
        this.runSearch();
      }
    },

    chooseMention(person) {
      const field = this.$refs.queryInput;
      const mention = this.mention;
      this.mention = null;
      if (!person || !mention || !field) return;
      const { ids, reason } = addSelected(this.selectedPeople, person.id, this.maxPeople);
      if (reason === 'limit') {
        // Nothing is inserted: the text must not name someone the search is not for.
        this.peopleNotice = LIMIT_MESSAGE;
        return;
      }
      this.selectedPeople = ids;
      this.peopleNotice = '';
      const next = applyMention(field.value, mention, field.selectionStart, person.name);
      this.query = next.text;
      this.$nextTick(() => {
        field.focus();
        field.setSelectionRange(next.caret, next.caret);
      });
    },

    applyAarResults(data) {
      this.results = data.results || [];
      this.queryInterpretation = data.ai_reasoning || null;
      this.errorMessage = '';
      this.hasSearched = true;
      this.query = '';
    },

    async runSearch() {
      if (!this.query.trim() || this.isSearching || this.aarSearching || !this.llmAvailable) return;

      this.isSearching = true;
      this.hasSearched = false;
      this.errorMessage = '';
      this.results = [];
      this.queryInterpretation = null;

      try {
        const res = await aiSearch(this.query.trim(), this.mediaType, [], this.maxResults, this.useHistory, this.excludeWatched, this.excludeSeen, this.originalLanguage, this.showPeoplePicker ? this.selectedPeople : []);
        const data = res.data;

        if (data.status === 'error') {
          this.errorMessage = data.message || 'Search failed.';
          return;
        }

        this.results = data.results || [];
        this.queryInterpretation = data.ai_reasoning || data.query_interpretation || null;
        this.hasSearched = true;
        this.saveToHistory(this.query.trim());
      } catch (err) {
        const msg = err.response?.data?.message || err.message || 'Unexpected error.';
        this.errorMessage = msg;
        // Someone may have just opted out: show who is still available.
        if (err.response?.status === 403) this.loadPeople();
      } finally {
        this.isSearching = false;
      }
    },

    async requestItem(item) {
      const key = item.id + '-' + item.media_type;
      if (this.requestedIds.has(key) || this.requestingIds.has(key)) return;

      this.requestingIds = new Set([...this.requestingIds, key]);

      try {
        const res = await aiSearchRequest(item.id, item.media_type, item.rationale || '', item, this.query.trim());
        if (res.data.status === 'success') {
          this.requestedIds = new Set([...this.requestedIds, key]);
        } else {
          this.$toast.open({ message: res.data.message || 'Request failed.', type: 'error' });
        }
      } catch (err) {
        this.$toast.open({ message: err.response?.data?.message || 'Request failed.', type: 'error' });
      } finally {
        this.requestingIds = new Set([...this.requestingIds].filter(k => k !== key));
      }
    },

    // The server records each successful search; this only keeps the list on screen current.
    saveToHistory(query) {
      if (!query) return;
      this.recentSearches = [query, ...this.recentSearches.filter(item => item !== query)].slice(0, 5);
    },

    async loadHistory() {
      try {
        const { data } = await aiSearchHistory();
        this.recentSearches = data.history || [];
        // Searches saved in this browser before history moved to the server are imported once.
        const local = readRecentSearches(this.historyKey);
        if (local.length) {
          if (!this.recentSearches.length) {
            const imported = await aiSearchHistoryImport(local);
            this.recentSearches = imported.data.history || [];
          }
          removeStorage(this.historyKey);
        }
      } catch {
        // Recent searches are a convenience; searching works without them.
      }
    },

    async clearHistory() {
      const previous = this.recentSearches;
      this.recentSearches = [];
      try {
        await aiSearchHistoryClear();
      } catch {
        this.recentSearches = previous;
        this.$toast.error('Could not clear recent searches.');
      }
    },

    toggleOption(key) {
      this[key] = !this[key];
    },

    openModal(item) {
      this.selectedItem = item;
    },

    closeModal() {
      const item = this.selectedItem;
      this.selectedItem = null;
      this.feedbackExpanded = false;
      if (item && HIDING_FEEDBACK.includes(this.feedbackOf(item))) this.dropResult(item);
    },

    releaseYear(item) {
      const date = item.release_date;
      if (!date) return null;
      return date.substring(0, 4);
    },

    formatVotes(votes) {
      const n = Number(votes);
      if (!n) return null;
      if (n >= 1_000_000) return (n / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M';
      if (n >= 1_000) return (n / 1_000).toFixed(1).replace(/\.0$/, '') + 'k';
      return String(n);
    },

    isRequested(item) {
      return this.requestedIds.has(item.id + '-' + item.media_type);
    },

    isRequesting(item) {
      return this.requestingIds.has(item.id + '-' + item.media_type);
    },

    requestButtonTone(item) {
      if (this.isRequested(item)) return 'bg-good/15 text-good';
      if (this.isRequesting(item)) return 'bg-raised text-ink-3';
      return 'bg-brand text-white';
    },

    requestButtonIcon(item) {
      const key = item.id + '-' + item.media_type;
      if (this.requestedIds.has(key)) return 'fas fa-check';
      if (this.requestingIds.has(key)) return 'fas fa-spinner fa-spin';
      return 'fas fa-plus';
    },

    requestButtonLabel(item) {
      const key = item.id + '-' + item.media_type;
      if (this.requestedIds.has(key)) return 'Requested';
      if (this.requestingIds.has(key)) return 'Requesting…';
      return 'Request';
    },
  },

  mounted() {
    this.checkLlmStatus();
    this.loadLanguages();
    this.loadFeedback();
    this.loadInspiration();
    this.loadHistory();
    this.loadPeople();
  },
};
</script>

