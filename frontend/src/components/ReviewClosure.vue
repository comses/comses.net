<template>
  <ConfirmButton
    v-if="closed"
    confirm-label="Yes, reopen"
    small
    :disabled="pending"
    @confirm="submit('reopen')"
  >
    <i class="fas fa-undo me-1" aria-hidden="true"></i>Reopen
  </ConfirmButton>
  <button
    v-else
    type="button"
    class="btn btn-sm btn-outline-gray"
    @click="
      error = '';
      modal?.show();
    "
  >
    <i class="fas fa-archive me-1" aria-hidden="true"></i>Close review
  </button>
  <p v-if="error && closed" class="small text-danger mb-0" role="alert">{{ error }}</p>

  <BootstrapModal id="close-review-modal" ref="modal" title="Close this review" centered>
    <template #content>
      <form @submit.prevent="submit('close')">
        <div class="modal-body">
          <label for="close-reason" class="form-label">Why are you closing it?</label>
          <textarea
            id="close-reason"
            v-model="reason"
            class="form-control"
            required
            maxlength="2000"
            rows="4"
            :disabled="pending"
          ></textarea>
          <p class="small text-muted mt-2 mb-0">Feedback is kept, and you can reopen it later.</p>
          <p v-if="error" class="small text-danger mt-2 mb-0" role="alert">{{ error }}</p>
        </div>
        <div class="modal-footer border-0">
          <button type="button" class="btn btn-outline-gray" data-bs-dismiss="modal">Cancel</button>
          <button class="btn btn-danger" :disabled="pending || !reason.trim()">Close review</button>
        </div>
      </form>
    </template>
  </BootstrapModal>
</template>

<script setup lang="ts">
import { ref } from "vue";
import BootstrapModal from "@/components/BootstrapModal.vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  errorText,
  useReviewWorkspaceAPI,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";

const props = defineProps<{ reviewId: string; closed: boolean }>();
const emit = defineEmits<{ updated: [workspace: ReviewWorkspaceResponse] }>();
const { decide } = useReviewWorkspaceAPI();
const modal = ref<InstanceType<typeof BootstrapModal> | null>(null);
const reason = ref("");
const pending = ref(false);
const error = ref("");

async function submit(action: "close" | "reopen") {
  if (pending.value) return;
  pending.value = true;
  error.value = "";
  try {
    const response = await decide(props.reviewId, { action, reason: reason.value || undefined });
    if (response.status >= 400) throw new Error(errorText(response.data, ""));
    modal.value?.hide();
    reason.value = "";
    emit("updated", response.data);
  } catch (err) {
    error.value = err instanceof Error && err.message ? err.message : "Couldn't update the review.";
  } finally {
    pending.value = false;
  }
}
</script>
