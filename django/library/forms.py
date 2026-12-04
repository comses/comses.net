import logging

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from .models import (
    PeerReviewerFeedback,
    PeerReviewInvitation,
    ReviewerRecommendation,
)

logger = logging.getLogger(__name__)


class PeerReviewClosedActionForm(forms.Form):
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


class CheckCharFieldLengthMixin:
    def _check_char_field_has_content(self, field_name, min_length=10):
        content = self.cleaned_data[field_name]
        if len(content) < min_length:
            raise forms.ValidationError(
                "Field {} must have at least {} characters".format(
                    PeerReviewerFeedback._meta.get_field(field_name).verbose_name,
                    min_length,
                )
            )
        return content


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
            self.instance.validate_editable()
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

    @transaction.atomic
    def save(self, commit=True):
        self.instance.invitation.review._lock_for_transition()
        self.instance.validate_editable()
        feedback = super().save(commit)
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


class PeerReviewerFeedbackEditorForm(CheckCharFieldLengthMixin, forms.ModelForm):
    def __init__(self, **kwargs):
        if "instance" in kwargs:
            feedback = kwargs["instance"]
            logger.debug("feedback %s", feedback.invitation.review.status)
            kwargs["initial"]["accept"] = feedback.invitation.review.is_complete
        self.editor = kwargs.pop("editor", feedback.invitation.editor)
        super().__init__(**kwargs)

    accept = forms.BooleanField(
        label="Accept and certify?",
        required=False,
        help_text="Leave unchecked to request revisions from the author",
    )

    def clean_notes_to_author(self):
        return self._check_char_field_has_content("notes_to_author")

    def clean(self):
        data = super().clean()
        try:
            self.instance.validate_editable()
        except ValidationError as exc:
            raise forms.ValidationError(str(exc.detail[0])) from exc
        if not self.instance.reviewer_submitted:
            raise forms.ValidationError("Wait for the reviewer to submit fresh feedback.")
        return data

    @transaction.atomic
    def save(self, commit=True):
        self.instance.invitation.review._lock_for_transition()
        self.instance.validate_editable()
        feedback = super().save(commit)
        if self.cleaned_data["accept"]:
            feedback.invitation.review.set_complete_status(editor=self.editor)
        else:
            feedback.editor_called_for_revisions(editor=self.editor)
        return feedback

    class Meta:
        model = PeerReviewerFeedback
        fields = ["private_editor_notes", "notes_to_author", "accept"]


class PeerReviewFilterForm(forms.Form):
    include_closed = forms.BooleanField(required=False)
    requires_editor_input = forms.BooleanField(required=False)
    author_changes_requested = forms.BooleanField(required=False)
    reviewer_feedback_requested = forms.BooleanField(required=False)
    order_by = forms.ChoiceField(
        choices=[
            ("-max_last_modified", "Most recently modified"),
            ("min_n_accepted_invites", "Least accepted invites"),
            ("title", "Title"),
        ],
        required=False,
    )

    def clean_order_by(self):
        data = self.cleaned_data["order_by"]
        if not data:
            return "-max_last_modified"
        return data
