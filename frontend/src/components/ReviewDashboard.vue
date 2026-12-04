<template>
  <ReviewerSignup
    v-if="joinProfileId && !joined"
    :member-profile-id="joinProfileId"
    @joined="onJoined"
  />
  <div
    v-else
    class="review-list review-split"
    :class="{ 'is-open': selectedSlug, 'is-wide': wide }"
  >
    <div class="review-list-toolbar">
      <form class="review-list-search" role="search" @submit.prevent="search">
        <label for="review-search" class="visually-hidden">Search reviews</label>
        <div class="input-group input-group-sm">
          <input
            id="review-search"
            v-model="searchText"
            class="form-control"
            type="search"
            placeholder="Search reviews"
            @search="search"
          />
          <button type="submit" class="btn btn-primary" aria-label="Search">
            <i class="fas fa-search px-1" aria-hidden="true"></i>
          </button>
        </div>
      </form>
      <div class="review-queues" role="group" aria-label="Show">
        <button
          v-for="option in queues"
          :key="option.value"
          type="button"
          class="review-queue"
          :class="{ active: queue === option.value }"
          :aria-pressed="queue === option.value"
          @click="setQueue(option.value)"
        >
          {{ option.label }}
          <span v-if="queueCounts" class="review-queue-count">{{ queueCounts[option.key] }}</span>
        </button>
      </div>
    </div>
    <div class="review-list-body">
      <section class="review-list-pane" aria-label="Reviews">
        <div class="review-list-sortbar">
          <label class="review-sort">
            <i class="fas fa-sort-amount-down" aria-hidden="true"></i>
            <span class="visually-hidden">Sort by</span>
            <select
              class="form-select form-select-sm"
              :value="orderBy"
              @change="setOrder(($event.target as HTMLSelectElement).value)"
            >
              <option v-for="option in orders" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
          </label>
        </div>
        <div v-if="error" class="alert alert-danger m-3" role="alert">
          Couldn't load reviews.
          <button class="btn btn-link p-0 align-baseline" @click="refreshList">Try again</button>
        </div>
        <p v-else-if="!loading && !reviews.length" class="review-list-empty">{{ emptyText }}</p>
        <ul v-else ref="rows" class="review-list-rows list-unstyled mb-0" :aria-busy="loading">
          <li v-for="review in reviews" :key="review.slug">
            <button
              type="button"
              class="review-list-row"
              :class="{ active: selectedSlug === review.slug }"
              :aria-current="selectedSlug === review.slug ? 'true' : undefined"
              @click="selectReview(review.slug)"
            >
              <span class="review-list-title">
                <span v-if="review.needsAction" class="review-attention-dot" title="Waiting on you"
                  ><span class="visually-hidden">Waiting on you:</span></span
                >
                <span class="text-truncate">{{ review.title }}</span>
                <span class="badge bg-gray">v{{ review.version }}</span>
              </span>
              <span class="review-list-meta">
                <span v-if="role !== 'author'" class="review-list-author text-truncate">{{
                  review.authorName
                }}</span>
                <span
                  v-if="review.programmingLanguages.length"
                  class="review-list-languages"
                  :title="review.programmingLanguages.join(', ')"
                >
                  <span
                    v-for="language in review.programmingLanguages"
                    :key="language"
                    class="review-language"
                    >{{ language }}</span
                  >
                </span>
              </span>
              <span class="review-list-status"><ReviewStatusBadge :review="review" /></span>
              <span
                class="review-list-age"
                :class="{ 'text-danger': review.overdue }"
                :title="`${review.overdue ? 'Overdue. ' : ''}Last activity ${formatDate(review.lastActivity)}`"
              >
                <i v-if="review.overdue" class="fas fa-clock me-1" aria-label="Overdue"></i>
                {{ daysSince(review.lastActivity) }}
              </span>
            </button>
          </li>
        </ul>

        <footer class="review-list-footer" :class="{ 'd-none d-lg-flex': pages <= 1 }">
          <button
            type="button"
            class="btn btn-sm btn-link review-list-widen"
            :title="wide ? 'Narrow the list' : 'Widen the list'"
            :aria-label="wide ? 'Narrow the list' : 'Widen the list'"
            :aria-pressed="wide"
            @click="widened = !wide"
          >
            <i
              class="fas"
              :class="wide ? 'fa-angle-double-left' : 'fa-angle-double-right'"
              aria-hidden="true"
            ></i>
          </button>
          <nav v-if="pages > 1" class="d-flex align-items-center gap-2" aria-label="Review pages">
            <button
              class="btn btn-sm btn-outline-gray"
              :disabled="page <= 1"
              aria-label="Previous page"
              @click="setPage(page - 1)"
            >
              <i class="fas fa-chevron-left" aria-hidden="true"></i>
            </button>
            <span>{{ page }} of {{ pages }}</span>
            <button
              class="btn btn-sm btn-outline-gray"
              :disabled="page >= pages"
              aria-label="Next page"
              @click="setPage(page + 1)"
            >
              <i class="fas fa-chevron-right" aria-hidden="true"></i>
            </button>
          </nav>
        </footer>
      </section>

      <section v-if="selectedSlug" class="review-list-detail" aria-label="Selected review">
        <button class="btn btn-link px-0 mb-3 d-lg-none" @click="selectReview('')">
          <i class="fas fa-chevron-left me-1" aria-hidden="true"></i> All reviews
        </button>
        <ReviewWorkspace
          :key="selectedSlug"
          :review-id="selectedSlug"
          :role="role"
          @changed="reviewChanged"
          @dirty-change="dirty = $event"
        />
      </section>
      <div v-else class="review-list-placeholder" aria-hidden="true">
        <i class="fas fa-stream"></i>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import ReviewStatusBadge from "@/components/ReviewStatusBadge.vue";
import ReviewerSignup from "@/components/ReviewerSignup.vue";
import ReviewWorkspace from "@/components/ReviewWorkspace.vue";
import {
  useReviewWorkspaceAPI,
  type ReviewRole,
  type ReviewSummary,
  type ReviewListResponse,
} from "@/composables/api/reviewWorkspace";
import { daysSince, formatDate } from "@/util";

// joinProfileId is set when the reviewer view opens for someone who doesn't review yet
const props = defineProps<{ role: ReviewRole; joinProfileId?: number }>();
const joined = ref(false);

const finished = [
  { value: "completed", key: "completed", label: "Completed" },
  { value: "closed", key: "closed", label: "Closed" },
  { value: "all", key: "all", label: "All" },
] as const;
// editors also split open reviews by whose turn it is; authors and reviewers have few, mostly waiting on others
const queues =
  props.role === "editor"
    ? ([
        { value: "open", key: "open", label: "Open" },
        { value: "attention", key: "attention", label: "Needs attention" },
        { value: "in_progress", key: "inProgress", label: "In progress" },
        ...finished,
      ] as const)
    : ([{ value: "open", key: "open", label: "Open" }, ...finished] as const);
// everyone starts on their open reviews, with those waiting on them first
const defaultQueue = "open";
const orders = [
  { value: "waiting", label: "Waiting longest" },
  { value: "recent", label: "Recent activity" },
  { value: "title", label: "Title" },
];
const api = useReviewWorkspaceAPI();
const queue = ref<string>(defaultQueue);
const query = ref("");
const searchText = ref("");
const page = ref(1);
const orderBy = ref("waiting");
const selectedSlug = ref("");
const reviews = ref<ReviewSummary[]>([]);
const queueCounts = ref<ReviewListResponse["queueCounts"] | null>(null);
const pages = ref(1);
const rows = ref<HTMLElement | null>(null);
const loading = ref(false);
const error = ref(false);
const dirty = ref(false);
let requestId = 0;
let currentUrl = window.location.href;

// the list is wide until a review opens, unless it was widened or narrowed by hand
const widened = ref<boolean | null>(null);
const wide = computed(() => widened.value ?? !selectedSlug.value);

const emptyText = computed(() => {
  if (query.value) return "No reviews match your search.";
  if (queue.value === "attention") return "Nothing needs your attention.";
  if (queue.value === "open") return "No open reviews.";
  return "Nothing here right now.";
});

function pick(value: string | null, options: readonly { value: string }[], fallback: string) {
  return options.some(option => option.value === value) ? value! : fallback;
}
function readUrl() {
  const params = new URLSearchParams(window.location.search);
  queue.value = pick(params.get("queue"), queues, defaultQueue);
  orderBy.value = pick(params.get("order_by"), orders, "waiting");
  query.value = params.get("query") || "";
  searchText.value = query.value;
  page.value = Math.max(1, Number.parseInt(params.get("page") || "1", 10) || 1);
  selectedSlug.value = params.get("review") || "";
}
const views: Record<ReviewRole, string> = {
  editor: "editorial",
  reviewer: "assigned",
  author: "submissions",
};
function writeUrl() {
  const url = new URL(window.location.href);
  const params = {
    view: views[props.role],
    queue: queue.value,
    query: query.value,
    page: page.value > 1 ? String(page.value) : "",
    order_by: orderBy.value,
    review: selectedSlug.value,
  };
  for (const [key, value] of Object.entries(params)) {
    if (value) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
  }
  window.history.pushState(null, "", url);
  currentUrl = url.href;
}

function onJoined() {
  joined.value = true;
  refreshList();
}
function canLeave() {
  return !dirty.value || window.confirm("You have unsaved changes. Discard them?");
}
function selectReview(slug: string) {
  if (slug === selectedSlug.value || !canLeave()) return;
  dirty.value = false;
  selectedSlug.value = slug;
  writeUrl();
}
// the open review stays open while the list changes around it
function updateList(apply: () => void) {
  apply();
  writeUrl();
  refreshList();
}
function setQueue(value: string) {
  if (value === queue.value) return;
  updateList(() => {
    queue.value = value;
    page.value = 1;
  });
}
function setOrder(value: string) {
  if (value === orderBy.value) return;
  updateList(() => {
    orderBy.value = value;
    page.value = 1;
  });
}
function setPage(value: number) {
  updateList(() => (page.value = value));
}
function search() {
  if (searchText.value.trim() === query.value) return;
  updateList(() => {
    query.value = searchText.value.trim();
    page.value = 1;
  });
}
function reviewChanged() {
  refreshList();
  window.dispatchEvent(new Event("reviews-changed"));
}

async function refreshList() {
  const id = ++requestId;
  loading.value = true;
  error.value = false;
  try {
    const response = await api.list({
      role: props.role,
      query: query.value,
      queue: queue.value,
      page: page.value,
      order_by: orderBy.value,
    });
    if (id !== requestId) return;
    if (response.status >= 400) throw new Error("Request failed");
    const data = response.data as ReviewListResponse;
    reviews.value = data.results;
    // a review opened from a link may sit further down the list
    nextTick(() => rows.value?.querySelector(".active")?.scrollIntoView({ block: "nearest" }));
    queueCounts.value = data.queueCounts;
    page.value = data.page;
    pages.value = data.pages;
  } catch {
    if (id === requestId) error.value = true;
  } finally {
    if (id === requestId) loading.value = false;
  }
}

function onPopState() {
  if (!canLeave()) {
    window.history.pushState(null, "", currentUrl);
    return;
  }
  dirty.value = false;
  readUrl();
  currentUrl = window.location.href;
  refreshList();
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value) {
    event.preventDefault();
    event.returnValue = "";
  }
}
onMounted(() => {
  readUrl();
  if (!props.joinProfileId) refreshList();
  window.addEventListener("popstate", onPopState);
  window.addEventListener("beforeunload", beforeUnload);
});
onBeforeUnmount(() => {
  requestId++;
  window.removeEventListener("popstate", onPopState);
  window.removeEventListener("beforeunload", beforeUnload);
});
</script>
