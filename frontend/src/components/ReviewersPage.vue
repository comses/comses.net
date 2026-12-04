<template>
  <div class="review-list">
    <div class="review-list-toolbar">
      <div class="review-list-search">
        <label for="reviewer-search" class="visually-hidden">Search reviewers</label>
        <input
          id="reviewer-search"
          v-model="name"
          class="form-control form-control-sm"
          type="search"
          placeholder="Name, email or expertise"
        />
      </div>
      <label for="reviewer-language" class="visually-hidden">Programming language</label>
      <select id="reviewer-language" v-model="language" class="form-select form-select-sm">
        <option value="">All languages</option>
        <option v-for="option in programmingLanguages" :key="option" :value="option">
          {{ option }}
        </option>
      </select>
      <label for="reviewer-status" class="visually-hidden">Show</label>
      <select id="reviewer-status" v-model="status" class="form-select form-select-sm">
        <option value="active">Active</option>
        <option value="inactive">Inactive</option>
        <option value="all">All reviewers</option>
      </select>
      <button
        type="button"
        class="btn btn-sm btn-primary"
        @click="
          addForm?.resetForm();
          addModal?.show();
        "
      >
        <i class="fas fa-plus me-1" aria-hidden="true"></i>Add
      </button>
    </div>

    <section class="review-list-pane" aria-label="Reviewers">
      <div v-if="error" class="alert alert-danger m-3" role="alert">
        {{ error }}
        <button class="btn btn-link p-0 align-baseline" @click="retrieveReviewers">
          Try again
        </button>
      </div>
      <p v-else-if="!loading && !filteredReviewers.length" class="review-list-empty">
        No reviewers match these filters.
      </p>
      <ul v-else class="review-list-rows list-unstyled mb-0" :aria-busy="loading">
        <li
          v-for="reviewer in filteredReviewers"
          :key="reviewer.id"
          class="reviewer-row"
          :class="{ 'is-inactive': !reviewer.isActive }"
        >
          <ReviewAvatar
            :name="reviewer.memberProfile.name"
            :src="reviewer.memberProfile.avatarUrl"
          />
          <div class="reviewer-row-who">
            <span class="fw-semibold">{{ reviewer.memberProfile.name }}</span>
            <span class="badge bg-gray">
              <i class="fas me-1" :class="availability(reviewer).icon" aria-hidden="true"></i
              >{{ availability(reviewer).label }}
            </span>
            <small class="d-block">
              <a :href="reviewer.memberProfile.profileUrl">{{ reviewer.memberProfile.username }}</a>
              <a
                v-if="reviewer.memberProfile.email"
                class="ms-3"
                :href="`mailto:${reviewer.memberProfile.email}`"
                >{{ reviewer.memberProfile.email }}</a
              >
            </small>
          </div>
          <ReviewerActions
            class="reviewer-row-actions"
            :reviewer="reviewer"
            @edit="edit(reviewer)"
            @change-active-state="retrieveReviewers"
          />
          <div class="reviewer-row-details">
            <p v-if="reviewer.programmingLanguages.length || reviewer.subjectAreas.length">
              {{ reviewer.programmingLanguages.join(", ") }}
              <span
                v-if="reviewer.programmingLanguages.length && reviewer.subjectAreas.length"
                class="text-muted mx-1"
                aria-hidden="true"
                >&middot;</span
              >
              <span class="text-muted">{{ reviewer.subjectAreas.join(", ") }}</span>
            </p>
            <ul class="reviewer-row-stats list-unstyled mb-0">
              <li>
                <i class="fas fa-check" aria-hidden="true"></i>
                {{ reviewer.reviewsCompleted ?? 0 }} completed
                <template v-if="reviewer.reviewsCompletedLastYear"
                  >({{ reviewer.reviewsCompletedLastYear }} past year)</template
                >
              </li>
              <li>
                <i class="fas fa-envelope-open" aria-hidden="true"></i>
                Accepted {{ reviewer.invitationsAccepted ?? 0 }} of
                {{ pluralize(reviewer.invitationsSent ?? 0, "invitation") }}
              </li>
              <li :title="formatDate(reviewer.lastActive)">
                <i class="fas fa-clock" aria-hidden="true"></i>
                {{ lastActive(reviewer) }}
              </li>
            </ul>
            <p v-if="reviewer.notes" class="reviewer-row-notes">{{ reviewer.notes }}</p>
          </div>
        </li>
      </ul>

      <footer v-if="filteredReviewers.length" class="review-list-footer">
        <span>{{ pluralize(filteredReviewers.length, "reviewer") }}</span>
      </footer>
    </section>
  </div>

  <BootstrapModal id="add-modal" ref="addModal" title="Add Reviewer" size="lg" centered>
    <template #content>
      <ReviewerEditForm
        id="add-reviewer-form"
        ref="addForm"
        :is-edit="false"
        @success="
          async () => {
            await retrieveReviewers();
            addModal?.hide();
          }
        "
      />
    </template>
  </BootstrapModal>
  <BootstrapModal id="edit-modal" ref="editModal" title="Edit Reviewer" size="lg" centered>
    <template #content>
      <ReviewerEditForm
        id="edit-reviewer-form"
        ref="editForm"
        :is-edit="true"
        :reviewer="editing ?? undefined"
        @success="
          async () => {
            await retrieveReviewers();
            editModal?.hide();
          }
        "
      />
    </template>
  </BootstrapModal>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from "vue";
import { useReviewEditorAPI } from "@/composables/api";
import BootstrapModal from "@/components/BootstrapModal.vue";
import ReviewAvatar from "@/components/ReviewAvatar.vue";
import ReviewerActions from "@/components/ReviewerActions.vue";
import ReviewerEditForm from "@/components/ReviewerEditForm.vue";
import type { Reviewer } from "@/types";
import { daysSince, formatDate } from "@/util";

const { findReviewers } = useReviewEditorAPI();
const reviewers = ref<Reviewer[]>([]);
const loading = ref(true);
const error = ref("");
const name = ref("");
const language = ref("");
const status = ref<"active" | "inactive" | "all">("active");
const editing = ref<Reviewer | null>(null);
const editForm = ref<InstanceType<typeof ReviewerEditForm> | null>(null);
const editModal = ref<InstanceType<typeof BootstrapModal> | null>(null);
const addForm = ref<InstanceType<typeof ReviewerEditForm> | null>(null);
const addModal = ref<InstanceType<typeof BootstrapModal> | null>(null);

const filteredReviewers = computed(() => {
  const term = name.value.trim().toLowerCase();
  return reviewers.value.filter(reviewer => {
    if (status.value !== "all" && reviewer.isActive !== (status.value === "active")) return false;
    if (language.value && !reviewer.programmingLanguages.includes(language.value)) return false;
    if (!term) return true;
    const profile = reviewer.memberProfile;
    return [
      profile.name,
      profile.username,
      profile.email,
      ...reviewer.programmingLanguages,
      ...reviewer.subjectAreas,
    ].some(text => text?.toLowerCase().includes(term));
  });
});

const programmingLanguages = computed(() =>
  [...new Set(reviewers.value.flatMap(reviewer => reviewer.programmingLanguages))].sort()
);

function pluralize(count: number, noun: string) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}
function availability(reviewer: Reviewer) {
  if (!reviewer.isActive) return { label: "Inactive", icon: "fa-pause" };
  if (reviewer.currentReviews) {
    return {
      label: `${pluralize(reviewer.currentReviews, "review")} in progress`,
      icon: "fa-hourglass-half",
    };
  }
  return { label: "Available", icon: "fa-check" };
}
function lastActive(reviewer: Reviewer) {
  if (!reviewer.lastActive) return "Never active";
  const days = daysSince(reviewer.lastActive);
  return days === "Today" ? "Active today" : `Active ${days} ago`;
}
async function edit(reviewer: Reviewer) {
  editing.value = reviewer;
  // the form reads the reviewer once it has rendered with it
  await nextTick();
  editForm.value?.resetForm();
  editModal.value?.show();
}

onMounted(retrieveReviewers);

async function retrieveReviewers() {
  error.value = "";
  try {
    const response = await findReviewers({});
    if (response.status >= 400) throw new Error();
    reviewers.value = response.data;
  } catch {
    error.value = "Couldn't load reviewers.";
  } finally {
    loading.value = false;
  }
}
</script>
