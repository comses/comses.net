<template>
  <span class="badge bg-gray">
    <i class="fas me-1" :class="icons[review.state]" aria-hidden="true"></i>{{ review.statusLabel }}
  </span>
</template>

<script setup lang="ts">
import type { ReviewState, ReviewSummary } from "@/composables/api/reviewWorkspace";

defineProps<{ review: ReviewSummary }>();

const icons: Record<ReviewState, string> = {
  closed: "fa-archive",
  certified: "fa-certificate",
  needs_reviewers: "fa-user-plus",
  awaiting_replies: "fa-envelope",
  awaiting_feedback: "fa-hourglass-half",
  ready_for_decision: "fa-gavel",
  awaiting_revisions: "fa-pen",
  invited: "fa-envelope-open",
  expired: "fa-calendar-times",
  declined: "fa-times",
  feedback_due: "fa-hourglass-half",
  with_author: "fa-pen",
  submitted: "fa-check",
  with_reviewers: "fa-hourglass-half",
  with_editor: "fa-gavel",
  revisions_requested: "fa-pen",
};
</script>
