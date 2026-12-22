from django.conf import settings
from django.urls import path, re_path
from django.views.generic.base import TemplateView
from rest_framework.routers import SimpleRouter

from core.settings.defaults import Environment
from . import views

app_name = "library"

router = SimpleRouter()
router.register(r"codebases", views.CodebaseViewSet)
router.register(r"codebases/(?P<identifier>[\w\-.]+)/media", views.CodebaseImageViewSet)
router.register(r"codebases/(?P<identifier>[\w\-.]+)/releases", views.CodebaseReleaseViewSet)
router.register(
    r"codebases/(?P<identifier>[\w\-.]+)/git/remotes",
    views.CodebaseGitRemoteViewSet,
    basename="codebase-git-remotes",
)
(router.register(r"reviewers", views.PeerReviewerViewSet),)
(router.register(r"programming-languages", views.ProgrammingLanguageViewSet),)
router.register(
    r"reviews/(?P<slug>[\da-f\-]+)/editor/invitations",
    views.PeerReviewInvitationViewSet,
)
router.register(
    views.CodebaseReleaseFilesSipViewSet.get_url_matcher(),
    views.CodebaseReleaseFilesSipViewSet,
    basename="codebaserelease-sip-files",
)
router.register(
    views.CodebaseReleaseFilesOriginalsViewSet.get_url_matcher(),
    views.CodebaseReleaseFilesOriginalsViewSet,
    basename="codebaserelease-original-files",
)
router.register(
    r"codebase-release",
    views.CodebaseReleaseShareViewSet,
    basename="codebaserelease-share",
)

if settings.DEPLOY_ENVIRONMENT.is_development:
    router.register(
        r"test_codebases",
        views.DevelopmentCodebaseDeleteView,
        basename="test_codebases",
    )

urlpatterns = [
    path("github-sync-webhook/", views.github_sync_webhook, name="github-sync-webhook"),
    path(
        "github/",
        views.GitHubSyncOverviewView.as_view(),
        name="github-sync-overview",
    ),
    path(
        "reviews/",
        TemplateView.as_view(template_name="library/review/peer-review-overview.jinja"),
        name="peer-review-overview",
    ),
    path("reviews/counts/", views.peer_review_counts, name="peer-review-counts"),
    path(
        "reviews/dashboard/data/",
        views.peer_review_dashboard_data,
        name="peer-review-dashboard-data",
    ),
    path(
        "reviews/<uuid:slug>/workspace/",
        views.peer_review_workspace,
        name="peer-review-workspace",
    ),
    path(
        "reviews/<uuid:slug>/workspace/decision/",
        views.peer_review_workspace_decision,
        name="peer-review-workspace-decision",
    ),
    path(
        "reviews/<uuid:slug>/workspace/withdraw/",
        views.peer_review_workspace_withdraw,
        name="peer-review-workspace-withdraw",
    ),
    path(
        "reviews/<uuid:slug>/workspace/reply/",
        views.peer_review_workspace_reply,
        name="peer-review-workspace-reply",
    ),
    path(
        "reviews/<uuid:slug>/workspace/feedback/",
        views.peer_review_workspace_feedback,
        name="peer-review-workspace-feedback",
    ),
    path(
        "reviews/dashboard/",
        views.ReviewHubView.as_view(),
        name="peer-review-dashboard",
    ),
    path(
        "reviews/reviewers/",
        views.PeerReviewerDashboardView.as_view(),
        name="peer-reviewer-dashboard",
    ),
    path(
        "reviews/<uuid:slug>/",
        views.PeerReviewRedirectView.as_view(),
        name="peer-review-detail",
    ),
    # older emails link here
    path("reviews/<uuid:slug>/editor/", views.PeerReviewRedirectView.as_view()),
    # emailed links, which open the review in the hub
    path(
        "invitation/<uuid:slug>/",
        views.PeerReviewInvitationRedirectView.as_view(),
        name="peer-review-invitation",
    ),
    path(
        "invitation/<uuid:slug>/feedback/<int:feedback_id>/edit/",
        views.PeerReviewInvitationRedirectView.as_view(),
        name="peer-review-feedback-edit",
    ),
    path("netlogo-web/", views.netlogo_web, name="netlogo-web"),
    path("contributors/", views.ContributorList.as_view()),
    path("codebases/add/", views.CodebaseFormCreateView.as_view(), name="codebase-add"),
    path(
        "codebases/<slug:identifier>/edit/",
        views.CodebaseFormUpdateView.as_view(),
        name="codebase-edit",
    ),
    path(
        "codebases/<slug:identifier>/releases/draft/",
        views.CodebaseReleaseDraftView.as_view(),
        name="codebaserelease-draft",
    ),
    path(
        "codebases/<slug:identifier>/version/<int:version_number>/",
        views.CodebaseVersionRedirectView.as_view(),
        name="version-redirect",
    ),
    re_path(
        r"^codebases/(?P<identifier>[\w\-.]+)/releases/(?P<version_number>\d+\.\d+\.\d+)/edit/$",
        views.CodebaseReleaseFormUpdateView.as_view(),
        name="codebaserelease-edit",
    ),
    path(
        "codebases/<slug:identifier>/releases/add/",
        views.CodebaseReleaseFormCreateView.as_view(),
        name="codebaserelease-add",
    ),
    path(
        "cc-license/",
        views.CCLicenseChangeView.as_view(),
        name="cc-license-change",
    ),
] + router.urls
