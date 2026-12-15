"""Each person's peer review work as editor, reviewer or author: the header counts, their list of reviews and the
thread of one review, showing each role only what it may see.

Editors see everything. Reviewers see the review's milestones and their own part in it, never other reviewers or
the editor's private notes. Authors see the milestones and the editor's letters, with reviewers left anonymous.
"""

from core.fields import render_sanitized_markdown, sanitize_html
from django.conf import settings
from django.db.models import Prefetch
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import urlencode
from rest_framework.exceptions import PermissionDenied

from .models import (
    PeerReview,
    PeerReviewerFeedback,
    PeerReviewEvent,
    PeerReviewInvitation,
)
from .serializers import (
    PeerReviewFeedbackEditorSerializer,
    PeerReviewFeedbackReviewerSerializer,
    PeerReviewSummarySerializer,
)

VIEWS = {"editor": "editorial", "reviewer": "assigned", "author": "submissions"}
ROLES = tuple(VIEWS)
ROLES_BY_VIEW = {view: role for role, view in VIEWS.items()}

DECISIONS = {
    PeerReviewEvent.REVISIONS_REQUESTED.name,
    PeerReviewEvent.RELEASE_CERTIFIED.name,
}
INVITATIONS = {
    PeerReviewEvent.INVITATION_SENT.name,
    PeerReviewEvent.INVITATION_RESENT.name,
}
REVIEWER_ACTIONS = {
    PeerReviewEvent.INVITATION_ACCEPTED.name,
    PeerReviewEvent.INVITATION_DECLINED.name,
    PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name,
}
# what happened to the review as a whole, which everyone taking part sees
MILESTONES = DECISIONS | {
    PeerReviewEvent.AUTHOR_RESUBMITTED.name,
    PeerReviewEvent.REVIEW_CLOSED.name,
    PeerReviewEvent.REVIEW_REOPENED.name,
}
# authors see reviewers arrive and report back, but not who they are
AUTHOR_VISIBLE = MILESTONES | {
    PeerReviewEvent.INVITATION_ACCEPTED.name,
    PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name,
}


def hub_url(review, role):
    query = urlencode({"view": VIEWS[role], "queue": "all", "review": review.slug})
    return f"{reverse('library:peer-review-dashboard')}?{query}"


def review_role(review, user):
    """The role the user takes part in the review as, preferring their own model over reviewing or editing"""
    if not user.is_authenticated:
        return None
    if PeerReview.objects.filter(pk=review.pk).submitted_by(user).exists():
        return "author"
    if review.invitation_set.filter(reviewer__member_profile__user=user).exists():
        return "reviewer"
    if user.has_perm("library.change_peerreview"):
        return "editor"
    return None


def review_counts(user):
    """Counts of reviews waiting on the user, keyed by tab"""
    is_editor = user.has_perm("library.change_peerreview")
    counts = {
        view: (
            PeerReview.objects.with_progress().for_role(user, role).in_queue("attention").count()
            if role != "editor" or is_editor
            else 0
        )
        for role, view in VIEWS.items()
    }
    return {**counts, "total": sum(counts.values())}


def role_reviews(user, role):
    """The reviews the user sees in a role, ready for PeerReviewSummarySerializer"""
    if role == "editor" and not user.has_perm("library.change_peerreview"):
        raise PermissionDenied
    reviews = (
        PeerReview.objects.with_progress()
        .for_role(user, role)
        .select_related("codebase_release__codebase", "submitter__user")
        .prefetch_related("codebase_release__programming_languages")
    )
    if role == "reviewer":
        own = (
            PeerReviewInvitation.objects.filter(reviewer__member_profile__user=user)
            .select_related("editor__user", "editor__picture", "reviewer__member_profile")
            .prefetch_related("feedback_set")
        )
        reviews = reviews.prefetch_related(Prefetch("invitation_set", queryset=own, to_attr="own_invitations"))
    return reviews


def search_reviews(reviews, role, query):
    if not query:
        return reviews
    # only editors may find a review by the people reviewing it
    return reviews.search(
        query,
        fields=None if role == "editor" else ("codebase_release__codebase__title",),
    )


def link_events(events, feedback, invitations):
    """Find the feedback and invitation each event concerns, which the event log doesn't record.

    A submission is the reviewer's newest unclaimed feedback written before it, a decision is the feedback the
    editor last wrote notes on during that round, before deciding, and an invitation names its reviewer's
    username in its message.
    Returns {event id: {"feedback": PeerReviewerFeedback, "invitation": PeerReviewInvitation}}.
    """
    by_username = {invitation.reviewer_profile.user.username: invitation for invitation in invitations}
    unclaimed = sorted(
        (item for item in feedback if item.reviewer_submitted),
        key=lambda item: item.date_created,
    )
    with_notes = [item for item in feedback if item.notes_to_author.raw or item.private_editor_notes.raw]
    round_started = None
    links = {}
    for event in sorted(events, key=lambda event: event.date_created):
        link = {}
        if event.action == PeerReviewEvent.AUTHOR_RESUBMITTED.name:
            round_started = event.date_created
        elif event.action == PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name:
            written = [
                item
                for item in unclaimed
                if item.invitation.reviewer_profile.pk == event.author_id
                and item.date_created <= event.date_created
            ]
            if written:
                link["feedback"] = written[-1]
                unclaimed.remove(written[-1])
        elif event.action in DECISIONS:
            this_round = [
                item
                for item in with_notes
                if item.last_modified <= event.date_created
                and (round_started is None or item.date_created >= round_started)
            ]
            if this_round:
                link["feedback"] = max(this_round, key=lambda item: item.last_modified)
        elif event.action in INVITATIONS:
            link["invitation"] = by_username.get(event.message.rpartition(" to reviewer ")[2])
        links[event.pk] = link
    return links


def review_workspace(review, role, request):
    """One review as a thread of events and feedback, limited to what the role may see.
    The review comes from role_reviews()"""
    own = review.own_invitations[0] if role == "reviewer" else None
    invitations = list(
        review.invitation_set.select_related("reviewer__member_profile__user", "candidate_reviewer__user")
    )
    feedback = list(
        PeerReviewerFeedback.objects.for_review(review).select_related(
            "invitation__reviewer__member_profile__user",
            "invitation__reviewer__member_profile__picture",
            "invitation__candidate_reviewer__user",
            "invitation__candidate_reviewer__picture",
            "invitation__review",
        )
    )
    events = list(review.event_set.select_related("author__user", "author__picture").order_by("date_created"))
    links = link_events(events, feedback, invitations)
    submitted_at = {
        link["feedback"].pk: event.date_created
        for event in events
        if event.action == PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name
        and (link := links[event.pk]).get("feedback")
    }

    if role == "editor":
        feedback_data = PeerReviewFeedbackEditorSerializer(feedback, many=True).data
    elif role == "reviewer":
        own_feedback = [item for item in feedback if item.invitation_id == own.pk]
        feedback_data = PeerReviewFeedbackReviewerSerializer(own_feedback, many=True).data
    else:
        feedback_data = []
    # each invitation's newest feedback belongs to the current round
    current = {}
    for item in feedback:
        current[item.invitation_id] = max(item.pk, current.get(item.invitation_id, 0))
    for item in feedback_data:
        item["submitted_at"] = submitted_at.get(item["id"])
        item["is_current"] = current[item["invitation"]] == item["id"]
    shown = {item["id"] for item in feedback_data}

    thread = [
        _thread_event(event, links[event.pk], role, review, own, shown)
        for event in events
        if _visible(event, links[event.pk], role, own)
    ]
    data = {
        "role": role,
        "review": PeerReviewSummarySerializer(review, context={"role": role}).data,
        "events": thread,
        "feedback": feedback_data,
    }
    if role == "editor":
        data["can_close"] = review.is_closable
    if role == "author":
        data["can_withdraw"] = not review.closed and review.is_cancellable
    if role == "reviewer":
        data["invitation"] = _own_invitation(own, review)
        data["guidelines"] = render_sanitized_markdown(
            render_to_string("library/review/includes/review_criteria.jinja", request=request)
        )
    return data


def _visible(event, link, role, own):
    if role == "editor":
        return True
    if role == "author":
        return event.action in AUTHOR_VISIBLE
    if event.action in MILESTONES:
        return True
    if event.action in INVITATIONS:
        invitation = link.get("invitation")
        return invitation is not None and invitation.pk == own.pk
    return event.action in REVIEWER_ACTIONS and event.author_id == own.reviewer.member_profile_id


def _thread_event(event, link, role, review, own, shown):
    linked = link.get("feedback")
    invitation = link.get("invitation")
    letter = ""
    if event.action == PeerReviewEvent.REVISIONS_REQUESTED.name and linked:
        # reviewers see the letter only when the editor wrote it on their own feedback
        if role != "reviewer" or linked.invitation_id == own.pk:
            letter = str(sanitize_html(linked.notes_to_author.rendered or ""))
    is_editor = role == "editor"
    return {
        "id": event.pk,
        "date_created": event.date_created,
        "action": event.action,
        **_actor(event, role, review),
        "subject": (invitation.reviewer_profile.name if invitation and role != "author" else None),
        "subject_url": (invitation.reviewer_profile.profile_url if invitation and role != "author" else None),
        # the author's summary of changes is for everyone; a reason for closing is for editors
        "note": (event.note if is_editor or event.action == PeerReviewEvent.AUTHOR_RESUBMITTED.name else ""),
        "feedback": (
            linked.pk
            if linked and linked.pk in shown and event.action == PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name
            else None
        ),
        "letter": letter,
        "editor_note": (
            str(sanitize_html(linked.private_editor_notes.rendered or ""))
            if is_editor and linked and event.action in DECISIONS
            else ""
        ),
        "message": event.message if is_editor else "",
    }


def _actor(event, role, review):
    """Who did it, with their profile link and picture unless they stay anonymous to the author"""
    if role != "author" or event.author_id == review.submitter_id:
        return {
            "actor": event.author.name,
            "actor_url": event.author.profile_url,
            "actor_avatar": event.author.avatar_url,
        }
    return {
        "actor": "Reviewer" if event.action in REVIEWER_ACTIONS else "Editor",
        "actor_url": None,
        "actor_avatar": None,
    }


def _own_invitation(invitation, review):
    active = not (review.closed or review.is_complete)
    return {
        "accepted": invitation.accepted,
        "expires": invitation.expiration_date,
        "can_reply": active and invitation.accepted is not True and not invitation.is_expired,
        "feedback_days": settings.PEER_REVIEW_FEEDBACK_DUE_DAYS,
        "overdue": invitation.is_feedback_overdue,
        "draft": invitation.current_feedback.pk if invitation.feedback_due_date else None,
        "editor_name": invitation.editor.name,
        "editor_url": invitation.editor.profile_url,
        "editor_avatar": invitation.editor.avatar_url,
        "editor_email": invitation.editor.email,
    }
