<template>
  <p v-if="loading" class="text-muted">Loading review…</p>
  <div v-else-if="!workspace" class="alert alert-danger" role="alert">
    <template v-if="unavailable">This review isn't available here.</template>
    <template v-else>
      Couldn't load this review.
      <button class="btn btn-link p-0 align-baseline" @click="load()">Try again</button>
    </template>
  </div>
  <article v-else>
    <header class="review-workspace-header">
      <div class="review-workspace-title">
        <h2>
          <a :href="workspace.review.modelUrl" target="_blank" rel="noopener">{{
            workspace.review.title
          }}</a>
          <span class="badge bg-gray">v{{ workspace.review.version }}</span>
        </h2>
        <div class="d-flex flex-shrink-0 gap-2 align-items-center mb-2">
          <a
            v-if="workspace.review.downloadUrl"
            class="btn btn-sm btn-primary"
            :href="workspace.review.downloadUrl"
            rel="nofollow"
          >
            <i class="fas fa-download me-1" aria-hidden="true"></i> Download for review
          </a>
          <ReviewClosure
            v-if="role === 'editor' && workspace.canClose"
            :review-id="reviewId"
            :closed="workspace.review.closed"
            @updated="updated"
          />
          <ConfirmButton
            v-if="role === 'author' && workspace.canWithdraw"
            confirm-label="Yes, withdraw"
            confirm-variant="btn-danger"
            small
            :disabled="withdrawing"
            @confirm="withdrawRequest"
          >
            <i class="fas fa-times me-1" aria-hidden="true"></i>Withdraw request
          </ConfirmButton>
        </div>
        <p v-if="withdrawError" class="small text-danger w-100 mb-2" role="alert">
          {{ withdrawError }}
        </p>
      </div>
      <div class="review-workspace-meta">
        <ReviewStatusBadge :review="workspace.review" />
        <span v-if="role !== 'author'"
          >by
          <a class="review-person" :href="workspace.review.authorUrl">{{
            workspace.review.authorName
          }}</a></span
        >
        <span v-if="workspace.review.programmingLanguages.length" class="d-flex flex-wrap gap-1">
          <span
            v-for="language in workspace.review.programmingLanguages"
            :key="language"
            class="review-language"
            >{{ language }}</span
          >
        </span>
      </div>

      <ReviewInvitations
        v-if="role === 'editor'"
        :review-id="reviewId"
        :review="workspace.review"
        :feedback="workspace.feedback"
        @changed="invitationsChanged"
      />
      <section
        v-else-if="role === 'reviewer' && invitation"
        class="review-people"
        aria-labelledby="editor-heading"
      >
        <h3 id="editor-heading" class="review-people-label">Editor</h3>
        <ul class="review-roster list-unstyled mb-0">
          <li>
            <ReviewAvatar :name="invitation.editorName" :src="invitation.editorAvatar" small />
            <a
              class="review-roster-name text-truncate review-person"
              :href="invitation.editorUrl"
              >{{ invitation.editorName }}</a
            >
            <a
              class="review-roster-status"
              :href="`mailto:${invitation.editorEmail}?subject=${mailSubject}`"
              ><i class="fas fa-envelope" aria-hidden="true"></i>Email the editor</a
            >
          </li>
        </ul>
      </section>
      <section
        v-else-if="role === 'author'"
        class="review-people"
        aria-labelledby="reviewers-heading"
      >
        <h3 id="reviewers-heading" class="review-people-label">Reviewers</h3>
        <ul v-if="reviewers.length" class="review-roster list-unstyled mb-0">
          <li v-for="(state, index) in reviewers" :key="index">
            <ReviewAvatar name="Reviewer" small />
            <span class="review-roster-name text-truncate"
              >Reviewer{{ reviewers.length > 1 ? ` ${index + 1}` : "" }}</span
            >
            <span class="review-roster-status">
              <i :class="`fas ${reviewerStates[state].icon}`" aria-hidden="true"></i
              >{{ reviewerStates[state].text }}
            </span>
          </li>
        </ul>
        <p v-else class="small text-muted mb-0">The editor is finding reviewers.</p>
      </section>

      <ReviewSandboxGuide
        v-if="
          role === 'reviewer' &&
          (invitation?.canReply || invitation?.draft) &&
          workspace.review.downloadUrl
        "
        :review="workspace.review"
      />
    </header>

    <ReviewThread
      :review="workspace.review"
      :events="workspace.events"
      :feedback="workspace.feedback"
    />

    <ReviewDecision
      v-if="role === 'editor'"
      :review-id="reviewId"
      :workspace="workspace"
      @updated="updated"
      @dirty-change="emit('dirty-change', $event)"
    />
    <template v-else-if="role === 'reviewer' && invitation">
      <ReviewReply
        v-if="invitation.canReply"
        :review-id="reviewId"
        :invitation="invitation"
        :guidelines="workspace.guidelines"
        @updated="updated"
      />
      <ReviewFeedbackForm
        v-else-if="draft"
        :key="draft.id"
        :review-id="reviewId"
        :feedback="draft"
        :invitation="invitation"
        :guidelines="workspace.guidelines"
        @updated="updated"
        @dirty-change="emit('dirty-change', $event)"
      />
    </template>
    <section
      v-else-if="role === 'author' && revising"
      class="review-composer"
      aria-labelledby="revise-heading"
    >
      <header>
        <h3 id="revise-heading"><i class="fas fa-pen me-2" aria-hidden="true"></i>Your revision</h3>
      </header>
      <div class="p-3 d-flex flex-wrap align-items-center gap-3">
        <p class="mb-0 flex-grow-1">
          Update your release with the editor's changes, then resubmit it from the release editor.
        </p>
        <a class="btn btn-primary" :href="workspace.review.editUrl">Revise release</a>
      </div>
    </section>
    <section
      v-else-if="
        role === 'author' &&
        workspace.review.status === 'complete' &&
        (workspace.review.publishUrl || workspace.review.published)
      "
      class="review-composer"
      aria-labelledby="certified-heading"
    >
      <header>
        <h3 id="certified-heading">
          <i class="fas fa-certificate me-2" aria-hidden="true"></i>Passed peer review
        </h3>
      </header>
      <div v-if="workspace.review.publishUrl" class="p-3 d-flex flex-wrap align-items-center gap-3">
        <p class="mb-0 flex-grow-1">
          Your release is still unpublished. Publish it to make it public and receive a DOI.
        </p>
        <a class="btn btn-primary" :href="workspace.review.publishUrl">Publish release</a>
      </div>
      <div
        v-else-if="workspace.review.published"
        class="p-3 d-flex flex-wrap align-items-center gap-3"
      >
        <p class="mb-0 flex-grow-1">Your release is published.</p>
        <a class="btn btn-outline-primary" :href="workspace.review.modelUrl">View release</a>
      </div>
    </section>
  </article>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import ConfirmButton from "@/components/ConfirmButton.vue";
import ReviewAvatar from "@/components/ReviewAvatar.vue";
import ReviewClosure from "@/components/ReviewClosure.vue";
import ReviewDecision from "@/components/ReviewDecision.vue";
import ReviewFeedbackForm from "@/components/ReviewFeedbackForm.vue";
import ReviewInvitations from "@/components/ReviewInvitations.vue";
import ReviewReply from "@/components/ReviewReply.vue";
import ReviewSandboxGuide from "@/components/ReviewSandboxGuide.vue";
import ReviewStatusBadge from "@/components/ReviewStatusBadge.vue";
import ReviewThread from "@/components/ReviewThread.vue";
import {
  errorMessage,
  requireOk,
  useReviewWorkspaceAPI,
  type ReviewRole,
  type ReviewWorkspaceResponse,
} from "@/composables/api/reviewWorkspace";

const props = defineProps<{ reviewId: string; role: ReviewRole }>();
const emit = defineEmits<{ changed: []; "dirty-change": [dirty: boolean] }>();
const { retrieve, withdraw } = useReviewWorkspaceAPI();
const workspace = ref<ReviewWorkspaceResponse | null>(null);
const loading = ref(true);
const unavailable = ref(false);
let requestId = 0;

const review = computed(() => workspace.value?.review);
const invitation = computed(() => workspace.value?.invitation);
const draft = computed(() =>
  workspace.value?.feedback.find(item => item.id === invitation.value?.draft)
);
const revising = computed(
  () => review.value?.status === "awaiting_author_changes" && !review.value.closed
);
const mailSubject = computed(() =>
  encodeURIComponent(`Peer review of ${review.value?.title ?? "a model"}`)
);

const reviewerStates = {
  submitted: { text: "Submitted feedback", icon: "fa-check" },
  reviewing: { text: "Reviewing", icon: "fa-hourglass-half" },
  invited: { text: "Invited", icon: "fa-envelope" },
};
const reviewers = computed(() => {
  const r = review.value;
  if (!r) return [];
  const reviewing = Math.max(0, r.acceptedCount - r.submittedCount);
  return [
    ...Array<"submitted">(r.submittedCount).fill("submitted"),
    ...Array<"reviewing">(reviewing).fill("reviewing"),
    ...Array<"invited">(r.pendingCount).fill("invited"),
  ];
});

load();

async function load() {
  const id = ++requestId;
  loading.value = !workspace.value;
  try {
    const response = await retrieve(props.reviewId, props.role);
    if (id !== requestId) return;
    unavailable.value = response.status === 403 || response.status === 404;
    if (response.status >= 400) throw new Error();
    workspace.value = response.data;
  } catch {
    // keeps showing what was loaded before
  } finally {
    if (id === requestId) loading.value = false;
  }
}

const withdrawing = ref(false);
const withdrawError = ref("");

async function withdrawRequest() {
  withdrawing.value = true;
  withdrawError.value = "";
  try {
    updated(requireOk(await withdraw(props.reviewId)));
  } catch (err) {
    withdrawError.value = errorMessage(err, "Couldn't withdraw the request.");
  } finally {
    withdrawing.value = false;
  }
}

function updated(data: ReviewWorkspaceResponse) {
  ++requestId;
  workspace.value = data;
  emit("changed");
}

async function invitationsChanged() {
  emit("changed");
  await load();
}
</script>
