import io
import pathlib
import shutil
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import connection, connections
from django.http import HttpResponse
from django.test import TestCase, TransactionTestCase, RequestFactory
from django.urls import reverse
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient
from wagtail.models import Site

from core.tests.base import UserFactory
from core.tests.permissions_base import (
    BaseViewSetTestCase,
    create_perm_str,
    ResponseStatusCodesMixin,
    ApiAccountMixin,
)
from library.forms import PeerReviewerFeedbackEditorForm, PeerReviewerFeedbackReviewerForm
from library.models import (
    ProgrammingLanguage,
    ReleaseLanguage,
    ReleaseDownloadRestriction,
    Codebase,
    CodebaseRelease,
    License,
    PeerReview,
    PeerReviewEvent,
    ReviewStatus,
    PeerReviewer,
    GitHubIntegrationConfiguration,
)
from library.fs import FileCategories
from library.review_hub import hub_url
from library.tests.base import ReviewSetup
from .base import (
    CodebaseFactory,
    ContributorFactory,
    ReleaseContributorFactory,
    PeerReviewInvitationFactory,
    ReleaseSetup,
)
from ..views import (
    CodebaseViewSet,
    CodebaseReleaseViewSet,
    PeerReviewInvitationViewSet,
    github_sync_webhook,
)
from allauth.socialaccount.models import SocialAccount
import json
import hmac
import hashlib
from django.test import override_settings
from library.models import GithubIntegrationAppInstallation

import logging

logger = logging.getLogger(__name__)


class ProgrammingLanguageViewSetTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language = ProgrammingLanguage.objects.create(
            name="Negotiation test language", is_pinned=True, is_user_defined=False
        )

    def test_list_and_retrieve_negotiate_json(self):
        urls = (
            reverse("library:programminglanguage-list"),
            reverse("library:programminglanguage-detail", args=[self.language.pk]),
        )
        for url in urls:
            for accept in (
                None,
                "*/*",
                "application/json",
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            ):
                with self.subTest(url=url, accept=accept):
                    headers = {} if accept is None else {"HTTP_ACCEPT": accept}
                    response = self.client.get(url, **headers)
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response["Content-Type"], "application/json")
                    data = response.json()
                    if isinstance(data, list):
                        data = next(item for item in data if item["id"] == self.language.pk)
                    self.assertEqual(data["name"], self.language.name)
                    self.assertTrue(data["isPinned"])
                    self.assertFalse(data["isUserDefined"])

    def test_html_only_requests_are_not_acceptable(self):
        for url in (
            reverse("library:programminglanguage-list"),
            reverse("library:programminglanguage-detail", args=[self.language.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_ACCEPT="text/html")
                self.assertEqual(response.status_code, status.HTTP_406_NOT_ACCEPTABLE)
                self.assertEqual(response["Content-Type"], "application/json")


class CodebaseViewSetTestCase(BaseViewSetTestCase):
    _view = CodebaseViewSet

    @property
    def serializer_class(self):
        view = self.view_class()
        view.action = self.action
        return view.get_serializer_class()

    def setUp(self):
        self.user_factory = UserFactory()
        submitter = self.user_factory.create()
        self.create_representative_users(submitter)
        self.instance_factory = CodebaseFactory(submitter=submitter)
        self.instance = self.instance_factory.create()
        self.instance.create_release(
            status=CodebaseRelease.Status.PUBLISHED,
            initialize=False,
        )

    def assertResponseNoPermission(self, instance, response):
        if instance.live:
            self.assertResponsePermissionDenied(response)
        else:
            self.assertResponseNotFound(response)

    def check_retrieve_permissions(self, user, instance):
        response = self.client.get(instance.get_absolute_url(), HTTP_ACCEPT="application/json", format="json")
        has_perm = user.has_perm(create_perm_str(self.model_class(), "view"), obj=instance)
        if has_perm:
            self.assertResponseOk(response)
        else:
            self.assertResponseNoPermission(instance, response)

    def check_destroy_method_not_allowed(self, user, instance):
        response = self.client.delete(instance.get_absolute_url(), HTTP_ACCEPT="application/json", format="json")
        self.assertResponseMethodNotAllowed(response)

    def check_update_permissions(self, user, instance):
        serialized = self.serializer_class(instance)
        response = self.client.put(
            instance.get_absolute_url(),
            serialized.data,
            HTTP_ACCEPT="application/json",
            format="json",
        )
        has_perm = user.has_perm(create_perm_str(instance, "change"), obj=instance)
        if has_perm:
            self.assertResponseOk(response)
        elif instance.live:
            self.assertResponsePermissionDenied(response)
        else:
            self.assertResponseNotFound(response)

    def check_destroy(self):
        for user in self.users_able_to_login:
            codebase = self.instance_factory.create()
            self.instance.create_release(initialize=False)
            codebase = Codebase.objects.get(pk=codebase.id)
            self.with_logged_in(user, codebase, self.check_destroy_method_not_allowed)

            other_codebase = self.instance_factory.create()
            other_codebase.create_release(initialize=False)
            other_codebase = Codebase.objects.get(pk=other_codebase.id)
            assign_perm(
                create_perm_str(other_codebase, "delete"),
                user_or_group=user,
                obj=other_codebase,
            )
            self.with_logged_in(user, other_codebase, self.check_destroy_method_not_allowed)

        codebase = self.instance_factory.create()
        codebase.create_release(initialize=False)
        codebase = Codebase.objects.get(pk=codebase.id)
        response = self.client.delete(codebase.get_absolute_url())
        self.assertResponseMethodNotAllowed(response)

    def check_update(self):
        for user in self.users_able_to_login:
            codebase = self.instance_factory.create()
            codebase.create_release(initialize=False)
            codebase = Codebase.objects.get(pk=codebase.id)
            self.with_logged_in(user, codebase, self.check_update_permissions)
            assign_perm(
                create_perm_str(self.instance, "change"),
                user_or_group=user,
                obj=codebase,
            )
            self.with_logged_in(user, codebase, self.check_update_permissions)

        codebase = self.instance_factory.create()
        codebase.create_release(initialize=False)
        codebase = Codebase.objects.get(pk=codebase.id)
        self.check_update_permissions(self.anonymous_user, codebase)

    def test_retrieve(self):
        self.action = "retrieve"
        self.check_retrieve()

    def test_retrieve_with_parameterized_html_accept_redirects_to_latest_release(self):
        self.login(self.submitter)
        response = self.client.get(
            self.instance.get_absolute_url(),
            HTTP_ACCEPT="text/html; charset=utf-8",
        )

        self.assertRedirects(
            response,
            self.instance.latest_version.get_absolute_url(),
            fetch_redirect_response=False,
        )

    def test_update(self):
        self.action = "update"
        self.check_update()

    def test_partial_update_accepts_video_source_url_only(self):
        codebase = self.instance_factory.create()
        video_source_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        self.login(self.submitter)

        response = self.client.patch(
            codebase.get_absolute_url(),
            {"video_source_url": video_source_url},
            HTTP_ACCEPT="application/json",
            format="json",
        )

        self.assertResponseOk(response)
        codebase.refresh_from_db()
        self.assertEqual(codebase.video_source_url, video_source_url)

    def test_destroy(self):
        self.action = "destroy"
        self.check_destroy()

    def test_create(self):
        self.action = "create"
        self.check_create()

    def test_list(self):
        self.action = "list"
        self.check_list()


class CodebaseReleaseViewSetTestCase(BaseViewSetTestCase):
    _view = CodebaseReleaseViewSet

    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create(username="submitter")
        self.other_user = self.user_factory.create(username="other_user")
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()
        self.codebase_release = self.codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        self.path = self.codebase_release.get_list_url()

    def test_release_creation_only_if_codebase_change_permission(self):
        response = self.client.post(path=self.path, format="json", HTTP_ACCEPT="application/json")
        self.assertResponsePermissionDenied(response)

        self.login(self.other_user, self.user_factory.password)
        response_other_user = self.client.post(path=self.path, data=None, HTTP_ACCEPT="application/json", format="json")
        self.assertResponsePermissionDenied(response_other_user)

        self.login(self.submitter, self.user_factory.password)
        response_submitter = self.client.post(path=self.path, HTTP_ACCEPT="application/json", format="json")
        self.assertResponseCreated(response_submitter)

    def test_destroy_method_not_allowed(self):
        path = self.codebase_release.get_absolute_url()

        response = self.client.delete(path=path)
        self.assertResponsePermissionDenied(response)

        self.client.login(username=self.other_user.username, password=self.user_factory.password)
        response = self.client.delete(path=path, HTTP_ACCEPT="application/json")
        self.assertResponseMethodNotAllowed(response)

        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        response = self.client.delete(path=path, HTTP_ACCEPT="application/json")
        self.assertResponseMethodNotAllowed(response)

    def test_request_peer_review_from_draft(self):
        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        draft_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        response = self.client.post(
            draft_release.get_request_peer_review_url(),
            HTTP_ACCEPT="application/json",
        )

        logger.fatal(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            CodebaseRelease.objects.get(id=draft_release.id).status,
            CodebaseRelease.Status.UNDER_REVIEW,
        )
        self.assertTrue(PeerReview.objects.filter(codebase_release=draft_release).exists())

    def test_request_peer_review_from_published(self):
        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        draft_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        draft_release.publish()

        response = self.client.post(
            draft_release.get_request_peer_review_url(),
            HTTP_ACCEPT="application/json",
        )

        under_review_release = draft_release.codebase.latest_accessible_release(self.submitter)

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(
            draft_release.id,
            under_review_release.id,
        )
        self.assertTrue(PeerReview.objects.filter(codebase_release=under_review_release).exists())

    def test_request_peer_review_existing_review(self):
        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        first_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        PeerReview.objects.create(codebase_release=first_release, submitter=self.submitter.member_profile)
        second_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)

        response = self.client.post(
            second_release.get_request_peer_review_url(),
            HTTP_ACCEPT="application/json",
        )

        # this returns a 200 success, might be better to 302 but that needs some refactoring
        self.assertEqual(PeerReview.objects.filter(codebase_release=first_release).count(), 1)
        self.assertEqual(PeerReview.objects.filter(codebase_release=second_release).count(), 0)

    def test_request_peer_review_existing_closed_review(self):
        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        first_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        pr = PeerReview.objects.create(codebase_release=first_release, submitter=self.submitter.member_profile)
        pr.close(self.submitter.member_profile)
        second_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)

        response = self.client.post(
            second_release.get_request_peer_review_url(),
            HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(PeerReview.objects.filter(codebase_release=second_release).exists())

    @patch("library.models.PeerReview.send_author_requested_peer_review_email")
    def test_request_peer_review_again_after_closing_same_release_review(self, notify):
        self.login(self.submitter, self.user_factory.password)
        source_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        request_url = source_release.get_request_peer_review_url()
        response = self.client.post(request_url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)
        closed_review = PeerReview.objects.get(codebase_release=source_release)
        release_count = self.codebase.releases.count()
        version_number = source_release.version_number

        response = self.client.post(
            reverse("library:peer-review-workspace-withdraw", kwargs={"slug": closed_review.slug})
        )
        self.assertEqual(response.status_code, 200)

        response = self.client.post(request_url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)
        reopened_review = PeerReview.get_codebase_latest_active_review(self.codebase)
        self.assertEqual(reopened_review.pk, closed_review.pk)
        self.assertEqual(reopened_review.codebase_release_id, source_release.pk)
        self.assertEqual(reopened_review.codebase_release.status, CodebaseRelease.Status.UNDER_REVIEW)
        self.assertEqual(reopened_review.status, closed_review.status)
        self.assertTrue(reopened_review.codebase_release.validate_metadata())
        self.assertTrue(reopened_review.codebase_release.validate_uploaded_files())
        self.assertEqual(
            response.json()["reviewReleaseUrl"],
            source_release.get_absolute_url(),
        )
        closed_review.refresh_from_db()
        source_release.refresh_from_db()
        self.assertFalse(closed_review.closed)
        self.assertEqual(closed_review.codebase_release_id, source_release.pk)
        self.assertEqual(source_release.status, CodebaseRelease.Status.UNDER_REVIEW)
        self.assertEqual(source_release.version_number, version_number)
        self.assertEqual(self.codebase.releases.count(), release_count)
        self.assertEqual(
            closed_review.event_set.filter(action=PeerReviewEvent.REVIEW_CLOSED.name).count(),
            1,
        )

        # Retrying must not create another release, reopen event, or notification.
        response = self.client.post(request_url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["reviewReleaseUrl"],
            source_release.get_absolute_url(),
        )
        self.assertEqual(
            PeerReview.objects.filter(codebase_release__codebase=self.codebase).count(),
            1,
        )
        self.assertEqual(self.codebase.releases.count(), release_count)
        self.assertEqual(
            closed_review.event_set.filter(action=PeerReviewEvent.REVIEW_REOPENED.name).count(),
            1,
        )
        self.assertEqual(notify.call_count, 2)

    def test_request_peer_review_same_draft_with_closed_review(self):
        self.login(self.submitter, self.user_factory.password)
        source_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        closed_review = PeerReview.objects.create(
            codebase_release=source_release, submitter=self.submitter.member_profile
        )
        closed_review.close(self.submitter.member_profile)

        response = self.client.post(source_release.get_request_peer_review_url(), HTTP_ACCEPT="text/html")
        reopened_review = PeerReview.get_codebase_latest_active_review(self.codebase)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, source_release.get_absolute_url())
        self.assertEqual(reopened_review.codebase_release_id, source_release.pk)
        self.assertEqual(reopened_review.pk, closed_review.pk)
        closed_review.refresh_from_db()
        self.assertFalse(closed_review.closed)
        source_release.refresh_from_db()
        self.assertEqual(source_release.status, CodebaseRelease.Status.UNDER_REVIEW)

    def test_request_peer_review_published_release_with_closed_review(self):
        self.login(self.submitter, self.user_factory.password)
        source_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        source_release.publish()
        closed_review = PeerReview.objects.create(
            codebase_release=source_release, submitter=self.submitter.member_profile
        )
        closed_review.close(self.submitter.member_profile)
        source_id = source_release.pk
        version_number = source_release.version_number

        response = self.client.post(source_release.get_request_peer_review_url(), HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)
        new_review = PeerReview.get_codebase_latest_active_review(self.codebase)
        self.assertNotEqual(new_review.codebase_release_id, source_id)
        self.assertNotEqual(new_review.pk, closed_review.pk)
        closed_review.refresh_from_db()
        source_release.refresh_from_db()
        self.assertTrue(closed_review.closed)
        self.assertTrue(source_release.is_published)
        self.assertEqual(source_release.version_number, version_number)

    def test_request_peer_review_rejects_completed_release_with_closed_review(self):
        self.login(self.submitter, self.user_factory.password)
        release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        release.status = CodebaseRelease.Status.UNDER_REVIEW
        release.save(update_fields=["status"])
        review = PeerReview.objects.create(codebase_release=release, submitter=self.submitter.member_profile)
        review.set_complete_status(self.submitter.member_profile)
        PeerReview.objects.filter(pk=review.pk).update(closed=True)

        response = self.client.post(release.get_request_peer_review_url(), HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            PeerReview.objects.filter(codebase_release__codebase=self.codebase).count(),
            1,
        )

    @patch("library.models.PeerReview.send_author_requested_peer_review_email")
    def test_completed_review_cannot_restart_even_with_draft_release_status(self, notify):
        self.login(self.submitter, self.user_factory.password)
        release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        review = PeerReview.objects.create(
            codebase_release=release,
            submitter=self.submitter.member_profile,
            status=ReviewStatus.COMPLETE,
            closed=True,
        )
        release_count = self.codebase.releases.count()
        response = self.client.post(release.get_request_peer_review_url(), HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        review.refresh_from_db()
        release.refresh_from_db()
        self.assertTrue(review.closed)
        self.assertEqual(release.status, CodebaseRelease.Status.DRAFT)
        self.assertEqual(self.codebase.releases.count(), release_count)
        self.assertEqual(review.event_set.count(), 0)
        notify.assert_not_called()

    def reopen_as_editor(self, review):
        editor = self.user_factory.create(username="editor", is_superuser=True)
        self.client.force_login(editor)
        url = reverse("library:peer-review-workspace-decision", kwargs={"slug": review.slug})
        return self.client.post(url, {"action": "reopen"})

    def test_editor_reopen_rejects_another_active_review(self):
        first = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        closed_review = PeerReview.objects.create(
            codebase_release=first, submitter=self.submitter.member_profile, closed=True
        )
        second = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        PeerReview.objects.create(codebase_release=second, submitter=self.submitter.member_profile)
        self.assertEqual(self.reopen_as_editor(closed_review).status_code, 400)
        closed_review.refresh_from_db()
        self.assertTrue(closed_review.closed)

    def test_both_restart_paths_require_uploaded_files(self):
        self.login(self.submitter, self.user_factory.password)
        release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase, with_files=False)
        review = PeerReview.objects.create(
            codebase_release=release,
            submitter=self.submitter.member_profile,
            closed=True,
        )
        response = self.client.post(release.get_request_peer_review_url(), HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.reopen_as_editor(review).status_code, 400)
        review.refresh_from_db()
        release.refresh_from_db()
        self.assertTrue(review.closed)
        self.assertEqual(release.status, CodebaseRelease.Status.DRAFT)
        self.assertEqual(review.event_set.count(), 0)


class ConcurrentPeerReviewRequestTestCase(TransactionTestCase):
    def setUp(self):
        self.submitter = UserFactory().create(username="submitter")
        self.editor = UserFactory().create(username="editor", is_superuser=True)
        self.codebase = CodebaseFactory(submitter=self.submitter).create()
        self.release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)

    def request_reviews_concurrently(self, first_release, second_release, second_review=None):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks and lock diagnostics")

        first_checked_review = Event()
        allow_first_request = Event()
        second_connected = Event()
        backend_pids = {}
        get_active_review = PeerReview.get_codebase_latest_active_review

        def hold_first_request(codebase):
            active_review = get_active_review(codebase)
            if not first_checked_review.is_set():
                first_checked_review.set()
                if not allow_first_request.wait(timeout=30):
                    raise TimeoutError("First review request was not released")
            return active_review

        def request_review(name, release):
            try:
                # PostgreSQL diagnostics let the test prove the second request is
                # blocked by the first, rather than relying on thread timing.
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pids[name] = cursor.fetchone()[0]
                if name == "second":
                    second_connected.set()
                client = APIClient()
                if name == "second" and second_review is not None:
                    client.force_authenticate(self.editor)
                    url = reverse("library:peer-review-workspace-decision", kwargs={"slug": second_review.slug})
                    return client.post(url, {"action": "reopen"})
                client.force_authenticate(self.submitter)
                return client.post(
                    release.get_request_peer_review_url(),
                    HTTP_ACCEPT="application/json",
                )
            finally:
                connections.close_all()

        with (
            patch.object(
                PeerReview,
                "get_codebase_latest_active_review",
                side_effect=hold_first_request,
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(request_review, "first", first_release)
            try:
                self.assertTrue(first_checked_review.wait(timeout=10))
                second = executor.submit(request_review, "second", second_release)
                self.assertTrue(second_connected.wait(timeout=10))
                deadline = monotonic() + 5
                blocked = False
                while monotonic() < deadline:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [backend_pids["second"]])
                        blocked = backend_pids["first"] in cursor.fetchone()[0]
                    if blocked or second.done():
                        break
                    sleep(0.01)
                self.assertTrue(blocked, "Second request did not wait for the lock")
            finally:
                allow_first_request.set()
            return [first.result(timeout=10), second.result(timeout=10)]

    @patch("library.models.PeerReview.send_author_requested_peer_review_email")
    def test_editor_reopen_serializes_with_request_for_another_release(self, notify):
        first_review = PeerReview.objects.create(
            codebase_release=self.release,
            submitter=self.submitter.member_profile,
            closed=True,
        )
        second_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        second_review = PeerReview.objects.create(
            codebase_release=second_release,
            submitter=self.submitter.member_profile,
            closed=True,
        )
        responses = self.request_reviews_concurrently(self.release, second_release, second_review=second_review)
        self.assertEqual([response.status_code for response in responses], [200, 400])
        first_review.refresh_from_db()
        second_review.refresh_from_db()
        self.assertFalse(first_review.closed)
        self.assertTrue(second_review.closed)
        notify.assert_called_once()

    @patch("library.models.PeerReview.send_author_requested_peer_review_email")
    def test_concurrent_requests_reopen_review_once(self, notify):
        self.release.status = CodebaseRelease.Status.UNDER_REVIEW
        self.release.save(update_fields=["status"])
        review = PeerReview.objects.create(codebase_release=self.release, submitter=self.submitter.member_profile)
        review.close(self.submitter.member_profile)
        release_count = self.codebase.releases.count()
        responses = self.request_reviews_concurrently(self.release, self.release)

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["reviewReleaseUrl"], self.release.get_absolute_url())
        review.refresh_from_db()
        self.release.refresh_from_db()
        self.assertFalse(review.closed)
        self.assertEqual(self.release.status, CodebaseRelease.Status.UNDER_REVIEW)
        self.assertEqual(self.codebase.releases.count(), release_count)
        self.assertEqual(
            PeerReview.objects.filter(codebase_release__codebase=self.codebase).count(),
            1,
        )
        self.assertEqual(
            review.event_set.filter(action=PeerReviewEvent.REVIEW_REOPENED.name).count(),
            1,
        )
        notify.assert_called_once()

    @patch("library.models.PeerReview.send_author_requested_peer_review_email")
    def test_concurrent_requests_from_different_releases_create_one_review(self, notify):
        second_release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        release_count = self.codebase.releases.count()
        responses = self.request_reviews_concurrently(self.release, second_release)

        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["reviewReleaseUrl"], self.release.get_absolute_url())
        review = PeerReview.objects.get(codebase_release__codebase=self.codebase)
        self.assertEqual(review.codebase_release_id, self.release.pk)
        self.assertFalse(review.closed)
        self.assertEqual(self.codebase.releases.count(), release_count)
        second_release.refresh_from_db()
        self.assertEqual(second_release.status, CodebaseRelease.Status.DRAFT)
        notify.assert_called_once()


class CodebaseReleaseUnpublishedFilesTestCase(ApiAccountMixin, ResponseStatusCodesMixin, TestCase):
    """Test file handling for creating a release. Only user with change permission on a unpublished release should be
    able to list, destroy or create files. No user should be able to create or destroy files from a published release
    """

    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create(username="submitter")
        self.superuser = self.user_factory.create(username="superuser", is_superuser=True)
        self.other_user = self.user_factory.create(username="other_user")
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()
        self.codebase_release = self.codebase.create_release(
            status=CodebaseRelease.Status.UNPUBLISHED,
            initialize=False,
        )

    def test_upload_file(self):
        api = self.codebase_release.get_fs_api()

        # Unpublished codebase release permissions
        response = self.client.post(api.get_originals_list_url(category=FileCategories.code))
        self.assertResponseNotFound(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_400_BAD_REQUEST),
            (self.superuser, status.HTTP_400_BAD_REQUEST),
            (self.other_user, status.HTTP_404_NOT_FOUND),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.post(
                api.get_originals_list_url(category=FileCategories.code),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(
                response.status_code,
                expected_status_code,
                msg="{} {}".format(repr(user), response.data),
            )

        self.codebase_release.status = CodebaseRelease.Status.PUBLISHED
        self.codebase_release.save()

        # Published codebase release permissions
        self.client.logout()
        response = self.client.post(api.get_originals_list_url(category=FileCategories.code))
        self.assertResponsePermissionDenied(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_403_FORBIDDEN),
            (self.superuser, status.HTTP_403_FORBIDDEN),
            (self.other_user, status.HTTP_403_FORBIDDEN),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.post(
                api.get_originals_list_url(category=FileCategories.code),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(
                response.status_code,
                expected_status_code,
                msg="{} {}".format(repr(user), response.data),
            )

    def test_list_files(self):
        api = self.codebase_release.get_fs_api()

        # Unpublished codebase release permissions
        response = self.client.get(api.get_originals_list_url(category=FileCategories.code))
        self.assertResponseNotFound(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_200_OK),
            (self.superuser, status.HTTP_200_OK),
            (self.other_user, status.HTTP_404_NOT_FOUND),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.get(
                api.get_originals_list_url(FileCategories.code),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(
                response.status_code,
                expected_status_code,
                msg="{} {}".format(repr(user), response.data),
            )

        self.codebase_release.status = CodebaseRelease.Status.PUBLISHED
        self.codebase_release.save()
        self.client.logout()

        # Published codebase release permissions
        response = self.client.get(api.get_originals_list_url(FileCategories.code))
        self.assertResponsePermissionDenied(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_403_FORBIDDEN),
            (self.superuser, status.HTTP_403_FORBIDDEN),
            (self.other_user, status.HTTP_403_FORBIDDEN),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.get(
                api.get_originals_list_url(FileCategories.code),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(
                response.status_code,
                expected_status_code,
                msg=f"{user} {response.data}",
            )

    def test_delete_file(self):
        path_to_foo = pathlib.Path("foo.txt")
        api = self.codebase_release.get_fs_api()
        # Unpublished codebase release permissions
        response = self.client.delete(api.get_absolute_url(category=FileCategories.code, relpath=path_to_foo))
        self.assertResponseNotFound(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_400_BAD_REQUEST),
            (self.superuser, status.HTTP_400_BAD_REQUEST),
            (self.other_user, status.HTTP_404_NOT_FOUND),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.delete(
                api.get_absolute_url(category=FileCategories.code, relpath=path_to_foo),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, expected_status_code, msg=repr(user))

        self.codebase_release.status = CodebaseRelease.Status.PUBLISHED
        self.codebase_release.save()
        self.client.logout()

        # Published codebase release permissions
        response = self.client.delete(api.get_absolute_url(category=FileCategories.code, relpath=path_to_foo))
        self.assertResponsePermissionDenied(response)
        for user, expected_status_code in [
            (self.submitter, status.HTTP_403_FORBIDDEN),
            (self.superuser, status.HTTP_403_FORBIDDEN),
            (self.other_user, status.HTTP_403_FORBIDDEN),
        ]:
            self.login(user, self.user_factory.password)
            response = self.client.delete(
                api.get_absolute_url(FileCategories.code, path_to_foo),
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, expected_status_code, msg=repr(user))


class CodebaseReleaseDraftViewTestCase(ApiAccountMixin, ResponseStatusCodesMixin, TestCase):
    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create(username="submitter")
        self.other_user = self.user_factory.create(username="other_user")
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()
        self.codebase_release = self.codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        self.path = self.codebase.get_draft_url()

    def test_release_creation_only_if_codebase_change_permission(self):
        response = self.client.post(path=self.path)
        self.assertResponsePermissionDenied(response)

        self.login(self.other_user, self.user_factory.password)
        response_other_user = self.client.post(path=self.path)
        self.assertResponsePermissionDenied(response_other_user)

        self.login(self.submitter, self.user_factory.password)
        response_submitter = self.client.post(path=self.path)
        self.assertResponseFound(response_submitter)


class ViewUrlRegexTestCase(TestCase):
    def test_download_unpublished(self):
        reverse(
            "library:codebaserelease-original-files-detail",
            kwargs={
                "version_number": "1.0.0",
                "identifier": "a822d39c-3e62-45a4-bf87-3340f524910c",
                "relpath": "converted/206/3-4/round3.17.save-bot-data.csv",
                "category": "code",
            },
        )


class CodebaseReleasePublishTestCase(TestCase):
    client_class = APIClient

    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create()
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()
        # Want to test get_fs_api creates the file system even if file system is not initialized properly
        self.codebase_release = self.codebase.create_release(initialize=False)
        contributor_factory = ContributorFactory(user=self.submitter)
        self.contributor = contributor_factory.create()
        self.release_contributor_factory = ReleaseContributorFactory(codebase_release=self.codebase_release)

    def test_publish_codebaserelease(self):
        with self.assertRaises(ValidationError):
            self.codebase_release.publish()

        self.release_contributor_factory.create(self.contributor)
        with self.assertRaises(ValidationError):
            self.codebase_release.publish()

        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        response = self.client.post(self.codebase_release.regenerate_share_url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)

        code_file = io.BytesIO(bytes("Hello world!", "utf8"))
        code_file.name = "test.nlogo"

        docs_file = io.BytesIO(bytes("A new model", "utf8"))
        docs_file.name = "README.md"

        api = self.codebase_release.get_fs_api()
        api.add(content=code_file, category=FileCategories.code)
        api.add(content=docs_file, category=FileCategories.docs)

        with self.assertRaises(ValidationError, msg="Codebase has no metadata, should fail publish"):
            self.codebase_release.publish()

        # FIXME: add metadata to codebase release and verify that publish doesn't raise a ValidationError
        self.codebase_release.os = "Windows"
        self.assertRaises(ValidationError, lambda: self.codebase_release.publish())

        self.codebase_release.license = License.objects.create(name="0BSD", url="https://spdx.org/licenses/0BSD.html")
        self.assertRaises(ValidationError, lambda: self.codebase_release.publish())

        java, _created = ProgrammingLanguage.objects.get_or_create(name="Java")
        ReleaseLanguage.objects.create(
            programming_language=java,
            release=self.codebase_release,
            version="8",
        )
        self.codebase_release.publish()

        download_response = self.client.get(self.codebase_release.get_review_download_url())
        self.assertEqual(
            download_response.status_code,
            404,
            msg="Published model should not allow access to a review download URL",
        )
        response = self.client.post(self.codebase_release.regenerate_share_url, HTTP_ACCEPT="application/json")
        self.assertEqual(
            response.status_code,
            400,
            msg="Published model should not permit regeneration of a unique share URL",
        )


class CodebaseRenderPageTestCase(TestCase):
    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create()
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()
        self.codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)

    def test_list(self):
        response = self.client.get(reverse("library:codebase-list"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/html"))

    def test_git_page_keeps_html_and_actions_use_json(self):
        config = GitHubIntegrationConfiguration.for_site(Site.objects.get(is_default_site=True))
        config.approved_users.add(self.submitter)
        self.client.force_login(self.submitter)
        kwargs = {"identifier": self.codebase.identifier}
        response = self.client.get(reverse("library:codebase-git-remotes-list", kwargs=kwargs))
        self.assertContains(response, "Connect a GitHub repository")
        self.assertTrue(response["Content-Type"].startswith("text/html"))
        self.assertIn("Accept", response["Vary"])

        response = self.client.get(
            reverse("library:codebase-git-remotes-active-remote", kwargs=kwargs),
            HTTP_ACCEPT="text/html,application/xhtml+xml,*/*;q=0.8",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.accepted_renderer.format, "json")
        self.assertEqual(response.content, b"")


class CodebaseReleaseRenderPageTestCase(TestCase):
    def setUp(self):
        self.user_factory = UserFactory()
        self.submitter = self.user_factory.create()
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        contributor_factory = ContributorFactory(user=self.submitter)
        contributor = contributor_factory.create(user=self.submitter)

        self.codebase = codebase_factory.create(submitter=self.submitter)
        self.codebase_release = self.codebase.create_release(initialize=False)
        release_contributor_factory = ReleaseContributorFactory(codebase_release=self.codebase_release)
        release_contributor_factory.create(contributor=contributor)

    def test_detail(self):
        self.client.login(username=self.submitter.username, password=self.user_factory.password)
        response = self.client.get(
            reverse(
                "library:codebaserelease-detail",
                kwargs={
                    "identifier": self.codebase.identifier,
                    "version_number": self.codebase_release.version_number,
                },
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/html"))

    def test_shared_detail_still_renders_html(self):
        response = self.client.get(self.codebase_release.share_url, HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/html"))

    @patch("library.views.build_archive_download_response")
    def test_downloads_preserve_file_response_for_browsers(self, build_download):
        self.client.force_login(self.submitter)
        for url in (self.codebase_release.get_download_url(), self.codebase_release.get_review_download_url()):
            with self.subTest(url=url):
                build_download.return_value = HttpResponse(headers={"X-Accel-Redirect": "/library/internal/archive.zip"})
                response = self.client.get(url, HTTP_ACCEPT="text/html")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Accel-Redirect"], "/library/internal/archive.zip")


class ReleaseDownloadRestrictionTestCase(TestCase):
    def setUp(self):
        self.users = UserFactory()
        self.submitter = self.users.create()
        self.codebase = CodebaseFactory(self.submitter).create(title="Watershed Simulation", identifier="streamflow")
        self.release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        self.release.doi = f"{settings.DATACITE_PREFIX}/example"
        self.release.publish()

    def test_admin_can_find_available_published_release_by_reference(self):
        url = reverse("release_restriction_search")
        self.client.force_login(self.submitter)
        self.submitter.user_permissions.add(Permission.objects.get(codename="access_admin"))
        response = self.client.get(url, {"term": self.release.doi}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.users.create(is_superuser=True, is_staff=True))
        self.codebase.create_release(initialize=False, version_number="3.0.0")
        for term in ("simulation", "streamflow", self.release.doi, f"https://doi.org/{self.release.doi}"):
            with self.subTest(term=term):
                results = self.client.get(url, {"term": term}).json()["results"]
                self.assertEqual([item["id"] for item in results], [self.release.pk])
        ReleaseDownloadRestriction.objects.create(release=self.release)
        self.assertEqual(self.client.get(url, {"term": self.release.doi}).json()["results"], [])

    def test_admin_can_restrict_and_restore_the_same_archive(self):
        release = self.release
        release.refresh_from_db()
        original = CodebaseRelease.objects.filter(pk=release.pk).values().get()
        archive = release.get_fs_api().archivepath
        contents = archive.read_bytes()
        modified = archive.stat().st_mtime_ns
        create_url = reverse("library_releasedownloadrestriction_modeladmin_create")
        index_url = reverse("library_releasedownloadrestriction_modeladmin_index")
        data = {"release": release.pk, "reason": "Dataset rights are under review."}

        self.submitter.user_permissions.add(Permission.objects.get(codename="access_admin"))
        self.client.force_login(self.submitter)
        self.client.post(create_url, data)
        self.assertFalse(ReleaseDownloadRestriction.objects.exists())

        admin = self.users.create(is_superuser=True, is_staff=True)
        self.client.force_login(admin)
        self.assertRedirects(self.client.post(create_url, data), index_url, fetch_redirect_response=False)
        restriction = ReleaseDownloadRestriction.objects.get(release=release)
        self.client.logout()

        landing = self.client.get(self.codebase.get_absolute_url(), follow=True, HTTP_ACCEPT="text/html")
        self.assertRedirects(landing, release.get_absolute_url())
        self.assertContains(landing, "Dataset rights are under review.")
        self.assertContains(landing, release.doi)
        self.assertContains(landing, "name='citation_title'")
        self.assertNotContains(landing, 'data-cy="release-version"')

        for accept in ("text/html", "application/json"):
            response = self.client.get(release.get_download_url(), HTTP_ACCEPT=accept)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("X-Accel-Redirect", response)
        survey_url = reverse(
            "library:codebaserelease-request-download", args=[self.codebase.identifier, release.version_number]
        )
        survey = {"industry": "university", "reason": "research", "affiliation": None, "saveToProfile": False}
        response = self.client.post(survey_url, survey, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(release.downloads.exists())
        self.assertEqual(self.client.get(release.get_review_download_url()).status_code, 404)

        self.client.force_login(admin)
        delete_url = reverse("library_releasedownloadrestriction_modeladmin_delete", args=[restriction.pk])
        self.assertRedirects(self.client.post(delete_url), index_url, fetch_redirect_response=False)
        self.client.logout()
        response = self.client.post(survey_url, survey, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(release.downloads.count(), 1)
        self.assertIn("X-Accel-Redirect", self.client.get(release.get_download_url()))
        self.assertEqual(CodebaseRelease.objects.filter(pk=release.pk).values().get(), original)
        self.assertEqual(archive.stat().st_mtime_ns, modified)
        self.assertEqual(archive.read_bytes(), contents)


class RunNetLogoModelTestCase(TestCase):
    """Running a model exposes its source, so it has to be exactly as reachable as downloading the release"""

    MODEL = "to go\nend"

    def setUp(self):
        codebase = CodebaseFactory(UserFactory().create()).create()
        self.release = ReleaseSetup.setUpPublishableDraftRelease(codebase)
        netlogo, _ = ProgrammingLanguage.objects.get_or_create(name="NetLogo")
        ReleaseLanguage.objects.create(programming_language=netlogo, release=self.release)
        self.add_model("model.nlogo")
        self.public_url = reverse(
            "library:codebaserelease-netlogo-model", args=[codebase.identifier, self.release.version_number]
        )
        self.share_url = reverse("library:codebaserelease-share-netlogo-model", args=[self.release.share_uuid])

    def add_model(self, name):
        model = io.BytesIO(self.MODEL.encode())
        model.name = name
        self.release.get_fs_api().add(content=model, category=FileCategories.code)

    def assertRunnable(self, page_url, model_url):
        self.assertContains(self.client.get(page_url, HTTP_ACCEPT="text/html"), f'data-model-url="{model_url}"')
        response = self.client.get(model_url)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {"path": "model.nlogo", "nlogo": self.MODEL})

    def test_access_follows_the_release_through_review_publication_and_restriction(self):
        # like the review download, anyone with the share link can run an unpublished release
        self.assertRunnable(self.release.share_url, self.share_url)
        self.assertEqual(self.client.get(self.public_url).status_code, 404)

        self.release.publish()
        self.assertRunnable(self.release.get_absolute_url(), self.public_url)
        self.assertEqual(self.client.get(self.share_url).status_code, 404)

        ReleaseDownloadRestriction.objects.create(release=self.release)
        page = self.client.get(self.release.get_absolute_url(), HTTP_ACCEPT="text/html")
        self.assertNotContains(page, self.public_url)
        self.assertEqual(self.client.get(self.public_url).status_code, 403)

    def test_not_offered_when_the_model_is_ambiguous(self):
        self.add_model("other.nlogox")
        self.assertNotContains(self.client.get(self.release.share_url, HTTP_ACCEPT="text/html"), self.share_url)
        self.assertEqual(self.client.get(self.share_url).status_code, 404)

    def test_runtime_is_isolated_even_when_opened_directly(self):
        policy = self.client.get(reverse("library:netlogo-web"))["Content-Security-Policy"]
        self.assertIn("sandbox allow-scripts", policy)
        self.assertNotIn("allow-same-origin", policy)
        self.assertIn("default-src 'none'", policy)


class CodebaseSearchTestCase(TestCase):
    def setUp(self):
        user_factory = UserFactory()
        self.submitter = user_factory.create()
        codebase_factory = CodebaseFactory(submitter=self.submitter)
        self.codebase = codebase_factory.create()

    def test_search(self):
        response = self.client.get(
            reverse("library:codebase-list"),
            {"q": "fauna"},
        )
        self.assertEqual(response.status_code, 200)


class PeerReviewInvitationTestCase(ReviewSetup, ResponseStatusCodesMixin, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.setUpReviewData()

    def setUp(self):
        invitation_factory = PeerReviewInvitationFactory(editor=self.editor, reviewer=self.reviewer, review=self.review)
        self.invitation = invitation_factory.create()

    def reply(self, accepted, user=None):
        self.client.force_login(user or self.reviewer.member_profile.user)
        return self.client.post(
            reverse("library:peer-review-workspace-reply", kwargs={"slug": self.review.slug}), {"accepted": accepted}
        )

    def test_accept_invitation_multiple_times(self):
        self.assertEqual(self.reply(True).status_code, 200)
        self.assertEqual(self.reply(True).status_code, 200)
        self.invitation.refresh_from_db()
        self.assertTrue(self.invitation.accepted)
        self.assertEqual(self.invitation.feedback_set.count(), 1)

    def test_accept_after_decline(self):
        self.assertEqual(self.reply(False).status_code, 200)
        # candidate reviewers are allowed to decline again, and to accept after declining
        self.assertEqual(self.reply(False).status_code, 200)
        response = self.reply(True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["invitation"]["draft"], self.invitation.latest_feedback.pk)

    def test_only_the_invited_reviewer_can_reply(self):
        self.assertEqual(self.reply(True, user=self.submitter).status_code, 404)
        self.invitation.refresh_from_db()
        self.assertIsNone(self.invitation.accepted)

    def test_emailed_links_open_the_review_in_the_hub(self):
        url = self.invitation.get_absolute_url()
        self.assertTrue(self.client.get(url).url.startswith(reverse("account_login")))
        self.client.force_login(self.reviewer.member_profile.user)
        self.assertRedirects(self.client.get(url), hub_url(self.review, "reviewer"), fetch_redirect_response=False)
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        self.assertRedirects(self.client.get(url), hub_url(self.review, "editor"), fetch_redirect_response=False)
        self.client.force_login(self.submitter)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_review_link_opens_the_review_in_the_users_role(self):
        url = self.review.get_absolute_url()
        self.client.force_login(self.submitter)
        self.assertRedirects(self.client.get(url), hub_url(self.review, "author"), fetch_redirect_response=False)
        self.client.force_login(self.reviewer.member_profile.user)
        self.assertRedirects(self.client.get(url), hub_url(self.review, "reviewer"), fetch_redirect_response=False)
        self.client.force_login(self.editor.user)
        self.assertEqual(self.client.get(url).status_code, 404)
        assign_perm("library.change_peerreview", self.editor.user)
        self.assertRedirects(self.client.get(url), hub_url(self.review, "editor"), fetch_redirect_response=False)

    def test_resend_invitation(self):
        # date_sent field should be updated when resending an invitation
        date_sent = self.invitation.date_sent
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        response = self.client.post(
            f"/reviews/{self.review.slug}/editor/invitations/{self.invitation.slug}/resend_invitation/",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.invitation.refresh_from_db()
        self.assertGreater(self.invitation.date_sent, date_sent)

    def test_review_record_apis_cannot_bypass_workflows(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        response = self.client.post(
            f"/reviews/{self.review.slug}/editor/invitations/",
            {},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 405)

    def test_send_invitation_validates_reviewer_id(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        for data in ({}, {"id": None}, {"id": "invalid"}):
            response = self.client.post(
                f"/reviews/{self.review.slug}/editor/invitations/send_invitation/",
                json.dumps(data),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, 400)

    def test_send_invitation_uses_the_selected_reviewers_profile(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        candidate = self.user_factory.create(username="candidate")
        reviewer = PeerReviewer.objects.create(member_profile=candidate.member_profile)
        response = self.client.post(
            f"/reviews/{self.review.slug}/editor/invitations/send_invitation/",
            json.dumps(
                {
                    "id": reviewer.pk,
                    "member_profile": {"id": self.submitter.member_profile.pk},
                }
            ),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        invitation = self.review.invitation_set.get(reviewer=reviewer)
        self.assertEqual(invitation.candidate_reviewer_id, candidate.member_profile.pk)

    def test_cannot_invite_the_author_or_invite_twice(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        author = PeerReviewer.objects.create(member_profile=self.submitter.member_profile)
        release_author_user = self.user_factory.create(username="release-author")
        release_author = PeerReviewer.objects.create(member_profile=release_author_user.member_profile)
        self.review.codebase_release.submitter = release_author_user
        self.review.codebase_release.save(update_fields=["submitter"])
        for reviewer in (author, release_author, self.reviewer):
            response = self.client.post(
                f"/reviews/{self.review.slug}/editor/invitations/send_invitation/",
                json.dumps({"id": reviewer.pk}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.review.invitation_set.count(), 1)

    def test_closed_review_rejects_resends_and_invitation_responses(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        self.review.close(self.submitter.member_profile)
        sent_at = self.invitation.date_sent
        response = self.client.post(
            f"/reviews/{self.review.slug}/editor/invitations/{self.invitation.slug}/resend_invitation/",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.reply(True).status_code, 400)
        self.invitation.refresh_from_db()
        self.assertIsNone(self.invitation.accepted)
        self.assertEqual(self.invitation.date_sent, sent_at)

    def test_resend_url_must_name_the_invitation_review(self):
        assign_perm("library.change_peerreview", self.editor.user)
        self.client.force_login(self.editor.user)
        response = self.client.post(
            f"/reviews/00000000-0000-0000-0000-000000000000/editor/invitations/{self.invitation.slug}/resend_invitation/",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 404)

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()


class PeerReviewFeedbackTestCase(ReviewSetup, ResponseStatusCodesMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.setUpReviewData()
        invitation_factory = PeerReviewInvitationFactory(editor=cls.editor, reviewer=cls.reviewer, review=cls.review)
        cls.invitation = invitation_factory.create()

    def setUp(self):
        self.feedback = self.invitation.latest_feedback

    COMPLETE = dict(has_narrative_documentation=True, has_clean_code=True, is_runnable=True)

    def save_feedback(self, feedback, **data):
        self.client.force_login(self.reviewer.member_profile.user)
        url = reverse("library:peer-review-workspace-feedback", kwargs={"slug": self.review.slug})
        return self.client.post(url, {"feedback_id": feedback.pk, "reviewer_submitted": False, **data})

    def test_can_only_update_feedback_if_invitation_accepted(self):
        feedback = self.invitation.accept()
        self.assertEqual(self.save_feedback(feedback, runnable_comments="Runs fine in NetLogo 6").status_code, 200)
        self.invitation.decline()
        self.assertEqual(self.save_feedback(feedback, runnable_comments="Changed").status_code, 400)
        feedback.refresh_from_db()
        self.assertEqual(feedback.runnable_comments, "Runs fine in NetLogo 6")

    def test_submitting_feedback_requires_a_recommendation(self):
        feedback = self.invitation.accept()
        complete = dict(reviewer_submitted=True, **self.COMPLETE)
        response = self.save_feedback(feedback, **complete)
        self.assertEqual(response.status_code, 400)
        self.assertIn("recommendation", response.json())
        self.assertEqual(self.save_feedback(feedback, recommendation="accept", **complete).status_code, 200)
        feedback.refresh_from_db()
        self.assertTrue(feedback.reviewer_submitted)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, ReviewStatus.AWAITING_EDITOR_FEEDBACK)

    def test_cannot_update_feedback_on_complete_review(self):
        feedback = self.invitation.accept()
        self.review.set_complete_status(self.editor)
        data = PeerReviewerFeedbackReviewerForm(instance=feedback).initial
        form = PeerReviewerFeedbackReviewerForm(data.copy(), instance=feedback)
        self.assertFalse(form.is_valid())

    def test_feedback_is_read_only_while_the_author_revises(self):
        # another reviewer's feedback led the editor to request revisions
        feedback = self.invitation.accept()
        self.review.status = ReviewStatus.AWAITING_AUTHOR_CHANGES
        self.review.save(update_fields=["status"])
        self.assertIsNone(self.workspace(self.reviewer.member_profile.user, "reviewer").json()["invitation"]["draft"])
        response = self.save_feedback(feedback, recommendation="accept", reviewer_submitted=True, **self.COMPLETE)
        self.assertEqual(response.status_code, 400)
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, ReviewStatus.AWAITING_AUTHOR_CHANGES)

    def test_closed_feedback_is_locked_and_available_again_after_reopening(self):
        release = ReleaseSetup.setUpPublishableDraftRelease(self.codebase)
        self.review.codebase_release = release
        self.review.save(update_fields=["codebase_release"])
        feedback = self.invitation.accept()
        self.review.close(self.submitter.member_profile)
        with self.assertRaises(ValidationError):
            feedback.validate_editable()
        self.review.reopen(self.submitter.member_profile)
        response = self.workspace(self.reviewer.member_profile.user, "reviewer")
        self.assertEqual(response.json()["invitation"]["draft"], feedback.pk)
        self.assertEqual(self.invitation.feedback_set.count(), 1)

    def test_author_cannot_withdraw_once_feedback_is_submitted(self):
        feedback = self.invitation.accept()
        feedback.reviewer_submitted = True
        feedback.save(update_fields=["reviewer_submitted"])
        self.client.force_login(self.submitter)
        response = self.client.post(
            reverse("library:peer-review-workspace-withdraw", kwargs={"slug": self.review.slug})
        )
        self.assertEqual(response.status_code, 400)
        feedback.refresh_from_db()
        self.assertTrue(feedback.reviewer_submitted)
        self.review.refresh_from_db()
        self.assertFalse(self.review.closed)

    def test_feedback_url_must_match_its_invitation(self):
        self.invitation.accept()
        self.client.force_login(self.reviewer.member_profile.user)
        url = reverse(
            "library:peer-review-feedback-edit",
            kwargs={
                "slug": "00000000-0000-0000-0000-000000000000",
                "feedback_id": self.feedback.pk,
            },
        )
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_editorial_queue_is_limited_to_editors(self):
        self.client.force_login(self.reviewer.member_profile.user)
        slug = {"slug": self.review.slug}
        self.assertEqual(self.client.get(f"{reverse('library:peer-review-dashboard')}?view=editorial").status_code, 403)
        for params in ({}, {"role": "editor"}):
            self.assertEqual(self.client.get(reverse("library:peer-review-dashboard-data"), params).status_code, 403)
            url = reverse("library:peer-review-workspace", kwargs=slug)
            self.assertEqual(self.client.get(url, params).status_code, 403)
        decision = self.client.post(
            reverse("library:peer-review-workspace-decision", kwargs=slug), {"action": "close", "reason": "spam"}
        )
        self.assertEqual(decision.status_code, 403)
        self.review.refresh_from_db()
        self.assertFalse(self.review.closed)


class PeerReviewRoleVisibilityTestCase(ReviewSetup, TestCase):
    """Reviewers see only their own part of a review, and authors see the editor's letters but not the reviewers"""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.setUpReviewData()
        second = cls.user_factory.create(username="second-reviewer")
        cls.other_reviewer = PeerReviewer.objects.create(member_profile=second.member_profile)
        cls.outsider = cls.user_factory.create(username="outsider")
        assign_perm("library.change_peerreview", cls.editor.user)
        notes = {}
        for reviewer in (cls.reviewer, cls.other_reviewer):
            invitation = PeerReviewInvitationFactory(editor=cls.editor, reviewer=reviewer, review=cls.review).create()
            feedback = invitation.accept()
            name = reviewer.member_profile.user.username
            feedback.recommendation = "revise"
            feedback.private_reviewer_notes = f"private note from {name}"
            feedback.reviewer_submitted = True
            feedback.save()
            feedback.reviewer_completed()
            notes[name] = feedback
        decision = notes[cls.other_reviewer.member_profile.user.username]
        form = PeerReviewerFeedbackEditorForm(
            data={
                "action": "revisions",
                "notes_to_author": "Letter to the author about units",
                "private_editor_notes": "Editors only: a secret",
            },
            instance=decision,
            editor=cls.editor,
        )
        assert form.is_valid(), form.errors
        form.save()

    def test_only_editors_list_reviewers(self):
        url = reverse("library:peerreviewer-list")
        self.assertIn(self.client.get(url, HTTP_ACCEPT="application/json").status_code, (401, 403))
        self.client.force_login(self.reviewer.member_profile.user)
        self.assertEqual(self.client.get(url, HTTP_ACCEPT="application/json").status_code, 403)
        self.client.force_login(self.editor.user)
        self.assertEqual(self.client.get(url, HTTP_ACCEPT="application/json").status_code, 200)

    def test_reviewers_see_only_their_own_part(self):
        response = self.workspace(self.reviewer.member_profile.user, "reviewer")
        self.assertEqual(response.status_code, 200)
        own = self.reviewer.member_profile.user.username
        other = self.other_reviewer.member_profile
        self.assertEqual(
            {item["reviewerName"] for item in response.json()["feedback"]}, {self.reviewer.member_profile.name}
        )
        for hidden in (other.name, other.user.username, "Editors only: a secret", "Letter to the author"):
            self.assertNotContains(response, hidden)
        self.assertContains(response, f"private note from {own}")

    def test_authors_see_letters_but_not_reviewers(self):
        response = self.workspace(self.submitter, "author")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["feedback"], [])
        self.assertContains(response, "Letter to the author about units")
        for reviewer in (self.reviewer, self.other_reviewer):
            self.assertNotContains(response, reviewer.member_profile.name)
            self.assertNotContains(response, reviewer.member_profile.user.username)
        self.assertNotContains(response, "Editors only: a secret")

    def test_authors_cannot_find_reviews_by_reviewer(self):
        self.client.force_login(self.submitter)
        url = reverse("library:peer-review-dashboard-data")
        params = {"role": "author", "queue": "all"}
        self.assertEqual(self.client.get(url, params).json()["count"], 1)
        name = self.reviewer.member_profile.user.username
        self.assertEqual(self.client.get(url, {**params, "query": name}).json()["count"], 0)

    def test_authors_open_reviews_start_with_those_waiting_on_them(self):
        def review(**fields):
            release = self.codebase_factory.create().create_release(initialize=False)
            return PeerReview.objects.create(
                codebase_release=release, submitter=self.submitter.member_profile, **fields
            )

        waiting_on_reviewers = review(status=ReviewStatus.AWAITING_REVIEWER_FEEDBACK)
        waiting_on_author = review(status=ReviewStatus.AWAITING_AUTHOR_CHANGES)
        finished = [review(status=ReviewStatus.COMPLETE), review(closed=True)]
        self.client.force_login(self.submitter)
        data = self.client.get(reverse("library:peer-review-dashboard-data"), {"role": "author"}).json()
        slugs = [item["slug"] for item in data["results"]]
        # the newer review waiting on the author comes before the older one waiting on reviewers
        self.assertLess(slugs.index(str(waiting_on_author.slug)), slugs.index(str(waiting_on_reviewers.slug)))
        flags = [item["needsAction"] for item in data["results"]]
        self.assertEqual(flags, sorted(flags, reverse=True))
        for item in finished:
            self.assertNotIn(str(item.slug), slugs)
        self.assertEqual(data["count"], data["queueCounts"]["open"])

    def test_people_without_a_part_see_nothing(self):
        for role in ("reviewer", "author"):
            self.assertEqual(self.workspace(self.outsider, role).status_code, 404)
            url = reverse("library:peer-review-dashboard-data")
            self.assertEqual(self.client.get(url, {"role": role, "queue": "all"}).json()["count"], 0)

    def test_editor_workspace_handles_legacy_invitation_without_reviewer(self):
        invitation = self.review.invitation_set.get(reviewer=self.reviewer)
        type(invitation).objects.filter(pk=invitation.pk).update(reviewer=None)
        response = self.workspace(self.editor.user, "editor")
        self.assertEqual(response.status_code, 200)
        names = {item["reviewerName"] for item in response.json()["feedback"]}
        self.assertIn(self.reviewer.member_profile.name, names)


class GitHubWebhookTestCase(ResponseStatusCodesMixin, TestCase):
    def setUp(self):
        self.user_factory = UserFactory()
        self.user = self.user_factory.create()
        self.path = reverse("library:github-sync-webhook")
        self.secret = "test-secret"
        self.factory = RequestFactory()

    def _create_signed_request(self, payload, signature=None):
        body = json.dumps(payload).encode("utf-8")
        return self._create_signed_raw_request(body, signature=signature)

    def _create_signed_raw_request(self, body, signature=None, event="installation"):
        if signature is None:
            hash_object = hmac.new(self.secret.encode("utf-8"), msg=body, digestmod=hashlib.sha256)
            signature = f"sha256={hash_object.hexdigest()}"
        request = self.factory.post(
            self.path,
            data=body,
            content_type="application/json",
            HTTP_X_GITHUB_EVENT=event,
            HTTP_X_HUB_SIGNATURE_256=signature,
        )
        return request

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_installation_webhook_no_matching_social_account(self):
        # if the github account doesn't match a social account user nothing happens
        payload = {
            "action": "created",
            "installation": {"id": 12345},
            "sender": {"id": 99999, "login": "newuser"},
        }
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(GithubIntegrationAppInstallation.objects.count(), 0)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_installation_webhook_creates_installation(self):
        # if it does, it creates a installation object for them
        SocialAccount.objects.create(
            user=self.user,
            provider="github",
            uid="54321",
        )
        payload = {
            "action": "created",
            "installation": {"id": 12345},
            "sender": {"id": 54321, "login": "testuser"},
        }
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GithubIntegrationAppInstallation.objects.count(), 1)
        installation = GithubIntegrationAppInstallation.objects.first()
        self.assertEqual(installation.user, self.user)
        self.assertEqual(installation.installation_id, 12345)
        self.assertEqual(installation.github_login, "testuser")

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_installation_webhook_updates_existing_installation(self):
        # re-installing the app on a user acc that already has the link will update the existing installation object
        SocialAccount.objects.create(
            user=self.user,
            provider="github",
            uid="54321",
        )
        GithubIntegrationAppInstallation.objects.create(
            user=self.user,
            installation_id=11111,
            github_user_id=54321,
            github_login="testuser",
        )
        payload = {
            "action": "created",
            "installation": {"id": 22222},
            "sender": {"id": 54321, "login": "testuser-renamed"},
        }
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GithubIntegrationAppInstallation.objects.count(), 1)
        installation = GithubIntegrationAppInstallation.objects.first()
        self.assertEqual(installation.installation_id, 22222)
        self.assertEqual(installation.github_login, "testuser-renamed")

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_bad_signature(self):
        # requests with a bad signature should be rejected
        payload = {"action": "created"}
        request = self._create_signed_request(payload, signature="sha256=bad-sig")
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 403)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_malformed_installation_payload_invalid_json(self):
        request = self._create_signed_raw_request(b"{not-json")
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 400)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_malformed_installation_payload_missing_sender(self):
        payload = {"action": "created", "installation": {"id": 12345}}
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 400)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_malformed_installation_payload_missing_installation_id(self):
        payload = {
            "action": "created",
            "installation": {},
            "sender": {"id": 54321, "login": "testuser"},
        }
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 400)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_missing_signature_header_returns_403(self):
        # requests that omit the signature header entirely must be rejected
        body = json.dumps({"action": "created"}).encode("utf-8")
        request = self.factory.post(
            self.path,
            data=body,
            content_type="application/json",
            HTTP_X_GITHUB_EVENT="installation",
            # deliberately no HTTP_X_HUB_SIGNATURE_256
        )
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 403)

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_installation_webhook_deletes_installation(self):
        # action=deleted removes the installation record matched by user (via social account uid),
        # NOT by installation_id — the id in the payload is parsed but unused by the delete path.
        SocialAccount.objects.create(
            user=self.user,
            provider="github",
            uid="54321",
        )
        GithubIntegrationAppInstallation.objects.create(
            user=self.user,
            installation_id=12345,
            github_user_id=54321,
            github_login="testuser",
        )
        # use a mismatched installation id to confirm deletion is keyed on user, not installation_id
        payload = {
            "action": "deleted",
            "installation": {"id": 99999},
            "sender": {"id": 54321, "login": "testuser"},
        }
        request = self._create_signed_request(payload)
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GithubIntegrationAppInstallation.objects.filter(user=self.user).exists())

    @override_settings(GITHUB_INTEGRATION_APP_WEBHOOK_SECRET="test-secret")
    def test_non_installation_event_returns_202(self):
        # unrecognised event types should be acknowledged but ignored
        body = json.dumps({"action": "opened"}).encode("utf-8")
        request = self._create_signed_raw_request(body, event="pull_request")
        response = github_sync_webhook(request)
        self.assertEqual(response.status_code, 202)


def tearDownModule():
    shutil.rmtree(settings.LIBRARY_ROOT, ignore_errors=True)
