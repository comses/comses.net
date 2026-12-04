<template>
  <section class="review-people" aria-labelledby="reviewers-heading">
    <h3 id="reviewers-heading" class="review-people-label">Reviewers</h3>
    <p v-if="!invitationsLoaded && !errors.length" class="small text-muted mb-0">Loading…</p>
    <template v-else-if="invitationsLoaded">
      <ul v-if="invitations.length || !disabled" class="review-roster list-unstyled mb-0">
        <li
          v-for="inv in invitations"
          :key="inv.id"
          :class="{ 'is-inactive': inv.accepted === false }"
        >
          <ReviewAvatar
            :name="inv.reviewer?.memberProfile.name ?? 'Former reviewer'"
            :src="inv.reviewer?.memberProfile.avatarUrl"
            small
          />
          <a
            v-if="inv.reviewer"
            class="review-roster-name text-truncate review-person"
            :href="inv.reviewer.memberProfile.profileUrl"
            >{{ inv.reviewer.memberProfile.name }}</a
          >
          <span v-else class="review-roster-name text-truncate text-muted">Former reviewer</span>
          <span class="review-roster-status" :class="{ 'text-danger': inv.isFeedbackOverdue }">
            <i :class="`fas ${standing(inv).icon}`" aria-hidden="true"></i>{{ standing(inv).text }}
          </span>
          <button
            v-if="!disabled && inv.accepted === null && inv.reviewer"
            type="button"
            class="btn btn-link btn-sm p-0"
            :disabled="pending"
            @click="resendEmail(inv.slug)"
          >
            {{ inv.isExpired ? "Invite again" : "Resend" }}
          </button>
        </li>
        <li v-if="!disabled" class="review-roster-invite">
          <span class="review-avatar review-avatar-sm review-avatar-add" aria-hidden="true">
            <i class="fas fa-plus"></i>
          </span>
          <ReviewerSearch
            :key="searchKey"
            v-model="candidateReviewer"
            :excluded-ids="excludedIds"
            label="Invite a reviewer"
            placeholder="Invite a reviewer by name or email"
          />
          <button
            v-if="candidateReviewer"
            class="btn btn-sm btn-primary"
            type="button"
            :disabled="pending"
            @click="sendEmail"
          >
            {{ pending ? "Sending…" : "Send invitation" }}
          </button>
        </li>
      </ul>
      <p v-else class="small text-muted mb-0">No one was invited.</p>
    </template>
    <button v-else class="btn btn-sm btn-outline-gray" @click="retrieveInvitations">
      Try again
    </button>
    <p v-if="errors.length" class="small text-danger mt-1 mb-0" role="alert">
      <span v-for="error in errors" :key="error" class="d-block">{{ error }}</span>
    </p>
    <p v-if="success" class="small text-success mt-1 mb-0" role="status">{{ success }}</p>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useReviewEditorAPI } from "@/composables/api";
import ReviewAvatar from "@/components/ReviewAvatar.vue";
import ReviewerSearch from "@/components/ReviewerSearch.vue";
import type { ReviewSummary, WorkspaceFeedback } from "@/composables/api/reviewWorkspace";
import type { Reviewer, ReviewInvitation } from "@/types";
import { formatDate } from "@/util";

const props = defineProps<{
  reviewId: string;
  review: ReviewSummary;
  feedback: WorkspaceFeedback[];
}>();
const emit = defineEmits<{ changed: [] }>();
const { listInvitations, sendInvitation, resendInvitation, serverErrors } = useReviewEditorAPI();
const invitations = ref<ReviewInvitation[]>([]);
const candidateReviewer = ref<Reviewer | null>(null);
// remounts the search to clear it after an invitation goes out
const searchKey = ref(0);
const invitationsLoaded = ref(false);
const pending = ref(false);
const errors = ref<string[]>([]);
const success = ref("");

const disabled = computed(() => props.review.closed || props.review.status === "complete");
const excludedIds = computed(() =>
  invitations.value.flatMap(inv => (inv.reviewer ? [inv.reviewer.id] : []))
);

// where each reviewer stands in the current round
function standing(inv: ReviewInvitation) {
  if (inv.accepted === null) {
    return inv.isExpired
      ? { text: "Invitation expired", icon: "fa-envelope" }
      : { text: `Invited ${formatDate(inv.dateSent)}`, icon: "fa-envelope" };
  }
  if (inv.accepted === false) return { text: "Declined", icon: "fa-ban" };
  if (inv.feedbackDueDate) {
    return inv.isFeedbackOverdue
      ? { text: `Feedback overdue since ${formatDate(inv.feedbackDueDate)}`, icon: "fa-clock" }
      : { text: `Feedback due ${formatDate(inv.feedbackDueDate)}`, icon: "fa-hourglass-half" };
  }
  const latest = props.feedback.find(item => item.invitation === inv.id && item.isCurrent);
  if (latest?.reviewerSubmitted) {
    const date = latest.submittedAt ?? latest.lastModified;
    return { text: `Submitted ${formatDate(date)}`, icon: "fa-check" };
  }
  return { text: "Accepted", icon: "fa-handshake" };
}

onMounted(retrieveInvitations);
// invitation due dates depend on the review's status and closed state
watch(
  () => [props.review.status, props.review.closed],
  () => retrieveInvitations()
);
async function retrieveInvitations() {
  try {
    const response = await listInvitations(props.reviewId);
    if (response.status >= 400) throw new Error();
    invitations.value = response.data;
    invitationsLoaded.value = true;
    errors.value = [];
  } catch {
    errors.value = serverErrors.value.length
      ? [...serverErrors.value]
      : ["Couldn't load reviewers."];
  }
}
function stopInviting() {
  candidateReviewer.value = null;
  searchKey.value++;
}
async function send(
  request: () => Promise<{ status: number }>,
  done: string,
  failed: string,
  clearSearch = false
) {
  if (pending.value) return;
  pending.value = true;
  errors.value = [];
  success.value = "";
  try {
    if ((await request()).status >= 400) throw new Error();
    if (clearSearch) stopInviting();
    await retrieveInvitations();
    success.value = done;
    emit("changed");
  } catch {
    errors.value = serverErrors.value.length ? [...serverErrors.value] : [failed];
  } finally {
    pending.value = false;
  }
}
function sendEmail() {
  const reviewer = candidateReviewer.value;
  if (reviewer) {
    send(
      () => sendInvitation(props.reviewId, reviewer),
      "Invitation sent.",
      "Couldn't send the invitation.",
      true
    );
  }
}
function resendEmail(slug: string) {
  send(
    () => resendInvitation(props.reviewId, slug),
    "Invitation resent.",
    "Couldn't resend the invitation."
  );
}
</script>
