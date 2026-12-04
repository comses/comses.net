<template>
  <section class="review-composer" aria-labelledby="feedback-heading">
    <header>
      <h3 id="feedback-heading">
        <i class="fas fa-clipboard-check me-2" aria-hidden="true"></i>Your review
      </h3>
      <small v-if="invitation.overdue && invitation.due" class="text-danger">
        Overdue since {{ formatDate(invitation.due) }}
      </small>
    </header>
    <form class="p-3" @submit.prevent>
      <details v-if="guidelines" class="mb-3">
        <summary>Review criteria</summary>
        <div class="review-guidelines" v-html="guidelines"></div>
      </details>

      <fieldset v-for="criterion in criteria" :key="criterion.met" class="review-criterion">
        <legend>{{ criterion.label }}</legend>
        <p>{{ criterion.question }}</p>
        <div class="btn-group btn-group-sm" role="group" :aria-label="criterion.label">
          <template v-for="option in [true, false]" :key="String(option)">
            <input
              :id="`${criterion.met}-${option}`"
              v-model="form[criterion.met]"
              :name="criterion.met"
              type="radio"
              class="btn-check"
              :value="option"
              :disabled="pending"
            />
            <label class="btn btn-outline-gray" :for="`${criterion.met}-${option}`">
              {{ option ? "Met" : "Not met" }}
            </label>
          </template>
        </div>
        <label :for="criterion.comments" class="visually-hidden"
          >{{ criterion.label }} comments</label
        >
        <textarea
          :id="criterion.comments"
          v-model="form[criterion.comments]"
          class="form-control mt-2"
          :class="{ 'is-invalid': fieldErrors[criterion.comments] }"
          rows="3"
          :disabled="pending"
          :placeholder="form[criterion.met] ? 'Comments (optional)' : 'What needs to change?'"
        ></textarea>
        <div class="invalid-feedback">{{ fieldErrors[criterion.comments] }}</div>
      </fieldset>

      <fieldset class="review-criterion">
        <legend>Recommendation</legend>
        <div v-for="option in recommendations" :key="option.value" class="form-check">
          <input
            :id="`recommendation-${option.value}`"
            v-model="form.recommendation"
            name="recommendation"
            type="radio"
            class="form-check-input"
            :class="{ 'is-invalid': fieldErrors.recommendation }"
            :value="option.value"
            :disabled="pending"
          />
          <label class="form-check-label" :for="`recommendation-${option.value}`">
            {{ option.label }}
          </label>
        </div>
        <div v-if="fieldErrors.recommendation" class="invalid-feedback d-block">
          {{ fieldErrors.recommendation }}
        </div>
      </fieldset>

      <label for="review-private-notes" class="form-label">
        <i class="fas fa-lock me-1" aria-hidden="true"></i>Notes for the editor
      </label>
      <textarea
        id="review-private-notes"
        v-model="form.privateReviewerNotes"
        class="form-control"
        rows="2"
        :disabled="pending"
        placeholder="Not shared with the author"
      ></textarea>

      <p
        v-if="notice"
        class="small mt-3 mb-0"
        :class="notice.kind === 'error' ? 'text-danger' : 'text-success'"
        :role="notice.kind === 'error' ? 'alert' : 'status'"
      >
        {{ notice.text }}
      </p>
      <div class="d-flex flex-wrap gap-2 mt-3">
        <button type="button" class="btn btn-outline-gray" :disabled="pending" @click="save(false)">
          Save draft
        </button>
        <ConfirmButton
          class="ms-auto"
          variant="btn-primary"
          confirm-label="Yes, submit"
          title="You can't edit your review after submitting it"
          :disabled="pending"
          @confirm="save(true)"
        >
          Submit to editor
        </ConfirmButton>
      </div>
    </form>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  criteria,
  errorText,
  useReviewWorkspaceAPI,
  type FeedbackForm,
  type OwnInvitation,
  type ReviewWorkspaceResponse,
  type WorkspaceFeedback,
} from "@/composables/api/reviewWorkspace";
import { formatDate } from "@/util";

const props = defineProps<{
  reviewId: string;
  feedback: WorkspaceFeedback;
  invitation: OwnInvitation;
  guidelines?: string;
}>();
const emit = defineEmits<{
  updated: [workspace: ReviewWorkspaceResponse];
  "dirty-change": [dirty: boolean];
}>();
const api = useReviewWorkspaceAPI();

const recommendations = [
  { value: "accept", label: "Accept: the model meets every criterion" },
  { value: "revise", label: "Revise: the author should make changes" },
] as const;

function fromFeedback(feedback: WorkspaceFeedback): FeedbackForm {
  return {
    recommendation: feedback.recommendation,
    hasNarrativeDocumentation: feedback.hasNarrativeDocumentation,
    narrativeDocumentationComments: feedback.narrativeDocumentationComments,
    hasCleanCode: feedback.hasCleanCode,
    cleanCodeComments: feedback.cleanCodeComments,
    isRunnable: feedback.isRunnable,
    runnableComments: feedback.runnableComments,
    privateReviewerNotes: feedback.privateReviewerNotesRaw ?? "",
  };
}
const saved = ref(fromFeedback(props.feedback));
const form = ref<FeedbackForm>({ ...saved.value });
const pending = ref(false);
const notice = ref<{ kind: "error" | "success"; text: string } | null>(null);
const fieldErrors = ref<Record<string, string>>({});

const dirty = computed(() => JSON.stringify(form.value) !== JSON.stringify(saved.value));
watch(dirty, value => emit("dirty-change", value));
onBeforeUnmount(() => emit("dirty-change", false));

async function save(submit: boolean) {
  if (pending.value) return;
  pending.value = true;
  notice.value = null;
  fieldErrors.value = {};
  try {
    const response = await api.saveFeedback(props.reviewId, {
      ...form.value,
      feedbackId: props.feedback.id,
      reviewerSubmitted: submit,
    });
    if (response.status >= 400) {
      // errors on the form's own fields show beside them, the rest above the buttons
      const data = response.data;
      if (data && typeof data === "object" && !Array.isArray(data)) {
        const known = Object.keys(form.value);
        const rest: Record<string, unknown> = {};
        for (const [key, messages] of Object.entries(data)) {
          if (known.includes(key))
            fieldErrors.value[key] = ([] as string[]).concat(messages as string[]).join(" ");
          else rest[key] = messages;
        }
        const text = errorText(rest, "");
        throw new Error(
          text || (Object.keys(fieldErrors.value).length ? "Check the highlighted fields." : "")
        );
      }
      throw new Error(errorText(data, ""));
    }
    saved.value = { ...form.value };
    emit("dirty-change", false);
    if (!submit) notice.value = { kind: "success", text: "Draft saved." };
    emit("updated", response.data);
  } catch (err) {
    const text = err instanceof Error && err.message ? err.message : "Couldn't save your review.";
    notice.value = { kind: "error", text };
  } finally {
    pending.value = false;
  }
}
</script>
