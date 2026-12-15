<template>
  <div>
    <label for="peer-reviewer-search" class="visually-hidden">{{ label }}</label>
    <VueMultiSelect
      v-model="value"
      id="peer-reviewer-search"
      name="Reviewer"
      :placeholder="placeholder"
      :multiple="false"
      track-by="id"
      label="id"
      :allow-empty="true"
      :options="availableReviewers"
      :loading="isLoading"
      :searchable="true"
      :internal-search="false"
      :close-on-select="true"
      :show-labels="false"
      :options-limit="50"
      @open="matchingReviewers.length || isLoading || fetchMatchingReviewers(query)"
      @search-change="search"
    >
      <template #option="{ option }">
        <strong>{{ option.memberProfile.name }}</strong>
        <small class="text-muted ms-2">{{ option.memberProfile.email }}</small>
        <small class="d-block text-muted">
          {{ option.currentReviews ?? 0 }} in progress,
          {{ option.reviewsCompleted ?? 0 }} completed, last active
          {{ formatDate(option.lastActive, "never") }}
        </small>
        <small
          v-if="option.programmingLanguages?.length || option.subjectAreas?.length"
          class="d-block"
          >{{ [...option.programmingLanguages, ...option.subjectAreas].join(", ") }}</small
        >
      </template>
      <template #singleLabel="{ option }">{{ option.memberProfile.name }}</template>
      <template #noOptions>No eligible reviewers found.</template>
      <template #noResult>No eligible reviewers found.</template>
    </VueMultiSelect>
    <div v-if="error" class="text-danger mt-1" role="alert">
      {{ error }}
      <button class="btn btn-link p-0" @click="fetchMatchingReviewers(query)">Retry</button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import VueMultiSelect from "vue-multiselect";
import { useDebounceFn } from "@vueuse/core";
import { useReviewEditorAPI } from "@/composables/api";
import type { Reviewer } from "@/types";
import { formatDate } from "@/util";

const props = withDefaults(
  defineProps<{
    modelValue?: Reviewer | null;
    label?: string;
    placeholder?: string;
    excludedIds?: number[];
  }>(),
  { label: "Search for peer reviewers", placeholder: "Find a reviewer", excludedIds: () => [] }
);
const emit = defineEmits(["update:modelValue"]);
const { findReviewers } = useReviewEditorAPI();
const matchingReviewers = ref<Reviewer[]>([]);
const isLoading = ref(false);
const error = ref("");
const query = ref("");
const availableReviewers = computed(() =>
  matchingReviewers.value.filter(
    reviewer => reviewer.isActive && !props.excludedIds.includes(reviewer.id)
  )
);
const value = computed({
  get: () => props.modelValue,
  set: value => emit("update:modelValue", value),
});
let requestVersion = 0;
const debouncedSearch = useDebounceFn(
  (term: string, version: number) => fetchMatchingReviewers(term, version),
  600
);
function search(term: string) {
  query.value = term;
  const version = ++requestVersion;
  isLoading.value = true;
  return debouncedSearch(term, version);
}
async function fetchMatchingReviewers(term: string, version = ++requestVersion) {
  isLoading.value = true;
  error.value = "";
  try {
    const response = await findReviewers({ query: term });
    if (response.status >= 400) throw new Error();
    if (version === requestVersion) matchingReviewers.value = response.data;
  } catch {
    if (version === requestVersion) {
      matchingReviewers.value = [];
      error.value = "Could not search reviewers.";
    }
  } finally {
    if (version === requestVersion) isLoading.value = false;
  }
}
</script>
