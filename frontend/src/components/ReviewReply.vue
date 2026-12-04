<template>
  <section class="review-composer" aria-labelledby="reply-heading">
    <header>
      <h3 id="reply-heading">
        <i class="fas fa-envelope-open-text me-2" aria-hidden="true"></i>Will you review this model?
      </h3>
      <small>Reply by {{ formatDate(invitation.expires) }}</small>
    </header>
    <div class="p-3">
      <p v-if="invitation.accepted === false">
        You declined this invitation. You can still accept it until it expires.
      </p>
      <p v-else>
        Reviewing is a short checklist: does the model run, is it documented, and is its code clean?
        Questions can go to
        <a class="review-person" :href="invitation.editorUrl">{{ invitation.editorName }}</a
        >.
      </p>
      <details v-if="guidelines">
        <summary>Review criteria</summary>
        <div class="review-guidelines" v-html="guidelines"></div>
      </details>
      <p v-if="error" class="small text-danger mt-3 mb-0" role="alert">{{ error }}</p>
      <div class="d-flex flex-wrap gap-2 mt-3">
        <ConfirmButton
          v-if="invitation.accepted !== false"
          class="ms-auto"
          confirm-label="Yes, decline"
          confirm-variant="btn-danger"
          title="The editor will be told"
          :disabled="pending"
          @confirm="reply(false)"
        >
          Decline
        </ConfirmButton>
        <button
          type="button"
          class="btn btn-primary"
          :class="{ 'ms-auto': invitation.accepted === false }"
          :disabled="pending"
          @click="reply(true)"
        >
          Accept
        </button>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  errorText,
  useReviewWorkspaceAPI,
  type OwnInvitation,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";
import { formatDate } from "@/util";

const props = defineProps<{ reviewId: string; invitation: OwnInvitation; guidelines?: string }>();
const emit = defineEmits<{ updated: [workspace: ReviewWorkspaceResponse] }>();
const api = useReviewWorkspaceAPI();
const pending = ref(false);
const error = ref("");

async function reply(accepted: boolean) {
  if (pending.value) return;
  pending.value = true;
  error.value = "";
  try {
    const response = await api.reply(props.reviewId, accepted);
    if (response.status >= 400) throw new Error(errorText(response.data, ""));
    emit("updated", response.data);
  } catch (err) {
    error.value = err instanceof Error && err.message ? err.message : "Couldn't send your reply.";
  } finally {
    pending.value = false;
  }
}
</script>
