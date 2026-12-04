<template>
  <span v-if="canRequest">
    <button type="button" :class="buttonClass" rel="nofollow" @click="reviewRequestModal?.show()">
      Request Peer Review
    </button>
    <BootstrapModal
      id="review-request-modal"
      title="Request Peer Review"
      ref="reviewRequestModal"
      size="xl"
      scrollable
      centered
    >
      <template #body>
        <ReviewReminders />
        <FormAlert :validation-errors="[]" :server-errors="reviewRequestErrors" />
      </template>
      <template #footer>
        <div v-if="!store.release.live" class="me-auto form-text">
          * You will be unable to publish this release until the process is complete.
        </div>
        <button type="button" class="btn btn-outline-gray" data-bs-dismiss="modal">Cancel</button>
        <button type="button" class="btn btn-danger" @click="submitReviewRequest">
          <span v-if="isLoading">
            <i class="fas fa-spinner fa-spin me-1"></i> Submitting Request...
          </span>
          <span v-else>Request Review</span>
        </button>
      </template>
    </BootstrapModal>
  </span>

  <span v-else-if="canNotify">
    <button type="button" :class="buttonClass" rel="nofollow" @click="reviewNotifyModal?.show()">
      Notify Reviewer of Changes
    </button>
    <BootstrapModal
      id="review-notify-modal"
      title="Notify Reviewers of Changes"
      ref="reviewNotifyModal"
      @shown="changesField?.focus()"
      @hidden="onNotifyHidden"
      centered
    >
      <template #body>
        <p>
          Submit this revision for review. Reviewers will be notified and asked for fresh feedback.
        </p>
        <label for="review-changes" class="form-label"
          >What changed? <span class="text-muted">(optional)</span></label
        >
        <textarea
          id="review-changes"
          ref="changesField"
          v-model="changesMade"
          class="form-control"
          rows="5"
          maxlength="5000"
        />
        <FormAlert :validation-errors="[]" :server-errors="reviewNotifyErrors" />
      </template>
      <template #footer>
        <button type="button" class="btn btn-outline-gray" data-bs-dismiss="modal">Cancel</button>
        <button
          type="button"
          class="btn btn-danger"
          :disabled="isLoading"
          @click="submitReviewNotify"
        >
          {{ isLoading ? "Submitting…" : "Submit revision" }}
        </button>
      </template>
    </BootstrapModal>
  </span>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import BootstrapModal from "@/components/BootstrapModal.vue";
import FormAlert from "@/components/form/FormAlert.vue";
import ReviewReminders from "@/components/ReviewReminders.vue";
import { errorText, useAxios } from "@/composables/api";
import { useReleaseEditorStore } from "@/stores/releaseEditor";

defineProps<{
  buttonClass: string;
}>();

const store = useReleaseEditorStore();
const { post } = useAxios();

const canRequest = computed(() => {
  return !store.release.reviewStatus;
});

const canNotify = computed(() => {
  return store.release.reviewStatus === "awaiting_author_changes";
});

const isLoading = ref(false);

const reviewRequestModal = ref<InstanceType<typeof BootstrapModal> | null>(null);
const reviewRequestErrors = ref<string[]>([]);

async function submitReviewRequest() {
  isLoading.value = true;
  reviewRequestErrors.value = [];
  const requestReviewUrl = store.release.urls.requestPeerReview ?? "";
  try {
    await post(requestReviewUrl, null, {
      onSuccess(response) {
        store.release.reviewStatus = response.data.reviewStatus;
        store.release.urls = response.data.urls;
        window.location.href = response.data.reviewReleaseUrl;
      },
      onError(error) {
        reviewRequestErrors.value = [
          errorText(error.response?.data, "Couldn't submit your review request."),
        ];
      },
    });
  } catch {
    if (!reviewRequestErrors.value.length) {
      reviewRequestErrors.value = ["Couldn't submit your review request."];
    }
  } finally {
    isLoading.value = false;
  }
}

const reviewNotifyModal = ref<InstanceType<typeof BootstrapModal> | null>(null);
const reviewNotifyErrors = ref<string[]>([]);
const changesMade = ref("");
const changesField = ref<HTMLTextAreaElement>();
const pendingReviewStatus = ref<string | null>(null);

function onNotifyHidden() {
  if (!pendingReviewStatus.value) return;
  store.release.reviewStatus = pendingReviewStatus.value;
  pendingReviewStatus.value = null;
  changesMade.value = "";
  window.dispatchEvent(new Event("reviews-changed"));
}

async function submitReviewNotify() {
  isLoading.value = true;
  reviewNotifyErrors.value = [];
  try {
    await post(
      store.release.urls.notifyReviewersOfChanges ?? "",
      { changesMade: changesMade.value },
      {
        onSuccess(response) {
          pendingReviewStatus.value = response.data.reviewStatus;
          reviewNotifyModal.value?.hide();
        },
        onError(error) {
          reviewNotifyErrors.value = [
            errorText(error.response?.data, "Couldn't notify reviewers of changes."),
          ];
        },
      }
    );
  } catch {
    if (!reviewNotifyErrors.value.length) {
      reviewNotifyErrors.value = ["Couldn't notify reviewers of changes."];
    }
  } finally {
    isLoading.value = false;
  }
}
</script>
