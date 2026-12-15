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
          <fieldset :disabled="pending">
            <legend class="form-label fs-6">Why are you closing it?</legend>
            <div v-for="option in REASONS" :key="option" class="form-check">
              <input
                :id="`close-reason-${option}`"
                v-model="choice"
                class="form-check-input"
                type="radio"
                name="close-reason"
                :value="option"
              />
              <label class="form-check-label" :for="`close-reason-${option}`">{{ option }}</label>
            </div>
            <textarea
              v-if="choice === OTHER"
              v-model="other"
              class="form-control mt-2"
              aria-label="Reason for closing"
              required
              maxlength="2000"
              rows="3"
            ></textarea>
          </fieldset>
          <p class="small text-muted mt-3 mb-0">Feedback is kept, and you can reopen it later.</p>
          <p v-if="error" class="small text-danger mt-2 mb-0" role="alert">{{ error }}</p>
        </div>
        <div class="modal-footer border-0">
          <button type="button" class="btn btn-outline-gray" data-bs-dismiss="modal">Cancel</button>
          <button class="btn btn-danger" :disabled="pending || !reason">Close review</button>
        </div>
      </form>
    </template>
  </BootstrapModal>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import BootstrapModal from "@/components/BootstrapModal.vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  errorMessage,
  requireOk,
  useReviewWorkspaceAPI,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";

const props = defineProps<{ reviewId: string; closed: boolean }>();
const emit = defineEmits<{ updated: [workspace: ReviewWorkspaceResponse] }>();
const { decide } = useReviewWorkspaceAPI();
const modal = ref<InstanceType<typeof BootstrapModal> | null>(null);
const OTHER = "Other";
const REASONS = ["Stale", "Duplicate", "Author request", OTHER] as const;
const choice = ref<(typeof REASONS)[number]>("Stale");
const other = ref("");
const reason = computed(() => (choice.value === OTHER ? other.value.trim() : choice.value));
const pending = ref(false);
const error = ref("");

async function submit(action: "close" | "reopen") {
  if (pending.value) return;
  pending.value = true;
  error.value = "";
  try {
    const data = requireOk(
      await decide(props.reviewId, {
        action,
        reason: action === "close" ? reason.value : undefined,
      })
    );
    modal.value?.hide();
    choice.value = "Stale";
    other.value = "";
    emit("updated", data);
  } catch (err) {
    error.value = errorMessage(err, "Couldn't update the review.");
  } finally {
    pending.value = false;
  }
}
</script>
