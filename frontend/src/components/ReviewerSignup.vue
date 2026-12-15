<template>
  <section class="review-signup" aria-labelledby="signup-heading">
    <i class="fas fa-clipboard-check review-signup-icon" aria-hidden="true"></i>
    <h2 id="signup-heading">Become a volunteer reviewer for CoMSES Net</h2>
    <p>
      Editors will invite you to review models that fit your expertise.
      <a href="/reviews/">Learn more about peer review</a>.
    </p>
    <button
      type="button"
      class="btn btn-primary"
      @click="
        form?.resetForm();
        modal?.show();
      "
    >
      <i class="fas fa-user-plus me-1" aria-hidden="true"></i>Become a reviewer
    </button>
  </section>

  <BootstrapModal
    id="signup-modal"
    ref="modal"
    title="Become a reviewer"
    size="lg"
    centered
    @hidden="completed && emit('joined')"
  >
    <template #content>
      <ReviewerEditForm
        id="signup-reviewer-form"
        ref="form"
        :member-profile-id="memberProfileId"
        :is-edit="false"
        @success="
          () => {
            completed = true;
            modal?.hide();
          }
        "
      />
    </template>
  </BootstrapModal>
</template>

<script setup lang="ts">
import { ref } from "vue";
import BootstrapModal from "@/components/BootstrapModal.vue";
import ReviewerEditForm from "@/components/ReviewerEditForm.vue";

defineProps<{ memberProfileId: number }>();
const emit = defineEmits<{ joined: [] }>();

const completed = ref(false);
const form = ref<InstanceType<typeof ReviewerEditForm> | null>(null);
const modal = ref<InstanceType<typeof BootstrapModal> | null>(null);
</script>
