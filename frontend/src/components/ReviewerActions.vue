<template>
  <div class="d-flex flex-wrap align-items-center gap-2">
    <template v-if="reviewer.isActive">
      <button type="button" class="btn btn-primary btn-sm" @click="emit('edit')">
        <i class="fas fa-pen me-1" aria-hidden="true"></i>Edit details
      </button>
      <ConfirmButton
        confirm-label="Yes, deactivate"
        confirm-variant="btn-danger"
        small
        title="Hides them from invitation searches"
        :disabled="pending"
        @confirm="setActive(false)"
      >
        <i class="fas fa-trash-alt me-1" aria-hidden="true"></i>Deactivate
      </ConfirmButton>
    </template>
    <button
      v-else
      type="button"
      class="btn btn-outline-gray btn-sm"
      :disabled="pending"
      @click="setActive(true)"
    >
      Reactivate
    </button>
    <span v-if="error" class="small text-danger" role="alert">{{ error }}</span>
  </div>
</template>

<script setup lang="ts">
import { ref } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import { useReviewEditorAPI } from "@/composables/api";
import type { Reviewer } from "@/types";

const props = defineProps<{ reviewer: Reviewer }>();
const emit = defineEmits<{ edit: []; changeActiveState: [Reviewer] }>();

const pending = ref(false);
const error = ref("");
const { updateReviewer } = useReviewEditorAPI();

async function setActive(isActive: boolean) {
  pending.value = true;
  error.value = "";
  try {
    const response = await updateReviewer(props.reviewer.id, {
      memberProfileId: props.reviewer.memberProfile.id,
      isActive,
    });
    if (response.status >= 400) throw new Error();
    emit("changeActiveState", response.data);
  } catch {
    error.value = "Couldn't update this reviewer. Please try again.";
  } finally {
    pending.value = false;
  }
}
</script>
