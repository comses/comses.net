<template>
  <section
    v-if="editable && decisionFeedback"
    class="review-composer"
    aria-labelledby="decision-heading"
  >
    <header>
      <h3 id="decision-heading">
        <i class="fas fa-gavel me-2" aria-hidden="true"></i>Your decision
      </h3>
      <small v-if="waitingOn">{{ waitingOn }}</small>
    </header>
    <div class="p-3">
      <label for="review-letter" class="form-label"
        >Message to author
        <span class="text-muted">(only sent if you request revisions)</span></label
      >
      <textarea
        id="review-letter"
        v-model="notesToAuthor"
        :disabled="pending"
        class="form-control"
        rows="5"
        placeholder="Summarize the reviewers' findings and the changes needed"
      ></textarea>
      <details class="mt-2" :open="!!savedNotes.private">
        <summary class="text-muted">
          <i class="fas fa-lock me-1" aria-hidden="true"></i>Private editor notes
        </summary>
        <label for="review-private" class="visually-hidden">Private editor notes</label>
        <textarea
          id="review-private"
          v-model="privateEditorNotes"
          :disabled="pending"
          class="form-control mt-2"
          rows="2"
        ></textarea>
      </details>
      <p
        v-if="notice"
        class="small mt-3 mb-0"
        :class="notice.kind === 'error' ? 'text-danger' : 'text-success'"
        :role="notice.kind === 'error' ? 'alert' : 'status'"
      >
        {{ notice.text }}
      </p>
      <div class="d-flex flex-wrap gap-2 mt-3">
        <button
          type="button"
          class="btn btn-outline-gray"
          :disabled="pending"
          @click="submit('draft')"
        >
          Save draft
        </button>
        <template v-if="decisionFeedback.reviewerSubmitted">
          <ConfirmButton
            class="ms-auto"
            variant="btn-warning"
            confirm-variant="btn-warning"
            confirm-label="Yes, request revisions"
            :title="
              letterReady ? 'Emails the author your message' : 'Write a message to the author first'
            "
            :disabled="pending || !letterReady"
            @confirm="submit('revisions')"
          >
            Request revisions
          </ConfirmButton>
          <ConfirmButton
            variant="btn-primary"
            confirm-label="Yes, certify"
            title="Sends the author a certification notice, without your message"
            :disabled="pending"
            @confirm="submit('certify')"
          >
            Certify
          </ConfirmButton>
        </template>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  errorText,
  useReviewWorkspaceAPI,
  type ReviewDecision,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";

const props = defineProps<{ reviewId: string; workspace: ReviewWorkspaceResponse }>();
const emit = defineEmits<{
  updated: [workspace: ReviewWorkspaceResponse];
  "dirty-change": [dirty: boolean];
}>();
const { decide } = useReviewWorkspaceAPI();
const pending = ref(false);
const notice = ref<{ kind: "error" | "success"; text: string } | null>(null);
const notesToAuthor = ref("");
// the server asks for at least this much explanation
const letterReady = computed(() => notesToAuthor.value.trim().length >= 10);
const privateEditorNotes = ref("");
const savedNotes = ref({ author: "", private: "" });
const responseFeedbackId = ref<number | null>(null);

const currentFeedback = computed(() => props.workspace.feedback.filter(item => item.isCurrent));
// the response is saved on one of this round's feedback, preferring submitted feedback and
// feedback that already holds a draft
const decisionFeedback = computed(() => {
  const current = currentFeedback.value;
  const hasSubmitted = current.some(item => item.reviewerSubmitted);
  const selected = current.find(item => item.id === responseFeedbackId.value);
  if (selected && (selected.reviewerSubmitted || !hasSubmitted)) return selected;
  return [...current].sort(
    (a, b) =>
      Number(b.reviewerSubmitted) - Number(a.reviewerSubmitted) ||
      Number(Boolean(b.notesToAuthorRaw || b.privateEditorNotesRaw)) -
        Number(Boolean(a.notesToAuthorRaw || a.privateEditorNotesRaw)) ||
      b.id - a.id
  )[0];
});
const editable = computed(
  () =>
    !props.workspace.review.closed &&
    !["complete", "awaiting_author_changes"].includes(props.workspace.review.status)
);
const waitingOn = computed(() => {
  const names = currentFeedback.value
    .filter(item => !item.reviewerSubmitted)
    .map(item => item.reviewerName);
  if (!names.length) return "";
  if (names.length === 1) return `${names[0]} hasn't submitted yet`;
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)} haven't submitted yet`;
});
// a hidden composer, as on a closed review, has nothing to lose
const dirty = computed(
  () =>
    editable.value &&
    (notesToAuthor.value !== savedNotes.value.author ||
      privateEditorNotes.value !== savedNotes.value.private)
);
watch(dirty, value => emit("dirty-change", value));
onBeforeUnmount(() => emit("dirty-change", false));

watch(
  decisionFeedback,
  next => {
    const nextId = next?.id ?? null;
    if (nextId === responseFeedbackId.value) return;
    const preserveDraft = dirty.value;
    responseFeedbackId.value = nextId;
    if (!preserveDraft) resetNotes();
  },
  { immediate: true }
);
watch(editable, value => {
  if (!value) notice.value = null;
});

function resetNotes() {
  const author = decisionFeedback.value?.notesToAuthorRaw ?? "";
  const privateNotes = decisionFeedback.value?.privateEditorNotesRaw ?? "";
  savedNotes.value = { author, private: privateNotes };
  notesToAuthor.value = author;
  privateEditorNotes.value = privateNotes;
}

async function submit(action: ReviewDecision["action"]) {
  if (pending.value) return;
  pending.value = true;
  notice.value = null;
  try {
    const response = await decide(props.reviewId, {
      action,
      feedbackId: decisionFeedback.value?.id,
      notesToAuthor: notesToAuthor.value,
      privateEditorNotes: privateEditorNotes.value,
    });
    if (response.status >= 400) throw new Error(errorText(response.data, ""));
    emit("dirty-change", false);
    emit("updated", response.data);
    // read the saved notes back once the new workspace reaches this component
    await nextTick();
    resetNotes();
    if (action === "draft") notice.value = { kind: "success", text: "Draft saved." };
  } catch (err) {
    const text = err instanceof Error && err.message ? err.message : "Couldn't update the review.";
    notice.value = { kind: "error", text };
  } finally {
    pending.value = false;
  }
}
</script>
