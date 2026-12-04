<template>
  <ul class="review-criteria list-unstyled mb-0">
    <li v-for="criterion in criteria" :key="criterion.label">
      <i
        class="fas"
        :class="feedback[criterion.met] ? 'fa-check text-success' : 'fa-times text-danger'"
        :aria-label="feedback[criterion.met] ? 'Met' : 'Not met'"
      ></i>
      <div>
        <strong>{{ criterion.label }}</strong>
        <p class="preserve-lines">{{ feedback[criterion.comments] || "No comments" }}</p>
      </div>
    </li>
  </ul>
  <div v-if="feedback.privateReviewerNotes" class="review-private-note">
    <span class="badge bg-gray mb-1">Editors only</span>
    <div v-html="feedback.privateReviewerNotes"></div>
  </div>
</template>

<script setup lang="ts">
import { criteria, type WorkspaceFeedback } from "@/composables/api/reviewWorkspace";

defineProps<{ feedback: WorkspaceFeedback }>();
</script>
