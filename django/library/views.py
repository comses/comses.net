import hashlib
import hmac
import json
import uuid
from allauth.socialaccount.models import SocialAccount
from django.forms import Form
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import PermissionRequiredMixin, LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction, IntegrityError
from django.db.models import Q
from django.http import (
    HttpResponse,
    Http404,
    HttpResponseRedirect,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import resolve, reverse
from django.utils.decorators import method_decorator
from django.utils import timezone
from django.utils.text import slugify
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from django.views.generic import FormView, TemplateView
from django.views.generic.base import RedirectView
from drf_spectacular.utils import extend_schema
from ipware import get_client_ip
from rest_framework import (
    viewsets,
    generics,
    status,
    permissions,
    filters,
    mixins,
)
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import (
    PermissionDenied as DrfPermissionDenied,
    ValidationError,
    NotFound,
)
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from core.models import MemberProfile
from core.permissions import ViewRestrictedObjectPermissions
from core.renderers import CodeMetaRenderer
from core.view_helpers import add_user_retrieve_perms, get_search_queryset
from core.mixins import CommonViewSetMixin, HtmlActionRendererMixin, SpamCatcherViewSetMixin
from core.views import (
    FormUpdateView,
    FormCreateView,
    NoDeleteViewSet,
    NoDeleteNoUpdateViewSet,
    HtmlNoDeleteViewSet,
)
from core.pagination import SmallResultSetPagination
from .github_integration import (
    GitHubReleaseImporter,
    GitHubRepoValidator,
    get_github_installation_status,
    list_github_releases_for_remote,
    GitHubApi,
)
from .forms import (
    PeerReviewerFeedbackReviewerForm,
    PeerReviewInvitationReplyForm,
    PeerReviewInvitationForm,
    PeerReviewerFeedbackEditorForm,
    PeerReviewRevisionForm,
    PeerReviewFilterForm,
    PeerReviewCloseForm,
)
from .fs import (
    FileCategories,
    StagingDirectories,
    MessageLevels,
)
from .models import (
    Codebase,
    CodebaseGitRemote,
    CodebaseRelease,
    Contributor,
    CodebaseImage,
    GithubIntegrationAppInstallation,
    License,
    ProgrammingLanguage,
    PeerReview,
    PeerReviewer,
    PeerReviewerFeedback,
    PeerReviewInvitation,
    ReviewStatus,
    GitHubIntegrationConfiguration,
)
from wagtail.models import Site
from .models import GitRefSyncState, ImportedReleaseSyncState
from .versions import VERSION_URL_PATTERN, order_releases, validate_version_label, version_from_url
from .permissions import (
    CodebaseReleaseUnpublishedFilePermissions,
    GitHubIntegrationPermission,
)
from .serializers import (
    CodebaseGitRemoteSerializer,
    CodebaseCreateSerializer,
    CodebaseSerializer,
    CodebaseReleaseSerializer,
    CodebaseReleaseWithGitRefSyncStateSerializer,
    RelatedCodebaseSerializer,
    ContributorSerializer,
    DownloadRequestSerializer,
    PeerReviewerSerializer,
    ProgrammingLanguageSerializer,
    ReleaseContributorSerializer,
    CodebaseReleaseEditSerializer,
    CodebaseReleasePublishSerializer,
    CodebaseImageSerializer,
    PeerReviewInvitationSerializer,
    PeerReviewInvitationRequestSerializer,
    PeerReviewSummarySerializer,
)
from .review_hub import (
    ROLES as REVIEW_ROLES,
    ROLES_BY_VIEW as REVIEW_ROLES_BY_VIEW,
    hub_url,
    review_counts,
    review_role,
    review_workspace,
    role_reviews,
    search_reviews,
)
from .tasks import (
    import_github_release_task,
    push_all_releases_to_github,
    build_local_git_repo,
)

import logging
import pathlib

logger = logging.getLogger(__name__)


def has_permission_to_create_release(request, view):
    user = request.user
    codebase = get_object_or_404(Codebase, identifier=view.kwargs["identifier"])
    if request.method == "POST":
        required_perms = ["library.change_codebase"]
    else:
        required_perms = []
    return user.has_perms(required_perms, obj=codebase)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def peer_review_counts(request):
    return Response(review_counts(request.user))


@method_decorator(never_cache, name="dispatch")
class ReviewHubView(LoginRequiredMixin, TemplateView):
    """Everyone's review work in one place: assignments, submissions and, for editors, the editorial queue"""

    template_name = "library/review/hub.jinja"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        selected = self.select_view()
        context.update(selected=selected, role=REVIEW_ROLES_BY_VIEW[selected])
        return context

    def select_view(self):
        """Use the requested view, else the first with work waiting"""
        is_editor = self.request.user.has_perm("library.change_peerreview")
        allowed = ["assigned", "submissions"] + (["editorial"] if is_editor else [])
        requested = self.request.GET.get("view")
        if requested == "editorial" and not is_editor:
            raise PermissionDenied
        if requested in allowed:
            return requested
        counts = review_counts(self.request.user)
        return next((key for key in allowed if counts[key]), None) or self.fallback_view(is_editor)

    def fallback_view(self, is_editor):
        if is_editor:
            return "editorial"
        if PeerReview.objects.submitted_by(self.request.user).exists():
            return "submissions"
        return "assigned"


def release_page_context(release, user):
    context = add_user_retrieve_perms(release, {"release": release}, user)
    # a link to the review for anyone taking part in it, closed or not
    review = getattr(release, "review", None)
    context["review_url"] = review.get_absolute_url() if review and review_role(review, user) else None
    return context


class PeerReviewRedirectView(LoginRequiredMixin, RedirectView):
    """A review's own link opens it in the hub, in the role the user takes part in it as"""

    def get_redirect_url(self, slug):
        review = get_object_or_404(PeerReview, slug=slug)
        role = review_role(review, self.request.user)
        if role is None:
            raise Http404
        return hub_url(review, role)


class PeerReviewInvitationRedirectView(LoginRequiredMixin, RedirectView):
    """Emailed invitation and feedback links open the review in the hub, for its reviewer or an editor"""

    def get_redirect_url(self, slug, feedback_id=None):
        invitation = get_object_or_404(PeerReviewInvitation.objects.select_related("review", "reviewer"), slug=slug)
        if feedback_id is not None:
            get_object_or_404(invitation.feedback_set, pk=feedback_id)
        user = self.request.user
        if invitation.reviewer and invitation.reviewer.member_profile_id == user.member_profile.pk:
            return hub_url(invitation.review, "reviewer")
        if user.has_perm("library.change_peerreview"):
            return hub_url(invitation.review, "editor")
        raise Http404


class ChangePeerReviewPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.user.has_perm("library.change_peerreview"):
            return True
        raise DrfPermissionDenied


def get_role_review(request, slug, role):
    """The review as the user sees it in a role, or 404 if they have no part in it"""
    if role not in REVIEW_ROLES:
        raise NotFound("Unknown role.")
    return get_object_or_404(role_reviews(request.user, role), slug=slug)


def workspace_response(request, slug, role):
    return Response(review_workspace(get_role_review(request, slug, role), role, request))


def save_for_workspace(form, request, slug, role):
    if not form.is_valid():
        return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)
    form.save()
    return workspace_response(request, slug, role)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def peer_review_dashboard_data(request):
    form = PeerReviewFilterForm(request.query_params)
    if not form.is_valid():
        return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)
    role = form.cleaned_data["role"]
    matching = search_reviews(role_reviews(request.user, role), role, form.cleaned_data["query"])
    queue = form.cleaned_data["queue"]
    reviews = matching.in_queue(queue)
    # reviews waiting on the user come first, and editors see the most pressing kind of work first
    waiting_first = ("editor_priority",) if role == "editor" else ("-needs_action",)
    ordering = waiting_first if queue in ("open", "attention") else ()
    reviews = reviews.order_by(*ordering, form.cleaned_data["order_by"], "pk")
    page = Paginator(reviews, 15).get_page(request.query_params.get("page"))
    return Response(
        {
            "results": PeerReviewSummarySerializer(page.object_list, many=True, context={"role": role}).data,
            "count": page.paginator.count,
            "page": page.number,
            "pages": page.paginator.num_pages,
            "queue_counts": matching.queue_counts(),
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def peer_review_workspace(request, slug):
    return workspace_response(request, slug, request.query_params.get("role", "editor"))


def get_feedback_or_404(queryset, raw_id):
    if isinstance(raw_id, bool):
        raise Http404
    try:
        pk = int(raw_id)
    except (TypeError, ValueError):
        raise Http404
    return get_object_or_404(queryset, pk=pk)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def peer_review_workspace_decision(request, slug):
    """Close or reopen the review, or save the editor's response to the latest feedback"""
    review = get_role_review(request, slug, "editor")
    editor = request.user.member_profile
    action = request.data.get("action")
    if action == "close":
        form = PeerReviewCloseForm(request.data)
        if not form.is_valid():
            return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)
        review.close(editor, reason=form.cleaned_data["reason"], as_editor=True)
    elif action == "reopen":
        review.reopen(editor, as_editor=True)
    else:
        feedback = get_feedback_or_404(
            PeerReviewerFeedback.objects.filter(invitation__review=review),
            request.data.get("feedback_id"),
        )
        form = PeerReviewerFeedbackEditorForm(data=request.data, instance=feedback, editor=editor)
        return save_for_workspace(form, request, slug, "editor")
    return workspace_response(request, slug, "editor")


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def peer_review_workspace_withdraw(request, slug):
    """The author withdraws their request, before anyone has reviewed it"""
    review = get_role_review(request, slug, "author")
    review.close(request.user.member_profile)
    return workspace_response(request, slug, "author")


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def peer_review_workspace_reply(request, slug):
    """Accept or decline the user's invitation to review"""
    review = get_role_review(request, slug, "reviewer")
    form = PeerReviewInvitationReplyForm(data=request.data, instance=review.own_invitations[0])
    return save_for_workspace(form, request, slug, "reviewer")


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def peer_review_workspace_feedback(request, slug):
    """Save or submit the user's feedback for the current round"""
    review = get_role_review(request, slug, "reviewer")
    feedback = get_feedback_or_404(review.own_invitations[0].feedback_set, request.data.get("feedback_id"))
    form = PeerReviewerFeedbackReviewerForm(data=request.data, instance=feedback)
    return save_for_workspace(form, request, slug, "reviewer")


class PeerReviewerDashboardView(PermissionRequiredMixin, TemplateView):
    template_name = "library/review/reviewers.jinja"
    permission_required = "library.change_peerreview"
    extra_context = {"selected": "reviewers"}


class PeerReviewerFilter(filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        if view.action != "list":
            return queryset
        query_params = request.query_params
        if query_params.get("query"):
            return get_search_queryset(query_params, queryset)
        return queryset.order_by("member_profile__user__last_name")


class PeerReviewerPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if request.user.has_perm("library.change_peerreview"):
            return True
        # others may only see or manage their own reviewer profile
        if not request.user.is_authenticated or view.action == "list":
            return False
        if view.action == "create":
            return self._is_creating_self_reviewer(request)
        return True  # drop through to object permission check

    def has_object_permission(self, request, view, obj: PeerReviewer):
        if request.user.has_perm("library.change_peerreview"):
            return True
        if obj.member_profile_id == request.user.member_profile.id:
            return True
        raise DrfPermissionDenied

    def _is_creating_self_reviewer(self, request):
        user_member_profile_id = request.user.member_profile.id
        request_member_profile_id = request.data.get("member_profile_id")
        return user_member_profile_id == request_member_profile_id


class PeerReviewerViewSet(CommonViewSetMixin, NoDeleteViewSet):
    queryset = (
        PeerReviewer.objects.with_activity()
        .select_related("member_profile__user", "member_profile__picture")
        .prefetch_related("member_profile__tags")
    )
    pagination_class = None
    serializer_class = PeerReviewerSerializer
    permission_classes = (PeerReviewerPermission,)
    filter_backends = (PeerReviewerFilter,)


class PeerReviewInvitationViewSet(viewsets.ReadOnlyModelViewSet):
    pagination_class = None
    queryset = PeerReviewInvitation.objects.all()
    permission_classes = (ChangePeerReviewPermission,)
    serializer_class = PeerReviewInvitationSerializer
    lookup_url_kwarg = "invitation_slug"
    lookup_field = "slug"

    def get_queryset(self):
        slug = self.kwargs["slug"]
        return (
            self.queryset.filter(review__slug=slug)
            .select_related("review", "reviewer__member_profile__user", "reviewer__member_profile__picture")
            .prefetch_related("feedback_set", "reviewer__member_profile__tags")
        )

    @transaction.atomic
    @action(detail=False, methods=["post"])
    def send_invitation(self, request, slug):
        serializer = PeerReviewInvitationRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reviewer = serializer.validated_data["id"]
        review = get_object_or_404(PeerReview, slug=slug)
        form_data = dict(
            review=review.id,
            editor=request.user.member_profile.id,
            candidate_reviewer=reviewer.member_profile_id,
            reviewer=reviewer.pk,
        )
        form = PeerReviewInvitationForm(data=form_data)
        if form.is_valid():
            invitation = form.save()
            invitation.send_candidate_reviewer_email()
            return Response(status=status.HTTP_200_OK)
        else:
            return Response(status=status.HTTP_400_BAD_REQUEST, data={"non_field_errors": form.non_field_errors()})

    @transaction.atomic
    @action(detail=True, methods=["post"])
    def resend_invitation(self, request, slug, invitation_slug):
        invitation = self.get_object()
        invitation.send_candidate_reviewer_email(resend=True)
        return Response(status=status.HTTP_200_OK)


class CodebaseFilter(filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        if view.action != "list":
            return queryset

        # Get request params
        query_params = request.query_params
        published_start_date = query_params.get("published_after")
        published_end_date = query_params.get("published_before")
        peer_review_status = query_params.get("peer_review_status")
        # platform = query_params.get("platform")
        programming_languages = query_params.getlist("programming_languages")

        tags = query_params.getlist("tags")

        # Handle filtering criteria
        criteria = {}
        if published_start_date and published_end_date:
            if published_start_date < published_end_date:
                criteria.update(first_published_at__range=[published_start_date, published_end_date])
            else:
                logger.warning(
                    "invalid date range: %s, %s",
                    published_start_date,
                    published_end_date,
                )
        elif published_start_date:
            criteria.update(first_published_at__gte=published_start_date)
        elif published_end_date:
            criteria.update(first_published_at__lte=published_end_date)

        if peer_review_status:
            # reviewed_releases = CodebaseRelease.objects.filter(review__isnull=False, codebase=OuterRef('pk'))
            if peer_review_status == "reviewed":
                criteria.update(peer_reviewed=True)
            elif peer_review_status == "not_reviewed":
                criteria.update(peer_reviewed=False)
        if programming_languages:
            # FIXME: this does not work for the same reason tags__name__in does not work, e.g.,
            # https://docs.wagtail.org/en/stable/topics/search/indexing.html#filtering-on-index-relatedfields
            # criteria.update(releases__release_languages__programming_language__name__in=programming_languages)
            codebases = Codebase.objects.public(releases__programming_languages__name__in=programming_languages)
            criteria.update(id__in=codebases.values_list("id", flat=True))

        return get_search_queryset(
            query_params,
            queryset,
            tags=tags,
            criteria=criteria,
        )


class CodebaseViewSet(SpamCatcherViewSetMixin, HtmlActionRendererMixin, CommonViewSetMixin, HtmlNoDeleteViewSet):
    html_actions = ("list", "retrieve", "mark_spam")
    lookup_field = "identifier"
    lookup_value_regex = r"[\w\-\.]+"
    pagination_class = SmallResultSetPagination
    queryset = Codebase.objects.with_tags().with_featured_images().order_by("-last_modified")
    filter_backends = (OrderingFilter, CodebaseFilter)
    permission_classes = (ViewRestrictedObjectPermissions,)
    serializer_class = CodebaseSerializer
    ordering_fields = (
        "first_published_at",
        "peer_reviewed",
        "last_modified",
    )
    ordering = ["-first_published_at"]
    context_list_name = "codebases"

    def get_list_context(self, page_or_queryset):
        context = {self.context_list_name: page_or_queryset}
        if self.paginator:
            context["paginator_data"] = self.paginator.get_context_data(context)
        return context

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)

        if request.accepted_renderer.format == "html":
            context = self.get_list_context(page or queryset)

            try:
                language_facets = queryset.facet("all_release_programming_languages")
            except NotImplementedError:
                # Some backends (e.g. database search backend) do not implement facet support.
                logger.info("Skipping language facets for codebase list because backend does not support faceting")
                language_facets = None
            if language_facets:
                logger.debug("Appending language_facets to response: %s", language_facets)
                # remove '0' key which represents releases with no programming languages
                if "0" in language_facets:
                    del language_facets["0"]
                context["language_facets"] = json.dumps(language_facets)

            return Response(context)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"], permission_classes=[permissions.IsAuthenticated])
    def submitted_codebases(self, request, *args, **kwargs):
        """
        Returns a list of codebases submitted by the requesting user
        """
        queryset = self.get_queryset().filter(submitter=request.user).order_by("-date_created")
        serializer = RelatedCodebaseSerializer(
            queryset,
            many=True,
            context=self.get_serializer_context(),
        )
        return Response(serializer.data)

    @action(detail=False, methods=["get"])
    def github_installation_status(self, request, *args, **kwargs):
        data = get_github_installation_status(request.user)
        return Response(data=data, status=status.HTTP_200_OK)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def get_queryset(self):
        if self.action == "list":
            return self.queryset.public()
        # On detail pages we want to see unpublished releases and spam
        queryset = self.queryset.accessible(user=self.request.user)
        if self.action in ("update", "partial_update"):
            queryset = queryset.select_for_update(of=("self",))
        return queryset

    def get_serializer_class(self):
        if self.action == "create":
            return CodebaseCreateSerializer
        return super().get_serializer_class()

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        submission_id = serializer.validated_data.pop("submission_id", None)
        initial_version = serializer.validated_data.pop("initial_version")
        save_kwargs = {}
        if submission_id is not None:
            # Scope retries to the submitter and serialize the first insert with its initial draft.
            codebase_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"comses:codebase:{request.user.pk}:{submission_id}")
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            existing = (
                Codebase.objects.filter(uuid=codebase_uuid, submitter=request.user)
                .select_related("submission_draft")
                .first()
            )
            fingerprint = serializer.fingerprint(initial_version)
            if existing is not None:
                if existing.submission_fingerprint != fingerprint:
                    detail = (
                        "This submission ID was already used with different form values. "
                        "Open the existing submission to make changes."
                        if existing.submission_fingerprint
                        else "The original form values are unavailable. Open the existing submission to continue."
                    )
                    return Response(
                        {"detail": detail, "identifier": existing.identifier}, status=status.HTTP_409_CONFLICT
                    )
                return Response(self.get_serializer(existing).data)
            save_kwargs = {"uuid": codebase_uuid, "submission_fingerprint": fingerprint}

        codebase = serializer.save(**save_kwargs)
        codebase.submission_draft = codebase.get_or_create_draft(
            initial_version=initial_version, submitter=request.user
        )
        codebase.save(rebuild_metadata=False, update_fields=["submission_draft"])
        self.handle_spam_detection(serializer)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=self.get_success_headers(serializer.data)
        )

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        # check content negotiation to see if we should redirect to the latest release detail page or if this is an API
        # request for a JSON serialization of this Codebase.
        if request.accepted_renderer.format == "html":
            current_version = instance.latest_version
            if not current_version:
                # no latest_version set, try to retrieve the latest accessible release for this user
                current_version = instance.latest_accessible_release(request.user)
            if not current_version:
                raise Http404
            return redirect(current_version)
        else:
            serializer = self.get_serializer(instance)
            data = add_user_retrieve_perms(instance, serializer.data, request.user)
            return Response(data)


class DevelopmentCodebaseDeleteView(mixins.DestroyModelMixin, CodebaseViewSet):
    lookup_field = "identifier"
    lookup_value_regex = r"[\w\-\.]+"
    pagination_class = SmallResultSetPagination
    queryset = Codebase.objects.with_tags().with_featured_images().order_by("-first_published_at")
    filter_backends = (OrderingFilter, CodebaseFilter)
    ordering_fields = (
        "first_published_at",
        "title",
        "last_modified",
        "peer_reviewed",
        "submitter__last_name",
        "submitter__username",
    )

    def get_queryset(self):
        if self.action == "list":
            # On detail pages we want to see unpublished releases
            return self.queryset.public()
        else:
            return self.queryset.accessible(user=self.request.user)

    def perform_destroy(self, instance):
        instance.releases.all().delete()
        instance.delete()


class CodebaseVersionRedirectView(RedirectView):
    """
    Provides simple redirection from legacy openabm.org model library incremental version numbers (e.g., 1, 2, 3, 4, 5)
    to semver versioning where 1 -> 1.0.0, 2 -> 1.1.0, 3 -> 1.2.0 etc.
    """

    permanent = True
    pattern_name = "library:codebaserelease-detail"

    def get_redirect_url(self, *args, **kwargs):
        simple_version_number = max(1, int(kwargs["version_number"]))
        semver_number = "1.{0}.0".format(simple_version_number - 1)
        kwargs.update(version_number=semver_number)
        return super().get_redirect_url(*args, **kwargs)


class CanChangeCodebase(permissions.BasePermission):
    def has_permission(self, request, view):
        codebase = get_object_or_404(Codebase, identifier=view.kwargs["identifier"])
        return request.user.has_perm("library.change_codebase", codebase)


class CodebaseGitRemoteViewSet(
    HtmlActionRendererMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    html_actions = ("list",)
    queryset = CodebaseGitRemote.objects.all()
    permission_classes = (CanChangeCodebase, GitHubIntegrationPermission)
    pagination_class = None
    serializer_class = CodebaseGitRemoteSerializer

    def get_queryset(self):
        resolved = resolve(self.request.path)
        identifier = resolved.kwargs["identifier"]
        return self.queryset.filter(codebase__identifier=identifier).prefetch_related(
            "git_ref_sync_states", "imported_sync_states"
        )

    def get_codebase(self):
        try:
            return Codebase.objects.get(identifier=self.kwargs.get("identifier"))
        except Codebase.DoesNotExist:
            raise NotFound("Codebase not found.")

    def _forward_integrity_error(self, e: IntegrityError):
        msg = str(e)
        if "single_active_remote" in msg:
            raise ValidationError("There can only be one active repository for a codebase at a time.")
        else:
            raise ValidationError("This repository is already connected to another model.")

    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except IntegrityError as e:
            self._forward_integrity_error(e)

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        if request.accepted_renderer.format == "html":
            context = {
                "codebase": self.get_codebase(),
                "remotes": queryset,
            }
            return Response(
                context,
                template_name="library/codebases/git.jinja",
            )
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["post"])
    def push_all(self, request, *args, **kwargs):
        """Manually push all releases to GitHub for the active remote.

        Immediately marks each release's GitRefSyncState as RUNNING for UI feedback,
        then enqueues an async task to perform the push and create GitHub releases.
        """
        codebase = self.get_codebase()
        queryset = self.get_queryset()
        active_remote = queryset.filter(is_active=True).first()
        if not active_remote:
            raise ValidationError("Active remote not found")

        # prevent concurrent push jobs for the same codebase
        if GitRefSyncState.objects.filter(
            Q(release__codebase=codebase) | Q(codebase=codebase),
            status=GitRefSyncState.Status.RUNNING,
        ).exists():
            raise ValidationError("Push already in progress for this codebase. Please wait.")

        # start all push jobs for this remote (set remotes and mark running)
        started = GitRefSyncState.start_all_push_jobs_for_codebase(codebase, active_remote)
        if not started:
            return Response(status=status.HTTP_204_NO_CONTENT)
        # enqueue task to carry out all the push jobs we just started
        push_all_releases_to_github(codebase.id, active_remote.id)
        return Response(status=status.HTTP_202_ACCEPTED, data="Push started.")

    @action(detail=False, methods=["get"])
    def active_remote(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        active_remote = queryset.filter(is_active=True).first()
        if active_remote:
            serializer = self.get_serializer(active_remote)
            return Response(data=serializer.data, status=status.HTTP_200_OK)
        return Response(data=None, status=status.HTTP_200_OK)

    @action(detail=False, methods=["get"])
    def local_releases(self, request, *args, **kwargs):
        """Return all local releases for this codebase with git ref sync states."""
        codebase = self.get_codebase()
        qs = CodebaseRelease.objects.filter(codebase=codebase).select_related("codebase", "git_ref_sync_state")
        releases = order_releases(qs, reverse=True)
        serializer = CodebaseReleaseWithGitRefSyncStateSerializer(
            releases, many=True, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    @action(detail=False, methods=["get"])
    def github_releases(self, request, *args, **kwargs):
        """fetch releases from the connected GitHub repository for this codebase

        requires an active remote. returns minimal release info suitable for client display
        and import selection.
        """
        queryset = self.get_queryset()
        active_remote = queryset.filter(is_active=True).first()
        if not active_remote:
            return Response([], status=status.HTTP_200_OK)
        try:
            releases = list_github_releases_for_remote(active_remote)
            return Response(releases, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("Failed to fetch GitHub releases: %s", e)
            raise ValidationError("Unable to fetch GitHub releases for the active remote")

    @action(detail=False, methods=["post"])
    def import_github_release(self, request, *args, **kwargs):
        """Start an async import for a specific GitHub release id for the active remote.

        body params:
        - github_release_id: str | int (required)
        - custom_version: str (optional) when the release has no tag
        """
        queryset = self.get_queryset()
        active_remote = queryset.filter(is_active=True).first()
        if not active_remote:
            raise ValidationError("Active remote not found")
        github_release_id = request.data.get("github_release_id")
        if not github_release_id:
            raise ValidationError("'github_release_id' is required")
        # require existing sync state
        sync_state = ImportedReleaseSyncState.objects.filter(
            remote=active_remote, github_release_id=str(github_release_id)
        ).first()
        if not sync_state:
            raise ValidationError("Import not prepared. refresh GitHub releases and try again.")
        custom_version = request.data.get("custom_version") if not sync_state.tag_name else None
        if custom_version is not None:
            try:
                validate_version_label(custom_version)
            except ValidationError as exc:
                raise ValidationError({"custom_version": exc.detail}) from exc
        if sync_state.status == ImportedReleaseSyncState.Status.RUNNING:
            raise ValidationError("GitHub release import is already in progress")
        # mark as RUNNING and dispatch import task
        sync_state.mark_running()
        import_github_release_task(
            active_remote.codebase_id,
            active_remote.id,
            str(github_release_id),
            custom_version,
        )
        return Response(status=status.HTTP_202_ACCEPTED, data="Import started.")

    @action(detail=False, methods=["get"])
    def submitter_installation_status(self, request, *args, **kwargs):
        codebase = self.get_codebase()
        submitter = codebase.submitter
        data = get_github_installation_status(submitter)
        return Response(data=data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"])
    def setup_user_github_remote(self, request, *args, **kwargs):
        codebase = self.get_codebase()
        installation = codebase.submitter.github_integration_app_installation
        if not installation:
            raise ValidationError("Installation of the Github integration app is required")

        is_preexisting = bool(request.data.get("is_preexisting", False))
        if not codebase.live and not is_preexisting:
            raise ValidationError("This model does not have any published releases")

        repo_name = request.data.get("repo_name")
        if not repo_name:
            raise ValidationError("Repository name is required")

        validator = GitHubRepoValidator(repo_name)
        try:
            validator.validate_format()
            repo_html_url = validator.get_url_for_connectable_user_repo(installation, is_preexisting)
        except ValueError as e:
            error_message = e.args[0] if e.args else "Invalid repository configuration"
            raise ValidationError(error_message)

        # swap out a new active remote for the old one
        queryset = self.get_queryset()
        current_remote = queryset.filter(is_active=True).first()
        try:
            with transaction.atomic():
                if current_remote:
                    current_remote.is_active = False
                    current_remote.save(update_fields=["is_active", "last_modified"])
                new_remote = codebase.create_remote(
                    owner=installation.github_login,
                    repo_name=repo_name,
                    is_user_repo=True,
                    is_preexisting=is_preexisting,
                    is_active=True,
                    url=repo_html_url,
                )
                # check if the refs were previously bound to a different remote and reassign
                # this handles both: switching from an active remote, and reconnecting after
                # a manual disconnect (where the refs still point to the old remote)
                previous_remote = GitRefSyncState.get_last_remote_for_codebase(codebase)
                if previous_remote and previous_remote.id != new_remote.id:
                    GitRefSyncState.reassign_remotes_for_codebase(codebase=codebase, remote=new_remote)
        except IntegrityError as e:
            self._forward_integrity_error(e)
        return Response(
            status=status.HTTP_200_OK,
            data="Repository connection successful.",
        )

    @action(detail=False, methods=["post"])
    def disconnect_remote(self, request, *args, **kwargs):
        """Deactivate the current active remote without reassigning refs.

        This allows users to disconnect without losing push state, so they can
        reconnect to the same remote later if desired.
        """
        queryset = self.get_queryset()
        active_remote = queryset.filter(is_active=True).first()
        if not active_remote:
            raise ValidationError("No active remote to disconnect")

        active_remote.is_active = False
        active_remote.save(update_fields=["is_active", "last_modified"])
        return Response(
            status=status.HTTP_200_OK,
            data="Repository disconnected.",
        )

    @action(detail=False, methods=["post"])
    def build_local_repo(self, request, *args, **kwargs):
        """Build or update the local git mirror for this codebase without pushing."""
        codebase = self.get_codebase()
        build_local_git_repo(codebase.id)
        return Response(status=status.HTTP_202_ACCEPTED, data="Local repository build started.")


class GitHubSyncOverviewView(TemplateView):
    """View for GitHub integration overview page with permission check."""

    template_name = "library/github_overview.jinja"

    def dispatch(self, request, *args, **kwargs):
        try:
            site = Site.objects.get(is_default_site=True)
            config = GitHubIntegrationConfiguration.for_site(site)
        except (Site.DoesNotExist, GitHubIntegrationConfiguration.DoesNotExist):
            raise PermissionDenied("GitHub integration is not available")

        if not config.can_use_github_integration(request.user):
            raise PermissionDenied("GitHub integration is not available")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["github_model_library_org_name"] = settings.GITHUB_MODEL_LIBRARY_ORG_NAME
        return context


@csrf_exempt
def github_sync_webhook(request):
    """
    Handle GitHub app webhook events:
    - new installations (match to connected socialaccount and save the installation record)

    for local testing, use smee.io or similar to forward webhooks:
    https://docs.github.com/en/webhooks/using-webhooks/handling-webhook-deliveries#setup
    """
    # verify the request signature
    signature_header = request.headers.get("X-Hub-Signature-256")
    if not signature_header:
        return HttpResponse("Missing signature header", status=403)
    secret = settings.GITHUB_INTEGRATION_APP_WEBHOOK_SECRET
    hash_object = hmac.new(
        secret.encode("utf-8"),
        msg=request.body,
        digestmod=hashlib.sha256,
    )
    expected_signature = f"sha256={hash_object.hexdigest()}"
    if not hmac.compare_digest(expected_signature, signature_header):
        return HttpResponse("Invalid signature", status=403)

    # parse the event
    event = request.headers.get("X-GitHub-Event")
    if event == "installation":
        try:
            payload = json.loads(request.body)
            logger.debug("received installation webhook %s", payload)
            action = payload["action"]
            sender = payload["sender"]
            installation_id = payload["installation"]["id"]
            sender_login = sender["login"]
        except (json.JSONDecodeError, KeyError, TypeError):
            return HttpResponse("Malformed payload", status=400)
        # match based on the uid
        uid = sender["id"]
        social_account = SocialAccount.objects.filter(provider="github", uid=str(uid)).first()
        if not social_account:
            logger.warning("No matching social account found for installation event: %s", payload)
            return HttpResponse(status=404)
        if action == "deleted":
            installation = GithubIntegrationAppInstallation.objects.filter(
                user=social_account.user,
            ).delete()
            return HttpResponse("OK", status=200)
        else:
            installation = GithubIntegrationAppInstallation.objects.update_or_create(
                user=social_account.user,
                defaults={
                    "github_user_id": uid,
                    "github_login": sender_login,
                    "installation_id": installation_id,
                },
            )
            logger.debug("Installation record updated/created: %s", installation)
            return HttpResponse("OK", status=200)

    return HttpResponse(status=202)


class CodebaseImageViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    lookup_field = "codebaseimage_id"
    lookup_value_regex = r"\d+"
    queryset = CodebaseImage.objects.all()
    serializer_class = CodebaseImageSerializer
    permission_classes = (CanChangeCodebase,)

    def get_queryset(self):
        resolved = resolve(self.request.path)
        identifier = resolved.kwargs["identifier"]
        return self.queryset.filter(codebase__identifier=identifier)

    def get_object(self, queryset=None):
        queryset = self.filter_queryset(self.get_queryset())
        parser_context = self.get_parser_context(self.request)
        kwargs = parser_context["kwargs"]
        codebase_image_id = kwargs["codebaseimage_id"]
        return get_object_or_404(queryset, id=codebase_image_id)

    def create(self, request, *args, **kwargs):
        codebase = get_object_or_404(Codebase, identifier=kwargs["identifier"])
        fileobj = request.data.get("file")
        if fileobj is None:
            raise ValidationError({"file": ["This field is required"]})
        image = codebase.import_media(fileobj, user=request.user)
        if image is None:
            raise ValidationError([{"msg": {"detail": "file is not an image", "stage": "media"}}])
        codebase.save()
        return Response(status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        codebaseimage = self.get_object()
        codebaseimage.file.storage.delete(codebaseimage.file.path)
        codebaseimage.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["delete"])
    def clear(self, request, *args, **kwargs):
        codebase = get_object_or_404(Codebase, identifier=kwargs["identifier"])
        for codebase_image in codebase.featured_images.all():
            codebase_image.file.storage.delete(codebase_image.file.path)
            codebase_image.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CodebaseReleaseDraftView(PermissionRequiredMixin, View):
    def has_permission(self):
        if has_permission_to_create_release(view=self, request=self.request):
            return True
        raise PermissionDenied("Sorry, you do not have permissions to create a new draft release for this codebase.")

    def post(self, *args, **kwargs):
        identifier = kwargs["identifier"]
        codebase = get_object_or_404(Codebase, identifier=identifier)
        codebase_release = codebase.get_or_create_draft(submitter=self.request.user)
        return redirect(codebase_release.get_edit_url())


class CodebaseFormCreateView(FormCreateView):
    model = Codebase


class CodebaseFormUpdateView(FormUpdateView):
    model = Codebase
    slug_field = "identifier"
    slug_url_kwarg = "identifier"


class NestedCodebaseReleasePermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if has_permission_to_create_release(request=request, view=view):
            return True
        raise DrfPermissionDenied


class NestedCodebaseReleaseUnpublishedFilesPermission(permissions.BasePermission):
    def has_object_permission(self, request, view, obj: CodebaseRelease):
        if obj.live:
            raise DrfPermissionDenied("Cannot access unpublished files of published release")
        if obj.is_review_complete:
            raise DrfPermissionDenied("Cannot modify unpublished files of a release that has been peer reviewed")
        if request.method == "GET" and not request.user.has_perm("library.change_codebaserelease", obj=obj):
            raise DrfPermissionDenied("Must have change permission to view release")
        return True


def check_release_download_allowed(release):
    if release.is_download_restricted:
        raise DrfPermissionDenied("Downloads are restricted for this release.")


def build_archive_download_response(codebase_release, review_archive=False):
    """
    Returns an HttpResponse object that uses nginx to serve our codebase archive zipfiles.
    (https://www.nginx.com/resources/wiki/start/topics/examples/x-accel/)
    :param codebase_release: The specific CodebaseRelease instance archive to download
    :param review_archive: when true we force a rebuild of the CodebaseRelease archive and use the review archive URI
    which is basically just review_archive.zip instead of archive.zip
    :return:
    """
    check_release_download_allowed(codebase_release)
    fs_api = codebase_release.get_fs_api()
    response = HttpResponse()
    response["Content-Type"] = ""
    response["Content-Disposition"] = "attachment; filename={}".format(codebase_release.archive_filename)
    # response['Content-Length'] = fs_api.archive_size
    archive_uri = fs_api.archive_uri
    archive_absolute_path = fs_api.archivepath
    if review_archive:
        fs_api.build_review_archive()
        archive_absolute_path = fs_api.review_archivepath
        archive_uri = fs_api.review_archive_uri
    #    response['Content-Length'] = fs_api.review_archive_size

    if not archive_absolute_path.exists():
        raise FileNotFoundError
    response["X-Accel-Redirect"] = "/library/internal/{0}".format(archive_uri)
    return response


class CodebaseReleaseShareViewSet(
    HtmlActionRendererMixin, CommonViewSetMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """
    viewset supporting private codebase release share page (e.g., Download for Review)
    """

    html_actions = ("retrieve", "download")
    namespace = "library/codebases/releases/"
    queryset = (
        CodebaseRelease.objects.with_platforms()
        .with_programming_languages()
        .select_related("download_restriction")
    )
    lookup_field = "share_uuid"
    serializer_class = CodebaseReleaseSerializer
    permission_classes = (permissions.AllowAny,)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        if request.accepted_renderer.format == "html":
            return Response(release_page_context(instance, request.user))
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=True, methods=["get"])
    def download(self, request, *args, **kwargs):
        """
        Download this model archive for review (no need for an interstitial survey)
        """
        codebase_release = self.get_object()
        if codebase_release.live:
            raise Http404("Cannot download review archive on published release")
        try:
            response = build_archive_download_response(codebase_release, review_archive=True)
        except FileNotFoundError:
            logger.error(
                "Unable to find review archive for codebase release %s (%s)",
                codebase_release.id,
                codebase_release.get_absolute_url(),
            )
            raise Http404

        return response


class CodebaseReleaseViewSet(HtmlActionRendererMixin, CommonViewSetMixin, NoDeleteViewSet):
    """
    Handles DRF requests to view, edit, or download the archival information packages for a specific codebase release
    """

    html_actions = (
        "list",
        "retrieve",
        "download",
        "notify_reviewers_of_changes",
        "request_peer_review",
    )
    namespace = "library/codebases/releases"
    lookup_field = "version_number"
    lookup_value_regex = VERSION_URL_PATTERN

    queryset = CodebaseRelease.objects.with_platforms().with_programming_languages()
    pagination_class = SmallResultSetPagination
    permission_classes = (
        IsAuthenticatedOrReadOnly,
        NestedCodebaseReleasePermission,
        ViewRestrictedObjectPermissions,
    )

    @property
    def template_name(self):
        # FIXME: figure out why this is needed, CommonViewSetMixin is *supposed* to obviate the need for this
        return f"library/codebases/releases/{self.action}.jinja"

    def get_serializer_class(self):
        edit = self.request.query_params.get("edit")
        if edit is not None:
            return CodebaseReleaseEditSerializer
        else:
            return CodebaseReleaseSerializer

    def create(self, request, *args, **kwargs):
        identifier = kwargs["identifier"]
        codebase = get_object_or_404(Codebase, identifier=identifier)
        codebase_release = codebase.get_or_create_draft(submitter=request.user)
        codebase_release_serializer = self.get_serializer_class()
        serializer = codebase_release_serializer(codebase_release)
        headers = self.get_success_headers(serializer.data)
        return Response(status=status.HTTP_201_CREATED, data=serializer.data, headers=headers)

    def list(self, request, *args, **kwargs):
        identifier = kwargs["identifier"]
        return redirect("library:codebase-detail", identifier=identifier)

    def get_renderers(self):
        renderers = super().get_renderers()
        if getattr(self, "action", None) == "retrieve":
            renderers.append(CodeMetaRenderer())
        return renderers

    @extend_schema(
        responses={
            (200, "text/html"): {"type": "string"},
            (200, "application/json"): CodebaseReleaseSerializer,
            (200, CodeMetaRenderer.media_type): {
                "type": "object",
                "description": "The CodeMeta snapshot embedded in the release page.",
                "properties": {
                    "@context": {"type": "string"},
                    "@type": {"type": "string", "enum": ["SoftwareSourceCode"]},
                    "@id": {"type": "string", "format": "uri"},
                    "name": {"type": "string"},
                    "version": {"type": "string"},
                },
            },
        }
    )
    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        if request.accepted_renderer.format == CodeMetaRenderer.format:
            return Response(instance.codemeta_snapshot)
        if request.accepted_renderer.format == "html":
            return Response(release_page_context(instance, request.user))
        serializer = self.get_serializer(instance)
        data = add_user_retrieve_perms(instance, serializer.data, request.user)
        return Response(data)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def get_object(self):
        if self.action in ("update", "partial_update", "contributors", "publish"):
            # Parent updates also rebuild release metadata. Always lock parent before release.
            get_object_or_404(Codebase.objects.select_for_update(), identifier=self.kwargs["identifier"])
        release = get_object_or_404(
            self.filter_queryset(self.get_queryset()),
            version_number=version_from_url(self.kwargs["version_number"]),
        )
        self.check_object_permissions(self.request, release)
        return release

    def get_queryset(self):
        resolved = resolve(self.request.path)
        identifier = resolved.kwargs["identifier"]
        queryset = self.queryset.filter(codebase__identifier=identifier)
        if self.action in ("update", "partial_update", "contributors", "publish"):
            queryset = queryset.select_for_update(of=("self",))
        if self.action == "list":
            return queryset.public()
        else:
            return (
                queryset.accessible(user=self.request.user)
                .with_submitter()
                .with_codebase()
                .select_related("download_restriction")
            )

    @action(detail=True, methods=["put"])
    @transaction.atomic
    def contributors(self, request, **kwargs):
        codebase_release = self.get_object()
        crs = ReleaseContributorSerializer(
            many=True,
            data=request.data,
            context={"release_id": codebase_release.id},
            allow_empty=False,
        )
        crs.is_valid(raise_exception=True)
        crs.save()
        # re-generate codemeta for the parent codebase and only this release
        codebase_release.codebase.save(rebuild_release_metadata=False)
        codebase_release.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def regenerate_share_uuid(self, request, **kwargs):
        codebase_release = self.get_object()
        if codebase_release.live:
            raise ValidationError({"non_field_errors": ["Cannot regenerate share uuid on published release"]})
        codebase_release.regenerate_share_uuid()
        return Response(
            data=request.build_absolute_uri(codebase_release.share_url),
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=CodebaseReleasePublishSerializer)
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def publish(self, request, **kwargs):
        serializer = CodebaseReleasePublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        codebase_release = self.get_object()
        codebase_release.publish(version_number=serializer.validated_data["version_number"])
        return Response(data=codebase_release.version_number, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def notify_reviewers_of_changes(self, request, **kwargs):
        codebase_release = self.get_object()
        review = codebase_release.get_review()
        if review:
            form = PeerReviewRevisionForm(request.data)
            if not form.is_valid():
                return Response(data=form.errors, status=status.HTTP_400_BAD_REQUEST)
            review.author_resubmitted_changes(form.cleaned_data["changes_made"])
            if request.accepted_renderer.format == "html":
                messages.success(request, "Reviewers notified of changes")
                return HttpResponseRedirect(codebase_release.get_absolute_url())
            return Response(data={"review_status": review.status}, status=status.HTTP_200_OK)
        else:
            msg = "Must request a review before reviewers can be contacted"
            if request.accepted_renderer.format == "html":
                response = HttpResponseRedirect(codebase_release.get_absolute_url())
                messages.error(request, msg)
                return response
            return Response(data={"non_field_errors": [msg]}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def request_peer_review(self, request, identifier, version_number):
        """
        Return an active review, reopen a closed review, or create a new one.

        Published releases are copied to a review draft; unpublished releases are
        reused. Notify the review editor when creating or reopening a review.
        """
        # Serialize requests across all releases, including when no review exists.
        # Read the release and review state only after acquiring the codebase lock.
        codebase = get_object_or_404(Codebase.objects.select_for_update(), identifier=identifier)
        codebase_release = get_object_or_404(
            CodebaseRelease,
            codebase=codebase,
            version_number=version_number,
        )
        if codebase_release.is_imported and codebase_release.is_published:
            raise ValidationError(
                "Cannot request a peer review for an imported release that has already been published. As a workaround, you can make another release on GitHub and request a peer review for that."
            )
        if codebase_release.is_download_restricted:
            raise ValidationError("Cannot request a peer review for a download-restricted release.")
        existing_review = PeerReview.get_codebase_latest_active_review(codebase_release.codebase)
        if existing_review:
            messages.info(
                request,
                "An active peer review already exists for this codebase.",
            )
            return self.build_review_request_response(request, existing_review.codebase_release, existing_review)

        codebase_release.validate_publishable()
        previous_review = getattr(codebase_release, "review", None)
        has_closed_review = previous_review is not None and previous_review.closed
        if codebase_release.is_review_complete or (codebase_release.is_under_review and not has_closed_review):
            raise ValidationError(
                "Cannot re-request a review on a release that has already completed or is undergoing review."
            )

        if codebase_release.is_published:
            review_release = codebase_release.codebase.create_review_draft_from_release(codebase_release)
            review = None
        else:
            review_release = codebase_release
            review = previous_review
            if review is None:
                review_release.status = CodebaseRelease.Status.UNDER_REVIEW
                review_release.save(update_fields=["status"])

        if review is None:
            review = PeerReview.objects.create(
                codebase_release=review_release,
                submitter=request.user.member_profile,
            )
            review.send_author_requested_peer_review_email()
        else:
            review.reopen(request.user.member_profile)
        messages.success(request, "Peer review request submitted.")
        return self.build_review_request_response(request, review_release, review)

    def build_review_request_response(self, request, codebase_release, review):
        if request.accepted_renderer.format == "html":
            return HttpResponseRedirect(codebase_release.get_absolute_url())
        else:
            return Response(
                data={
                    "review_status": review.status,
                    "review_release_url": codebase_release.get_absolute_url(),
                    "urls": {
                        "review": review.get_absolute_url(),
                        "notify_reviewers_of_changes": codebase_release.get_notify_reviewers_of_changes_url(),
                    },
                },
                status=status.HTTP_200_OK,
            )

    @action(detail=True, methods=["post"], permission_classes=[AllowAny])
    @transaction.atomic
    def request_download(self, request, **kwargs):
        """
        Save a download request form and redirect to the download URL
        """
        user = request.user if request.user.is_authenticated else None
        download_request = request.data
        codebase_release = self.get_object()
        check_release_download_allowed(codebase_release)
        referrer = request.META.get("HTTP_REFERER", "")
        client_ip, is_routable = get_client_ip(request)
        download_request.update(
            ip_address=client_ip,
            referrer=referrer,
            user=user.id if user else None,
            release=codebase_release.id,
        )
        serializer = DownloadRequestSerializer(data=download_request)

        if not serializer.is_valid(raise_exception=True):
            raise ValidationError(f"Invalid download request: {download_request}")

        try:
            response = Response(status=status.HTTP_201_CREATED)
            serializer.save()  # records the download + metadata
        except FileNotFoundError:
            logger.error(
                "Unable to find archive for codebase release %s (%s)",
                codebase_release.id,
                codebase_release.get_absolute_url(),
            )
            raise Http404
        return response

    @action(detail=True, methods=["get"])
    @transaction.atomic
    def download(self, request, **kwargs):
        """
        Download the published model archive
        """
        codebase_release = self.get_object()
        try:
            response = build_archive_download_response(codebase_release)
        except FileNotFoundError:
            logger.error(
                "Unable to find archive for codebase release %s (%s)",
                codebase_release.id,
                codebase_release.get_absolute_url(),
            )
            raise Http404

        return response

    @action(detail=True, methods=["get"])
    def download_preview(self, request, **kwargs):
        codebase_release = self.get_object()
        fs_api = codebase_release.get_fs_api()
        contents = fs_api.list_sip_contents()
        return Response(data=contents, status=status.HTTP_200_OK)


class BaseCodebaseReleaseFilesViewSet(viewsets.GenericViewSet):
    lookup_field = "relpath"
    lookup_value_regex = r".*"

    queryset = CodebaseRelease.objects.all()
    pagination_class = SmallResultSetPagination
    permission_classes = (
        NestedCodebaseReleaseUnpublishedFilesPermission,
        CodebaseReleaseUnpublishedFilePermissions,
    )

    stage = None

    @classmethod
    def get_url_matcher(cls):
        return "".join(
            [
                r"codebases/(?P<identifier>[\w\-.]+)",
                rf"/releases/(?P<version_number>{VERSION_URL_PATTERN})",
                r"/files/{}/(?P<category>{})".format(cls.stage.name, "|".join(c.name for c in FileCategories)),
            ]
        )

    def get_queryset(self):
        resolved = resolve(self.request.path)
        identifier = resolved.kwargs["identifier"]
        queryset = self.queryset.filter(codebase__identifier=identifier)
        if self.request.method not in permissions.SAFE_METHODS:
            queryset = queryset.select_for_update(of=("self",))
        return queryset.accessible(user=self.request.user)

    def get_list_url(self, api):
        raise NotImplementedError

    def get_category(self) -> FileCategories:
        category = self.get_parser_context(self.request)["kwargs"]["category"]
        try:
            return FileCategories[category]
        except KeyError:
            raise ValidationError(
                "Target category name {} invalid. Must be one of {}".format(
                    category, list(d.name for d in FileCategories)
                )
            )

    def list(self, request, *args, **kwargs):
        codebase_release = self.get_object()
        api = codebase_release.get_fs_api()
        category = self.get_category()
        data = api.list(stage=self.stage, category=category)
        if self.stage == StagingDirectories.originals:
            data = [
                {
                    "name": path,
                    "identifier": api.get_absolute_url(category=category, relpath=path),
                }
                for path in data
            ]
        return Response(data=data, status=status.HTTP_200_OK)

    def get_object(self, queryset=None):
        # FIXME: should we always override the queryset? This logic is a bit confusing
        queryset = self.filter_queryset(self.get_queryset())
        parser_context = self.get_parser_context(self.request)
        kwargs = parser_context["kwargs"]
        identifier = kwargs["identifier"]
        version_number = version_from_url(kwargs["version_number"])
        obj = get_object_or_404(queryset, codebase__identifier=identifier, version_number=version_number)

        # May raise a permission denied
        self.check_object_permissions(self.request, obj)

        return obj


class CodebaseReleaseFilesSipViewSet(BaseCodebaseReleaseFilesViewSet):
    stage = StagingDirectories.sip

    def get_list_url(self, api):
        return api.get_sip_list_url

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def update_category(self, request, **kwargs):
        """update a file's category, currently only for imported releases

        Note: the category given in the request data is the new category for the file
        and the category in the URL is the current category of the file (or anything,
        it is ignored here)
        """
        codebase_release = self.get_object()
        if not codebase_release.is_imported:
            raise ValidationError("Cannot update file category on non-imported release")
        fs_api = codebase_release.get_fs_api()
        file_path = request.data.get("path")
        new_category_str = request.data.get("category")
        if not file_path or not new_category_str:
            raise ValidationError("Both a file 'path' and 'category' are required")
        try:
            new_category = FileCategories[new_category_str]
        except KeyError:
            raise ValidationError(
                f"Target category name {new_category_str} invalid. Must be one of {[c.name for c in FileCategories]}"
            )
        try:
            fs_api.manifest.update_file_category(file_path, new_category)
        except ValueError as e:
            error_message = e.args[0] if e.args else "Unable to update file category"
            raise ValidationError(error_message)
        return Response(status=status.HTTP_200_OK)


class CodebaseReleaseFilesOriginalsViewSet(BaseCodebaseReleaseFilesViewSet):
    stage = StagingDirectories.originals

    def get_list_url(self, api):
        return api.get_originals_list_url

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        codebase_release = self.get_object()
        fs_api = codebase_release.get_fs_api()
        category = self.get_category()
        fileobj = request.FILES.get("file")
        if fileobj is None:
            raise ValidationError({"file": ["This field is required"]})
        msgs = fs_api.add(content=fileobj, category=category)
        logs, level = msgs.serialize()
        status_code = status.HTTP_400_BAD_REQUEST if level > MessageLevels.info else status.HTTP_202_ACCEPTED
        return Response(status=status_code, data=logs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        relpath = kwargs["relpath"]
        codebase_release = self.get_object()
        fs_api = codebase_release.get_fs_api()
        category = self.get_category()
        msgs = fs_api.delete(category=category, relpath=pathlib.Path(relpath))
        logs, level = msgs.serialize()
        status_code = status.HTTP_400_BAD_REQUEST if level > MessageLevels.info else status.HTTP_202_ACCEPTED
        return Response(status=status_code, data=logs)

    @action(detail=False, methods=["DELETE"])
    @transaction.atomic
    def clear_category(self, request, **kwargs):
        codebase_release = self.get_object()
        fs_api = codebase_release.get_fs_api()
        category = self.get_category()
        fs_api.clear_category(category)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CodebaseReleaseFormCreateView(FormCreateView):
    namespace = "library/codebases/releases"
    model = CodebaseRelease
    context_object_name = "release"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["review_status_enum_json"] = ReviewStatus.as_json()
        return context


class CodebaseReleaseFormUpdateView(FormUpdateView):
    namespace = "library/codebases/releases"
    model = CodebaseRelease
    context_object_name = "release"

    def get_object(self, queryset=None):
        identifier = self.kwargs["identifier"]
        version_number = version_from_url(self.kwargs["version_number"])
        return get_object_or_404(
            queryset or CodebaseRelease,
            version_number=version_number,
            codebase__identifier=identifier,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["review_status_enum_json"] = ReviewStatus.as_json()
        return context


class ContributorFilter(filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        query_params = request.query_params
        return get_search_queryset(query_params, queryset)


class ContributorList(generics.ListAPIView):
    queryset = Contributor.objects.all()
    serializer_class = ContributorSerializer
    pagination_class = SmallResultSetPagination
    filter_backends = (ContributorFilter,)


class CCLicenseChangeView(LoginRequiredMixin, FormView):
    template_name = "library/cc_license_change.jinja"
    form_class = Form  # just a confirmation form, we don't need any fields
    success_message = "Licenses updated successfully."

    # maps CC license SPDX names to a default alternative
    LICENSE_MAPPING = {
        "CC-BY-4.0": "MIT",
        "CC-BY-ND-4.0": "MIT",
        "CC-BY-NC-4.0": "MIT",
        "CC-BY-NC-ND-4.0": "MIT",
        "CC-BY-SA-4.0": "GPL-3.0",
        "CC-BY-NC-SA-4.0": "GPL-3.0",
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_releases = CodebaseRelease.objects.with_cc_license(
            submitter=self.request.user,
        )
        for release in user_releases:
            candidate_license_name = self.LICENSE_MAPPING.get(release.license.name)
            release.candidate_license = License.objects.get(name=candidate_license_name)

        context["user_releases"] = user_releases
        return context

    def form_valid(self, form):
        # update all codebase releases with invalid licenses with their mapped alternative
        try:
            releases_with_cc = CodebaseRelease.objects.with_cc_license(submitter=self.request.user)
            for release in releases_with_cc:
                candidate_license_name = self.LICENSE_MAPPING.get(release.license.name)
                release.license = License.objects.get(name=candidate_license_name)
                release.save()
            messages.success(
                self.request,
                "Licenses successfully updated. Thanks for making your models more reusable on CoMSES.Net!",
            )
            return super().form_valid(form)
        except Exception as e:
            messages.error(
                self.request,
                "An error occurred while attempting to update your licenses. Please contact us if the problem persists.",
            )
            logger.error("Error updating licenses: %s", e)
            return super().form_invalid(form)

    def get_success_url(self):
        return reverse("core:profile-detail", kwargs={"pk": self.request.user.id})


class ProgrammingLanguageViewSet(CommonViewSetMixin, NoDeleteViewSet):
    """
    ViewSet for ProgrammingLanguage model
    """

    queryset = ProgrammingLanguage.objects.all()
    pagination_class = None
    serializer_class = ProgrammingLanguageSerializer
    permission_classes = (IsAuthenticatedOrReadOnly,)
    filter_backends = (OrderingFilter,)
    ordering = ["-is_pinned", "name"]
