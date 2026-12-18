import hashlib
import json
import logging
from collections import defaultdict
from urllib.parse import parse_qs, urlparse

from django.db import models
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from wagtail.images.models import SourceImageIOError

from core.fields import sanitize_html
from core.models import MemberProfile
from core.validators import validate_affiliations
from core.serializers import (
    YMD_DATETIME_FORMAT,
    DATE_PUBLISHED_FORMAT,
    FULL_DATETIME_FORMAT,
    create,
    update,
    set_tags,
    TagSerializer,
    MarkdownField,
)

from core.serializers import (
    RelatedMemberProfileSerializer,
    RelatedUserSerializer,
)
from .models import (
    CodebaseGitRemote,
    GitRefSyncState,
    ImportedReleaseSyncState,
    PeerReviewer,
    ReleaseContributor,
    Codebase,
    CodebaseRelease,
    CodebaseReleaseDownload,
    Contributor,
    License,
    ProgrammingLanguage,
    ReleaseLanguage,
    CodebaseImage,
    PeerReviewerFeedback,
    PeerReviewInvitation,
    ReviewStatus,
    SemanticVersion,
)

from .versions import VERSION_LABEL_MAX_LENGTH, order_releases, validate_version_label

logger = logging.getLogger(__name__)

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
YOUTUBE_VIDEO_ID_LENGTH = 11


class PeerReviewInvitationRequestSerializer(serializers.Serializer):
    id = serializers.PrimaryKeyRelatedField(
        queryset=PeerReviewer.objects.filter(is_active=True, member_profile__user__is_active=True)
    )


def is_valid_youtube_url(value):
    parsed = urlparse(value)
    hostname = parsed.hostname
    video_id = None

    if hostname not in YOUTUBE_HOSTS:
        return False

    if hostname == "youtu.be":
        video_id = parsed.path.lstrip("/").split("/", 1)[0]
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [None])[0]
    elif parsed.path.startswith(("/embed/", "/v/", "/shorts/")):
        path_parts = parsed.path.strip("/").split("/")
        if len(path_parts) >= 2:
            video_id = path_parts[1]

    return bool(
        video_id and len(video_id) == YOUTUBE_VIDEO_ID_LENGTH and all(c.isalnum() or c in "_-" for c in video_id)
    )


class LicenseSerializer(serializers.ModelSerializer):
    def validate_name(self, value):
        if not License.objects.filter(name=value).exists():
            raise ValidationError(_(f"Invalid license: {value}"))
        return value

    def create(self, validated_data):
        return License.objects.filter(name=validated_data["name"]).first()

    class Meta:
        model = License
        fields = (
            "name",
            "url",
        )


class ProgrammingLanguageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProgrammingLanguage
        fields = (
            "id",
            "name",
            "url",
            "is_pinned",
            "is_user_defined",
        )


class ReleaseLanguageSerializer(serializers.ModelSerializer):
    programming_language = ProgrammingLanguageSerializer(read_only=True)

    class Meta:
        model = ReleaseLanguage
        fields = (
            "programming_language",
            "release",
            "version",
        )


class ContributorSerializer(serializers.ModelSerializer):
    # Need an ID for Vue-Multiselect
    id = serializers.IntegerField(read_only=True)
    user = RelatedUserSerializer(required=False, allow_null=True)
    json_affiliations = models.JSONField(default=list, help_text=_("JSON-LD list of affiliated institutions"))

    profile_url = serializers.SerializerMethodField()

    def _trying_to_modify_attributes(self, instance, validated_data):
        try:
            if "user_id" in validated_data:
                # is user_id is present, then proxy user has been changed, skip the attribute check
                return False

            for key in [
                "given_name",
                "middle_name",
                "family_name",
                "email",
                "type",
                "json_affiliations",
            ]:
                if key in validated_data and getattr(instance, key) != validated_data[key]:
                    logger.debug(
                        "[key %s] has different incoming value %s != %s - Contributors can only be updated when exclusive to one codebase",
                        key,
                        getattr(instance, key),
                        validated_data[key],
                    )
                    return True
            logger.debug("no update detected, all attributes match")
            return False
        except Exception as e:
            logger.exception(e)
            return True

    def get_existing_contributor(self, validated_data):
        user = validated_data.get("user")
        username = user.get("username") if user else None
        email = validated_data.get("email")
        contributor = None
        # attempt to find contributor by username, then email, then name without an email
        if username:
            user = User.objects.filter(username=username).first()
            if user:
                contributor = Contributor.objects.filter(user=user).first()
        elif email:
            user = User.objects.filter(email=email).first()
            contributor = Contributor.objects.filter(email=email).first()
            if not user:
                user = contributor.user if contributor else None
        else:
            contrib_filter = {k: validated_data.get(k, "") for k in ["given_name", "family_name", "email"]}
            contributor = Contributor.objects.filter(**contrib_filter).first()
            user = None

        return user, contributor

    def save(self, **kwargs):
        if self.instance is None:
            validated_data = dict(list(self.validated_data.items()) + list(kwargs.items()))
            user, self.instance = self.get_existing_contributor(validated_data)
            if user:
                kwargs["user_id"] = user.id

        self.validated_data.pop("user")
        return super().save(**kwargs)

    def get_profile_url(self, instance):
        user = instance.user
        if user:
            return user.member_profile.get_absolute_url()
        else:
            return "{0}?{1}".format(reverse("core:profile-list"), urlencode({"query": instance.name}))

    def update(self, instance, validated_data):
        if self._trying_to_modify_attributes(instance, validated_data):
            raise ValidationError("Updating contributors is not allowed.")
        # Server side validation:
        # if a contributor proxies a User, do not allow modification of its data.
        # POP following:
        # 'given_name'
        # 'middle_name'
        # 'family_name'
        # 'email'
        # 'type'
        # 'json_affiliations'
        user_id = validated_data.pop("user_id", None)
        if user_id:
            validated_data.pop("given_name", None)
            validated_data.pop("middle_name", None)
            validated_data.pop("family_name", None)
            validated_data.pop("email", None)
            validated_data.pop("type", None)
            validated_data.pop("json_affiliations", None)

        instance = super().update(instance, validated_data)
        instance.save()
        return instance

    def create(self, validated_data):
        logger.debug("CREATE with: %s", validated_data)
        instance = super().create(validated_data)
        instance.save()
        return instance

    class Meta:
        model = Contributor
        fields = (
            "id",
            "given_name",
            "middle_name",
            "family_name",
            "name",
            "email",
            "user",
            "type",
            "json_affiliations",
            "primary_affiliation_name",
            "profile_url",
        )


class ListReleaseContributorSerializer(serializers.ListSerializer):
    def validate(self, attrs):
        attrs = super().validate(attrs)
        self.check_unique_users([rc["contributor"] for rc in attrs])
        return attrs

    def check_unique_users(self, contributors):
        user_map = defaultdict(list)
        contributors_map = defaultdict(list)
        for contributor in contributors:
            raw_user = contributor["user"]
            if raw_user:
                username = raw_user["username"]
                user_map[username].append(contributor)
            elif contributor["type"] == "person":
                contributors_map[contributor["email"]].append(contributor)
            else:
                contributors_map[contributor["given_name"]].append(contributor)

        error_messages = []
        for username, related_contributors in user_map.items():
            related_contributor_count = len(related_contributors)
            if related_contributor_count > 1:
                error_messages.append(
                    (
                        f'Contributor with username "{username}" was listed {related_contributor_count} times in the contributors list. Please remove all duplicates and assign multiple roles to them instead.'
                    )
                )
        for email, related_contributors in contributors_map.items():
            related_contributor_count = len(related_contributors)
            if related_contributor_count > 1:
                error_messages.append(
                    (
                        f'Contributor with email "{email}" was listed {related_contributor_count} times in the contributors list. Please remove all duplicates and assign multiple roles to them instead.'
                    )
                )
        if error_messages:
            raise ValidationError({"non_field_errors": error_messages})

    def create(self, validated_data):
        ReleaseContributor.objects.filter(release_id=self.context["release_id"]).delete()
        release_contributors = []
        for i, attr in enumerate(validated_data):
            attr["index"] = i
            release_contributors.append(ReleaseContributorSerializer.create_unsaved(self.context, attr))

        ReleaseContributor.objects.bulk_create(release_contributors)
        return release_contributors


class FeaturedImageMixin(serializers.Serializer):
    featured_image = serializers.SerializerMethodField()

    def get_featured_image(self, instance):
        featured_image = instance.get_featured_image()
        request = self.context.get("request")
        if featured_image:
            if request and request.accepted_media_type != "text/html":
                try:
                    return featured_image.get_rendition("width-780").url
                except SourceImageIOError as e:
                    logger.error(e)
                    return None
            else:
                return featured_image
        else:
            return None


class ReleaseContributorSerializer(serializers.ModelSerializer):
    contributor = ContributorSerializer()
    profile_url = serializers.SerializerMethodField()
    index = serializers.IntegerField(required=False)

    def get_profile_url(self, instance):
        user = instance.contributor.user
        if user:
            return user.member_profile.get_absolute_url()
        else:
            return "{0}?{1}".format(
                reverse("core:profile-list"),
                urlencode({"query": instance.contributor.name}),
            )

    @staticmethod
    def create_unsaved(context, validated_data):
        raw_contributor = validated_data.pop("contributor")
        contributor_serializer = ContributorSerializer(data=raw_contributor, context=context)
        contributor_serializer.is_valid(raise_exception=True)
        contributor = contributor_serializer.save()

        validated_data["release_id"] = context["release_id"]
        validated_data["contributor_id"] = contributor.id
        instance = ReleaseContributor(**validated_data)
        return instance

    def create(self, validated_data):
        release_contributor = self.create_unsaved(self.context, validated_data)
        release_contributor.save()
        return release_contributor

    def update(self, instance, validated_data):
        release_contributor = super().update(instance, validated_data)
        return release_contributor

    class Meta:
        list_serializer_class = ListReleaseContributorSerializer
        model = ReleaseContributor
        fields = (
            "contributor",
            "profile_url",
            "include_in_citation",
            "roles",
            "index",
        )


class RelatedCodebaseReleaseSerializer(serializers.ModelSerializer):
    absolute_url = serializers.URLField(
        source="get_absolute_url",
        read_only=True,
        help_text=_("URL to the detail page of the codebase"),
    )
    release_contributors = ReleaseContributorSerializer(
        read_only=True,
        many=True,
        source="index_ordered_release_contributors",
    )
    submitter = RelatedUserSerializer(read_only=True, label="Submitter")
    first_published_at = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    last_published_on = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)

    class Meta:
        model = CodebaseRelease
        fields = (
            "absolute_url",
            "release_contributors",
            "submitter",
            "first_published_at",
            "last_published_on",
            "version_number",
            "live",
            "status",
        )


class CodebaseSerializer(serializers.ModelSerializer, FeaturedImageMixin):
    absolute_url = serializers.URLField(source="get_absolute_url", read_only=True)
    all_contributors = ContributorSerializer(many=True, read_only=True)
    date_created = serializers.DateTimeField(read_only=True, default=serializers.CreateOnlyDefault(timezone.now))
    download_count = serializers.IntegerField(read_only=True)
    first_published_at = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    last_published_on = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    latest_version_number = serializers.ReadOnlyField(source="latest_version.version_number")
    releases = serializers.SerializerMethodField()
    submitter = RelatedUserSerializer(read_only=True, default=serializers.CurrentUserDefault())
    summarized_description = serializers.CharField(read_only=True)
    identifier = serializers.ReadOnlyField()
    tags = TagSerializer(many=True)

    description = MarkdownField()

    def validate_video_source_url(self, value):
        if value and not is_valid_youtube_url(value):
            raise ValidationError("Must be a valid YouTube URL")
        return value

    def get_releases(self, obj):
        request = self.context.get("request")
        user = request.user if request else User.get_anonymous()
        releases = order_releases(obj.releases.accessible(user), reverse=True)
        return RelatedCodebaseReleaseSerializer(releases, read_only=True, many=True, context=self.context).data

    def create(self, validated_data):
        serialized_tags = TagSerializer(many=True, data=validated_data.pop("tags"))
        codebase = Codebase(**validated_data)
        codebase.submitter = self.context["request"].user
        codebase.identifier = codebase.uuid
        set_tags(codebase, serialized_tags)
        codebase.save()
        return codebase

    def update(self, instance, validated_data):
        return update(super().update, instance, validated_data)

    class Meta:
        model = Codebase
        read_only_fields = ("doi", "peer_reviewed")
        fields = (
            "absolute_url",
            "all_contributors",
            "date_created",
            "download_count",
            "featured_image",
            "repository_url",
            "video_source_url",
            "first_published_at",
            "last_published_on",
            "latest_version_number",
            "releases",
            "submitter",
            "summarized_description",
            "tags",
            "description",
            "title",
            "doi",
            "identifier",
            "id",
            "references_text",
            "associated_publication_text",
            "replication_text",
            "peer_reviewed",
        )


class CodebaseCreateSerializer(CodebaseSerializer):
    submission_id = serializers.UUIDField(
        required=False, write_only=True, help_text="Reuse this UUID when retrying the same submission."
    )
    draft_version_number = serializers.SerializerMethodField()

    def validate(self, attrs):
        request = self.context.get("request")
        initial_version = request.query_params.get("initial_version", "") if request else ""
        if initial_version:
            try:
                validate_version_label(initial_version)
            except ValidationError as exc:
                raise ValidationError({"initial_version": exc.detail}) from exc
        attrs["initial_version"] = initial_version or str(SemanticVersion.DEFAULT)
        return attrs

    def get_draft_version_number(self, obj) -> str | None:
        draft = obj.submission_draft
        return draft.version_number if draft and draft.is_draft else None

    def fingerprint(self, initial_version):
        # Validated blank fields use the same values as their omitted defaults.
        # Tags are stored as an unordered set of names.
        payload = {key: value for key, value in self.validated_data.items() if key != "tags" and value != ""}
        payload["tags"] = sorted({tag["name"] for tag in self.validated_data["tags"]})
        payload["initial_version"] = initial_version
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    class Meta(CodebaseSerializer.Meta):
        fields = CodebaseSerializer.Meta.fields + ("submission_id", "draft_version_number")


class RelatedCodebaseSerializer(serializers.ModelSerializer, FeaturedImageMixin):
    """
    Sparse codebase serializer
    """

    absolute_url = serializers.URLField(source="get_absolute_url", read_only=True)
    github_config_url = serializers.SerializerMethodField(read_only=True)
    active_git_remote = serializers.SerializerMethodField(read_only=True)
    all_contributors = ContributorSerializer(many=True, read_only=True)
    tags = TagSerializer(many=True)
    version_number = serializers.ReadOnlyField(source="latest_version.version_number")
    first_published_at = serializers.DateTimeField(read_only=True, format=DATE_PUBLISHED_FORMAT)
    last_published_on = serializers.DateTimeField(read_only=True, format=DATE_PUBLISHED_FORMAT)
    summarized_description = serializers.CharField(read_only=True)
    live = serializers.ReadOnlyField()
    description = MarkdownField()

    def get_github_config_url(self, instance):
        return reverse("library:codebase-git-remotes-list", args=[instance.identifier])

    def get_active_git_remote(self, instance):
        active_git_remote = instance.active_git_remote
        if active_git_remote:
            return CodebaseGitRemoteSerializer(active_git_remote).data
        return None

    def create(self, validated_data):
        return create(self.Meta.model, validated_data, self.context)

    def update(self, instance, validated_data):
        return update(super().update, instance, validated_data)

    class Meta:
        model = Codebase
        fields = (
            "absolute_url",
            "all_contributors",
            "github_config_url",
            "active_git_remote",
            "tags",
            "title",
            "first_published_at",
            "last_published_on",
            "identifier",
            "version_number",
            "featured_image",
            "summarized_description",
            "description",
            "live",
            "peer_reviewed",
            "repository_url",
            "video_source_url",
        )


class GitRefSyncStateSerializer(serializers.ModelSerializer):
    can_push = serializers.SerializerMethodField()

    def get_can_push(self, instance):
        return instance.can_push()

    class Meta:
        model = GitRefSyncState
        fields = "__all__"


class ImportedReleaseSyncStateSerializer(serializers.ModelSerializer):
    can_reimport = serializers.SerializerMethodField()

    def get_can_reimport(self, instance):
        return instance.can_reimport()

    class Meta:
        model = ImportedReleaseSyncState
        fields = "__all__"


class CodebaseGitRemoteSerializer(serializers.ModelSerializer):
    is_active = serializers.ReadOnlyField()

    class Meta:
        model = CodebaseGitRemote
        fields = (
            "id",
            "owner",
            "repo_name",
            "url",
            "is_user_repo",
            "is_preexisting",
            "is_active",
        )
        read_only_fields = (
            "id",
            "owner",
            "repo_name",
            "url",
            "is_user_repo",
            "is_preexisting",
            "is_active",
        )


class CodebaseImageSerializer(serializers.ModelSerializer):
    identifier = serializers.IntegerField(source="id")
    name = serializers.CharField(source="title")

    def get_url(self, instance):
        return instance.get_rendition("max-200x200").url

    class Meta:
        model = CodebaseImage
        fields = ("identifier", "name", "file")
        extra_kwargs = {"file": {"write_only": True}}


class DownloadRequestSerializer(serializers.ModelSerializer):
    # customize save functionality to validate and record a new CodebaseReleaseDownload
    save_to_profile = serializers.BooleanField()

    def create(self, validated_data):
        logger.debug("creating download request serializer from: %s", validated_data)
        save_to_profile = validated_data.pop("save_to_profile")
        industry = validated_data.get("industry")
        affiliation = validated_data.get("affiliation")
        instance = CodebaseReleaseDownload(**validated_data)
        instance.user = validated_data.get("user")
        # update user's profile to reflect information provided
        if instance.user and save_to_profile:
            self.update_profile(instance, industry, affiliation)
        instance.save()
        return instance

    def update_profile(self, instance, industry, affiliation):
        member_profile = instance.user.member_profile
        member_profile.industry = industry
        if affiliation:
            # check if affiliation with this name already exists in member_profile
            if not any(mem_aff["name"] == affiliation["name"] for mem_aff in member_profile.affiliations):
                member_profile.affiliations.append(affiliation)
        # run validation on updated member_profile
        try:
            validate_affiliations(member_profile.affiliations)
        except Exception as e:
            raise ValidationError(e.messages)
        else:
            member_profile.save()

    class Meta:
        model = CodebaseReleaseDownload
        fields = (
            "save_to_profile",
            "referrer",
            "reason",
            "ip_address",
            "user",
            "industry",
            "affiliation",
            "release",
        )


class CodebaseReleasePublishSerializer(serializers.Serializer):
    version_number = serializers.CharField(
        max_length=VERSION_LABEL_MAX_LENGTH, trim_whitespace=False, validators=[validate_version_label]
    )


class CodebaseReleaseSerializer(serializers.ModelSerializer):
    absolute_url = serializers.URLField(
        source="get_absolute_url",
        read_only=True,
        help_text=_("URL to the detail page of the codebase"),
    )
    citation_text = serializers.ReadOnlyField()
    codebase = CodebaseSerializer(read_only=True)
    release_contributors = ReleaseContributorSerializer(
        read_only=True, source="index_ordered_release_contributors", many=True
    )
    date_created = serializers.DateTimeField(format=YMD_DATETIME_FORMAT, read_only=True)
    first_published_at = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    last_published_on = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    license = LicenseSerializer()
    live = serializers.ReadOnlyField()
    can_edit_originals = serializers.ReadOnlyField()
    os_display = serializers.ReadOnlyField(source="get_os_display")
    platforms = TagSerializer(many=True, source="platform_tags")
    programming_language_tags = TagSerializer(many=True, read_only=True)
    release_languages = ReleaseLanguageSerializer(read_only=True, many=True)
    submitter = RelatedUserSerializer(read_only=True, label="Submitter")
    version_number = serializers.ReadOnlyField()
    release_notes = MarkdownField(max_length=2048)
    urls = serializers.SerializerMethodField()
    review_status = serializers.SerializerMethodField()
    imported_release_sync_state = ImportedReleaseSyncStateSerializer(read_only=True)

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.instance, CodebaseRelease) and not self.instance.can_edit_originals:
            for name in ("documentation", "submitted_package"):
                fields[name].read_only = True
        return fields

    def get_urls(self, instance):
        request_peer_review_url = instance.get_request_peer_review_url()
        review = instance.get_review()
        review_url = review.get_absolute_url() if review else None
        notify_reviewers_of_changes_url = instance.get_notify_reviewers_of_changes_url() if review else None
        return {
            "request_peer_review": request_peer_review_url,
            "review": review_url,
            "notify_reviewers_of_changes": notify_reviewers_of_changes_url,
        }

    def get_review_status(self, instance):
        return instance.review.status if instance.get_review() else None

    class Meta:
        model = CodebaseRelease
        read_only_fields = ("doi", "status", "peer_reviewed")
        fields = (
            "absolute_url",
            "status",
            "can_edit_originals",
            "citation_text",
            "release_contributors",
            "date_created",
            "dependencies",
            "release_notes",
            "documentation",
            "doi",
            "download_count",
            "embargo_end_date",
            "first_published_at",
            "last_modified",
            "last_published_on",
            "license",
            "live",
            "os",
            "os_display",
            "peer_reviewed",
            "platforms",
            "programming_language_tags",
            "release_languages",
            "submitted_package",
            "submitter",
            "codebase",
            "review_status",
            "output_data_url",
            "input_data_url",
            "version_number",
            "id",
            "imported_release_sync_state",
            "share_url",
            "urls",
        )


class CodebaseReleaseWithGitRefSyncStateSerializer(CodebaseReleaseSerializer):
    """Extends base release serializer to include git ref sync state for local mirror context"""

    git_ref_sync_state = GitRefSyncStateSerializer(read_only=True)

    class Meta(CodebaseReleaseSerializer.Meta):
        fields = CodebaseReleaseSerializer.Meta.fields + ("git_ref_sync_state",)


class CodebaseReleaseEditSerializer(CodebaseReleaseSerializer):
    possible_licenses = serializers.SerializerMethodField()

    def get_possible_licenses(self, instance):
        serialized = LicenseSerializer(
            # FXIME: directly exclude CC licenses, this will be unnecessary if/when we manage
            # to fully migrate all codebases to proper OSI-approved licenses
            License.objects.software(),
            many=True,
        )
        return serialized.data

    def update(self, instance, validated_data):
        if "platform_tags" in validated_data:
            platform_tags = TagSerializer(many=True, data=validated_data.pop("platform_tags"))
            set_tags(instance, platform_tags, "platform_tags")

        # Handle programming languages
        release_languages_data = self.initial_data.get("release_languages")
        if release_languages_data is not None:
            # Clear existing programming languages
            ReleaseLanguage.objects.clear(instance)

            # Create new release languages
            for release_language_data in release_languages_data:
                language_data = release_language_data.get("programming_language")
                if not language_data or "name" not in language_data:
                    raise ValidationError("Malformed programming language data")
                programming_language, _created = ProgrammingLanguage.objects.get_or_create_by_name(
                    language_data["name"]
                )
                ReleaseLanguage.objects.create(
                    programming_language=programming_language,
                    release=instance,
                    version=release_language_data.get("version", ""),
                )

        if "license" in validated_data:
            raw_license = validated_data.pop("license")
            instance.license = License.objects.get(name=raw_license["name"])

        return super().update(instance, validated_data)

    def save_release_contributors(
        self,
        instance: CodebaseRelease,
        release_contributors_serializer: ReleaseContributorSerializer,
    ):
        release_contributors_serializer.is_valid(raise_exception=True)
        release_contributors = release_contributors_serializer.save()

        # Old contributors are not deleted from the database
        instance.contributors.clear()
        instance.codebase_contributors = release_contributors

    class Meta(CodebaseReleaseSerializer.Meta):
        fields = CodebaseReleaseSerializer.Meta.fields + ("possible_licenses",)


class PeerReviewFeedbackReviewerSerializer(serializers.ModelSerializer):
    """A reviewer's own feedback, without the editor's notes"""

    reviewer_name = serializers.CharField(source="invitation.reviewer_profile.name")
    reviewer_url = serializers.CharField(source="invitation.reviewer_profile.profile_url")
    reviewer_avatar = serializers.CharField(source="invitation.reviewer_profile.avatar_url", allow_null=True)
    private_reviewer_notes = serializers.SerializerMethodField()
    private_reviewer_notes_raw = MarkdownField(source="private_reviewer_notes", read_only=True)

    def get_private_reviewer_notes(self, instance):
        return str(sanitize_html(instance.private_reviewer_notes.rendered or ""))

    class Meta:
        model = PeerReviewerFeedback
        fields = (
            "id",
            "date_created",
            "last_modified",
            "invitation",
            "recommendation",
            "private_reviewer_notes",
            "private_reviewer_notes_raw",
            "has_narrative_documentation",
            "narrative_documentation_comments",
            "has_clean_code",
            "clean_code_comments",
            "is_runnable",
            "runnable_comments",
            "reviewer_submitted",
            "reviewer_name",
            "reviewer_url",
            "reviewer_avatar",
        )
        read_only_fields = fields


class PeerReviewFeedbackEditorSerializer(PeerReviewFeedbackReviewerSerializer):
    """Feedback with the editor's notes, which only editors see"""

    notes_to_author_raw = MarkdownField(source="notes_to_author", read_only=True)
    private_editor_notes_raw = MarkdownField(source="private_editor_notes", read_only=True)

    class Meta(PeerReviewFeedbackReviewerSerializer.Meta):
        fields = (*PeerReviewFeedbackReviewerSerializer.Meta.fields, "notes_to_author_raw", "private_editor_notes_raw")
        read_only_fields = fields


class PeerReviewSummarySerializer(serializers.Serializer):
    """A review as someone sees it in their role, given as context["role"]. Requires
    PeerReview.objects.with_progress().for_role(), and for reviewers their invitation prefetched as own_invitations
    """

    slug = serializers.UUIDField()
    title = serializers.CharField(source="codebase_release.codebase.title")
    version = serializers.CharField(source="codebase_release.version_number")
    author_name = serializers.CharField(source="submitter.name")
    author_url = serializers.CharField(source="submitter.profile_url")
    programming_languages = serializers.SlugRelatedField(
        source="codebase_release.programming_languages", slug_field="name", many=True, read_only=True
    )
    status = serializers.CharField()
    closed = serializers.BooleanField()
    date_created = serializers.DateTimeField()
    last_activity = serializers.DateTimeField()
    accepted_count = serializers.IntegerField()
    pending_count = serializers.IntegerField()
    submitted_count = serializers.IntegerField()

    def to_representation(self, review):
        data = super().to_representation(review)
        role = self.context["role"]
        release = review.codebase_release
        # only its author can open an unpublished release without the share link
        data["model_url"] = release.get_absolute_url() if role == "author" or release.live else release.share_url
        data["edit_url"] = release.get_edit_url() if role == "author" else ""
        data["publish_url"] = release.get_publish_url() if role == "author" and release.is_review_complete else ""
        data["published"] = release.live
        # the review archive only exists until the release is published
        data["download_url"] = "" if release.live else release.get_review_download_url()
        data["state"], data["status_label"], data["overdue"] = getattr(self, f"{role}_status")(review)
        data["needs_action"] = bool(getattr(review, "needs_action", False))
        return data

    def editor_status(self, review):
        if review.closed:
            return "closed", "Closed", False
        if review.status == ReviewStatus.AWAITING_REVIEWER_FEEDBACK:
            if review.accepted_count:
                return "awaiting_feedback", "Awaiting feedback", review.overdue_feedback_count > 0
            if review.pending_count:
                return "awaiting_replies", "Awaiting replies", False
            return "needs_reviewers", "Needs reviewers", review.reviewers_overdue
        if review.status == ReviewStatus.AWAITING_EDITOR_FEEDBACK:
            return "ready_for_decision", "Ready for decision", False
        if review.status == ReviewStatus.AWAITING_AUTHOR_CHANGES:
            return "awaiting_revisions", "Awaiting revisions", review.revisions_overdue
        return "certified", "Certified", False

    def reviewer_status(self, review):
        invitation = review.own_invitations[0]
        if review.closed:
            return "closed", "Closed", False
        if review.status == ReviewStatus.COMPLETE:
            return "certified", "Certified", False
        if invitation.accepted is None:
            if invitation.is_expired:
                return "expired", "Invitation expired", False
            return "invited", "Invited", False
        if invitation.accepted is False:
            return "declined", "Declined", False
        if invitation.feedback_due_date:
            return "feedback_due", "Awaiting your feedback", invitation.is_feedback_overdue
        if review.status == ReviewStatus.AWAITING_AUTHOR_CHANGES:
            return "with_author", "With author", False
        return "submitted", "Submitted", False

    def author_status(self, review):
        if review.closed:
            return "closed", "Closed", False
        return {
            ReviewStatus.AWAITING_REVIEWER_FEEDBACK: ("with_reviewers", "With reviewers", False),
            ReviewStatus.AWAITING_EDITOR_FEEDBACK: ("with_editor", "With editor", False),
            ReviewStatus.AWAITING_AUTHOR_CHANGES: (
                "revisions_requested",
                "Revisions requested",
                review.revisions_overdue,
            ),
            ReviewStatus.COMPLETE: ("certified", "Certified", False),
        }[review.status]


class PeerReviewerSerializer(serializers.ModelSerializer):
    member_profile_id = serializers.PrimaryKeyRelatedField(
        queryset=MemberProfile.objects.all(),
        source="member_profile",
    )
    member_profile = RelatedMemberProfileSerializer(read_only=True)
    date_created = serializers.DateTimeField(format=DATE_PUBLISHED_FORMAT, read_only=True)
    # activity, present when the queryset uses PeerReviewer.objects.with_activity()
    last_active = serializers.DateTimeField(read_only=True)
    invitations_sent = serializers.IntegerField(read_only=True)
    invitations_accepted = serializers.IntegerField(read_only=True)
    current_reviews = serializers.IntegerField(read_only=True)
    reviews_completed = serializers.IntegerField(read_only=True)
    reviews_completed_last_year = serializers.IntegerField(read_only=True)

    def create(self, validated_data):
        member_profile = validated_data.pop("member_profile")
        instance, created = PeerReviewer.objects.get_or_create(member_profile=member_profile)
        # assuming we want to override the existing instance with the new data
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.is_active = True
        instance.save()
        return instance

    class Meta:
        model = PeerReviewer
        fields = (
            "id",
            "member_profile",
            "member_profile_id",
            "date_created",
            "is_active",
            "programming_languages",
            "subject_areas",
            "notes",
            "last_active",
            "invitations_sent",
            "invitations_accepted",
            "current_reviews",
            "reviews_completed",
            "reviews_completed_last_year",
        )


class PeerReviewInvitationSerializer(serializers.ModelSerializer):
    """Serialize review invitations. Build for list, detail and create routes
    (updating a peer review invitation may not make sense since an email has
    already been sent)"""

    url = serializers.ReadOnlyField(source="get_absolute_url")
    reviewer = PeerReviewerSerializer(read_only=True)
    expiration_date = serializers.SerializerMethodField()

    def get_expiration_date(self, obj):
        return format(obj.expiration_date, FULL_DATETIME_FORMAT)

    is_expired = serializers.BooleanField(read_only=True)
    feedback_due_date = serializers.DateTimeField(read_only=True)
    is_feedback_overdue = serializers.BooleanField(read_only=True)

    class Meta:
        model = PeerReviewInvitation
        fields = "__all__"
        read_only_fields = ("date_created",)
