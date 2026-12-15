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
        ref="letterInput"
        v-model="notesToAuthor"
        :disabled="pending"
        class="form-control"
        :class="{ 'is-invalid': letterNeeded }"
        rows="5"
        placeholder="Summarize the reviewers' findings and the changes needed"
      ></textarea>
      <p v-if="letterNeeded" class="small text-danger mt-1 mb-0" role="alert">
        Requesting revisions needs a message to the author of at least
        {{ MIN_LETTER_LENGTH }} characters.
      </p>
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
        <ConfirmButton
          class="ms-auto"
          variant="btn-warning"
          confirm-variant="btn-warning"
          confirm-label="Yes, request revisions"
          title="Emails the author your message"
          :disabled="pending"
          :guard="checkLetter"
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
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import {
  errorMessage,
  requireOk,
  useReviewWorkspaceAPI,
  type ReviewDecision,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";

const MIN_LETTER_LENGTH = 10;

const props = defineProps<{ reviewId: string; workspace: ReviewWorkspaceResponse }>();
const emit = defineEmits<{
  updated: [workspace: ReviewWorkspaceResponse];
  "dirty-change": [dirty: boolean];
}>();
const { decide } = useReviewWorkspaceAPI();
const pending = ref(false);
const notice = ref<{ kind: "error" | "success"; text: string } | null>(null);
const notesToAuthor = ref("");
const letterReady = computed(() => notesToAuthor.value.trim().length >= MIN_LETTER_LENGTH);
const letterInput = ref<HTMLTextAreaElement | null>(null);
const triedWithoutLetter = ref(false);
const letterNeeded = computed(() => triedWithoutLetter.value && !letterReady.value);
const privateEditorNotes = ref("");
const savedNotes = ref({ author: "", private: "" });
const responseFeedbackId = ref<number | null>(null);

const currentFeedback = computed(() => props.workspace.feedback.filter(item => item.isCurrent));
// the decision is saved on submitted feedback, preferring one that already holds a draft
const decisionFeedback = computed(() => {
  const submitted = currentFeedback.value.filter(item => item.reviewerSubmitted);
  const selected = submitted.find(item => item.id === responseFeedbackId.value);
  if (selected) return selected;
  return [...submitted].sort(
    (a, b) =>
      Number(Boolean(b.notesToAuthorRaw || b.privateEditorNotesRaw)) -
        Number(Boolean(a.notesToAuthorRaw || a.privateEditorNotesRaw)) || b.id - a.id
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

// requesting revisions without a message points the editor at the message instead
function checkLetter() {
  triedWithoutLetter.value = !letterReady.value;
  if (!letterReady.value) letterInput.value?.focus();
  return letterReady.value;
}

async function submit(action: ReviewDecision["action"]) {
  if (pending.value) return;
  pending.value = true;
  notice.value = null;
  try {
    const data = requireOk(
      await decide(props.reviewId, {
        action,
        feedbackId: decisionFeedback.value?.id,
        notesToAuthor: notesToAuthor.value,
        privateEditorNotes: privateEditorNotes.value,
      })
    );
    emit("dirty-change", false);
    emit("updated", data);
    await nextTick();
    resetNotes();
    if (action === "draft") notice.value = { kind: "success", text: "Draft saved." };
  } catch (err) {
    notice.value = { kind: "error", text: errorMessage(err, "Couldn't update the review.") };
  } finally {
    pending.value = false;
  }
}
</script>
