from django import forms
from django.contrib import admin
from django.contrib.admin.widgets import AutocompleteSelect
from django.contrib.auth.decorators import permission_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET
from wagtail import hooks
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.panels import FieldPanel, ObjectList
from wagtail_modeladmin.options import (
    ModelAdmin,
    modeladmin_register,
    ModelAdminGroup,
)

from .models import (
    CodebaseImage,
    CodebaseRelease,
    PeerReview,
    PeerReviewerFeedback,
    PeerReviewInvitation,
    ReleaseDownloadRestriction,
)


class CodebaseImageAdmin(ModelAdmin):
    model = CodebaseImage
    list_display = (
        "title",
        "file",
    )
    search_fields = ("title",)


modeladmin_register(CodebaseImageAdmin)


def release_choice_label(release):
    label = f"{release.title} · {release.codebase.identifier}"
    return f"{label} · {release.doi}" if release.doi else label


class ReleaseSearchForm(forms.Form):
    term = forms.CharField(max_length=512)


@permission_required("library.add_releasedownloadrestriction", raise_exception=True)
@require_GET
def search_releases(request):
    form = ReleaseSearchForm(request.GET)
    releases = CodebaseRelease.objects.none()
    if form.is_valid():
        releases = (
            CodebaseRelease.objects.public(download_restriction__isnull=True)
            .matching_reference(form.cleaned_data["term"])
            .select_related("codebase")
            .only("codebase__title", "codebase__identifier", "version_number", "doi")
            .order_by("codebase__title", "codebase__identifier", "-first_published_at", "-pk")
        )
    page = Paginator(releases, 20).get_page(request.GET.get("page"))
    return JsonResponse(
        {
            "results": [{"id": release.pk, "text": release_choice_label(release)} for release in page],
            "pagination": {"more": page.has_next()},
        }
    )


@hooks.register("register_admin_urls")
def register_release_search():
    return [path("download-restrictions/search/", search_releases, name="release_restriction_search")]


class ReleaseAutocomplete(AutocompleteSelect):
    def get_url(self):
        return reverse("release_restriction_search")

    def build_attrs(self, base_attrs, extra_attrs=None):
        attrs = super().build_attrs(base_attrs, extra_attrs)
        attrs.update(
            {
                "data-theme": "default",
                "data-width": "100%",
                "data-placeholder": "Search by DOI, title, or identifier",
                "data-minimum-input-length": 1,
            }
        )
        return attrs


class ReleaseDownloadRestrictionForm(WagtailAdminModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        release = self.fields["release"]
        release.queryset = release.queryset.select_related("codebase")
        release.label_from_instance = release_choice_label
        release.disabled = bool(self.instance.pk)
        release.help_text = (
            "Delete this restriction to restore downloads for this version."
            if release.disabled
            else "Only published versions without a download restriction appear here."
        )


class ReleaseDownloadRestrictionAdmin(ModelAdmin):
    model = ReleaseDownloadRestriction
    menu_label = "Download restrictions"
    menu_icon = "lock"
    list_display = ("__str__", "reason")
    search_fields = ("release__codebase__title", "release__doi", "release__version_number")
    edit_handler = ObjectList(
        [
            FieldPanel(
                "release",
                widget=ReleaseAutocomplete(ReleaseDownloadRestriction._meta.get_field("release"), admin.site),
            ),
            FieldPanel("reason"),
        ],
        base_form_class=ReleaseDownloadRestrictionForm,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("release__codebase")


modeladmin_register(ReleaseDownloadRestrictionAdmin)


class PeerReviewAdmin(ModelAdmin):
    model = PeerReview
    list_display = ("status", "codebase_release", "date_created")
    list_filter = (
        "status",
        "date_created",
    )
    search_fields = ("submitter", "codebase_release__codebase__title")
    edit_template_name = "modeladmin/library/peerreview/edit.html"


class PeerReviewerFeedbackAdmin(ModelAdmin):
    model = PeerReviewerFeedback
    list_display = ("date_created", "recommendation", "reviewer")
    list_filter = ("date_created", "recommendation", "reviewer")


class PeerReviewInvitationAdmin(ModelAdmin):
    model = PeerReviewInvitation
    list_display = (
        "date_created",
        "review__codebase_release",
        "candidate_reviewer",
    )
    list_filter = (
        "date_created",
        "review__codebase_release",
        "candidate_reviewer",
    )


class PeerReviewGroup(ModelAdminGroup):
    menu_label = "Peer Review"
    menu_icon = "folder-open-inverse"
    label = _("Peer Review")
    items = (
        PeerReviewAdmin,
        PeerReviewerFeedbackAdmin,
        PeerReviewInvitationAdmin,
    )


modeladmin_register(PeerReviewGroup)
