import logging

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from .models import (
    PeerReviewerFeedback,
    PeerReviewInvitation,
    PeerReviewQuerySet,
    ReviewerRecommendation,
)
from .review_hub import ROLES

logger = logging.getLogger(__name__)


class PeerReviewClosedActionForm(forms.Form):
    reason = forms.CharField(required=False, max_length=2000)
    action = forms.ChoiceField(choices=[("close", "Close"), ("reopen", "Reopen")])


class PeerReviewInvitationForm(forms.ModelForm):
    """
    Sends an invitation to a candidate reviewer
    """

    def clean(self):
        data = super().clean()
        review = data.get("review")
        reviewer = data.get("reviewer")
        if review and (review.closed or review.is_complete):
            raise forms.ValidationError("This peer review is closed or complete.")
        if (
            review
            and reviewer
            and (
                reviewer.member_profile_id == review.submitter_id
                or reviewer.member_profile.user_id == review.codebase_release.submitter_id
            )
        ):
            raise forms.ValidationError("Authors can't review their own models.")
        return data

    @transaction.atomic
    def save(self, commit=True):
        self.instance.review._lock_for_transition()
        self.instance.review.validate_active()
        return super().save(commit)

    class Meta:
        model = PeerReviewInvitation
        fields = [
            "review",
            "editor",
            "candidate_reviewer",
            "reviewer",
        ]
        error_messages = {
            NON_FIELD_ERRORS: {
                "unique_together": "This reviewer has already been invited. Resend the invitation instead."
            }
        }


class PeerReviewInvitationReplyForm(forms.ModelForm):
    """
    Processes a peer review invitation reply (accept / decline) from a candidate reviewer
    """

    def clean_accepted(self):
        data = self.cleaned_data["accepted"]
        if data is None:
            raise forms.ValidationError("Please accept or decline the invitation")
        return data

    def clean(self):
        data = super().clean()
        try:
            self.instance.validate_response()
        except ValidationError as exc:
            raise forms.ValidationError(str(exc.detail[0])) from exc
        return data

    @transaction.atomic
    def save(self, commit=True):
        if not commit:
            return super().save(commit=False)
        invitation = self.instance
        if self.cleaned_data["accepted"]:
            invitation.accept()
        else:
            invitation.decline()
        return invitation

    class Meta:
        model = PeerReviewInvitation
        fields = ["accepted"]


def save_own_fields(form):
    """Apply the form to the feedback as stored, read under the review lock, so an editor and a reviewer saving
    the same feedback at once don't undo each other's changes"""
    form.instance.refresh_from_db()
    forms.models.construct_instance(form, form.instance, form._meta.fields)
    form.instance.save()
    return form.instance


class PeerReviewerFeedbackReviewerForm(forms.ModelForm):
    """A reviewer's feedback, which can be saved as a draft in any state and is checked once submitted"""

    # each criterion and the comments that must explain it when it isn't met
    CRITERIA = {
        "has_narrative_documentation": "narrative_documentation_comments",
        "has_clean_code": "clean_code_comments",
        "is_runnable": "runnable_comments",
    }
    MIN_COMMENT_LENGTH = 10

    def clean(self):
        cleaned_data = super().clean()
        try:
            self.validate_editable()
        except ValidationError as exc:
            raise forms.ValidationError(str(exc.detail[0])) from exc
        if cleaned_data.get("reviewer_submitted"):
            self.validate_submission(cleaned_data)
        return cleaned_data

    def validate_submission(self, cleaned_data):
        recommendation = cleaned_data.get("recommendation")
        if not recommendation:
            self.add_error("recommendation", "Please select a valid recommendation (accept or revise).")
        for criterion, comments in self.CRITERIA.items():
            if not cleaned_data.get(criterion) and len(cleaned_data.get(comments, "")) < self.MIN_COMMENT_LENGTH:
                verbose_name = PeerReviewerFeedback._meta.get_field(comments).verbose_name
                self.add_error(
                    comments, f"Field {verbose_name} must have at least {self.MIN_COMMENT_LENGTH} characters"
                )
        if recommendation == ReviewerRecommendation.ACCEPT:
            checklist_errors = []
            if not cleaned_data.get("has_narrative_documentation"):
                checklist_errors.append(_("Recommended releases must have accompanying narrative documentation."))
            if not cleaned_data.get("has_clean_code"):
                checklist_errors.append(_("Recommended releases should have clean code."))
            if not cleaned_data.get("is_runnable"):
                checklist_errors.append(_("Recommended releases must have runnable code."))
            for error in checklist_errors:
                self.add_error(None, error)

    def validate_editable(self):
        self.instance.validate_editable()
        # check what is stored, not what was posted
        if PeerReviewerFeedback.objects.filter(pk=self.instance.pk, reviewer_submitted=True).exists():
            raise ValidationError("This feedback has already been submitted and is read-only.")

    @transaction.atomic
    def save(self, commit=True):
        self.instance.invitation.review._lock_for_transition()
        self.validate_editable()
        feedback = save_own_fields(self)
        if feedback.reviewer_submitted:
            feedback.reviewer_completed()
        return feedback

    class Meta:
        model = PeerReviewerFeedback
        fields = [
            "is_runnable",
            "runnable_comments",
            "has_narrative_documentation",
            "narrative_documentation_comments",
            "has_clean_code",
            "clean_code_comments",
            "private_reviewer_notes",
            "reviewer_submitted",
            "recommendation",
        ]
        widgets = {"reviewer_submitted": forms.HiddenInput()}


class PeerReviewerFeedbackEditorForm(forms.ModelForm):
    action = forms.ChoiceField(
        choices=[
            ("draft", "Save draft"),
            ("revisions", "Request revisions"),
            ("certify", "Accept and certify"),
        ]
    )

    def __init__(self, **kwargs):
        self.editor = kwargs.pop("editor")
        super().__init__(**kwargs)

    def clean(self):
        data = super().clean()
        try:
            self.instance.validate_editable()
        except ValidationError as exc:
            raise forms.ValidationError(str(exc.detail[0])) from exc
        action = data.get("action")
        if action != "draft" and not self.instance.reviewer_submitted:
            raise forms.ValidationError("Wait for the reviewer to submit fresh feedback.")
        min_length = PeerReviewerFeedbackReviewerForm.MIN_COMMENT_LENGTH
        if action == "revisions" and len(data.get("notes_to_author", "").strip()) < min_length:
            self.add_error(
                "notes_to_author",
                f"Please provide at least {min_length} characters explaining the requested revisions.",
            )
        return data

    @transaction.atomic
    def save(self):
        review = self.instance.invitation.review
        review._lock_for_transition()
        # re-check under the lock in case the review changed since clean()
        self.instance.validate_editable()
        feedback = save_own_fields(self)
        action = self.cleaned_data["action"]
        if action == "certify":
            review.set_complete_status(editor=self.editor)
        elif action == "revisions":
            feedback.editor_called_for_revisions(editor=self.editor)
        return feedback

    class Meta:
        model = PeerReviewerFeedback
        fields = ["private_editor_notes", "notes_to_author"]


class PeerReviewRevisionForm(forms.Form):
    changes_made = forms.CharField(required=False, max_length=5000, strip=True)


class PeerReviewFilterForm(forms.Form):
    # last_activity requires PeerReview.objects.with_progress()
    ORDERINGS = {
        "waiting": "last_activity",
        "recent": "-last_activity",
        "title": "codebase_release__codebase__title",
    }

    role = forms.ChoiceField(choices=[(role, role) for role in ROLES], required=False)
    query = forms.CharField(required=False, max_length=200)
    queue = forms.ChoiceField(choices=[(queue, queue) for queue in PeerReviewQuerySet.QUEUES], required=False)
    order_by = forms.ChoiceField(choices=[(key, key) for key in ORDERINGS], required=False)

    def clean_role(self):
        return self.cleaned_data["role"] or "editor"

    def clean_queue(self):
        return self.cleaned_data["queue"] or "attention"

    def clean_order_by(self):
        return self.ORDERINGS[self.cleaned_data["order_by"] or "waiting"]
