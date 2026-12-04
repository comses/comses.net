<template>
  <ol class="review-thread list-unstyled mb-0">
    <li v-for="item in items" :key="item.key" :class="`review-thread-${item.kind}`">
      <template v-if="item.kind === 'round'">
        <span class="review-thread-icon"><i class="fas fa-redo" aria-hidden="true"></i></span>
        <span>Round {{ item.round }}</span>
      </template>

      <template v-else-if="item.kind === 'line'">
        <span class="review-thread-icon"
          ><i :class="`fas ${item.icon}`" aria-hidden="true"></i
        ></span>
        <span class="review-thread-text">
          <strong
            ><a class="review-person" :href="item.actorUrl ?? undefined">{{
              item.actor
            }}</a></strong
          >
          {{ item.text }}
          <strong v-if="item.subject"
            ><a class="review-person" :href="item.subjectUrl ?? undefined">{{
              item.subject
            }}</a></strong
          >
        </span>
        <time :datetime="item.date">{{ formatDate(item.date) }}</time>
      </template>

      <template v-else-if="item.kind === 'feedback'">
        <ReviewAvatar :name="item.feedback.reviewerName" :src="item.feedback.reviewerAvatar" />
        <!-- earlier rounds start collapsed; the header toggles every card -->
        <details class="review-thread-card" :open="!item.earlier">
          <summary>
            <strong
              ><a class="review-person" :href="item.feedback.reviewerUrl">{{
                item.feedback.reviewerName
              }}</a></strong
            >
            reviewed
            <span
              v-if="item.feedback.recommendation"
              class="badge"
              :class="recommendationTones[item.feedback.recommendation]"
            >
              {{ recommendations[item.feedback.recommendation] }}
            </span>
            <span
              class="text-nowrap"
              :title="`${criteriaMet(item.feedback)} of ${criteria.length} criteria met`"
            >
              <i class="fas fa-check" aria-hidden="true"></i> {{ criteriaMet(item.feedback) }}/{{
                criteria.length
              }}
            </span>
            <time :datetime="item.date">{{ formatDate(item.date) }}</time>
            <i class="fas fa-chevron-down review-thread-chevron" aria-hidden="true"></i>
          </summary>
          <div class="review-thread-body">
            <ReviewCriteria :feedback="item.feedback" />
          </div>
        </details>
      </template>

      <template v-else>
        <ReviewAvatar :name="item.actor" :src="item.actorAvatar" />
        <article class="review-thread-card">
          <header>
            <strong
              ><a class="review-person" :href="item.actorUrl ?? undefined">{{
                item.actor
              }}</a></strong
            >
            {{ item.verb }}
            <time :datetime="item.date">{{ formatDate(item.date) }}</time>
          </header>
          <div class="review-thread-body">
            <p v-if="item.text" class="preserve-lines">{{ item.text }}</p>
            <div v-if="item.html" v-html="item.html"></div>
            <div v-if="item.privateHtml" class="review-private-note">
              <span class="badge bg-gray mb-1">Editors only</span>
              <div v-html="item.privateHtml"></div>
            </div>
          </div>
        </article>
      </template>
    </li>
  </ol>
</template>

<script setup lang="ts">
import { computed } from "vue";
import ReviewAvatar from "@/components/ReviewAvatar.vue";
import ReviewCriteria from "@/components/ReviewCriteria.vue";
import {
  criteria,
  type ReviewSummary,
  type ThreadEvent,
  type WorkspaceFeedback,
} from "@/composables/api/reviewWorkspace";
import { formatDate } from "@/util";

// the server has already left out what this person may not see
const props = defineProps<{
  review: ReviewSummary;
  events: ThreadEvent[];
  feedback: WorkspaceFeedback[];
}>();

type Item = { key: string; date: string } & (
  | { kind: "round"; round: number }
  | {
      kind: "line";
      icon: string;
      actor: string;
      actorUrl: string | null;
      text: string;
      subject?: string | null;
      subjectUrl?: string | null;
    }
  | { kind: "feedback"; feedback: WorkspaceFeedback; earlier: boolean }
  | {
      kind: "note";
      actor: string;
      actorUrl: string | null;
      actorAvatar?: string | null;
      verb: string;
      text?: string;
      html?: string;
      privateHtml?: string;
    }
);

const recommendations = { accept: "Recommends acceptance", revise: "Recommends revisions" };
const recommendationTones = { accept: "bg-success", revise: "bg-warning text-dark" };

// short sentences for events that need no card, worded after "<actor> ..."
const lines: Record<string, { icon: string; text: string }> = {
  INVITATION_SENT: { icon: "fa-envelope", text: "invited" },
  INVITATION_RESENT: { icon: "fa-envelope", text: "resent the invitation to" },
  INVITATION_ACCEPTED: { icon: "fa-check", text: "accepted the invitation" },
  INVITATION_DECLINED: { icon: "fa-times", text: "declined the invitation" },
  REVIEWER_FEEDBACK_SUBMITTED: { icon: "fa-clipboard-check", text: "submitted feedback" },
  REVISIONS_REQUESTED: { icon: "fa-gavel", text: "requested revisions" },
  RELEASE_CERTIFIED: { icon: "fa-certificate", text: "certified this release" },
  AUTHOR_RESUBMITTED: { icon: "fa-upload", text: "resubmitted the release" },
  REVIEW_CLOSED: { icon: "fa-archive", text: "closed the review" },
  REVIEW_REOPENED: { icon: "fa-undo", text: "reopened the review" },
  REVIEW_STATUS_UPDATED: { icon: "fa-exchange-alt", text: "changed the review status" },
};

const items = computed(() => {
  const feedbackById = new Map(props.feedback.map(item => [item.id, item]));
  const shown = new Set<number>();
  let round = 1;

  const result: Item[] = [
    {
      key: "requested",
      kind: "line",
      date: props.review.dateCreated,
      icon: "fa-paper-plane",
      actor: props.review.authorName,
      actorUrl: props.review.authorUrl,
      text: "requested peer review",
    },
  ];
  for (const event of props.events) {
    const key = `event-${event.id}`;
    const date = event.dateCreated;
    const who = { actor: event.actor, actorUrl: event.actorUrl, actorAvatar: event.actorAvatar };
    const line = lines[event.action] ?? { icon: "fa-circle", text: event.message };
    const linked = event.feedback ? feedbackById.get(event.feedback) : undefined;

    if (event.action === "AUTHOR_RESUBMITTED") {
      round += 1;
      result.push({ key: `round-${round}`, kind: "round", date, round });
    }
    if (linked) {
      shown.add(linked.id);
      result.push({ key, kind: "feedback", date, feedback: linked, earlier: !linked.isCurrent });
    } else if (event.letter || event.editorNote) {
      result.push({
        key,
        kind: "note",
        date,
        ...who,
        verb: line.text,
        html: event.letter,
        privateHtml: event.editorNote,
      });
    } else if (event.note) {
      const verb = event.action === "AUTHOR_RESUBMITTED" ? "resubmitted" : line.text;
      result.push({ key, kind: "note", date, ...who, verb, text: event.note });
    } else if (line.text) {
      result.push({
        key,
        kind: "line",
        date,
        ...who,
        ...line,
        subject: event.subject,
        subjectUrl: event.subjectUrl,
      });
    }
  }
  // feedback submitted before the event log existed has no event to sit beside
  for (const item of props.feedback) {
    if (item.reviewerSubmitted && !shown.has(item.id)) {
      result.push({
        key: `feedback-${item.id}`,
        kind: "feedback",
        date: item.lastModified,
        feedback: item,
        earlier: !item.isCurrent,
      });
    }
  }
  // a stable sort keeps each round marker ahead of the resubmission it introduces
  return result.sort((a, b) => Date.parse(a.date) - Date.parse(b.date));
});

function criteriaMet(item: WorkspaceFeedback) {
  return criteria.filter(criterion => item[criterion.met]).length;
}
</script>
