import hashlib
import io
import json
import yaml
import logging
import os
import pathlib
import re
from string import Template
import uuid
import semver
from packaging.version import Version
from abc import ABC
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from copy import copy
from datetime import date, timedelta
from http import HTTPStatus

from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.postgres.fields import ArrayField
from django.core.files.images import ImageFile
from django.core.files.storage import FileSystemStorage
from django.db import IntegrityError, models, transaction
from django.db.models import Prefetch, Q, Count
from django.utils.functional import cached_property
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from modelcluster.contrib.taggit import ClusterTaggableManager
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel
from rest_framework.exceptions import ValidationError, UnsupportedMediaType
from taggit.models import TaggedItemBase
from wagtail.admin.panels import FieldPanel, InlinePanel, HelpPanel
from wagtail.coreutils import string_to_ascii
from wagtail.images.models import (
    Image,
    AbstractImage,
    AbstractRendition,
    Filter,
    get_upload_to,
    ImageQuerySet,
)
from wagtail.models import Orderable
from wagtail.search import index
from wagtail.snippets.models import register_snippet
from wagtail.contrib.settings.models import BaseSiteSetting, register_setting
from django.utils.html import format_html

from core import fs
from core.backends import add_to_comses_permission_whitelist
from core.fields import MarkdownField
from core.models import Platform, MemberProfile, ModeratedContent
from core.queryset import get_viewable_objects_for_user
from core.utils import send_markdown_email
from core.view_helpers import get_search_queryset
from .fs import (
    CodebaseReleaseFsApi,
    ImportedCodebaseReleaseFsApi,
    StagingDirectories,
    FileCategories,
    MessageLevels,
)
from .metadata import CodeMetaConverter, DataCiteConverter, CitationFileFormatConverter

logger = logging.getLogger(__name__)

DOI_SUFFIX_PATTERN = re.compile(r"[-._;()/:a-zA-Z0-9]+\Z")


@contextmanager
def publication_transaction():
    """Hold archive replacements until the outer database transaction commits."""
    with ExitStack() as files, transaction.atomic(durable=True):
        # Disarm rollback before any post-commit integrations can raise.
        transaction.on_commit(files.close)

        def publish(release, *, version_number=None):
            release._publish(files, version_number=version_number)

        yield publish
        if transaction.get_rollback():
            raise transaction.TransactionManagementError("Publication transaction was marked for rollback")


# Cherry picked from
# https://www.ngdc.noaa.gov/metadata/published/xsd/schema/resources/Codelist/gmxCodelists.xml#CI_RoleCode
class Role(models.TextChoices):
    AUTHOR = "author", _("Author")
    PUBLISHER = "publisher", _("Publisher")
    CUSTODIAN = "custodian", _("Custodian")
    RESOURCE_PROVIDER = "resourceProvider", _("Resource Provider")
    MAINTAINER = "maintainer", _("Maintainer")
    POINT_OF_CONTACT = "pointOfContact", _("Point of contact")
    EDITOR = "editor", _("Editor")
    CONTRIBUTOR = "contributor", _("Contributor")
    COLLABORATOR = "collaborator", _("Collaborator")
    FUNDER = "funder", _("Funder")
    COPYRIGHT_HOLDER = "copyrightHolder", _("Copyright holder")


class OS(models.TextChoices):
    OTHER = "other", _("Other")
    LINUX = "linux", _("Unix/Linux")
    MACOS = "macos", _("Mac OS")
    WINDOWS = "windows", _("Windows")
    PLATFORM_INDEPENDENT = "platform_independent", _("Operating System Independent")


class CodebaseTag(TaggedItemBase):
    content_object = ParentalKey("library.Codebase", related_name="tagged_codebases")


class ProgrammingLanguageTag(TaggedItemBase):
    content_object = ParentalKey("library.CodebaseRelease", related_name="tagged_release_languages")


class ProgrammingLanguageQuerySet(models.QuerySet):
    def pinned(self):
        return self.filter(is_pinned=True)

    def user_defined(self):
        return self.filter(is_user_defined=True)

    def get_or_create_by_name(self, name, user_defined=True):
        sanitized_name = name.strip()
        programming_language, created = self.get_or_create(
            name=sanitized_name,
            defaults={"name": sanitized_name, "is_user_defined": user_defined},
        )
        return programming_language, created


@register_snippet
class ProgrammingLanguage(models.Model):
    name = models.CharField(max_length=100, unique=True)
    url = models.URLField(blank=True)
    is_pinned = models.BooleanField(default=False)
    is_user_defined = models.BooleanField(default=False)

    objects = ProgrammingLanguageQuerySet.as_manager()

    def __str__(self):
        return f"{self.name} {' 📌' if self.is_pinned else ''} {' (user-defined)' if self.is_user_defined else ''}"


class ReleaseLanguageQuerySet(models.QuerySet):
    def clear(self, release):
        self.filter(release=release).delete()

    def for_release(self, release):
        return self.filter(release=release)

    def copy_to(self, target_release):
        release_languages = list(self)
        for rl in release_languages:
            rl.id = None
            rl.release = target_release
        return self.bulk_create(release_languages)


class ReleaseLanguage(models.Model):
    programming_language = models.ForeignKey(
        "library.ProgrammingLanguage",
        related_name="release_languages",
        on_delete=models.CASCADE,
    )
    release = models.ForeignKey(
        "library.CodebaseRelease",
        on_delete=models.CASCADE,
    )
    version = models.CharField(max_length=20, blank=True)

    objects = ReleaseLanguageQuerySet.as_manager()

    @property
    def name(self):
        return self.programming_language.name

    @property
    def label(self):
        if self.version:
            return f"{self.programming_language.name} {self.version}"
        return self.programming_language.name

    def __str__(self):
        return f"{self.release.title} - {self.programming_language.name} {self.version}"

    class Meta:
        ordering = ["programming_language__name"]


class CodebaseReleasePlatformTag(TaggedItemBase):
    content_object = ParentalKey("library.CodebaseRelease", related_name="tagged_release_platforms")


class LicenseQuerySet(models.QuerySet):
    def software(self, **kwargs):
        return self.no_cc(**kwargs)

    def no_cc(self, **kwargs):
        return self.exclude(name="None").exclude(name__istartswith="CC", **kwargs).order_by("name")

    def creative_commons(self, **kwargs):
        return self.filter(name__istartswith="CC", **kwargs)


@register_snippet
class License(models.Model):
    objects = LicenseQuerySet.as_manager()

    name = models.CharField(max_length=200, help_text=_("SPDX license code from https://spdx.org/licenses/"))
    url = models.URLField(blank=True)
    text = models.TextField(blank=True, help_text=_("Full license text"))

    def get_formatted_text(self, authors: str):
        template = Template(self.text)
        return template.substitute(
            {
                "copyright_year": timezone.now().year,
                "copyright_name": authors,
            }
        )

    def __str__(self):
        return f"{self.name} ({self.url})"


class Contributor(index.Indexed, ClusterableModel):
    given_name = models.CharField(max_length=100, blank=True, help_text=_("Also doubles as organizational name"))
    middle_name = models.CharField(max_length=100, blank=True)
    family_name = models.CharField(max_length=100, blank=True)

    json_affiliations = models.JSONField(default=list, help_text=_("JSON-LD list of affiliated institutions"))

    type = models.CharField(
        max_length=16,
        choices=(("person", "person"), ("organization", "organization")),
        default="person",
        help_text=_("organizations only use given_name"),
    )
    email = models.EmailField(blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    search_fields = [
        index.SearchField("given_name"),
        index.SearchField("family_name"),
        index.SearchField("json_affiliations_string"),
        index.SearchField("email"),
        index.RelatedFields(
            "user",
            [
                index.SearchField("first_name"),
                index.SearchField("last_name"),
                index.SearchField("email"),
                index.SearchField("username"),
            ],
        ),
    ]

    @property
    def affiliations(self):
        if self.json_affiliations:
            return self.json_affiliations
        if self.user:
            return self.user.member_profile.affiliations
        return []

    @property
    def affiliation_ror_ids(self):
        return [
            {"name": affiliation.get("name"), "ror_id": affiliation.get("ror_id")} for affiliation in self.affiliations
        ]

    @cached_property
    def json_affiliations_string(self):
        return ", ".join([self.to_affiliation_string(affiliation) for affiliation in self.json_affiliations])

    @classmethod
    def to_affiliation_string(cls, afl):
        # e.g., "Arizona State University https://www.asu.edu ASU"
        return f"{afl.get('name')} {afl.get('url')} {afl.get('acronym')}"

    @property
    def primary_affiliation(self):
        return self.affiliations[0] if self.affiliations else {}

    @property
    def primary_affiliation_name(self):
        return self.affiliations[0]["name"] if self.affiliations else ""

    @staticmethod
    def from_user(user):
        """
        Returns a tuple of (object, created) based on the
        https://docs.djangoproject.com/en/4.2/ref/models/querysets/#get-or-create
        contract
        """
        try:
            return Contributor.objects.get_or_create(
                user=user,
                defaults={
                    "given_name": user.first_name,
                    "family_name": user.last_name,
                    "email": user.email,
                    # FIXME: rename to affiliations eventually
                    "json_affiliations": user.member_profile.affiliations,
                },
            )
        except Contributor.MultipleObjectsReturned:
            logger.exception(
                "Data integrity issue: found multiple Contributors with the same User %s",
                user,
            )
            return (Contributor.objects.filter(user=user).first(), False)
        except Exception:
            logger.exception("Unable to create Contributor for user %s", user)
            return (None, False)

    @property
    def name(self):
        return self.get_full_name()

    @property
    def is_person(self):
        return self.type == "person"

    @property
    def is_organization(self):
        # or explicit check on type == "organization"
        return not self.is_person

    @property
    def orcid_url(self):
        if self.user:
            return self.user.member_profile.orcid_url
        return None

    def member_profile_url(self, include_base_url=False):
        if self.user:
            profile_url = self.user.member_profile.get_absolute_url()
            return f"{settings.BASE_URL}{profile_url}" if include_base_url else profile_url
        return None

    def get_profile_url(self):
        profile_url = self.member_profile_url()
        if not profile_url:
            return "{0}?{1}".format(reverse("core:profile-list"), urlencode({"query": self.name}))
        return profile_url

    def get_markdown_link(self):
        return f"[{self.get_full_name()}]({self.member_profile_url()})"

    def get_aggregated_search_fields(self):
        return " ".join({self.given_name, self.family_name, self.email} | self._get_user_fields())

    def _get_user_fields(self):
        if self.user:
            user = self.user
            return {user.first_name, user.last_name, user.username, user.email}
        return set()

    @property
    def has_name(self):
        return any([self.given_name, self.family_name]) or self.user

    def get_full_name(self, family_name_first=False):
        if self.type == "person":
            return self._get_person_full_name(family_name_first)
        else:
            # organizations only use given_name
            return self.given_name

    def get_given_name(self):
        return self.given_name or (self.user.first_name if self.user else "")

    def get_family_name(self):
        return self.family_name or (self.user.last_name if self.user else "")

    def get_email(self):
        return self.email or (self.user.email if self.user else "")

    def _get_person_full_name(self, family_name_first=False):
        if not self.has_name:
            logger.warning("No usable name found for contributor %s", self.id)
            return ""
        if self.user and not any([self.given_name, self.family_name]):
            return self.user.member_profile.name
        if family_name_first:
            return f"{self.family_name}, {self.given_name} {self.middle_name}".strip()
        else:
            return f"{self.given_name} {self.middle_name}".strip() + f" {self.family_name}".rstrip()

    def __str__(self):
        if self.email:
            return f"{self.get_full_name()} ({self.email})"
        return self.get_full_name()


class SemanticVersion:
    ALPHA = semver.parse_version_info("0.0.1")
    BETA = semver.parse_version_info("0.1.0")
    DEFAULT = semver.parse_version_info("1.0.0")

    @staticmethod
    def possible_next_versions(version_number, minor_only=False):
        try:
            version_info = semver.parse_version_info(version_number)
        except ValueError:
            version_info = SemanticVersion.DEFAULT
        if minor_only:
            return {
                version_info.bump_minor(),
            }
        return {
            version_info.bump_major(),
            version_info.bump_minor(),
            version_info.bump_patch(),
        }


class CodebaseReleaseDownload(models.Model):
    class Reason(models.TextChoices):
        RESEARCH = "research", _("Research")
        EDUCATION = "education", _("Education")
        COMMERCIAL = "commercial", _("Commercial")
        POLICY = "policy", _("Policy / Planning")
        OTHER = "other", _("Other")

    date_created = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    referrer = models.URLField(max_length=500, blank=True, help_text=_("captures the HTTP_REFERER if set"))
    release = models.ForeignKey("library.CodebaseRelease", related_name="downloads", on_delete=models.CASCADE)
    reason = models.CharField(max_length=500, choices=Reason.choices)
    affiliation = models.JSONField(default=None, null=True)
    industry = models.CharField(max_length=255, choices=MemberProfile.Industry.choices)

    def __str__(self):
        return f"[download] ip: {self.ip_address}, release: {self.release}"

    class Meta:
        indexes = [models.Index(fields=["date_created"])]


class CodebaseQuerySet(models.QuerySet):
    def update_publish_date(self):
        for codebase in self.all():
            if codebase.releases.exists():
                first_release = codebase.releases.order_by("first_published_at").first()
                last_release = codebase.releases.order_by("-last_published_on").first()
                codebase.first_published_at = first_release.first_published_at
                codebase.last_published_on = last_release.last_published_on
                codebase.save()

    def update_liveness(self):
        for codebase in self.all():
            codebase.live = codebase.releases.filter(status=CodebaseRelease.Status.PUBLISHED).exists()
            codebase.save()

    def with_viewable_releases(self, user):
        queryset = get_viewable_objects_for_user(user=user, queryset=CodebaseRelease.objects.all())
        return self.prefetch_related(Prefetch("releases", queryset=queryset))

    def with_tags(self):
        return self.prefetch_related("tagged_codebases__tag")

    def with_featured_images(self):
        return self.prefetch_related("featured_images__renditions")

    def with_submitter(self):
        return self.select_related("submitter")

    def exclude_spam(self):
        # FIXME: duplicated across Event/Job/Codebase querysets
        return self.exclude(is_marked_spam=True)

    def accessible(self, user):
        return get_viewable_objects_for_user(user=user, queryset=self.with_viewable_releases(user=user))

    def get_contributor_q(self, user):
        if Contributor.objects.filter(user=user).count() > 1:
            logger.warning("User %s has multiple contributors", user)
        return Q(releases__contributors__user=user)

    def filter_by_contributor(self, user):
        return self.filter(self.get_contributor_q(user)).distinct()

    def filter_by_contributor_or_submitter(self, user):
        return self.filter(Q(submitter=user) | self.get_contributor_q(user)).distinct()

    def with_contributors(self, release_contributor_qs=None, user=None, **kwargs):
        if user is not None:
            release_qs = get_viewable_objects_for_user(user=user, queryset=CodebaseRelease.objects.all())
            codebase_qs = get_viewable_objects_for_user(user=user, queryset=self.filter(**kwargs))
            release_prefetch = Prefetch("releases", release_qs.with_release_contributors(release_contributor_qs))
        else:
            release_qs = CodebaseRelease.objects.public().only("id", "codebase_id")
            codebase_qs = self.filter(live=True, **kwargs)
            release_prefetch = Prefetch(
                "releases",
                release_qs.with_release_contributors(release_contributor_qs),
                to_attr="_published_releases_with_contributors",
            )
        return codebase_qs.prefetch_related(release_prefetch)

    def with_doi(self, **kwargs):
        return self.exclude(Q(doi__isnull=True) | Q(doi=""), **kwargs)

    def public(self, **kwargs):
        """Returns a queryset of all live codebases and their live releases"""
        return self.with_contributors(**kwargs).exclude_spam()

    def peer_reviewed(self):
        return self.public().filter(peer_reviewed=True)

    def latest_for_feed(self, number=10, include_all=False):
        qs = self.public().select_related("submitter__member_profile").order_by("-date_created")
        if include_all:
            return qs
        return qs[:number]

    def updated_after(self, start_date, end_date=None, **kwargs):
        """
        copy pasted and then refactored from the curator_statistics.py management command

        Returns a tuple of three querysets containing new codebases, recently updated codebases, and
        all releases matching the date filters, in that order.

        FIXME: can probably remove the third queryset, we no longer need all releases

        Parameters are a start_date, optional end_date, and arbitrary filters placed in the kwargs (we should probably validate these)

        New codebases are those with releases that were created or published after start_date and before end_date if specified
        Updated codebases are those Codebases created outside the (start_date, end_date) interval but with new CodebaseReleases
        all_releases are all CodebaseReleases that were created or modified within the (start_date, end_date) interval
        """

        # Establish initial querysets
        # new codebases are those created or published after the given start_date
        new_codebases = Codebase.objects.public(**kwargs).filter(
            Q(date_created__gte=start_date) | Q(first_published_at__gte=start_date)
        )
        # updated codebases are those codebases with a last_modified after the start date, sans the new codebases
        updated_codebases = Codebase.objects.public(last_modified__gte=start_date)
        if end_date is None:
            # set today as the default interval end
            end_date = timezone.now().date()
        else:
            # otherwise, apply the filter based on the desired end date over the new and updated codebases
            new_codebases = new_codebases.filter(Q(date_created__lte=end_date) & Q(first_published_at__lte=end_date))
            updated_codebases = updated_codebases.filter(last_modified__lte=end_date)
        # remove the new codebases from the updated codebases
        updated_codebases = updated_codebases.difference(new_codebases)
        releases = CodebaseRelease.objects.filter(
            id__in=(
                new_codebases.values_list("releases", flat=True).union(
                    updated_codebases.values_list("releases", flat=True)
                )
            )
        )
        return new_codebases, updated_codebases, releases


class GithubIntegrationAppInstallation(models.Model):
    """Represents a user's installation of the Github Integration App"""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        related_name="github_integration_app_installation",
        on_delete=models.CASCADE,
    )
    github_user_id = models.BigIntegerField(unique=True)
    github_login = models.CharField(max_length=255)
    installation_id = models.BigIntegerField(unique=True)
    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.github_login} (installation_id={self.installation_id})"


class CodebaseGitRemote(models.Model):
    """Represents a remote repository associated with a `Codebase` that can be pushed to or imported from"""

    is_user_repo = models.BooleanField(default=False, help_text="Whether this is a user-owned remote")
    is_preexisting = models.BooleanField(
        default=False,
        help_text="Whether this remote was pre-existing or based on a codebase git mirror",
    )
    repo_name = models.CharField(max_length=100)
    owner = models.CharField(
        max_length=100,
        help_text="Github username (or organization) who owns the remote repository",
    )
    url = models.URLField(
        blank=True,
        help_text=_("http URL of remote repository"),
    )
    is_active = models.BooleanField(default=False)
    codebase = models.ForeignKey(
        "Codebase",
        related_name="git_remotes",
        on_delete=models.CASCADE,
    )
    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)

    @property
    def installation(self) -> GithubIntegrationAppInstallation | None:
        if self.is_user_repo:
            return self.codebase.submitter.github_integration_app_installation
        return None

    def __str__(self):
        return f"{self.owner}/{self.repo_name} (active={self.is_active}))"

    class Meta:
        unique_together = ("owner", "repo_name")
        constraints = [
            models.UniqueConstraint(
                fields=["codebase"],
                condition=models.Q(is_active=True),
                name="single_active_remote",
            ),
        ]


class BaseReleaseSyncState(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", _("pending")
        RUNNING = "RUNNING", _("running")
        SUCCESS = "SUCCESS", _("success")
        ERROR = "ERROR", _("error")

    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    last_log = models.TextField(blank=True)
    full_log = models.JSONField(default=list)
    error_message = models.TextField(blank=True)
    http_status = models.IntegerField(null=True, blank=True)
    last_sync_started_at = models.DateTimeField(null=True, blank=True)
    last_sync_finished_at = models.DateTimeField(null=True, blank=True)
    batch_id = models.CharField(max_length=36, blank=True, null=True)
    tag_name = models.CharField(max_length=128, blank=True)

    def __str__(self):
        return f"status: {self.status}, last_log: {self.last_log}, error_message: {self.error_message}"

    def _append_log(self, message: str, now):
        logs = list(self.full_log or [])
        logs.append({"t": now.isoformat(), "msg": message})
        self.full_log = logs
        self.last_log = message

    def mark_running(self):
        """set status to RUNNING and stamp last_sync_started_at"""
        self.status = self.Status.RUNNING
        self.last_sync_started_at = timezone.now()
        self.save(update_fields=["status", "last_sync_started_at", "last_modified"])
        return self

    def log_failure(self, message: str):
        """mark this sync state as ERROR and append a log entry"""
        now = timezone.now()
        self.status = self.Status.ERROR
        self.error_message = message
        self.last_sync_finished_at = now
        self._append_log(message, now)
        self.save()
        return self

    def log_success(self, message: str | None = None):
        """mark this sync state as SUCCESS and optionally append a log entry"""
        now = timezone.now()
        self.status = self.Status.SUCCESS
        self.last_sync_finished_at = now
        if message:
            self._append_log(message, now)
        self.save()
        return self

    class Meta:
        abstract = True


class GitRefSyncState(BaseReleaseSyncState):
    """
    Represents the sync state (to a remote) of a git ref (release branch/tag or the codebase main branch)
    that was built from a submission

    exactly one is attached to either a CodebaseRelease (release branch / tag)
    or a Codebase (main branch)

    created with remote=None and assigned to a remote once a push is attempted, when swapping remotes,
    the state is reset and assigned to the new remote
    """

    remote = models.ForeignKey(
        "library.CodebaseGitRemote",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="git_ref_sync_states",
    )
    built_commit_sha = models.CharField(
        max_length=40,
        blank=True,
        help_text=_("Last commit SHA created for this git ref in the mirror repo"),
    )
    last_built_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Updated when the git ref is committed to the mirror repo"),
    )
    pushed_commit_sha = models.CharField(
        max_length=40,
        blank=True,
        help_text=_("Last commit SHA pushed to the remote repo"),
    )
    branch_name = models.CharField(max_length=128, blank=True)

    @classmethod
    def latest_release_ref_for_codebase(cls, codebase):
        states = list(
            cls.objects.filter(release__codebase=codebase)
            .exclude(built_commit_sha="")
            .select_related("release")
        )
        return max(states, key=lambda s: Version(s.release.version_number), default=None)

    @classmethod
    def releases_without_git_ref_sync_state(cls, codebase):
        built_ids = (
            cls.objects.filter(release__codebase=codebase)
            .exclude(built_commit_sha="")
            .values_list("release__id", flat=True)
        )
        releases = list(codebase.releases.internal().downloadable().exclude(id__in=built_ids))
        latest_built = cls.latest_release_ref_for_codebase(codebase)
        if latest_built:
            latest_version = Version(latest_built.release.version_number)
            releases = [r for r in releases if Version(r.version_number) > latest_version]
        return releases

    @classmethod
    def for_release(cls, release):
        """Fetch or create the release's git ref sync state."""
        state = getattr(release, "git_ref_sync_state", None)
        if state:
            return state
        state = cls.objects.create(status=cls.Status.PENDING)
        release.git_ref_sync_state = state
        release.save(
            rebuild_metadata=False,
            update_fields=["git_ref_sync_state", "last_modified"],
        )
        return state

    @classmethod
    def for_codebase(cls, codebase, branch_name="main"):
        """Fetch or create the codebase main branch git ref sync state."""
        state = getattr(codebase, "main_git_ref_sync_state", None)
        if state:
            return state
        state = cls.objects.create(status=cls.Status.PENDING, branch_name=branch_name)
        codebase.main_git_ref_sync_state = state
        codebase.save(
            rebuild_metadata=False,
            rebuild_release_metadata=False,
            update_fields=["main_git_ref_sync_state", "last_modified"],
        )
        return state

    @classmethod
    def get_last_remote_for_codebase(cls, codebase):
        """return the remote that git ref sync states are currently bound to, if any.

        checks the main branch state first, then falls back to the first release state.
        returns None if no states have a remote assigned.
        """
        main_state = getattr(codebase, "main_git_ref_sync_state", None)
        if main_state and main_state.remote:
            return main_state.remote
        release_state = cls.objects.filter(release__codebase=codebase, remote__isnull=False).first()
        if release_state:
            return release_state.remote
        return None

    @classmethod
    def reassign_remotes_for_codebase(cls, codebase, remote):
        """reassign all git ref sync states for a codebase to a new remote and
        DESTROY push state for the prior remote"""
        qs = cls.objects.filter(release__codebase=codebase)
        for state in qs:
            state.reassign_remote(remote)
        main_state = getattr(codebase, "main_git_ref_sync_state", None)
        if main_state:
            main_state.reassign_remote(remote)

    @classmethod
    def start_all_push_jobs_for_codebase(cls, codebase, remote) -> bool:
        """set remotes and mark pushable refs (main + releases) as RUNNING"""
        releases = codebase.mirrorable_releases()
        latest_built = cls.latest_release_ref_for_codebase(codebase)
        if latest_built:
            latest_version = Version(latest_built.release.version_number)
            releases = [
                r
                for r in releases
                if (getattr(r, "git_ref_sync_state", None) and r.git_ref_sync_state.built_commit_sha)
                or Version(r.version_number) > latest_version
            ]
        if not releases:
            return False
        started = False
        # start main branch job if needed
        main_state = codebase.get_or_create_main_git_ref_sync_state()
        main_state.set_remote(remote)
        if main_state.can_push():
            main_state.mark_running()
            started = True
        # start release jobs that can be pushed
        for release in releases:
            state = release.get_or_create_git_ref_sync_state()
            state.set_remote(remote)
            if state.can_push():
                state.mark_running()
                started = True
        return started

    def reassign_remote(self, remote):
        """bind to a new remote and reset push status/logs"""
        self.remote = remote
        self.pushed_commit_sha = ""
        self.status = self.Status.PENDING
        self.last_log = ""
        self.error_message = ""
        self.http_status = None
        self.last_sync_started_at = None
        self.last_sync_finished_at = None
        # keeping this for now, might be useful if something goes wrong
        # self.full_log = []
        self.save()
        return self

    def record_build(self, commit_sha, tag_name=None, branch_name=None):
        """record the latest commit hash and optionally tag/branch names if given and not already set"""
        self.built_commit_sha = commit_sha
        # only update if given and not already set
        if tag_name and not (self.tag_name or "").strip():
            self.tag_name = tag_name
        if branch_name and not (self.branch_name or "").strip():
            self.branch_name = branch_name
        self.last_built_at = timezone.now()
        self.save()
        return self

    def set_remote(self, remote):
        """set the remote, only if not already set to something different"""
        if self.remote and self.remote.id != remote.id:
            raise ValueError("git ref sync state already bound to a different remote")
        self.remote = remote
        self.save()
        return self

    def record_push_success(self, commit_sha, summary=None):
        self.pushed_commit_sha = commit_sha
        self.save(update_fields=["pushed_commit_sha", "last_modified"])
        return self.log_success(summary)

    def can_push(self) -> bool:
        """
        return true when a git ref is pushable, either:
        - push failed
        - no commit sha has been pushed
        - or the pushed sha is out of date
        """
        if self.status == self.Status.ERROR:
            return True
        if not self.pushed_commit_sha:
            return True
        if self.built_commit_sha and self.built_commit_sha != self.pushed_commit_sha:
            return True
        return False


class ImportedReleaseSyncState(BaseReleaseSyncState):
    """Represents the state of the process involved in importing a release from GitHub.
    Will only exist for releases that have at least been attempted to be imported from GitHub

    only one will exist for a given CodebaseRelease, since a release can only be imported once.
    though multiple can exist for a GitHub release, only if they are from different remotes.
    """

    # remote is the source repository this GitHub release came from
    remote = models.ForeignKey(
        "library.CodebaseGitRemote",
        null=True,
        on_delete=models.SET_NULL,
        related_name="imported_sync_states",
        help_text=_("Remote from which this release was imported"),
    )
    category_manifest = models.JSONField(
        default=dict,
        help_text="Maps file paths to categories (code, docs, data, results)",
    )
    github_release_id = models.CharField(
        max_length=128,
    )
    display_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="A human-readable name for the release, if different from the tag name",
    )
    html_url = models.URLField(
        blank=True,
        help_text="URL to the (browser-viewable) page for the release on the external service",
    )
    download_url = models.URLField(
        blank=True,
        help_text="URL to the downloadable package for the release on the external service, ideally a zipball such as in the case of github",
    )
    extra_data = models.JSONField(
        default=dict,
        help_text="Additional data for the external release, ideally the full object (e.g. github release) from the external service",
    )

    class Meta:
        unique_together = ("remote", "github_release_id")

    # manager-style helpers
    @classmethod
    def for_github_release(cls, remote, gh_release_raw: dict):
        """create or update a sync state from a github release object from the github API.
        only updates when tracked fields change
        """
        release_id = str(gh_release_raw.get("id", ""))
        if not release_id:
            raise ValueError("missing github release id")
        tag_name = gh_release_raw.get("tag_name")
        display_name = gh_release_raw.get("name")
        html_url = gh_release_raw.get("html_url")
        download_url = gh_release_raw.get("zipball_url")

        obj, _ = cls.objects.get_or_create(
            remote=remote,
            github_release_id=release_id,
            defaults={
                "tag_name": tag_name,
                "display_name": display_name,
                "html_url": html_url,
                "download_url": download_url,
                "extra_data": gh_release_raw,
                "status": cls.Status.PENDING,
            },
        )
        changed = False
        if obj.tag_name != tag_name:
            obj.tag_name = tag_name
            changed = True
        if obj.display_name != display_name:
            obj.display_name = display_name
            changed = True
        if obj.html_url != html_url:
            obj.html_url = html_url
            changed = True
        if obj.download_url != download_url:
            obj.download_url = download_url
            changed = True
        # store full release object
        if (obj.extra_data or {}) != (gh_release_raw or {}):
            obj.extra_data = gh_release_raw or {}
            changed = True

        if changed:
            obj.save()
        return obj

    def can_reimport(self) -> bool:
        """
        return true when a re-import should be allowed:
        - job has completed (SUCCESS) or failed (ERROR)
        - and either no CodebaseRelease exists yet for this sync state
        - or the existing CodebaseRelease allows edits to its original files
        """
        if self.status not in [self.Status.SUCCESS, self.Status.ERROR]:
            return False
        release = CodebaseRelease.objects.filter(imported_release_sync_state=self).first()
        if not release:
            return True
        return release.can_edit_originals


@add_to_comses_permission_whitelist
class Codebase(index.Indexed, ModeratedContent, ClusterableModel):
    """
    Metadata applicable across a set of CodebaseReleases

    Note: metadata is mirrored in CodeMeta format in codemeta_snapshot, which is updated on save().
    Using update() on the queryset performs a direct SQL update and will result in codemeta_snapshot
    and other derived fields or actions not being updated.
    """

    # shortname = models.CharField(max_length=128, unique=True)
    title = models.CharField(max_length=300)
    description = MarkdownField()
    summary = models.CharField(max_length=500, blank=True)

    featured = models.BooleanField(default=False)

    # db cached liveness dependent on live releases
    live = models.BooleanField(default=False)
    # has_draft_release = models.BooleanField(default=False)
    first_published_at = models.DateTimeField(null=True, blank=True)
    last_published_on = models.DateTimeField(null=True, blank=True)

    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    # set to true if any of this Codebase's releases have passed peer review
    peer_reviewed = models.BooleanField(default=False)

    identifier = models.CharField(max_length=128, unique=True)
    doi = models.CharField(max_length=128, unique=True, null=True)
    uuid = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)

    latest_version = models.ForeignKey(
        "CodebaseRelease",
        null=True,
        related_name="latest_version",
        on_delete=models.SET_NULL,
    )

    repository_url = models.URLField(
        blank=True,
        help_text=_("URL to code repository, e.g., https://github.com/comses/wolf-sheep"),
    )
    video_source_url = models.URLField(
        blank=True,
        help_text=_("Optional video URL showcasing this codebase (currently supports YouTube)."),
    )
    replication_text = models.TextField(
        blank=True,
        help_text=_("URL / DOI / citation for the original model being replicated"),
    )
    # FIXME: original Drupal data was stored as text fields -
    # after catalog integration remove these / replace with M2M relationships to Publication entities
    # publication metadata
    references_text = models.TextField(
        blank=True,
        help_text=_("References to related publications (DOIs or citation text"),
    )
    associated_publication_text = models.TextField(
        blank=True,
        help_text=_("DOI, Permanent URL, or citation to a publication associated with this codebase."),
    )
    tags = ClusterTaggableManager(through=CodebaseTag)
    # evaluate this JSONField as an add-anything way to record relationships between this Codebase and other entities
    # with URLs / resolvable identifiers
    relationships = models.JSONField(default=list)

    # JSONField list of image metadata records with paths referring to self.relative_media_path()
    media = models.JSONField(
        default=list,
        help_text=_("JSON metadata dict of media associated with this Codebase"),
    )

    submitter = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="codebases", on_delete=models.PROTECT)

    codemeta_snapshot = models.JSONField(
        default=dict,
        help_text=_("JSON metadata conforming to the codemeta schema. Cached as of the last update"),
    )
    main_git_ref_sync_state = models.OneToOneField(
        "library.GitRefSyncState",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="codebase",
    )

    objects = CodebaseQuerySet.as_manager()

    spam_check_fields = [
        "title",
        "summary",
        "description",
        "repository_url",
        "video_source_url",
        "replication_text",
        "references_text",
        "associated_publication_text",
    ]

    search_fields = [
        index.SearchField("title", boost=10.0),
        index.SearchField("description", boost=8.0),
        index.SearchField("get_all_contributors_search_fields", boost=5.0),
        index.SearchField("references_text", boost=2.0),
        index.SearchField("permanent_url"),
        index.SearchField("associated_publication_text", boost=4.0),
        index.RelatedFields(
            "tags",
            [
                index.SearchField("name"),
            ],
        ),
        # filter and sort fields
        index.FilterField("id"),
        index.FilterField("all_release_frameworks"),
        index.FilterField("all_release_programming_languages"),
        index.FilterField("is_marked_spam"),
        index.FilterField("last_modified"),
        index.FilterField("peer_reviewed"),
        index.FilterField("featured"),
        index.FilterField("is_replication"),
        index.FilterField("live"),
        index.FilterField("first_published_at"),
        index.FilterField("last_published_on"),
    ]

    HAS_PUBLISHED_KEY = True

    @property
    def codemeta(self):
        """a freshly generated CodeMeta object representing this codebase"""
        return CodeMetaConverter.convert_codebase(self)

    @cached_property
    def datacite(self):
        return DataCiteSchema.from_codebase(self)

    # FIXME: this is currently unused, should replace the above datacite property
    @property
    def datacite_temp(self):
        return DataCiteConverter.convert_codebase(self, codemeta=self.codemeta_snapshot or None)

    @property
    def code_repository(self):
        git_remote = self.active_git_remote
        if self.pk and git_remote:
            return git_remote.url
        return self.repository_url

    @property
    def is_replication(self):
        return bool(self.replication_text.strip())

    @property
    def concatenated_tags(self):
        return " ".join(self.tags.values_list("name", flat=True))

    @property
    def deletable(self):
        return not self.live

    @staticmethod
    def _release_upload_path(instance, filename):
        return str(pathlib.Path(instance.codebase.upload_path, filename))

    def as_featured_content_dict(self):
        return dict(
            title=self.title,
            summary=self.summarized_description,
            codebase_image=self.get_featured_image(),
            link_codebase=self,
        )

    def get_featured_image(self):
        prefetched_images = getattr(self, "_prefetched_objects_cache", {}).get("featured_images")
        if prefetched_images is not None:
            return prefetched_images[0] if prefetched_images else None
        return self.featured_images.first()

    def get_image_urls(self, spec="max-900x600"):
        urls = []
        for image in self.featured_images.all():
            try:
                rendition = image.get_rendition(Filter(spec=spec))
                urls.append(rendition.url)
            except Exception:
                logger.warn("Unable to find featured image %s for %s", image, self)
                pass  # image does not exist, ignore
        return urls

    def get_featured_rendition_url(self):
        try:
            featured_image = self.get_featured_image()
            if featured_image:
                return featured_image.get_rendition("max-900x600").url
            return None
        except Exception as e:
            logger.error(f"Failed to get featured image for codebase {self.pk}. Error{e}")
            return None

    def subpath(self, *args):
        return pathlib.Path(self.base_library_dir, *args)

    @property
    def upload_path(self):
        return self.relative_media_path("uploads")

    def media_dir(self, *args):
        return pathlib.Path(settings.LIBRARY_ROOT, self.relative_media_path(*args))

    def relative_media_path(self, *args):
        return pathlib.Path(str(self.uuid), "media", *args)

    @property
    def active_git_remote(self):
        return self.git_remotes.filter(is_active=True).first()

    @property
    def summarized_description(self):
        if self.summary:
            return self.summary
        # FIXME: convert to cached/regenerate-able AI summary of model description
        raw_description = self.description.raw
        lines = raw_description.splitlines()
        max_lines = 6
        if len(lines) > max_lines:
            return "{0} \n...".format("\n".join(lines[:max_lines]))
        return raw_description

    @property
    def base_library_dir(self):
        # FIXME: slice up UUID eventually if needed
        return pathlib.Path(settings.LIBRARY_ROOT, str(self.uuid))

    @property
    def base_git_dir(self):
        return pathlib.Path(settings.REPOSITORY_ROOT, str(self.uuid))

    def get_or_create_main_git_ref_sync_state(self, branch_name="main"):
        """return the git ref sync state for this codebase's main branch"""
        return GitRefSyncState.for_codebase(self, branch_name)

    def create_remote(self, owner, repo_name, **kwargs):
        """create a new remote for this codebase, or get an existing one if there is a
        matching remote that was previously deactivated"""
        existing_remote = CodebaseGitRemote.objects.filter(
            codebase=self,
            owner=owner,
            repo_name=repo_name,
        ).first()
        if existing_remote:
            existing_remote.is_active = True
            existing_remote.save(update_fields=["is_active", "last_modified"])
            return existing_remote
        remote = CodebaseGitRemote.objects.create(
            codebase=self,
            owner=owner,
            repo_name=repo_name,
            **kwargs,
        )
        return remote

    def latest_release_git_ref_sync_state(self):
        """return the latest (by version number) git ref sync state for this codebase"""
        return GitRefSyncState.latest_release_ref_for_codebase(self)

    def releases_without_git_ref_sync_state(self):
        """return internal (non-github imported), public releases that have not yet been added to the git repo"""
        return GitRefSyncState.releases_without_git_ref_sync_state(self)

    @property
    def publication_year(self):
        return self.last_published_on.year if self.last_published_on else date.today().year

    @property
    def all_contributors(self):
        """
        Return all contributors for this Codebase across all releases in an unordered fashion.
        There should not be any duplicates.
        FIXME: do not use for citation generation at the moment as the set of contributors is unordered
        """
        prefetched_releases = getattr(self, "_published_releases_with_contributors", None)
        if prefetched_releases is not None:
            contributors = {}
            for release in prefetched_releases:
                for release_contributor in release.codebase_contributors.all():
                    contributor = release_contributor.contributor
                    contributors[contributor.pk] = contributor
            return list(contributors.values())
        return self._get_unique_contributors(ReleaseContributor.objects)

    @property
    def all_author_contributors(self):
        return self._get_unique_contributors(ReleaseContributor.objects.authors())

    @property
    def all_nonauthor_contributors(self):
        return self._get_unique_contributors(ReleaseContributor.objects.nonauthors())

    @property
    def all_citable_contributors(self):
        """
        Returns all citable Contributors for this codebase, across all releases.
        FIXME: currently unordered, but could impose total ordering by earliest release and then individual Release ordering
        or some other heuristic
        """
        return self._get_unique_contributors(ReleaseContributor.objects.citable())

    @property
    def citable_names(self):
        return [c.get_full_name() for c in self.all_citable_contributors if c.has_name]

    def _get_unique_contributors(self, release_contributors):
        """
        Returns a unique, unordered set of Contributor objects given an initial filtered set of ReleaseContributors for this Codebase.
        """
        if not self.pk:
            return Contributor.objects.none()
        return Contributor.objects.select_related("user__member_profile").filter(
            id__in=release_contributors.for_codebase(self).values("contributor_id")
        )

    def get_all_contributors_search_fields(self):
        return " ".join([c.get_aggregated_search_fields() for c in self.all_contributors])

    @property
    def all_release_frameworks(self):
        return list(self.releases.exclude(platform_tags__isnull=True).values_list("platform_tags__name", flat=True))

    @property
    def all_release_programming_languages(self):
        return list(self.releases.values_list("programming_languages__name", flat=True).distinct())

    def download_count(self):
        return CodebaseReleaseDownload.objects.filter(release__codebase__id=self.id).count()

    def ordered_releases_list(self, has_change_perm=False, asc=True, internal_only=False, **kwargs):
        """
        list public releases (or all release if has_change_perm is True) in ascending (default) or descending order.
        If internal_only is True, only return internal (directly uploaded) releases
        """
        if has_change_perm:
            releases = self.releases.filter(**kwargs)
        else:
            releases = self.releases.public(**kwargs)
        if internal_only:
            releases = releases.internal()
        releases_list = list(releases)
        releases_list.sort(key=lambda r: Version(r.version_number), reverse=not asc)
        return releases_list

    def mirrorable_releases(self):
        return self.ordered_releases_list(internal_only=True, download_restriction__isnull=True)

    @classmethod
    def get_list_url(cls):
        return reverse("library:codebase-list")

    @staticmethod
    def format_doi_url(doi):
        if not doi:
            return ""
        normalized_doi = doi.strip()
        doi_prefix = f"{settings.DATACITE_PREFIX}/"
        if not normalized_doi.startswith(doi_prefix):
            logger.warning("invalid doi %s", normalized_doi)
            return ""
        suffix = normalized_doi[len(doi_prefix) :]
        if not DOI_SUFFIX_PATTERN.fullmatch(suffix):
            return ""
        return f"https://doi.org/{normalized_doi}"

    @cached_property
    def permanent_url(self):
        """Returns a persistent, absolute URL to this codebase"""
        if self.doi:
            return Codebase.format_doi_url(self.doi)
        return self.comses_permanent_url

    @property
    def comses_permanent_url(self):
        return f"{settings.BASE_URL}{self.get_absolute_url()}"

    def get_absolute_url(self):
        return reverse("library:codebase-detail", kwargs={"identifier": self.identifier})

    def get_draft_url(self):
        return reverse("library:codebaserelease-draft", kwargs={"identifier": self.identifier})

    def media_url(self, name):
        return f"{self.get_absolute_url()}/media/{name}"

    def latest_accessible_release(self, user):
        return CodebaseRelease.objects.accessible(user).filter(codebase=self).order_by("-last_modified").first()

    def get_all_next_possible_version_numbers(self, minor_only=False):
        if self.releases.exists():
            possible_version_numbers = set()
            all_releases = self.releases.all()
            for release in all_releases:
                possible_version_numbers.update(release.possible_next_versions(minor_only))
            for release in all_releases:
                possible_version_numbers.discard(release.version_info)
            return possible_version_numbers
        else:
            return {
                SemanticVersion.DEFAULT,
            }

    def next_version_number(self, minor_only=True):
        possible_version_numbers = self.get_all_next_possible_version_numbers(minor_only=minor_only)
        next_version_number = max(possible_version_numbers)
        return str(next_version_number)

    def import_media(self, fileobj, user=None, title=None, images_only=True):
        if user is None:
            user = self.submitter

        name = os.path.basename(fileobj.name)

        if title is None:
            title = name or self.title

        path = self.media_dir(name)
        os.makedirs(str(path.parent), exist_ok=True)
        with path.open("wb") as f:
            f.write(fileobj.read())

        is_image = fs.is_image(str(path))
        if not is_image and images_only:
            logger.info("removing non image file: %s", path)
            path.unlink()
            raise UnsupportedMediaType(
                fs.mimetypes.guess_type(name)[0],
                detail=f"{name} has the wrong file type. You can only upload {settings.ACCEPTED_IMAGE_TYPES} files",
            )
        image_metadata = {
            "name": name,
            "path": str(self.media_dir()),
            "mimetype": fs.mimetypes.guess_type(str(path)),
            "url": self.media_url(name),
            "featured": is_image,
        }

        logger.info("featured image: %s", image_metadata)
        if image_metadata["featured"]:
            filename = image_metadata["name"]
            path = pathlib.Path(image_metadata["path"], filename)
            image = CodebaseImage(
                codebase=self,
                title=title,
                file=ImageFile(path.open("rb")),
                uploaded_by_user=user,
            )
            image.save()
            self.featured_images.add(image)
            logger.info("added featured image")
            return image
        else:
            self.media.append(image_metadata)
            return image_metadata

    @transaction.atomic
    def get_or_create_draft(self, initial_version: str | None = None, submitter=None):
        existing_draft = self.releases.filter(status=CodebaseRelease.Status.DRAFT).first()
        if existing_draft:
            return existing_draft

        overrides = {}
        if submitter is not None:
            overrides["submitter"] = submitter
        # allow for overriding the version number of the initial draft
        # this is currently used to create a less conflict-prone 0.0.1 draft when
        # someone wants to import all their work with the github integration
        if initial_version:
            overrides["version_number"] = initial_version
        draft_release = self.create_release(**overrides)
        # reset fields that should not be copied over to a new draft
        # NOTE: input_data_url and output_data_url intentionally carry forward
        # (see docs/source/metadata_schema.md, "Draft inheritance")
        draft_release.doi = None
        draft_release.release_notes = ""
        draft_release.save()
        return draft_release

    @transaction.atomic
    def create_review_draft_from_release(self, source_release):
        """create a new "under review" release from an existing release

        (should only be called from a publishable, non-external release)
        """

        source_id = source_release.id
        review_draft = self.create_release(status=CodebaseRelease.Status.UNDER_REVIEW, source_release=source_release)
        fs_api = review_draft.get_fs_api()
        fs_api.copy_originals(CodebaseRelease.objects.get(id=source_id))
        return review_draft

    def create_release_from_source(self, source_release, release_metadata):
        # cache these before removing source release id to copy it over
        release_contributors = source_release.release_contributors
        release_languages = source_release.release_languages
        platform_tags = source_release.platform_tags.all()
        # set source_release.id to None to create a new release
        # see https://docs.djangoproject.com/en/4.2/topics/db/queries/#copying-model-instances
        source_release.id = None
        source_release.imported_release_sync_state = None
        source_release.git_ref_sync_state = None
        source_release._state.adding = True
        # use setattr (not __dict__.update) so FK fields like submitter go through
        # their descriptor and actually update the underlying _id column on save
        for key, value in release_metadata.items():
            setattr(source_release, key, value)
        source_release.save()
        source_release.platform_tags.add(*platform_tags)
        # many to many relationships with intermediary models need to be copied over manually
        release_languages.copy_to(source_release)
        release_contributors.copy_to(source_release)
        return source_release

    @transaction.atomic
    def create_release(self, initialize=True, status=None, source_release=None, **overrides):
        if status is None:
            status = CodebaseRelease.Status.DRAFT
        if source_release is None:
            source_release = self.releases.last()

        existing_draft = self.releases.filter(status=status).first()
        if existing_draft:
            logger.warning(
                "Attempting to create a new %s release when one already exists: %s",
                status,
                existing_draft.identifier,
            )
        release_metadata = dict(
            submitter=self.submitter,
            version_number=self.next_version_number(),
            identifier=None,
            status=status,
            share_uuid=uuid.uuid4(),
            first_published_at=None,
            last_published_on=None,
            doi=None,
            peer_reviewed=False,
        )
        # applied regardless of branch so a submitter override isn't lost for non-initial releases
        release_metadata.update(overrides)

        if source_release is None:  # this is the first release of the codebase
            release_metadata["codebase"] = self
            release = CodebaseRelease.objects.create(**release_metadata)
            # add submitter as a release contributor automatically
            contributor, created = Contributor.from_user(release.submitter)
            release.add_contributor(contributor)
        else:
            # copy source release metadata (previous or specified source)
            release = self.create_release_from_source(source_release, release_metadata)

        if initialize:
            release.get_fs_api()  # implicitly initializes the release filesystem

        if release.is_published:
            self.latest_version = release
            self.save()
        return release

    @transaction.atomic
    def save(self, rebuild_metadata=True, rebuild_release_metadata=True, **kwargs):
        """save the codebase and optionally rebuild metadata by updating codemeta_snapshot.
        If rebuild_release_metadata is True, refresh internal releases and published imported releases.
        """
        if rebuild_metadata and self.pk:
            logger.debug("Building codemeta for codebase: %s", self)
            self.codemeta_snapshot = CodeMetaConverter.validated_snapshot(self)
        super().save(**kwargs)
        # saving releases will trigger metadata rebuilding and updating
        # the fs and git mirror if one exists
        if rebuild_metadata and rebuild_release_metadata:
            for release in self.releases.internal() | self.releases.public():
                release.save(update_fields=["codemeta_snapshot", "last_modified"])

    @classmethod
    def get_indexed_objects(cls):
        return cls.objects.public()

    def __str__(self):
        return f"[codebase] {self.title} {self.date_created} (identifier:{self.identifier}, live:{self.live})"


class CodebaseImageQuerySet(ImageQuerySet):
    def accessible(self, user):
        return self.filter(uploaded_by_user=user)


class CodebaseImage(AbstractImage):
    codebase = models.ForeignKey(Codebase, related_name="featured_images", on_delete=models.CASCADE)
    file = models.ImageField(
        verbose_name=_("file"),
        upload_to=get_upload_to,
        width_field="width",
        height_field="height",
        storage=FileSystemStorage(location=settings.LIBRARY_ROOT),
    )

    admin_form_fields = Image.admin_form_fields + ("codebase", "file")

    objects = CodebaseImageQuerySet.as_manager()

    def get_upload_to(self, filename):
        # adapted from wagtailimages/models
        folder_name = str(self.codebase.relative_media_path())
        # use string_to_ascii on filename to sidestep issues with filesystem encoding
        ascii_filename = string_to_ascii(self.file.field.storage.get_valid_name(filename))
        # Truncate filename so it fits in the 100 character limit
        # https://code.djangoproject.com/ticket/9893
        full_path = os.path.join(folder_name, ascii_filename)
        if len(full_path) >= 95:
            chars_to_trim = len(full_path) - 94
            prefix, extension = os.path.splitext(ascii_filename)
            ascii_filename = prefix[:-chars_to_trim] + extension
            full_path = os.path.join(folder_name, ascii_filename)

        logger.debug("codebase image full path: %s", full_path)
        return full_path


class CodebaseRendition(AbstractRendition):
    image = models.ForeignKey(CodebaseImage, related_name="renditions", on_delete=models.CASCADE)

    class Meta:
        unique_together = (("image", "filter_spec", "focal_point_key"),)


""" FIXME: disabled until citation migrates to django 2.0
class CodebasePublication(models.Model):
    release = models.ForeignKey('library.CodebaseRelease', on_delete=models.CASCADE)
    publication = models.ForeignKey('citation.Publication', on_delete=models.CASCADE)
    is_primary = models.BooleanField(default=False)
    index = models.PositiveIntegerField(default=1)
"""


class CodebaseReleaseQuerySet(models.QuerySet):
    def with_release_contributors(self, release_contributor_qs=None, user=None):
        if release_contributor_qs is None:
            release_contributor_qs = ReleaseContributor.objects.only("id", "contributor_id", "release_id")
        release_contributor_qs = release_contributor_qs.select_related("contributor__user__member_profile")
        return self.prefetch_related(Prefetch("codebase_contributors", release_contributor_qs))

    def with_platforms(self):
        return self.prefetch_related("tagged_release_platforms__tag")

    def with_programming_languages(self):
        return self.prefetch_related("programming_languages")

    def with_codebase(self):
        return self.prefetch_related(models.Prefetch("codebase", Codebase.objects.with_tags().with_featured_images()))

    def with_submitter(self):
        return self.prefetch_related("submitter")

    def internal(self, **kwargs):
        """returns only releases that are locally uploaded and not archived from an external service"""
        return self.filter(imported_release_sync_state__isnull=True, **kwargs)

    def imported(self, **kwargs):
        """returns only releases that are imported from an external service such as GitHub"""
        return self.filter(imported_release_sync_state__isnull=False, **kwargs)

    def public(self, **kwargs):
        return self.filter(status=CodebaseRelease.Status.PUBLISHED, **kwargs)

    def downloadable(self, **kwargs):
        return self.public(download_restriction__isnull=True, **kwargs)

    def matching_reference(self, term):
        term = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", term.strip(), flags=re.IGNORECASE)
        if not term:
            return self.none()
        return self.filter(
            Q(doi__icontains=term)
            | Q(identifier__icontains=term)
            | Q(codebase__doi__icontains=term)
            | Q(codebase__identifier__icontains=term)
            | Q(codebase__title__icontains=term)
        )

    def accessible(self, user):
        return get_viewable_objects_for_user(user, queryset=self)

    def reviewed(self, **kwargs):
        return self.filter(peer_reviewed=True, **kwargs)

    def unreviewed(self, **kwargs):
        return self.exclude(peer_reviewed=True).filter(**kwargs)

    def with_doi(self, **kwargs):
        return self.exclude(Q(doi__isnull=True) | Q(doi="")).filter(**kwargs)

    def without_doi(self, **kwargs):
        return self.filter(Q(doi__isnull=True) | Q(doi=""), **kwargs)

    def latest_for_feed(self, number=10, include_all=False):
        qs = (
            self.public()
            .select_related("codebase", "submitter__member_profile")
            .annotate(description=models.F("codebase__description"))
            .order_by("-date_created")
        )
        if include_all:
            return qs
        return qs[:number]

    def with_cc_license(self, **kwargs):
        return self.filter(license__in=License.objects.creative_commons(), **kwargs)

    def most_recently_reviewed(self, number=10, published_only=True):
        qs = (
            self.reviewed()
            .select_related("codebase", "submitter__member_profile", "review")
            .filter(review__event_set__action="RELEASE_CERTIFIED")
        )
        if published_only:
            qs = qs.public()

        # order by the certification event date
        return qs.order_by("-review__event_set__date_created").distinct()[:number]


@add_to_comses_permission_whitelist
class CodebaseRelease(index.Indexed, ClusterableModel):
    """
    A snapshot of a codebase at a particular moment in time, versioned and addressable in a git repo behind-the-scenes
    and a bagit repository.

    Currently using simple FS organization in lieu of HashFS or other content addressable filesystem.

    * release tarballs or zipfiles located at /library/<codebase_identifier>/releases/<version_number>/<id>.(tar.gz|zip)
    * release bagits at /library/<codebase_identifier>/releases/<release_identifier>/sip
    * git repository in /repository/<codebase_identifier>/

    Note: metadata is mirrored in CodeMeta format in codemeta_snapshot, which is updated on save().
    Using update() on the queryset performs a direct SQL update and will result in codemeta_snapshot
    and other derived fields or actions not being updated.
    """

    class Status(models.TextChoices):
        """
        Represents the various states a release can be in.
        """

        # editable and not live
        DRAFT = "draft", _("Draft")
        # equivalent to draft but indicates that a release is under review and should not
        # block the normal flow of creating/publishing new releases
        UNDER_REVIEW = "under_review", _("Under review")
        # status given after completing the review process, not editable and not live
        REVIEW_COMPLETE = "review_complete", _("Review complete")
        # not editable and live
        PUBLISHED = "published", _("Published")
        # indicates a release that was once published but has been unpublished
        UNPUBLISHED = "unpublished", _("Unpublished")

    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)

    status = models.CharField(
        choices=Status.choices,
        default=Status.DRAFT,
        help_text=_("The current status of this codebase release."),
        max_length=32,
    )

    imported_release_sync_state = models.OneToOneField(
        ImportedReleaseSyncState,
        null=True,
        on_delete=models.SET_NULL,
    )
    git_ref_sync_state = models.OneToOneField(
        "library.GitRefSyncState",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="release",
    )

    first_published_at = models.DateTimeField(null=True, blank=True)
    last_published_on = models.DateTimeField(null=True, blank=True)

    peer_reviewed = models.BooleanField(default=False)
    flagged = models.BooleanField(default=False)
    share_uuid = models.UUIDField(default=None, blank=True, null=True, unique=True)
    identifier = models.CharField(max_length=128, unique=True, null=True)
    doi = models.CharField(max_length=128, unique=True, null=True)
    license = models.ForeignKey(License, null=True, on_delete=models.SET_NULL)
    release_notes = MarkdownField(
        blank=True,
        max_length=2048,
        help_text=_("Markdown formattable text, e.g., run conditions"),
    )
    summary = models.CharField(max_length=1000, blank=True)
    documentation = models.FileField(null=True, help_text=_("Fulltext documentation file (PDF/PDFA)"))
    embargo_end_date = models.DateTimeField(null=True, blank=True)
    output_data_url = models.URLField(blank=True, help_text=_("Permanent URL to output data from this model."))
    input_data_url = models.URLField(blank=True, help_text=_("Permanent URL to input data for this model."))
    version_number = models.CharField(max_length=32, help_text=_("semver string, e.g., 1.0.5, see semver.org"))

    os = models.CharField(max_length=32, choices=OS.choices, blank=True)
    dependencies = models.JSONField(
        default=list,
        help_text=_("JSON list of software dependencies (identifier, name, version, packageSystem, OS, URL)"),
    )
    """
    platform and programming language tags are also dependencies that can reference additional metadata in the
    dependencies JSONField
    """
    platform_tags = ClusterTaggableManager(
        through=CodebaseReleasePlatformTag, related_name="platform_codebase_releases"
    )
    platforms = models.ManyToManyField(Platform)
    programming_language_tags = ClusterTaggableManager(
        through=ProgrammingLanguageTag, related_name="pl_codebase_releases"
    )
    codebase = models.ForeignKey(Codebase, related_name="releases", on_delete=models.PROTECT)
    submitter = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="releases", on_delete=models.PROTECT)
    contributors = models.ManyToManyField(Contributor, through="ReleaseContributor")
    programming_languages = models.ManyToManyField(ProgrammingLanguage, through="ReleaseLanguage")
    submitted_package = models.FileField(
        upload_to=Codebase._release_upload_path,
        max_length=1000,
        null=True,
        storage=FileSystemStorage(location=settings.LIBRARY_ROOT),
    )
    codemeta_snapshot = models.JSONField(
        default=dict,
        help_text=_("JSON metadata conforming to the codemeta schema. Cached as of the last update"),
    )
    # M2M relationships for publications, disabled until citation migrates to django 2.0
    # https://github.com/comses/citation/issues/20
    """
    publications = models.ManyToManyField(
        'citation.Publication',
        through=CodebasePublication,

        related_name='releases',
        help_text=_('Publications on this work'))
    references = models.ManyToManyField('citation.Publication',
                                        related_name='codebase_references',
                                        help_text=_('Related publications'))
    """

    objects = CodebaseReleaseQuerySet.as_manager()

    search_fields = [
        index.SearchField("release_notes"),
        index.SearchField("summary"),
        index.SearchField("permanent_url"),
        index.SearchField("identifier"),
        index.FilterField("os"),
        index.FilterField("first_published_at"),
        index.FilterField("last_published_on"),
        index.FilterField("last_modified"),
        index.FilterField("peer_reviewed"),
        index.FilterField("flagged"),
        index.RelatedFields(
            "platform_tags",
            [
                index.SearchField("name"),
            ],
        ),
        index.RelatedFields(
            "programming_languages",
            [
                index.SearchField("name"),
            ],
        ),
        index.RelatedFields(
            "contributors",
            [
                index.SearchField("get_aggregated_search_fields"),
            ],
        ),
    ]

    HAS_PUBLISHED_KEY = True

    def regenerate_share_uuid(self):
        self.share_uuid = uuid.uuid4()
        self.save()

    def get_edit_url(self):
        return reverse(
            "library:codebaserelease-edit",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    def get_publish_url(self):
        return f"{self.get_edit_url()}?publish"

    def get_upload_image_url(self):
        return f"{self.get_edit_url()}?upload-image"

    def get_list_url(self):
        return reverse(
            "library:codebaserelease-list",
            kwargs={"identifier": self.codebase.identifier},
        )

    def get_absolute_url(self):
        return reverse(
            "library:codebaserelease-detail",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    def get_request_peer_review_url(self):
        return reverse(
            "library:codebaserelease-request-peer-review",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    def get_download_url(self):
        return reverse(
            "library:codebaserelease-download",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    def latest_downloadable_successor(self):
        eligible = CodebaseRelease.objects.downloadable(codebase_id=self.codebase_id)
        versions = eligible.order_by().values_list("pk", "version_number")
        latest = max(versions, key=lambda row: Version(row[1]), default=None)
        if latest is None:
            return None
        release_id, version_number = latest
        if Version(version_number) <= Version(self.version_number):
            return None
        return eligible.select_related("codebase").filter(pk=release_id).first()

    def get_notify_reviewers_of_changes_url(self):
        return reverse(
            "library:codebaserelease-notify-reviewers-of-changes",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    def get_or_create_git_ref_sync_state(self):
        """Return the git ref sync state for this release (creating if needed)."""
        return GitRefSyncState.for_release(self)

    def get_review(self):
        review = getattr(self, "review", None)
        return review if review and not review.closed else None

    def get_review_status_display(self):
        review = self.get_review()
        if review:
            return review.get_simplified_status_display()
        return "Review closed" if self.is_review_closed else "Unreviewed"

    def get_review_download_url(self):
        if not self.share_uuid:
            self.regenerate_share_uuid()
        return reverse(
            "library:codebaserelease-share-download",
            kwargs={"share_uuid": self.share_uuid},
        )

    def validate_publishable(self):
        self.validate_metadata()
        self.validate_uploaded_files()
        if self.is_under_review:
            # if under review, raise validation error if review is not complete
            review = self.get_review()
            if review and not review.is_complete:
                raise ValidationError(_("Releases under review cannot be published until the review is complete."))

    def validate_metadata(self):
        """
        Validates that this CodebaseRelease has enough metadata to be publish()-able

        Does not validate files

        metadata: has license, author contributor, programming languages, software framework, operating system
        :return: True if this codebase release satisfies publishing metadata requirements,
        raises a ValidationError with appropriate error messages if any metadata is missing
        """
        errors = []

        # naive check for metadata being present (i.e., None or false-y values)
        if not self.license:
            errors.append(ValidationError(_("Please specify a software license.")))
        if not self.release_languages.exists():
            errors.append(
                ValidationError(_("Please list at least one programming language used to implement this model."))
            )
        if not self.os:
            errors.append(ValidationError(_("Please specify compatible operating systems for this model.")))
        if not self.contributors.exists():
            errors.append(ValidationError(_("Please add at least one contributor.")))
        if errors:
            raise ValidationError(errors)
        return True

    def validate_uploaded_files(self):
        """Validates that this CodebaseRelease has the required files to be publish()-able
        - at least one code file
        - at least one documentation file
        """
        fs_api = self.get_fs_api()
        missing_categories = []
        if not fs_api.check_category_file_exists(FileCategories.code):
            missing_categories.append(FileCategories.code.name)
        if not fs_api.check_category_file_exists(FileCategories.docs):
            missing_categories.append(FileCategories.docs.name)
        if missing_categories:
            missing_str = " and ".join(missing_categories)
            raise ValidationError(f"Must have at least one {missing_str} file.")
        return True

    @property
    def version_info(self):
        if self.version_number:
            try:
                return semver.parse_version_info(self.version_number)
            except ValueError:
                logger.exception("invalid version number: %s", self.version_number)
        return None

    @property
    def share_url(self):
        if not self.share_uuid:
            self.regenerate_share_uuid()
        return reverse(
            "library:codebaserelease-share-detail",
            kwargs={"share_uuid": self.share_uuid},
        )

    @property
    def regenerate_share_url(self):
        return reverse(
            "library:codebaserelease-regenerate-share-uuid",
            kwargs={
                "identifier": self.codebase.identifier,
                "version_number": self.version_number,
            },
        )

    @property
    def is_download_restricted(self):
        return hasattr(self, "download_restriction")

    @property
    def is_peer_review_requestable(self):
        """
        Returns true if this release is
        1. ready to be published
        2. has not already been peer reviewed
        3. a related PeerReview does not exist
        4. is not an imported, published release
        5. is not download-restricted
        """
        return (
            self.is_publishable
            and not self.peer_reviewed
            and self.get_review() is None
            and not (self.is_imported and self.is_published)
            and not self.is_download_restricted
        )

    @property
    def is_publishable(self):
        """
        Returns true if this release is ready to be published
        """
        try:
            self.validate_publishable()
            return True
        except ValidationError:
            return False

    @property
    def is_latest_version(self):
        if self.codebase.latest_version:
            return self.version_number == self.codebase.latest_version.version_number
        logger.warning("Codebase %s has no latest version", self.codebase)
        return True

    @property
    def comses_permanent_url(self):
        """returns a comses.net based permanent URL to this codebase release"""
        return f"{settings.BASE_URL}{self.get_absolute_url()}"

    @property
    def permanent_url(self):
        if self.doi:
            return Codebase.format_doi_url(self.doi)
        return self.comses_permanent_url

    @property
    def release_contributors(self):
        return ReleaseContributor.objects.for_release(self)

    @property
    def release_languages(self):
        return ReleaseLanguage.objects.for_release(self)

    @property
    def author_release_contributors(self):
        return ReleaseContributor.objects.authors().for_release(self)

    @property
    def coauthor_release_contributors(self):
        return self.author_release_contributors.exclude(contributor__user=self.submitter)

    @property
    def nonauthor_release_contributors(self):
        return ReleaseContributor.objects.nonauthors().for_release(self)

    @property
    def citable_release_contributors(self):
        return ReleaseContributor.objects.citable().for_release(self)

    @cached_property
    def citation_authors(self):
        authors = self.submitter.member_profile.name
        citable_contributors = self.citable_release_contributors
        if citable_contributors:
            authors = ", ".join([rc.get_full_name() for rc in citable_contributors if rc.has_name])
        else:
            logger.warning(
                "No authors found for release when building citation text, using default submitter name: %s",
                authors,
            )
        return authors

    @cached_property
    def citation_text(self):
        if not self.live:
            return "This model must be published in order to be citable."
        return '{authors} ({publish_date}). "{title}" (Version {version}). _{cml}_. Retrieved from: {purl}'.format(
            authors=self.citation_authors,
            publish_date=self.last_published_on.strftime("%Y, %B %d"),
            title=self.codebase.title,
            version=self.version_number,
            cml="CoMSES Computational Model Library",
            purl=self.permanent_url,
        )

    def download_count(self):
        return self.downloads.count()

    def get_previous_release(self):
        return (
            CodebaseRelease.objects.filter(codebase=self.codebase, version_number__lt=self.version_number)
            .order_by("-version_number")
            .first()
        )

    def get_next_release(self):
        return (
            CodebaseRelease.objects.filter(codebase=self.codebase, version_number__gt=self.version_number)
            .order_by("-version_number")
            .last()
        )

    @property
    def title(self):
        return f"{self.codebase.title} v{self.version_number}"

    @property
    def archive_filename(self):
        return f"{slugify(self.codebase.title)}_v{self.version_number}.zip"

    @property
    def contributor_names(self):
        """Returns the names for all contributors for just this CodebaseRelease"""
        return [rc.contributor.get_full_name() for rc in self.release_contributors if rc.contributor.has_name]

    @property
    def index_ordered_release_contributors(self):
        return self.codebase_contributors.select_related("contributor").order_by("index")

    @cached_property
    def bagit_info(self):
        return {
            "Contact-Name": self.submitter.get_full_name(),
            "Contact-Email": self.submitter.email,
            "Author": self.contributor_names,
            "Version-Number": self.version_number,
            "Codebase-DOI": str(self.codebase.doi),
            "DOI": str(self.doi),
            # FIXME: check codemeta for additional metadata
        }

    @cached_property
    def common_metadata(self):
        """
        FIXME: remove when we fully migrate to codemeticulous
        """
        return CommonMetadata(self)

    @cached_property
    def datacite(self):
        if not self.live:
            logger.warning("Attempting to generate datacite for an unpublished release: %s", self)
        return DataCiteSchema.from_release(self)

    # FIXME: this is currently unused, should replace the above datacite property
    @property
    def datacite_temp(self):
        if not self.live:
            logger.warning("Attempting to generate datacite for an unpublished release: %s", self)
        return DataCiteConverter.convert_release(self, codemeta=self.codemeta_snapshot or None)

    @property
    def codemeta(self):
        """a freshly generated CodeMeta object representing this release"""
        return CodeMetaConverter.convert_release(self)

    @property
    def cff(self):
        """an object representing this release in the Citation File Format"""
        return CitationFileFormatConverter.convert_release(self, codemeta=self.codemeta_snapshot or None)

    @property
    def codemeta_json_str(self):
        """json-formatted string of the codemeta metadata"""
        return json.dumps(self.codemeta_snapshot, indent=2)

    @property
    def cff_yaml_str(self):
        """yaml-formatted string of the cff metadata"""
        return yaml.dump(self.cff.dict(serialize=True), default_flow_style=False)

    @cached_property
    def license_text(self) -> str:
        """return the license text with the copyright notice filled in"""
        return self.license.get_formatted_text(self.citation_authors) if self.license else ""

    @property
    def is_draft(self):
        return self.status == self.Status.DRAFT

    @property
    def is_published(self):
        return self.status == self.Status.PUBLISHED

    @property
    def is_under_review(self):
        return self.status == self.Status.UNDER_REVIEW

    @property
    def is_review_complete(self):
        return self.status == self.Status.REVIEW_COMPLETE

    @property
    def is_review_closed(self):
        """Still marked under review, but its review was closed, so nothing is reviewing it"""
        return self.is_under_review and self.get_review() is None

    @property
    def live(self):
        return self.is_published

    @property
    def can_edit_originals(self):
        """return true if the original (unpublished) files are editable"""
        return not self.live and not self.is_review_complete

    def get_status_display(self):
        if self.is_review_closed:
            return _("Review closed")
        return self.Status(self.status).label

    def get_status_color(self):
        if self.is_review_closed:
            return "gray"
        COLOR_MAP = {
            self.Status.DRAFT: "warning",
            self.Status.UNPUBLISHED: "gray",
            self.Status.UNDER_REVIEW: "danger",
            self.Status.PUBLISHED: "success",
            self.Status.REVIEW_COMPLETE: "primary",
        }
        return COLOR_MAP.get(self.status)

    @property
    def is_imported(self):
        return self.imported_release_sync_state is not None

    def create_or_update_codemeta(self, force=True):
        return self.get_fs_api().create_or_update_codemeta(force=force)

    def get_fs_api(
        self, mimetype_mismatch_message_level=MessageLevels.error, *, initialize=True
    ) -> CodebaseReleaseFsApi | ImportedCodebaseReleaseFsApi:
        """Factory method to return the appropriate filesystem API for this release."""
        if self.is_imported:
            factory = ImportedCodebaseReleaseFsApi.initialize if initialize else ImportedCodebaseReleaseFsApi
            return factory(self)
        factory = CodebaseReleaseFsApi.initialize if initialize else CodebaseReleaseFsApi
        return factory(self, mimetype_mismatch_message_level=mimetype_mismatch_message_level)

    def add_contributor(
        self,
        contributor: Contributor,
        role=Role.AUTHOR,
        index=None,
        include_in_citation=True,
    ):
        # Check if a ReleaseContributor with the same contributor already exists
        logger.debug("Adding contributor with role: %s, %s", contributor, role)
        existing_release_contributor = self.codebase_contributors.filter(contributor=contributor).first()

        if existing_release_contributor is None:
            if index is None:
                index = self.codebase_contributors.all().count()
            # Create a new ReleaseContributor instance if the contributor is not already associated
            new_release_contributor = self.codebase_contributors.create(
                contributor=contributor,
                roles=[role],
                index=index,
                include_in_citation=include_in_citation,
            )
            return new_release_contributor
        else:
            if role not in existing_release_contributor.roles:
                # Update the roles of the existing ReleaseContributor instance
                existing_release_contributor.roles.append(role)
                existing_release_contributor.save()

            return existing_release_contributor

    def publish(self, *, version_number=None):
        with publication_transaction() as publish:
            publish(self, version_number=version_number)

    def _publish(self, files, *, version_number):
        codebase = self.codebase
        codebase.refresh_from_db(from_queryset=Codebase.objects.select_for_update())
        expected_status = self.status
        self.refresh_from_db(from_queryset=CodebaseRelease.objects.select_for_update().filter(codebase=codebase))
        self.codebase = codebase
        if expected_status != self.status:
            raise ValidationError(
                {"non_field_errors": [_("The release status changed. Reload the release and try again.")]}
            )
        from .tasks import sync_release_submitter_to_discourse, update_fs_release_metadata

        if self.live and version_number in (None, self.version_number):
            api = self.get_fs_api(initialize=False)
            if api.recover_published_archive(files):
                transaction.on_commit(lambda release_id=self.pk: update_fs_release_metadata(release_id), robust=True)
            return

        candidate = self._publication_preflight(version_number)
        candidate.save(rebuild_metadata=False)
        codebase.latest_version = candidate
        codebase.live = True
        codebase.last_published_on = candidate.last_published_on
        if codebase.first_published_at is None:
            codebase.first_published_at = candidate.first_published_at
        codebase.save(rebuild_release_metadata=False)

        if candidate.get_fs_api().build_archive_from_submission(files):
            transaction.on_commit(lambda release_id=self.id: update_fs_release_metadata(release_id), robust=True)
        self.refresh_from_db()

        sync_release_submitter_to_discourse(self.id)
        if self.peer_reviewed:
            # if this release is peer reviewed schedule a DOI minting
            from .tasks import schedule_mint_public_doi

            schedule_mint_public_doi(self.id, dry_run=settings.DEPLOY_ENVIRONMENT.is_development)
        if GitRefSyncState.objects.filter(release__codebase=self.codebase).exists():
            # if this codebase has a local git repo built by us, append the new release to it
            from .tasks import append_releases_to_local_git_repo

            transaction.on_commit(lambda: append_releases_to_local_git_repo(self.codebase.id))

    def _publication_preflight(self, version_number):
        candidate = copy(self)
        candidate.set_version_number(self.version_number if version_number is None else version_number)
        candidate.validate_publishable()
        now = timezone.now()
        candidate.first_published_at = candidate.first_published_at or now
        candidate.last_published_on = now
        candidate.last_modified = now
        candidate.status = self.Status.PUBLISHED
        candidate.codemeta_snapshot = CodeMetaConverter.validated_snapshot(candidate)
        return candidate

    @transaction.atomic
    def unpublish(self):
        """Withdraw a release from the Django shell."""
        codebase = Codebase.objects.select_for_update().get(pk=self.codebase_id)
        # DOI registration takes the same release lock before creating a claim.
        self.refresh_from_db(from_queryset=CodebaseRelease.objects.select_for_update())
        if self.datacite_logs.filter(
            action=DataCiteAction.CREATE_RELEASE_DOI, http_status=HTTPStatus.PROCESSING
        ).exists():
            raise ValidationError(_("Resolve pending DOI registration before unpublishing this release."))

        self.codebase = codebase
        if self.status != self.Status.UNPUBLISHED:
            self.status = self.Status.UNPUBLISHED
            self.last_published_on = None
            self.save(update_fields=["status", "last_published_on", "codemeta_snapshot", "last_modified"])
        elif codebase.latest_version_id != self.pk:
            return

        latest_release = (
            codebase.releases.public()
            .order_by(models.F("last_published_on").desc(nulls_last=True), "-pk")
            .first()
        )
        codebase.latest_version = latest_release
        fields = ["latest_version", "codemeta_snapshot", "last_modified"]
        if latest_release is None:
            codebase.live = False
            codebase.last_published_on = None
            codebase.first_published_at = None
            fields.extend(["live", "last_published_on", "first_published_at"])
        codebase.save(update_fields=fields, rebuild_release_metadata=False)

    def possible_next_versions(self, minor_only=False):
        return SemanticVersion.possible_next_versions(self.version_number, minor_only)

    def get_allowed_version_numbers(self):
        codebase = Codebase.objects.prefetch_related(
            Prefetch("releases", CodebaseRelease.objects.exclude(id=self.id))
        ).get(id=self.codebase_id)
        return codebase.get_all_next_possible_version_numbers()

    def set_version_number(self, version_number):
        if self.is_published:
            raise ValidationError({"non_field_errors": ["You cannot set the version number on a published release."]})
        if self.doi and self.first_published_at and version_number != self.version_number:
            raise ValidationError({"version_number": ["You cannot change the version number of a release with a DOI."]})
        try:
            parsed = semver.parse(version_number)
            if parsed["prerelease"] or parsed["build"]:
                raise ValueError
        except (TypeError, ValueError):
            raise ValidationError(
                {"version_number": [_("Enter a semantic version in MAJOR.MINOR.PATCH format.")]}
            ) from None
        existing_version_numbers = (
            self.codebase.releases.exclude(id=self.id)
            .order_by("version_number")
            .values_list("version_number", flat=True)
        )
        if version_number in existing_version_numbers:
            raise ValidationError(
                {
                    "version_number": [
                        f"Another release has this version number {version_number}. Please select a different version number."
                    ]
                }
            )
        self.version_number = version_number

    @transaction.atomic
    def save(self, rebuild_metadata=True, defer_fs=True, **kwargs):
        """Save release metadata and refresh generated archive files after commit by default."""
        if not rebuild_metadata:
            return super().save(**kwargs)

        creating = self._state.adding
        if creating:
            # Conversion reads related objects and needs a saved release.
            super().save(**kwargs)
        old_snapshot = self.codemeta_snapshot
        self.codemeta_snapshot = CodeMetaConverter.validated_snapshot(self)

        if creating:
            return super().save(update_fields=["codemeta_snapshot"])
        super().save(**kwargs)
        if old_snapshot != self.codemeta_snapshot:
            if defer_fs:
                from .tasks import update_fs_release_metadata

                logger.info(
                    "Queueing async release metadata rebuild release_id=%s codebase_id=%s version=%s",
                    self.id,
                    self.codebase_id,
                    self.version_number,
                )
                transaction.on_commit(lambda release_id=self.id: update_fs_release_metadata(release_id))
            else:
                self.get_fs_api().rebuild_metadata()

    @classmethod
    def get_indexed_objects(cls):
        return cls.objects.public()

    def __str__(self):
        return f"[codebase_release] {self.codebase} (submitter:{self.submitter}, v:{self.version_number})"

    class Meta:
        unique_together = ("codebase", "version_number")


class ReleaseDownloadRestriction(models.Model):
    release = models.OneToOneField(
        CodebaseRelease,
        related_name="download_restriction",
        on_delete=models.CASCADE,
        limit_choices_to={"status": CodebaseRelease.Status.PUBLISHED},
    )
    reason = models.CharField(
        "public reason",
        max_length=500,
        blank=True,
        help_text="Optional. Shown on the release page in place of the download.",
    )

    def __str__(self):
        return self.release.title


class ReleaseContributorQuerySet(models.QuerySet):
    def for_codebase(self, codebase, ordered=True):
        """all release contributors (with contributors) for any published release
        of a codebase"""
        qs = self.select_related("contributor").filter(
            release__codebase=codebase, release__status=CodebaseRelease.Status.PUBLISHED
        )
        if ordered:
            return qs.order_by("release__date_created", "index")
        return qs

    def for_release(self, release, ordered=True):
        """release contributors (with contributors) for a release"""
        qs = self.select_related("contributor").filter(release=release)
        if ordered:
            return qs.order_by("index")
        return qs

    def authors(self):
        """all release contributors with a role of 'Author' or include_in_citation=True"""
        return self.filter(Q(include_in_citation=True) | Q(roles__contains="{author}"))

    def nonauthors(self):
        """all release contributors without a role of 'Author' or include_in_citation=True"""
        return self.exclude(Q(include_in_citation=True) | Q(roles__contains="{author}"))

    def citable(self):
        """release contributors that should be included in a citation"""
        return self.filter(include_in_citation=True).order_by("index")

    def copy_to(self, release: CodebaseRelease):
        release_contributors = list(self)
        for release_contributor in release_contributors:
            release_contributor.id = None
            release_contributor.release = release
        return self.bulk_create(release_contributors)


class ReleaseContributor(models.Model):
    release = models.ForeignKey(CodebaseRelease, on_delete=models.CASCADE, related_name="codebase_contributors")
    contributor = models.ForeignKey(Contributor, on_delete=models.CASCADE, related_name="codebase_contributors")
    include_in_citation = models.BooleanField(default=True)
    roles = ArrayField(
        models.CharField(
            max_length=100,
            choices=Role.choices,
            default=Role.AUTHOR,
            help_text=_(
                "Roles from https://www.ngdc.noaa.gov/metadata/published/xsd/schema/resources/Codelist/gmxCodelists.xml#CI_RoleCode"
            ),
        ),
        default=list,
    )
    index = models.PositiveSmallIntegerField(help_text=_("Ordering field for codebase contributors"))

    objects = ReleaseContributorQuerySet.as_manager()

    def __getattribute__(self, attribute_name):
        """
        Proxy to the underlying Contributor object for the given properties.
        """
        if attribute_name in [
            "family_name",
            "given_name",
            "has_name",
            "get_full_name",
            "get_profile_url",
            "get_aggregated_search_fields",
            "member_profile_url",
            "name",
            "email",
            "affiliations",
            "json_affiliations",
            "type",
            "user",
        ]:
            return getattr(self.contributor, attribute_name)
        return object.__getattribute__(self, attribute_name)

    def __str__(self):
        return f"[release_contributor] (release:{self.release}, contributor:{self.contributor})"


class ReviewerRecommendation(models.TextChoices):
    ACCEPT = (
        "accept",
        _("This computational model meets CoMSES Net peer review requirements."),
    )
    REVISE = (
        "revise",
        _("This computational model must be revised to meet CoMSES Net peer review requirements."),
    )


class ReviewStatus(models.TextChoices):
    """
    Review status represents the aggregate status of the review.

    Used by the editor, author and reviewer to determine who has to respond and if the review is complete
    """

    # No reviewer has given feedback
    AWAITING_REVIEWER_FEEDBACK = (
        "awaiting_reviewer_feedback",
        _("Awaiting reviewer feedback"),
    )
    # At least one reviewer has provided feedback on a model and an editor has not requested changes
    # to the model
    AWAITING_EDITOR_FEEDBACK = "awaiting_editor_feedback", _("Awaiting editor feedback")
    # An editor has requested changes to a model. The author has either not given changes or
    # given changes that the editor has not approved of yet or has asked further revisions on
    AWAITING_AUTHOR_CHANGES = (
        "awaiting_author_changes",
        _("Awaiting author release changes"),
    )
    # The model review process is complete
    COMPLETE = "complete", _("Review is complete")

    @classmethod
    def as_json(cls):
        return json.dumps([status.name for status in cls])

    @property
    def is_pending(self):
        return self != ReviewStatus.COMPLETE

    @property
    def simple_display_message(self):
        return "Peer review in process" if self.is_pending else "Peer reviewed"


class PeerReviewEvent(models.TextChoices):
    """
    The review event represents events that have occurred on a review.

    Used by the editor to understand the history of changes applied to the models
    """

    INVITATION_SENT = "invitation_sent", _("Reviewer has been invited")
    INVITATION_RESENT = "invitation_resent", _("Reviewer invitation has been resent")
    INVITATION_ACCEPTED = "invitation_accepted", _("Reviewer has accepted invitation")
    INVITATION_DECLINED = "invitation_declined", _("Reviewer has declined invitation")
    REVIEWER_FEEDBACK_SUBMITTED = (
        "reviewer_feedback_submitted",
        _("Reviewer has given feedback"),
    )
    AUTHOR_RESUBMITTED = (
        "author_resubmitted",
        _("Author has resubmitted release for review"),
    )
    REVIEW_STATUS_UPDATED = (
        "review_status_updated",
        _("Editor manually changed review status"),
    )
    REVISIONS_REQUESTED = (
        "revisions_requested",
        _("Editor has requested revisions to this release"),
    )
    RELEASE_CERTIFIED = (
        "release_certified",
        _("Editor has taken reviewer feedback into account and certified this release as peer reviewed"),
    )
    REVIEW_CLOSED = "review_closed", _("Peer review was closed")
    REVIEW_REOPENED = "review_reopened", _("Peer review was reopened")


def _count(queryset, group_by, field="pk"):
    """Count a correlated subquery's rows on their own, so several counts can't multiply through joins"""
    counted = queryset.order_by().values(group_by).annotate(n=Count(field, distinct=True)).values("n")
    return models.functions.Coalesce(models.Subquery(counted, output_field=models.IntegerField()), 0)


class PeerReviewQuerySet(models.QuerySet):
    QUEUES = {
        "attention": Q(closed=False, needs_action=True),
        "in_progress": Q(closed=False, needs_action=False) & ~Q(status=ReviewStatus.COMPLETE),
        "open": Q(closed=False) & ~Q(status=ReviewStatus.COMPLETE),
        "completed": Q(closed=False, status=ReviewStatus.COMPLETE),
        "closed": Q(closed=True),
        "all": Q(),
    }

    def submitted_by(self, user):
        return self.filter(Q(submitter__user=user) | Q(codebase_release__submitter=user))

    # Does not seem to be in use currently, move this to PeerReviewerViewSet when implementing fully
    def find_candidate_reviewers(self, query=None):
        # TODO: return a MemberProfile queryset annotated with number of invitations, accepted invitations, and completed
        # reviews
        # invited_reviewers_qs = PeerReviewInvitation.objects.candidate_reviewers()
        """
        raw_query = ('SELECT mp.id, sum(case when pri.id is not null and pri.accepted is null then 1 else 0 end) as n_unresponded_invitations, '
                     'sum(case when pri.accepted=false then 1 else 0 end) as n_declined_invitations, '
                     'sum(case when pri.accepted=true then 1 else 0 end) as n_accepted_invitations '
                     'FROM library_peerreviewinvitation pri RIGHT JOIN core_memberprofile mp ON pri.candidate_reviewer_id=mp.id '
                     'INNER JOIN auth_user u on mp.user_id=u.id '
                     'WHERE u.is_active=true AND u.id > 2 '
                     'GROUP BY mp.id;')
        """

        queryset = MemberProfile.objects.public()
        if query:
            return get_search_queryset({"query": query}, queryset)
        return queryset

    def with_progress(self):
        """Annotate invitation counts, overdue work, last activity and whether an editor needs to act,
        which for_role(), in_queue() and PeerReviewSummarySerializer rely on"""
        now = timezone.now()
        invitations = PeerReviewInvitation.objects.filter(review=models.OuterRef("pk"))
        current_round = invitations.with_current_round()
        unsubmitted = Q(latest_submitted=False) | Q(latest_submitted__isnull=True)
        feedback_cutoff = now - timedelta(days=settings.PEER_REVIEW_FEEDBACK_DUE_DAYS)
        expiration_cutoff = now - timedelta(days=settings.PEER_REVIEW_INVITATION_EXPIRATION)
        events = PeerReviewEventLog.objects.filter(review=models.OuterRef("pk")).order_by("-date_created")
        revisions_requested = events.filter(action=PeerReviewEvent.REVISIONS_REQUESTED.name)
        queryset = self.annotate(
            accepted_count=_count(invitations.filter(accepted=True), "review"),
            pending_count=_count(
                invitations.filter(accepted__isnull=True, date_sent__gte=expiration_cutoff),
                "review",
            ),
            submitted_count=_count(current_round.filter(accepted=True, latest_submitted=True), "review"),
            overdue_feedback_count=_count(
                current_round.filter(unsubmitted, accepted=True, round_started__lt=feedback_cutoff),
                "review",
            ),
            # older reviews may predate the event log
            revisions_requested_at=models.functions.Coalesce(
                models.Subquery(revisions_requested.values("date_created")[:1]),
                "last_modified",
            ),
            last_activity=models.functions.Coalesce(models.Subquery(events.values("date_created")[:1]), "date_created"),
        ).annotate(
            reviewers_overdue=models.ExpressionWrapper(
                Q(
                    status=ReviewStatus.AWAITING_REVIEWER_FEEDBACK,
                    accepted_count=0,
                    pending_count=0,
                    last_activity__lt=now - timedelta(days=settings.PEER_REVIEW_REVIEWERS_DUE_DAYS),
                ),
                output_field=models.BooleanField(),
            ),
            revisions_overdue=models.ExpressionWrapper(
                Q(
                    status=ReviewStatus.AWAITING_AUTHOR_CHANGES,
                    revisions_requested_at__lt=now - timedelta(days=settings.PEER_REVIEW_REVISIONS_DUE_DAYS),
                ),
                output_field=models.BooleanField(),
            ),
        )
        awaiting_reviewers = Q(status=ReviewStatus.AWAITING_REVIEWER_FEEDBACK)
        no_reviewers = Q(accepted_count=0, pending_count=0)
        nothing_to_do = 3
        return queryset.annotate(
            # what an editor should pick up first: decisions, then finding reviewers, then chasing late feedback
            editor_priority=models.Case(
                models.When(closed=True, then=nothing_to_do),
                models.When(status=ReviewStatus.AWAITING_EDITOR_FEEDBACK, then=0),
                models.When(awaiting_reviewers & no_reviewers, then=1),
                models.When(awaiting_reviewers & Q(overdue_feedback_count__gt=0), then=2),
                default=nothing_to_do,
                output_field=models.IntegerField(),
            )
        ).annotate(
            needs_editor=models.ExpressionWrapper(
                Q(editor_priority__lt=nothing_to_do),
                output_field=models.BooleanField(),
            )
        )

    def search(self, query, fields=None):
        """Match every word of the query across the given fields (or titles, authors, and reviewers by default)."""
        fields = fields or (
            "codebase_release__codebase__title",
            "codebase_release__codebase__identifier",
            "codebase_release__codebase_contributors__contributor__given_name",
            "codebase_release__codebase_contributors__contributor__family_name",
            "codebase_release__codebase_contributors__contributor__email",
            "submitter__user__username",
            "submitter__user__first_name",
            "submitter__user__last_name",
            "submitter__user__email",
            "invitation_set__reviewer__member_profile__user__username",
            "invitation_set__reviewer__member_profile__user__first_name",
            "invitation_set__reviewer__member_profile__user__last_name",
            "invitation_set__reviewer__member_profile__user__email",
        )
        matches = PeerReview.objects.all()
        for word in query.split():
            terms = Q()
            for field in fields:
                terms |= Q(**{f"{field}__icontains": word})
            matches = matches.filter(terms)
        # filtering through a subquery keeps multi-valued joins from duplicating rows or inflating counts
        return self.filter(pk__in=matches.values("pk"))

    def for_role(self, user, role):
        """The reviews a user works on as editor, reviewer or author, annotated with whether they need to act.
        Requires with_progress(); editors must be checked for permission first"""
        if role == "editor":
            return self.annotate(needs_action=models.F("needs_editor"))
        if role == "reviewer":
            invitations = PeerReviewInvitation.objects.filter(review=models.OuterRef("pk"))
            return self.filter(models.Exists(invitations.filter(reviewer__member_profile__user=user))).annotate(
                needs_action=models.Exists(
                    PeerReviewInvitation.objects.needing_action(user).filter(review=models.OuterRef("pk"))
                )
            )
        if role == "author":
            return self.submitted_by(user).annotate(
                needs_action=models.ExpressionWrapper(
                    Q(closed=False, status=ReviewStatus.AWAITING_AUTHOR_CHANGES),
                    output_field=models.BooleanField(),
                )
            )
        raise ValueError(f"Unknown review role: {role}")

    def in_queue(self, queue):
        """Filter by queue; requires for_role()"""
        return self.filter(self.QUEUES[queue])

    def queue_counts(self):
        """How many reviews are in each queue; requires for_role()"""
        return self.order_by().aggregate(
            **{
                queue: models.Count("pk", filter=condition or None, distinct=True)
                for queue, condition in self.QUEUES.items()
            }
        )

    def completed(self, **kwargs):
        return self.filter(status=ReviewStatus.COMPLETE, **kwargs)

    def completed_releases(self, **kwargs):
        return CodebaseRelease.objects.filter(id__in=self.completed(**kwargs).values("codebase_release"))


@register_snippet
class PeerReview(models.Model):
    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    status = models.CharField(
        choices=ReviewStatus.choices,
        default=ReviewStatus.AWAITING_REVIEWER_FEEDBACK,
        help_text=_("The current status of this review."),
        max_length=32,
    )
    closed = models.BooleanField(default=False)
    codebase_release = models.OneToOneField(CodebaseRelease, related_name="review", on_delete=models.PROTECT)
    submitter = models.ForeignKey(MemberProfile, related_name="+", on_delete=models.PROTECT)
    slug = models.UUIDField(default=uuid.uuid4, unique=True, null=True)

    objects = PeerReviewQuerySet.as_manager()

    panels = [
        FieldPanel("status"),
    ]

    @property
    def is_open(self):
        return not self.closed

    @property
    def is_complete(self):
        return self.status == ReviewStatus.COMPLETE

    @property
    def is_awaiting_author_changes(self):
        return self.status == ReviewStatus.AWAITING_AUTHOR_CHANGES

    @property
    def is_awaiting_reviewer_feedback(self):
        return self.status == ReviewStatus.AWAITING_REVIEWER_FEEDBACK

    def get_simplified_status_display(self):
        return ReviewStatus(self.status).simple_display_message

    def get_edit_url(self):
        return reverse("library:profile-edit", kwargs={"user_pk": self.user.id})

    def get_invite(self, member_profile):
        # return self.invitation_set.filter(candidate_reviewer=member_profile).first()
        return self.invitation_set.filter(reviewer__member_profile=member_profile).first()

    @transaction.atomic
    def get_absolute_url(self):
        if not self.slug:
            self.slug = uuid.uuid4()
            self.save()
        return reverse("library:peer-review-detail", kwargs={"slug": self.slug})

    @transaction.atomic
    def set_complete_status(self, editor: MemberProfile):
        self._lock_for_transition()
        if self.is_complete:
            return False
        self.validate_active()
        self.status = ReviewStatus.COMPLETE
        self.save()
        self.log(
            author=editor,
            action=PeerReviewEvent.RELEASE_CERTIFIED,
            message="Model has been certified as peer reviewed",
        )
        # dont un-publish releases with a review started before the new review process
        if self.codebase_release.is_under_review:
            self.codebase_release.status = CodebaseRelease.Status.REVIEW_COMPLETE
        self.codebase_release.peer_reviewed = True
        self.codebase_release.save()
        self.codebase_release.codebase.peer_reviewed = True
        self.codebase_release.codebase.save()
        self.send_model_certified_email()
        return True

    def log(self, message: str, action: PeerReviewEvent, author: MemberProfile):
        return self.event_set.create(message=message, action=action.name, author=author)

    def validate_active(self):
        if self.closed or self.is_complete or self.codebase_release.is_review_complete:
            raise ValidationError("This peer review is closed or complete.")

    @transaction.atomic
    def author_resubmitted_changes(self, changes_made=None):
        self._lock_for_transition()
        self.validate_active()
        if not self.is_awaiting_author_changes:
            raise ValidationError("This review is not awaiting author changes.")
        author = self.submitter
        self.log(
            message="Release has been resubmitted for review" + (f": {changes_made}" if changes_made else ""),
            action=PeerReviewEvent.AUTHOR_RESUBMITTED,
            author=author,
        )
        self.send_author_updated_content_email(changes_made)

    def _lock_for_transition(self):
        """Serialize with review requests and reload state inside a transaction."""
        Codebase.objects.select_for_update().get(pk=self.codebase_release.codebase_id)
        self.refresh_from_db()

    def validate_reopen(self):
        self.validate_closable()
        if not self.closed:
            return
        if self.get_codebase_latest_active_review(self.codebase_release.codebase):
            raise ValidationError("Another active peer review already exists for this codebase.")
        self.codebase_release.validate_publishable()

    @property
    def is_closable(self):
        return not (self.is_complete or self.codebase_release.is_review_complete)

    def validate_closable(self):
        if not self.is_closable:
            raise ValidationError("Completed reviews cannot be closed or reopened.")

    @property
    def is_cancellable(self):
        """Whether the submitter may still withdraw or restart it: nobody has reviewed or decided anything yet"""
        protected_events = (
            PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name,
            PeerReviewEvent.REVISIONS_REQUESTED.name,
            PeerReviewEvent.RELEASE_CERTIFIED.name,
        )
        return not (
            self.is_complete
            or self.is_awaiting_author_changes
            or self.codebase_release.is_review_complete
            or PeerReviewerFeedback.objects.for_review(self).with_review_decisions().exists()
            or self.event_set.filter(action__in=protected_events).exists()
        )

    def validate_cancellable(self):
        if not self.is_cancellable:
            raise ValidationError(
                "This review has submitted feedback or an editorial decision. "
                "Curatorial handling is required to close or reopen it."
            )

    @transaction.atomic
    def close(self, submitter_or_editor: MemberProfile, reason="", as_editor=False):
        self._lock_for_transition()
        if self.closed:
            return False

        if as_editor:
            self.validate_closable()
        else:
            self.validate_cancellable()
        self.closed = True
        self.log(
            message=f"Peer review closed. {reason.strip()}".strip(),
            action=PeerReviewEvent.REVIEW_CLOSED,
            author=submitter_or_editor,
        )
        self.save()
        return True

    @transaction.atomic
    def reopen(self, submitter_or_editor: MemberProfile, as_editor=False):
        self._lock_for_transition()
        self.validate_reopen()
        if not self.closed:
            return False

        if not as_editor:
            self.validate_cancellable()
        if not self.codebase_release.is_published:
            self.codebase_release.status = CodebaseRelease.Status.UNDER_REVIEW
            self.codebase_release.save(update_fields=["status"])
        self.closed = False
        # closing used to delete drafts, which accepted reviewers need to give feedback
        for invitation in self.invitation_set.filter(accepted=True, feedback_set__isnull=True):
            invitation.feedback_set.create()
        self.log(
            message="Peer review reopened; feedback and invitation responses retained.",
            action=PeerReviewEvent.REVIEW_REOPENED,
            author=submitter_or_editor,
        )
        self.save()
        self.send_author_requested_peer_review_email()
        return True

    @transaction.atomic
    def send_author_updated_content_email(self, changes_made=None):
        self._lock_for_transition()
        self.validate_active()
        qs = self.invitation_set.filter(accepted=True)
        # if there are no currently accepted invitations, status should be set to awaiting editor feedback
        has_reviewers = qs.exists()
        for invitation in qs:
            invitation.send_author_resubmitted_email(changes_made)
        self.status = (
            ReviewStatus.AWAITING_REVIEWER_FEEDBACK if has_reviewers else ReviewStatus.AWAITING_EDITOR_FEEDBACK
        )
        self.save(update_fields=["status", "last_modified"])

    def send_author_requested_peer_review_email(self):
        send_markdown_email(
            subject=f"Peer review requested: {self.title}",
            template_name="library/review/email/review_requested.jinja",
            context={"review": self},
            to=[settings.REVIEW_EDITOR_EMAIL],
        )

    def send_model_certified_email(self):
        send_markdown_email(
            subject=f"Peer review completed: {self.title}",
            template_name="library/review/email/model_certified.jinja",
            context={"review": self},
            to=[self.submitter.email],
            cc=[settings.REVIEW_EDITOR_EMAIL],
        )

    @property
    def title(self):
        return self.codebase_release.title

    @property
    def contact_author_name(self):
        return self.codebase_release.submitter.member_profile.name

    @classmethod
    def get_codebase_latest_active_review(cls, codebase):
        """returns the latest review for a codebase that is not complete and not closed"""
        qs = cls.objects.filter(codebase_release__codebase=codebase).exclude(
            Q(status=ReviewStatus.COMPLETE) | Q(closed=True)
        )
        return qs.latest("date_created") if qs.exists() else None

    def __str__(self):
        return f"[peer review] {self.title} (status: {self.status}, created: {self.date_created}, last_modified {self.last_modified})"


class PeerReviewerQuerySet(models.QuerySet):
    def with_activity(self):
        """Annotate how much and how recently each reviewer has reviewed, for choosing whom to invite.

        Totals come from invitations and feedback; dates come from the review event log, since
        feedback rows are also modified by editors.
        """
        now = timezone.now()
        invitations = PeerReviewInvitation.objects.filter(reviewer=models.OuterRef("pk"))
        open_review = Q(review__closed=False) & ~Q(review__status=ReviewStatus.COMPLETE)
        submitted = PeerReviewerFeedback.objects.filter(invitation=models.OuterRef("pk"), reviewer_submitted=True)
        events = PeerReviewEventLog.objects.filter(
            author=models.OuterRef("member_profile"),
            action__in=[
                PeerReviewEvent.INVITATION_ACCEPTED.name,
                PeerReviewEvent.INVITATION_DECLINED.name,
                PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name,
            ],
        )
        recent_submissions = events.filter(
            action=PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED.name,
            date_created__gte=now - timedelta(days=365),
        )
        return self.annotate(
            last_active=models.Subquery(events.order_by("-date_created").values("date_created")[:1]),
            invitations_sent=_count(invitations, "reviewer"),
            invitations_accepted=_count(invitations.filter(accepted=True), "reviewer"),
            current_reviews=_count(invitations.filter(open_review, accepted=True), "reviewer"),
            reviews_completed=_count(invitations.filter(models.Exists(submitted)), "reviewer"),
            reviews_completed_last_year=_count(recent_submissions, "author", field="review"),
        )


@register_snippet
class PeerReviewer(index.Indexed, models.Model):
    date_created = models.DateTimeField(auto_now_add=True)
    member_profile = models.OneToOneField(MemberProfile, related_name="peer_reviewer", on_delete=models.CASCADE)
    is_active = models.BooleanField(default=True)
    programming_languages = ArrayField(
        models.CharField(max_length=100),
        default=list,
        blank=True,
        help_text=_("Programming Languages this reviewer knows, e.g. Python, Java"),
    )
    subject_areas = ArrayField(
        models.CharField(max_length=100),
        default=list,
        blank=True,
        help_text=_("Areas of expertise, e.g. social science, biology"),
    )
    notes = models.TextField(blank=True, help_text=_("Any additional notes about this reviewer"))

    objects = PeerReviewerQuerySet.as_manager()

    search_fields = [
        index.FilterField("is_active"),
        index.SearchField("programming_languages"),
        index.SearchField("subject_areas"),
        index.RelatedFields(
            "member_profile",
            [
                index.SearchField("username"),
                index.SearchField("email"),
                index.SearchField("name"),
                index.SearchField("research_interests"),
            ],
        ),
    ]

    def get_active_label(self):
        return "Active" if self.is_active else "Inactive"

    def __str__(self):
        return f"{self.member_profile} ({self.get_active_label()}) Languages: {self.programming_languages} Subject areas: {self.subject_areas}"


class PeerReviewInvitationQuerySet(models.QuerySet):
    def with_current_round(self):
        """Annotate whether the latest feedback was submitted and when that round began"""
        latest = PeerReviewerFeedback.objects.filter(invitation=models.OuterRef("pk")).order_by("-pk")
        return self.annotate(
            latest_submitted=models.Subquery(latest.values("reviewer_submitted")[:1]),
            round_started=models.Subquery(latest.values("date_created")[:1]),
        )

    def needing_action(self, user):
        cutoff = timezone.now() - timedelta(days=settings.PEER_REVIEW_INVITATION_EXPIRATION)
        awaiting_reply = Q(accepted__isnull=True, date_sent__gte=cutoff)
        awaiting_feedback = (
            Q(accepted=True)
            & ~Q(review__status=ReviewStatus.AWAITING_AUTHOR_CHANGES)
            & (Q(latest_submitted=False) | Q(latest_submitted__isnull=True))
        )
        return (
            self.filter(reviewer__member_profile__user=user, review__closed=False)
            .exclude(review__status=ReviewStatus.COMPLETE)
            .with_current_round()
            .filter(awaiting_reply | awaiting_feedback)
        )

    def accepted(self, **kwargs):
        return self.filter(accepted=True, **kwargs)

    def declined(self, **kwargs):
        return self.filter(accepted=False, **kwargs)

    def pending(self, **kwargs):
        return self.filter(accepted__isnull=True, **kwargs)


@register_snippet
class PeerReviewInvitation(models.Model):
    date_created = models.DateTimeField(auto_now_add=True)
    date_sent = models.DateTimeField(auto_now=True)
    review = models.ForeignKey(PeerReview, related_name="invitation_set", on_delete=models.CASCADE)
    editor = models.ForeignKey(MemberProfile, related_name="+", on_delete=models.PROTECT)
    candidate_reviewer = models.ForeignKey(
        MemberProfile,
        related_name="peer_review_invitation_set",
        on_delete=models.CASCADE,
    )
    reviewer = models.ForeignKey(PeerReviewer, related_name="invitation_set", on_delete=models.PROTECT, null=True)
    optional_message = MarkdownField(help_text=_("Optional markdown text to be added to the email"))
    slug = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    accepted = models.BooleanField(
        null=True,
        verbose_name=_("Invitation status"),
        choices=(
            (None, _("Waiting for response")),
            (False, _("Decline")),
            (True, _("Accept")),
        ),
        help_text=_("Accept or decline this peer review invitation"),
    )

    objects = PeerReviewInvitationQuerySet.as_manager()

    @property
    @transaction.atomic
    def latest_feedback(self):
        feedback = self.feedback_set.order_by("-pk").first()
        if feedback is not None:
            return feedback
        self.review._lock_for_transition()
        self.review.validate_active()
        return self.feedback_set.order_by("-pk").first() or self.feedback_set.create()

    @property
    def expiration_date(self):
        return self.date_sent + timedelta(days=settings.PEER_REVIEW_INVITATION_EXPIRATION)

    @property
    def is_expired(self):
        return timezone.now() > self.expiration_date

    @property
    def feedback_due_date(self):
        """When the reviewer's feedback for the current round is due, or None if nothing is owed"""
        review = self.review
        if (
            not self.accepted
            or review.closed
            or review.status in (ReviewStatus.COMPLETE, ReviewStatus.AWAITING_AUTHOR_CHANGES)
        ):
            return None
        latest = self.current_feedback
        if latest is None or latest.reviewer_submitted:
            return None
        return latest.date_created + timedelta(days=settings.PEER_REVIEW_FEEDBACK_DUE_DAYS)

    @property
    def current_feedback(self):
        """The newest feedback, which belongs to the current round. Reads prefetched feedback when available"""
        return max(self.feedback_set.all(), key=lambda feedback: feedback.pk, default=None)

    @property
    def is_feedback_overdue(self):
        due = self.feedback_due_date
        return due is not None and timezone.now() > due

    @property
    def reviewer_profile(self):
        return self.reviewer.member_profile if self.reviewer else self.candidate_reviewer

    @property
    def reviewer_email(self):
        return self.reviewer.member_profile.email

    @property
    def editor_email(self):
        return self.editor.email

    @property
    def invitee(self):
        return self.reviewer.member_profile.name

    @property
    def from_email(self):
        return settings.DEFAULT_FROM_EMAIL

    @transaction.atomic
    def send_author_resubmitted_email(self, changes_made=None):
        self.review._lock_for_transition()
        self.review.validate_active()
        if not self.accepted:
            logger.error("Trying to send an author resubmitted notification to an unaccepted invitation - ignoring.")
            return
        send_markdown_email(
            subject=f"Peer review: updates to release {self.review.title}",
            template_name="library/review/email/author_updated_content_for_reviewer_email.jinja",
            context={
                "invitation": self,
                "changes_made": changes_made,
                # create a fresh feedback object for the reviewer to edit
                "feedback": self.feedback_set.create(),
            },
            to=[self.reviewer_email],
            cc=[settings.REVIEW_EDITOR_EMAIL],
        )

    @transaction.atomic
    def send_candidate_reviewer_email(self, resend=False):
        self.review._lock_for_transition()
        self.review.validate_active()
        self.refresh_from_db()
        if self.accepted is not None:
            raise ValidationError("This invitation has already been answered.")
        if not self.reviewer or not self.reviewer.is_active or not self.reviewer.member_profile.user.is_active:
            raise ValidationError("This reviewer is not currently available for invitations.")
        self.date_sent = timezone.now()
        self.save(update_fields=["date_sent"])
        send_markdown_email(
            subject="Peer review: request to review a computational model",
            template_name="library/review/email/review_invitation.jinja",
            context={"invitation": self},
            to=[self.reviewer_email],
            cc=[settings.REVIEW_EDITOR_EMAIL],
        )
        self.review.log(
            action=(PeerReviewEvent.INVITATION_RESENT if resend else PeerReviewEvent.INVITATION_SENT),
            author=self.editor,
            message=f"{self.editor} sent an invitation to reviewer {self.reviewer.member_profile}",
        )

    @transaction.atomic
    def accept(self):
        self.review._lock_for_transition()
        self.review.validate_active()
        self.refresh_from_db()
        if self.accepted is True:
            return self.latest_feedback
        self.validate_response()
        self.accepted = True
        self.save(update_fields=["accepted"])
        feedback = self.latest_feedback
        self.review.log(
            action=PeerReviewEvent.INVITATION_ACCEPTED,
            author=self.reviewer.member_profile,
            message=f"Invitation accepted by {self.reviewer.member_profile}",
        )
        send_markdown_email(
            subject="Peer review: accepted invitation to review model",
            template_name="library/review/email/review_invitation_accepted.jinja",
            context={"invitation": self, "feedback": feedback},
            to=[self.reviewer_email],
            cc=[settings.REVIEW_EDITOR_EMAIL],
        )
        return feedback

    @transaction.atomic
    def decline(self):
        self.review._lock_for_transition()
        self.review.validate_active()
        self.refresh_from_db()
        if self.accepted is False:
            return False
        self.validate_response()
        self.accepted = False
        self.save(update_fields=["accepted"])
        self.review.log(
            action=PeerReviewEvent.INVITATION_DECLINED,
            author=self.reviewer.member_profile,
            message=f"Invitation declined by {self.reviewer.member_profile}",
        )
        send_markdown_email(
            subject="Peer review: declined invitation to review model",
            template_name="library/review/email/review_invitation_declined.jinja",
            context={"invitation": self, "profile": self.reviewer.member_profile},
            to=[settings.REVIEW_EDITOR_EMAIL],
        )
        return True

    def validate_response(self):
        self.review.validate_active()
        if self.is_expired and self.accepted is not True:
            raise ValidationError("This invitation has expired. Ask the editor to resend it.")

    def get_absolute_url(self):
        return reverse("library:peer-review-invitation", kwargs=dict(slug=self.slug))

    class Meta:
        unique_together = (("review", "reviewer"),)
        ordering = ["-date_sent"]


class PeerReviewerFeedbackQuerySet(models.QuerySet):
    def for_review(self, review):
        return self.filter(invitation__review=review)

    def with_review_decisions(self):
        return self.filter(Q(reviewer_submitted=True) | ~Q(private_editor_notes="") | ~Q(notes_to_author=""))


@register_snippet
class PeerReviewerFeedback(models.Model):
    date_created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    invitation = models.ForeignKey(PeerReviewInvitation, related_name="feedback_set", on_delete=models.CASCADE)
    recommendation = models.CharField(choices=ReviewerRecommendation.choices, max_length=16, blank=True)
    private_reviewer_notes = MarkdownField(
        help_text=_("Private reviewer notes to be sent to and viewed by the CoMSES review editors only."),
        blank=True,
    )
    private_editor_notes = MarkdownField(help_text=_("Private editor notes regarding this peer review"), blank=True)
    notes_to_author = MarkdownField(
        help_text=_("Editor's notes to be sent to the model author, manually compiled from other reviewer comments."),
        blank=True,
    )
    has_narrative_documentation = models.BooleanField(
        default=False,
        help_text=_(
            "Is there sufficiently detailed accompanying narrative documentation? (A checked box indicates that the model has narrative documentation)"
        ),
    )
    narrative_documentation_comments = models.TextField(
        help_text=_("Reviewer comments on the narrative documentation"), blank=True
    )
    has_clean_code = models.BooleanField(
        default=False,
        help_text=_(
            "Is the code clean, well-written, and well-commented with consistent formatting? (A checked box indicates that the model code is clean)"
        ),
    )
    clean_code_comments = models.TextField(help_text=_("Reviewer comments on code cleanliness"), blank=True)
    is_runnable = models.BooleanField(
        default=False,
        help_text=_(
            "Were you able to run the model with the provided instructions? (A checked box indicates that the model is runnable)"
        ),
    )
    runnable_comments = models.TextField(
        help_text=_("Reviewer comments on running the model with the provided instructions"),
        blank=True,
    )
    reviewer_submitted = models.BooleanField(
        help_text=_(
            "Internal field, set to True when the reviewer has finalized their feedback and is ready for an editor to check their submission."
        ),
        default=False,
    )
    objects = PeerReviewerFeedbackQuerySet.as_manager()

    def validate_editable(self):
        self.invitation.refresh_from_db()
        self.invitation.review.validate_active()
        if not self.invitation.accepted:
            raise ValidationError("Accept the invitation before updating feedback.")
        if not self.is_latest:
            raise ValidationError("This feedback is from an earlier round and is read-only.")
        if self.invitation.review.is_awaiting_author_changes:
            raise ValidationError("Revisions have been requested; feedback is read-only until the author resubmits.")

    def get_absolute_url(self):
        return reverse(
            "library:peer-review-feedback-edit",
            kwargs={"slug": self.invitation.slug, "feedback_id": self.id},
        )

    @property
    def is_latest(self):
        """Only the newest feedback of an invitation belongs to the current review round"""
        return not self.invitation.feedback_set.filter(pk__gt=self.pk).exists()

    @transaction.atomic
    def reviewer_completed(self):
        """Add a reviewer gave feedback event to the log

        Preconditions:

        reviewer updated feedback
        """
        review = self.invitation.review
        review._lock_for_transition()
        self.validate_editable()
        review.status = ReviewStatus.AWAITING_EDITOR_FEEDBACK
        review.save()
        reviewer = self.invitation.reviewer.member_profile
        review.log(
            action=PeerReviewEvent.REVIEWER_FEEDBACK_SUBMITTED,
            author=reviewer,
            message=f"Reviewer {reviewer} provided feedback",
        )
        send_markdown_email(
            subject="[CoMSES Peer Review]: reviewer feedback submitted, editor action needed",
            template_name="library/review/email/reviewer_submitted.jinja",
            context={"review": review, "invitation": self.invitation},
            to=[settings.REVIEW_EDITOR_EMAIL],
        )
        send_markdown_email(
            subject="Peer review: feedback submitted",
            template_name="library/review/email/reviewer_submitted_thanks.jinja",
            context={"review": review, "invitation": self.invitation},
            to=[reviewer.email],
            bcc=[settings.REVIEW_EDITOR_EMAIL],
        )

    @transaction.atomic
    def editor_called_for_revisions(self, editor: MemberProfile):
        """Add an editor called for revisions event to the log

        Preconditions:

        editor updated feedback
        """
        review = self.invitation.review
        review._lock_for_transition()
        self.validate_editable()
        review.log(
            action=PeerReviewEvent.REVISIONS_REQUESTED,
            author=editor,
            message=f"Editor {editor} called for revisions",
        )
        review.status = ReviewStatus.AWAITING_AUTHOR_CHANGES
        review.save()
        recipients = {review.submitter.email, review.codebase_release.submitter.email}

        if review.codebase_release.is_imported:
            template_name = "library/review/email/model_revisions_requested_imported.jinja"
        else:
            template_name = "library/review/email/model_revisions_requested.jinja"
        send_markdown_email(
            subject=f"Peer review revisions requested: {review.title}",
            template_name=template_name,
            context={"review": review, "feedback": self},
            to=recipients,
            bcc=[settings.REVIEW_EDITOR_EMAIL],
        )

    def __str__(self):
        invitation = self.invitation
        return f"[peer review] {invitation.reviewer.member_profile} submitted? {self.reviewer_submitted}, recommendation: {self.get_recommendation_display()}"


class CommonMetadata:
    """
    This class serves as an object cache for metadata from a CodebaseRelease common to both CodeMeta and DataCite metadata.

    FIXME: currently CodebaseRelease specific, should consider making it universal for both Codebase and CodebaseRelease
    """

    DATE_PUBLISHED_FORMAT = "%Y-%m-%d"

    COMSES_ORGANIZATION = {
        "name": "CoMSES Net",
        "url": "https://www.comses.net",
        "ror_id": "https://ror.org/015bsfc29",
    }

    def __init__(self, release: CodebaseRelease):
        codebase = release.codebase
        self.codebase_release = release
        self.name = codebase.title
        self.release_title = release.title
        self.abstract = codebase.summary
        self.comses_permanent_url = release.comses_permanent_url
        self.description = codebase.description.raw
        self.release_notes = release.release_notes.raw if release.release_notes else ""
        self.version = release.version_number
        self.release_languages = release.release_languages.all()
        self.os = release.os
        self.identifier = release.permanent_url
        self.url = release.permanent_url
        self.live = release.live
        self.date_created = release.date_created.date()
        self.date_modified = release.last_modified.date()
        self.keywords = self.convert_keywords()
        self.runtime_platform = self.convert_platforms()
        self.download_url = release.get_download_url()
        self.get_featured_rendition_url = codebase.get_featured_rendition_url()

        self.citations = [
            text
            for text in [
                release.citation_text,
                codebase.references_text,
                codebase.replication_text,
                codebase.associated_publication_text,
            ]
            if text
        ]

        if release.live:
            self.first_published = release.first_published_at.date()
            self.last_published = release.last_published_on.date()
        else:
            # FIXME: default to today for unpublished releases
            # should not generate CodeMeta or DataCite for non-published releases but CodeMeta is generated even for unpublished
            logger.warning("Generating CommonMetadata for an unpublished release: %s", release)
            self.first_published = self.last_published = date.today()
        self.copyright_year = self.last_published.year
        if release.license:
            self.license = release.license
        else:
            self.license = CommonMetadata.default_license()
            logger.error(
                "WARNING: Attempting to build common metadata for a degenerate release with no license, setting to MIT default: %s",
                release,
            )
            # FIXME: turns out there are quite a number of releases without Licenses (incomplete / draft form), though we should not be creating CodeMeta for them if they are incomplete
            # raise ValueError("Invalid release with no License")

        # FIXME: set all of these fields explicitly
        self.code_repository = codebase.code_repository
        self.permanent_url = release.permanent_url

    def convert_keywords(self):
        return [tag.name for tag in self.codebase_release.codebase.tags.all()]

    def convert_platforms(self):
        return [tag.name for tag in self.codebase_release.platform_tags.all()]

    @classmethod
    def default_license(cls):
        return License.objects.get(name="MIT")

    @property
    def license_url(self):
        if self.license:
            return self.license.url
        return CommonMetadata.default_license().url

    @property
    def descriptions(self):
        return [
            {
                "description": self.description,
                "descriptionType": "Abstract",
                "lang": "en",  # FIXME: this might not always be the case
            },
            {
                "description": self.release_notes,
                "descriptionType": "TechnicalInfo",
                "lang": "en",  # FIXME: this might not always be the case
            },
        ]

    @cached_property
    def release_contributor_nonauthors(self):
        return ReleaseContributor.objects.nonauthors().for_release(self.codebase_release)

    @cached_property
    def release_contributor_authors(self):
        return ReleaseContributor.objects.authors().for_release(self.codebase_release)


class DataCiteSchema(ABC):
    SCHEMA_VERSION = "http://datacite.org/schema/kernel-4"

    COMSES_PUBLISHER = {
        "publisherIdentifier": CommonMetadata.COMSES_ORGANIZATION["ror_id"],
        "publisherIdentifierScheme": "ROR",
        "schemeUri": "https://ror.org",
        "name": CommonMetadata.COMSES_ORGANIZATION["name"],
        "lang": "en",
    }

    INITIAL_DATA = {
        "schemaVersion": SCHEMA_VERSION,
        "publisher": COMSES_PUBLISHER,
        "types": {
            "resourceType": "Computational Model",
            "resourceTypeGeneral": "Software",
        },
        "formats": ["text/plain"],
    }

    def __init__(self, metadata: dict):
        if not metadata:
            raise ValueError("Initialize with a base dictionary with DataCite terms mapped to JSON-serializable values")
        # always include default initial_data
        self.metadata = {**DataCiteSchema.INITIAL_DATA, **metadata}

    @classmethod
    def from_codebase(cls, codebase: Codebase):
        return CodebaseDataCiteSchema(codebase)

    @classmethod
    def from_release(cls, release: CodebaseRelease):
        return ReleaseDataCiteSchema(release)

    @classmethod
    def convert_keywords(cls, common_metadata: CommonMetadata):
        unique_keywords = sorted(set(common_metadata.keywords))
        return [{"subject": keyword} for keyword in unique_keywords]

    @classmethod
    def convert_contributor(cls, contributor: Contributor):
        """
        Converts a ReleaseContributor to a DataCite creator dictionary
        """
        creator = {}
        # check for ORCID name identifier first: https://datacite-metadata-schema.readthedocs.io/en/4.5/properties/creator/#nameidentifier
        if contributor.is_person:
            creator.update(
                nameType="Personal",
                givenName=contributor.given_name,
                familyName=contributor.family_name,
                name=f"{contributor.family_name}, {contributor.given_name}",
            )
            if contributor.orcid_url:
                creator.update(
                    nameIdentifiers=[
                        {
                            "nameIdentifier": contributor.orcid_url,
                            "nameIdentifierScheme": "ORCID",
                            "schemeUri": "https://orcid.org",
                        }
                    ]
                )
        else:
            creator.update(nameType="Organizational", creatorName=contributor.name)

        # check for ROR affiliations or freetext: https://datacite-metadata-schema.readthedocs.io/en/4.5/properties/creator/#affiliation
        affiliations = contributor.affiliations
        if affiliations:
            creator_affiliations = [cls.convert_affiliation(a) for a in affiliations if a]
            creator.update(affiliation=creator_affiliations)
        return creator

    @classmethod
    def convert_affiliation(cls, affiliation: dict):
        """
        Converts a CoMSES affiliation dict into a DataCite affiliation dict
        """
        datacite_affiliation = {}
        if affiliation.get("name"):
            datacite_affiliation = {
                "name": affiliation.get("name"),
            }
            # FIXME: should we validate the ror id
            if affiliation.get("ror_id"):
                affiliation.update(
                    affiliationIdentifier=affiliation.get("ror_id"),
                    affiliationIdentifierScheme="ROR",
                )
        return datacite_affiliation

    @classmethod
    def to_citable_authors(cls, contributors: Contributor):
        """
        Maps a set of ReleaseContributors to a list of dictionaries representing DataCite creators

        https://datacite-metadata-schema.readthedocs.io/en/4.5/properties/creator/
        """
        return [cls.convert_contributor(c) for c in contributors]

    @classmethod
    def to_publication_year(cls, common_metadata: CommonMetadata):
        if common_metadata.live:
            return common_metadata.copyright_year
        return date.today().year

    @classmethod
    def to_contributors(cls, common_metadata: CommonMetadata):
        """
        Sets up non-author contributors in the DataCite metadata

        https://datacite-metadata-schema.readthedocs.io/en/4.5/properties/contributor/
        """
        nonauthor_contributors = common_metadata.release_contributor_nonauthors

        contributors = []

        if nonauthor_contributors:
            role_mapping = defaultdict(
                lambda: "Other",
                {
                    "copyrightHolder": "RightsHolder",
                    "editor": "Editor",
                    "funder": "Sponsor",
                    "pointOfContact": "ContactPerson",
                    "resourceProvider": "Distributor",
                },
            )
            has_other_role_already = False
            for release_contributor in nonauthor_contributors:
                for role in release_contributor.roles:
                    contributor_type = role_mapping.get(role, "Other")
                    # only allow a single Other role per contributor
                    if contributor_type == "Other":
                        if has_other_role_already:
                            continue
                        else:
                            has_other_role_already = True
                    contributors.append(
                        {
                            "name": release_contributor.contributor.name,
                            "contributorType": contributor_type,
                        }
                    )
        if common_metadata.code_repository:
            contributors.append(
                {
                    "name": common_metadata.code_repository,
                    "contributorType": "HostingInstitution",
                }
            )

        return contributors

    def to_dict(self):
        return self.metadata.copy()

    def to_json(self, **kwargs):
        return json.dumps(self.metadata, **kwargs)

    def hash(self):
        """
        Compute a repeatable hash from this DataCiteMetadata's underlying metadata dictionary
        """
        # Convert metadata dictionary to ordered JSON string
        metadata_json = self.to_json(sort_keys=True)
        # Use sha256 for balance of speed and collision resistance
        hashing_function = hashlib.sha256
        return hashing_function(metadata_json.encode("utf-8")).hexdigest()


class ReleaseDataCiteSchema(DataCiteSchema):
    def __init__(self, release: CodebaseRelease):
        super().__init__(self.convert(release.common_metadata))

    @classmethod
    def convert(cls, common_metadata: CommonMetadata):
        """
        Builds a dictionary from the DataCite schema 4.3 dictionary
        See documentation @ https://schema.datacite.org/meta/kernel-4.3/doc/DataCite-MetadataKernel_v4.3.pdf
        page 7 for the require fields and page 8 for required and optional fields.
        Also see https://support.datacite.org/reference/post_dois for current REST API field list
        which shows a required field "type": "dois"
        Important: this should be call AFTER the release has been published as DataCite
        requires the copyrightYear information

        See https://codemeta.github.io/crosswalk/datacite/ for documentation on CodeMeta to DataCite crosswalk.
        """
        metadata = {
            "creators": cls.to_citable_authors([rc.contributor for rc in common_metadata.release_contributor_authors]),
            "descriptions": common_metadata.descriptions,
            "publicationYear": str(cls.to_publication_year(common_metadata)),
            "titles": [{"title": common_metadata.name}],
            "version": common_metadata.version,
            "contributors": cls.to_contributors(common_metadata),
            "subjects": cls.convert_keywords(common_metadata),
            "rightsList": [
                {
                    "rights": common_metadata.license.name,
                    "rightsIdentifier": common_metadata.license.name,
                    "rightsUri": common_metadata.license.url,
                }
            ],
        }
        keywords = getattr(common_metadata, "keywords", None)
        if keywords:
            metadata["subjects"] = cls.convert_keywords(common_metadata)

        """
        Set release relatedIdentifiers
        """

        metadata["relatedIdentifiers"] = []

        """
        Set relationship to parent
        """
        codebase_doi = common_metadata.codebase_release.codebase.doi
        if codebase_doi:
            metadata["relatedIdentifiers"].append(
                {
                    "relationType": "IsVersionOf",
                    "relatedIdentifier": codebase_doi,
                    "relatedIdentifierType": "DOI",
                }
            )

        """
        Set relationships to siblings
        """
        previous_release = common_metadata.codebase_release.get_previous_release()
        next_release = common_metadata.codebase_release.get_next_release()

        # set relationship to previous_release
        if previous_release and previous_release.doi:
            metadata["relatedIdentifiers"].append(
                {
                    "relationType": "IsNewVersionOf",
                    "relatedIdentifier": previous_release.doi,
                    "relatedIdentifierType": "DOI",
                }
            )

        # set relationship to next_release
        if next_release and next_release.doi:
            metadata["relatedIdentifiers"].append(
                {
                    "relationType": "IsPreviousVersionOf",
                    "relatedIdentifier": next_release.doi,
                    "relatedIdentifierType": "DOI",
                }
            )

        return metadata


class CodebaseDataCiteSchema(DataCiteSchema):
    def __init__(self, codebase: Codebase):
        super().__init__(self.convert(codebase))

    @classmethod
    def convert(cls, codebase: Codebase):
        """
        Converts the given Codebase into a DataCite schema 4.3 dictionary and returns the dictionary

        :param cls: The class object.
        :param codebase: The Codebase object to be converted.
        :return: The DataCite schema 4.3 dictionary representing the Codebase.

        Example usage:
        ```
        codebase = Codebase.objects.last()
        datacite_md = codebase.datacite  # equivalent to DataCiteSchema.from_codebase(codebase) or CodebaseDataCiteMetadata(codebase)
        ```
        """
        # FIXME: establish CommonMetadata for Codebases as well and change signature to operate on CommonMetadata
        # add references_text and associated_publication_text fields when better structured metadata for those fields are available
        metadata = {
            "creators": cls.to_citable_authors(codebase.all_author_contributors),
            "titles": [{"title": codebase.title}],
            "descriptions": [
                {
                    "description": codebase.description.raw,
                    "descriptionType": "Abstract",
                },
                {
                    "description": """The DOI pointing to this resource is a `concept version` representing all
                    versions of this computational model and will always redirect to the latest version of this
                    computational model. See https://zenodo.org/help/versioning for more details on the rationale
                    behind a concept version DOI that rolls up all versions of a given computational model or any
                    other digital research object.
                    """,
                    "descriptionType": "Other",
                },
            ],
            "publicationYear": str(codebase.publication_year),
        }

        """
        Set codebase relatedIdentifiers
        """

        metadata["relatedIdentifiers"] = []
        # assumes that all peer reviewed releases have been issued a DOI before issuing a DOI for the parent Codebase
        for release in codebase.ordered_releases_list():
            if release.doi:
                metadata["relatedIdentifiers"].append(
                    {
                        "relationType": "HasVersion",
                        "relatedIdentifier": release.doi,
                        "relatedIdentifierType": "DOI",
                    }
                )
                # do we also need to set reverse relationship IsVersionOf and IsNewVersionOf / IsPreviousVersionOf?
                # other identifiers to consider (too many, prioritize which ones)
                # IsReviewedBy, IsRequiredBy, IsDocumentedBy, IsReferencedBy, IsVariantOf, IsDerivedFrom, Obsoletes, IsObsoletedBy, IsCitedBy, IsSupplementTo, IsSupplementedBy
        return metadata


@register_snippet
class PeerReviewEventLog(models.Model):
    date_created = models.DateTimeField(auto_now_add=True)
    review = models.ForeignKey(PeerReview, related_name="event_set", on_delete=models.CASCADE)
    action = models.CharField(
        choices=PeerReviewEvent.choices,
        help_text=_("status action requested."),
        max_length=32,
    )
    author = models.ForeignKey(
        MemberProfile,
        related_name="+",
        on_delete=models.CASCADE,
        help_text=_("User originating this action"),
    )
    message = models.TextField(blank=True)

    @property
    def note(self):
        """The author's summary of changes or the reason for closing, when the event recorded one"""
        if self.action == PeerReviewEvent.AUTHOR_RESUBMITTED.name:
            note = self.message.partition(": ")[2]
            # older events logged a missing summary as "None"
            return "" if note == "None" else note
        if self.action == PeerReviewEvent.REVIEW_CLOSED.name:
            return self.message.removeprefix("Peer review closed.").strip()
        return ""


class DataCiteRegistrationLogQuerySet(models.QuerySet):
    def mock(self, codebase_or_release, **kwargs):
        """
        Returns a mock DataCiteRegistrationLog entry for testing
        """
        return DataCiteRegistrationLog(
            codebase=(codebase_or_release if isinstance(codebase_or_release, Codebase) else None),
            release=(codebase_or_release if isinstance(codebase_or_release, CodebaseRelease) else None),
            doi="10.1234/XYZZY.DRY.RUN",
            metadata_hash="dry-run-metadata-hash",
            http_status=200,
            message="Mock log entry for testing",
        )

    def last_rejected_doi(self, action):
        # Retain reservations previously closed on 401/403 as well. New ambiguous
        # failures keep their processing row and never reach this fallback.
        return (
            self.filter(
                action=action,
                http_status__in=(
                    HTTPStatus.BAD_REQUEST,
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    HTTPStatus.UNAUTHORIZED,
                    HTTPStatus.FORBIDDEN,
                ),
                doi__startswith=f"{settings.DATACITE_PREFIX}/",
            )
            .order_by("-pk")
            .values_list("doi", flat=True)
            .first()
        )

    def latest_entry(self, codebase_or_release, **kwargs):
        """
        Returns the latest "successful" (200 status code from DataCite)
        registration log entry for a given codebase or release
        """
        query = Q(http_status=200)
        if isinstance(codebase_or_release, Codebase):
            query &= Q(codebase=codebase_or_release)
        elif isinstance(codebase_or_release, CodebaseRelease):
            query &= Q(release=codebase_or_release)
        return self.filter(query, **kwargs).latest("timestamp")


class DataCiteAction(models.TextChoices):
    CREATE_RELEASE_DOI = "CREATE_RELEASE_DOI", _("create release DOI")
    CREATE_CODEBASE_DOI = "CREATE_CODEBASE_DOI", _("create codebase DOI")
    UPDATE_RELEASE_METADATA = "UPDATE_RELEASE_METADATA", _("update release metadata")
    UPDATE_CODEBASE_METADATA = "UPDATE_CODEBASE_METADATA", _("update codebase metadata")

    def is_update_action(self):
        return self in (
            DataCiteAction.UPDATE_CODEBASE_METADATA,
            DataCiteAction.UPDATE_RELEASE_METADATA,
        )

    def is_create_action(self):
        return self in (
            DataCiteAction.CREATE_CODEBASE_DOI,
            DataCiteAction.CREATE_RELEASE_DOI,
        )


@register_snippet
class DataCiteRegistrationLog(models.Model):
    release = models.ForeignKey(
        CodebaseRelease,
        related_name="datacite_logs",
        on_delete=models.CASCADE,
        null=True,
    )
    codebase = models.ForeignKey(Codebase, related_name="datacite_logs", on_delete=models.CASCADE, null=True)
    action = models.CharField(max_length=50, choices=DataCiteAction.choices)
    timestamp = models.DateTimeField(auto_now_add=True)
    http_status = models.IntegerField(default=None, null=True)
    message = models.TextField(default=None, null=True)
    metadata_hash = models.CharField(max_length=255)
    doi = models.CharField(max_length=255, null=True, blank=True)

    objects = DataCiteRegistrationLogQuerySet.as_manager()

    @property
    def codebase_or_release_id(self):
        if self.codebase:
            return f"Codebase {self.codebase.pk}"
        elif self.release:
            return f"Codebase Release {self.release.pk}"
        else:
            return "No associated codebase or release"

    def __str__(self):
        return f"""DataCiteRegistrationLog for {self.codebase_or_release_id} at {self.timestamp}
                   HTTP Status: {self.http_status}, Message: {self.message},
                   Hash: {self.metadata_hash}, DOI: {self.doi}
                   """


class GitHubIntegrationFaqEntry(index.Indexed, Orderable):
    configuration = ParentalKey(
        "GitHubIntegrationConfiguration",
        related_name="faq_entries",
        on_delete=models.CASCADE,
    )
    question = models.CharField(max_length=500, help_text=_("The FAQ question"))
    answer = MarkdownField(help_text=_("The FAQ answer in Markdown format"))

    class Meta:
        ordering = ["sort_order", "id"]


class GitHubIntegrationInfoItemBase(index.Indexed, Orderable):
    icon = models.CharField(
        max_length=200,
        help_text=_("optional icon class (e.g., 'fas fa-link')"),
        blank=True,
    )
    text = MarkdownField(help_text=_("The info item text (Markdown)"))

    panels = [
        FieldPanel("icon"),
        FieldPanel("text"),
    ]

    class Meta:
        abstract = True
        ordering = ["sort_order", "id"]


class GitHubIntegrationExistingRepoInfoItem(GitHubIntegrationInfoItemBase):
    configuration = ParentalKey(
        "GitHubIntegrationConfiguration",
        related_name="existing_repo_info_items",
        on_delete=models.CASCADE,
    )


class GitHubIntegrationNewRepoInfoItem(GitHubIntegrationInfoItemBase):
    configuration = ParentalKey(
        "GitHubIntegrationConfiguration",
        related_name="new_repo_info_items",
        on_delete=models.CASCADE,
    )


class GitHubIntegrationTutorialVideoBase(index.Indexed, Orderable):
    title = models.CharField(blank=True, max_length=200, help_text=_("optional short title for the tutorial"))
    youtube_id = models.CharField(
        max_length=32,
        help_text=_("YouTube video id (e.g., dQw4w9WgXcQ)"),
    )
    caption = MarkdownField(blank=True, help_text=_("optional caption (Markdown)"))

    panels = [
        FieldPanel("title"),
        FieldPanel("youtube_id"),
        FieldPanel("caption"),
    ]

    class Meta:
        abstract = True
        ordering = ["sort_order", "id"]

    def __str__(self):
        if self.title:
            return f"{self.title} ({self.youtube_id})"
        return self.youtube_id


class GitHubIntegrationExistingRepoTutorialVideo(GitHubIntegrationTutorialVideoBase):
    configuration = ParentalKey(
        "GitHubIntegrationConfiguration",
        related_name="existing_repo_tutorial_videos",
        on_delete=models.CASCADE,
    )


class GitHubIntegrationNewRepoTutorialVideo(GitHubIntegrationTutorialVideoBase):
    configuration = ParentalKey(
        "GitHubIntegrationConfiguration",
        related_name="new_repo_tutorial_videos",
        on_delete=models.CASCADE,
    )


@register_setting
class GitHubIntegrationConfiguration(BaseSiteSetting, ClusterableModel):
    is_beta = models.BooleanField(
        default=True,
        help_text=_("Mark the GitHub integration feature as a beta feature"),
    )
    is_enabled_globally = models.BooleanField(
        default=False,
        help_text=_("Enable GitHub integration for all users. When enabled, approved_users whitelist is ignored"),
    )
    approved_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="github_integration_approved",
        help_text=_("Whitelist of users who can access GitHub integration. Superusers/staff are implicitly included"),
    )

    def can_use_github_integration(self, user):
        """
        Check if a user can use the GitHub integration feature.

        returns True if:
        - globally enabled (allows anonymous users)
        - user is superuser or staff
        - user is in the approved_users
        """
        if self.is_enabled_globally:
            return True
        if user is None or not user.is_authenticated:
            return False
        if user.is_superuser or user.is_staff:
            return True
        return self.approved_users.filter(id=user.id).exists()

    @staticmethod
    def github_app_settings_help_content():
        """Create formatted content for a configuration help panel on the GitHub Integration settings page"""
        info_html = format_html(
            '<p>See the <a href="https://github.com/comses/infra/wiki" target="_blank" rel="noopener noreferrer">infra wiki</a> for configuration info.</p>'
        )
        app_name = settings.GITHUB_INTEGRATION_APP_NAME
        org_name = settings.GITHUB_MODEL_LIBRARY_ORG_NAME
        warnings = []
        if not app_name:
            warnings.append("GitHub app name is not configured. Set GITHUB_INTEGRATION_APP_NAME in the environment.")
        if not org_name:
            warnings.append(
                "GitHub organization name is not configured. Set GITHUB_MODEL_LIBRARY_ORG_NAME in the environment."
            )
        if warnings:
            help_html = format_html(
                '<div class="help-block help-warning"><strong>WARNING!</strong> {}</div>',
                " ".join(warnings),
            )
        else:
            url = f"https://github.com/organizations/{org_name}/settings/apps/{slugify(app_name)}"
            help_html = format_html(
                '<a href="{}" class="button" target="_blank" rel="noopener noreferrer">{} settings on GitHub</a>',
                url,
                app_name,
            )
        return info_html + help_html

    panels = [
        HelpPanel(content=github_app_settings_help_content()),
        FieldPanel("is_beta"),
        FieldPanel("is_enabled_globally"),
        FieldPanel(
            "approved_users",
            widget=FilteredSelectMultiple("approved users", is_stacked=False),
        ),
        InlinePanel("faq_entries", label="FAQ Entries"),
        InlinePanel("existing_repo_info_items", label="Existing Repo Info Items"),
        InlinePanel("existing_repo_tutorial_videos", label="Existing Repo Tutorial Videos"),
        InlinePanel("new_repo_info_items", label="New Repo Info Items"),
        InlinePanel("new_repo_tutorial_videos", label="New Repo Tutorial Videos"),
    ]
