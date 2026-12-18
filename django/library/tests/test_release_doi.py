import csv
import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import chdir
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from core.tests.base import UserFactory
from curator.management.commands.doi_mint_parent_codebases import mint_parent_codebases
from datacite.errors import DataCiteForbiddenError, DataCiteNotFoundError
from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from requests import Response
from requests.exceptions import Timeout
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from library.doi import DOI_CLAIM_LEASE, DataCiteApi, RegistrationClient
from library.metadata import CodeMetaConverter
from library.models import Codebase, CodebaseRelease, DataCiteAction
from library.tasks import schedule_mint_public_doi
from library.tests.base import CodebaseFactory


class ReleaseDoiRegistrationTests(TransactionTestCase):
    def setUp(self):
        factory = CodebaseFactory(UserFactory().create(first_name="Alex", last_name="Modeler"))
        self.release = factory.create_published_release(factory.create())
        self.release.peer_reviewed = True
        self.release.save(update_fields=["peer_reviewed"], rebuild_metadata=False)
        self.registry = self.enterContext(patch("library.doi.RegistrationClient", autospec=True)).return_value
        self.enterContext(patch.object(DataCiteApi, "is_datacite_available", return_value=True))
        self.api = DataCiteApi(dry_run=False)

    def mint(self):
        return self.api.mint_public_doi(CodebaseRelease.objects.get(pk=self.release.pk))

    def assert_concurrent_mints(self, item, field, correction, action):
        def mint():
            return self.api.mint_public_doi(type(item).objects.get(pk=item.pk))

        posting = Event()
        resume = Event()

        def post(payload, url, doi):
            self.assertFalse(connection.in_atomic_block)
            posting.set()
            self.assertTrue(resume.wait(timeout=15))
            return doi

        def worker():
            try:
                return mint()
            finally:
                connections.close_all()

        self.registry.public_doi.side_effect = post
        self.registry.get_metadata.side_effect = DataCiteNotFoundError()
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(worker)
            try:
                self.assertTrue(posting.wait(timeout=15))
                claim, ok = mint()
                self.assertFalse(ok)
                self.assertEqual(claim.http_status, 102)
                self.assertIsNone(type(item).objects.get(pk=item.pk).doi)
                setattr(item, field, correction)
                item.save()
            finally:
                resume.set()
            completed, ok = first.result(timeout=15)
        self.assertTrue(ok)
        self.assertEqual(claim.pk, completed.pk)
        item.refresh_from_db()
        self.assertEqual(item.doi, claim.doi)
        again, ok = mint()
        self.assertTrue(ok)
        self.assertEqual(again.pk, completed.pk)
        self.assertEqual(completed.action, action)
        self.assertEqual(self.registry.public_doi.call_args.kwargs, {"url": item.comses_permanent_url, "doi": item.doi})
        self.registry.public_doi.assert_called_once()
        self.assertEqual(item.datacite_logs.count(), 1)

    def test_concurrent_mints_leave_release_editable(self):
        self.assert_concurrent_mints(
            self.release, "release_notes", "Edited during registration", DataCiteAction.CREATE_RELEASE_DOI
        )
        self.assertEqual(self.release.release_notes.raw, "Edited during registration")

    def test_release_doi_finalization_waits_for_codebase_edit(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks and lock diagnostics")

        parent = self.release.codebase
        snapshot_ready = Event()
        resume_edit = Event()
        registration_pid = Future()
        convert_release = CodeMetaConverter.convert_release

        def hold_snapshot(release):
            snapshot = convert_release(release)
            if release.pk == self.release.pk and not release.doi:
                snapshot_ready.set()
                self.assertTrue(resume_edit.wait(timeout=15))
            return snapshot

        def edit_codebase():
            try:
                client = APIClient()
                client.force_authenticate(parent.submitter)
                return client.patch(
                    parent.get_absolute_url(),
                    {"title": "Corrected title"},
                    format="json",
                    HTTP_ACCEPT="application/json",
                )
            finally:
                connections.close_all()

        def register(payload, url, doi):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                registration_pid.set_result(cursor.fetchone()[0])
            return doi

        def mint_release_doi():
            try:
                return self.mint()
            finally:
                connections.close_all()

        self.registry.public_doi.side_effect = register
        with (
            patch.object(CodeMetaConverter, "convert_release", side_effect=hold_snapshot),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            edit = pool.submit(edit_codebase)
            try:
                self.assertTrue(snapshot_ready.wait(timeout=10))
                mint = pool.submit(mint_release_doi)
                pid = registration_pid.result(timeout=10)
                # Advance once PostgreSQL confirms finalization is blocked, or once
                # an unlocked finalization has already committed its DOI.
                deadline = monotonic() + 5
                while not mint.done():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [pid])
                        if cursor.fetchone()[0]:
                            break
                    self.assertLess(monotonic(), deadline, "DOI finalization neither blocked nor completed")
                    sleep(0.01)
            finally:
                resume_edit.set()
            response = edit.result(timeout=10)
            self.assertEqual(response.status_code, 200, response.data)
            completed, ok = mint.result(timeout=10)

        self.assertTrue(ok)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, completed.doi)
        self.assertEqual(self.release.codemeta_snapshot["@id"], f"https://doi.org/{completed.doi}")
        self.assertEqual(self.release.codemeta_snapshot["name"], "Corrected title")

    def test_concurrent_concept_mints_leave_codebase_editable(self):
        parent = self.release.codebase
        self.assert_concurrent_mints(parent, "title", "Corrected concept title", DataCiteAction.CREATE_CODEBASE_DOI)
        self.assertEqual(parent.title, "Corrected concept title")
        self.assertIn(parent.doi, parent.codemeta_snapshot["identifier"])
        self.assertEqual(parent.codemeta_snapshot["name"], parent.title)
        self.release.refresh_from_db()
        self.assertIsNone(self.release.doi)
        self.assertFalse(self.release.datacite_logs.exists())

    def test_parent_command_recovers_concept_doi_after_timeout(self):
        version_doi = f"{settings.DATACITE_PREFIX}/version"
        self.release.doi = version_doi
        self.release.save()
        parent = self.release.codebase
        remote = {}

        def accept_then_timeout(payload, url, doi):
            self.assertFalse(connection.in_atomic_block)
            remote[doi] = {"url": url, "state": "findable"}
            raise Timeout("response lost after concept registration")

        self.registry.public_doi.side_effect = accept_then_timeout
        self.registry.get_metadata.side_effect = remote.__getitem__
        with self.assertRaises(Timeout):
            mint_parent_codebases(interactive=False, dry_run=False)
        claim = parent.datacite_logs.get()
        self.assertIsNone(Codebase.objects.get(pk=parent.pk).doi)
        self.assertEqual(remote[claim.doi]["url"], parent.comses_permanent_url)
        with patch.object(CodeMetaConverter, "_convert_codebase", side_effect=ValueError("conversion failed")):
            mint_parent_codebases(interactive=False, dry_run=False)
        claim.refresh_from_db()
        self.assertEqual(claim.http_status, 102)
        self.assertIsNone(Codebase.objects.get(pk=parent.pk).doi)

        mint_parent_codebases(interactive=False, dry_run=False)
        parent.refresh_from_db()
        claim.refresh_from_db()
        self.assertEqual(parent.doi, claim.doi)
        self.assertEqual(claim.http_status, 200)
        self.assertEqual(claim.action, DataCiteAction.CREATE_CODEBASE_DOI)
        self.assertEqual(parent.datacite_logs.count(), 1)
        self.assertEqual([entry.args for entry in self.registry.get_metadata.call_args_list], [(parent.doi,)] * 2)
        self.registry.public_doi.assert_called_once()
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, version_doi)

    def test_batch_defers_release_while_concept_registration_is_pending(self):
        parent = self.release.codebase
        self.registry.public_doi.side_effect = Timeout()
        with self.assertRaises(Timeout):
            self.api.mint_public_doi(parent)
        self.registry.get_metadata.side_effect = DataCiteNotFoundError()
        # The batch writes its failed-item report in the current working directory.
        with TemporaryDirectory() as tmp, chdir(tmp):
            self.api.mint_pending_dois()
        self.release.refresh_from_db()
        self.assertIsNone(self.release.doi)
        self.assertFalse(self.release.datacite_logs.exists())
        self.assertEqual(parent.datacite_logs.count(), 1)
        self.registry.public_doi.assert_called_once()

    def test_batch_reports_failed_sibling_updates_and_continues(self):
        factory = CodebaseFactory(self.release.submitter)
        other = factory.create_published_release(factory.create())
        other.peer_reviewed = True
        other.save(update_fields=["peer_reviewed"], rebuild_metadata=False)

        siblings = {}
        for release in (self.release, other):
            parent = release.codebase
            parent.doi = f"{settings.DATACITE_PREFIX}/parent-{parent.pk}"
            parent.save()
            siblings[release] = parent.create_release(
                initialize=False,
                version_number="2.0.0",
                status=CodebaseRelease.Status.PUBLISHED,
                doi=f"{settings.DATACITE_PREFIX}/sibling-{release.pk}",
                first_published_at=timezone.now(),
                last_published_on=timezone.now(),
            )

        def update(doi, payload):
            if any(sibling.doi == doi for sibling in siblings.values()):
                raise DataCiteNotFoundError("Sibling metadata unavailable")

        self.registry.put_doi.side_effect = update
        self.registry.public_doi.side_effect = lambda payload, url, doi: doi
        with TemporaryDirectory() as tmp, chdir(tmp):
            self.api.mint_pending_dois()
            with open("mint_pending_dois__invalid_pending_releases.csv", newline="") as report:
                rows = list(csv.DictReader(report))

        self.assertCountEqual([row["release_id"] for row in rows], [str(release.pk) for release in siblings])
        rows_by_release = {row["release_id"]: row for row in rows}
        for release, sibling in siblings.items():
            row = rows_by_release[str(release.pk)]
            self.assertEqual(row["status_code"], "404")
            self.assertIn(f"next release id {sibling.pk} ", row["message"])
            self.assertIn("Sibling metadata unavailable", row["message"])
            release.refresh_from_db()
            self.assertTrue(release.doi)

    def test_timeout_after_remote_success_reconciles_claim(self):
        remote = {}

        def post(payload, url, doi):
            remote[doi] = dict(payload, url=url, state="findable")
            raise Timeout("response lost after registration")

        self.registry.public_doi.side_effect = post
        self.registry.get_metadata.side_effect = remote.__getitem__
        with self.assertRaises(Timeout):
            schedule_mint_public_doi.call_local(self.release.pk)
        claim = self.release.datacite_logs.get()
        self.assertIsNone(CodebaseRelease.objects.get(pk=self.release.pk).doi)
        with self.assertRaisesRegex(ValidationError, "pending DOI registration"):
            self.release.unpublish()
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        self.assertEqual(self.release.codebase.latest_version_id, self.release.pk)

        result, ok = schedule_mint_public_doi.call_local(self.release.pk)
        self.assertTrue(ok)
        self.assertEqual(result.pk, claim.pk)
        self.assertEqual(result.http_status, 200)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, claim.doi)
        self.registry.get_metadata.assert_called_once_with(claim.doi)
        self.registry.public_doi.assert_called_once()

        self.release.unpublish()
        self.release.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertEqual(self.release.doi, claim.doi)

    def registration_response(self, status, message, media_type="application/vnd.api+json"):
        response = Response()
        response.status_code = status
        response.headers["Content-Type"] = media_type
        response._content = json.dumps({"errors": [{"status": str(status), "title": message}]}).encode()
        return response

    def use_registration_transport(self):
        client = RegistrationClient("test", "test", settings.DATACITE_PREFIX, test_mode=True)
        self.api.datacite_client = client
        return self.enterContext(patch.object(client, "_create_request")).return_value

    def test_retry_after_rejected_post_reuses_reserved_doi(self):
        transport = self.use_registration_transport()
        transport.post.return_value = self.registration_response(422, "Invalid metadata")
        rejected, ok = self.mint()
        self.assertFalse(ok)
        self.assertEqual(rejected.http_status, 422)
        self.assertFalse(self.release.datacite_logs.filter(http_status=102).exists())
        self.release.release_notes = "Corrected metadata"
        self.release.save()
        transport.post.return_value.status_code = 201
        transport.post.return_value._content = json.dumps({"data": {"id": rejected.doi}}).encode()
        accepted, ok = self.mint()
        self.assertTrue(ok)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, rejected.doi)
        self.assertEqual(accepted.doi, rejected.doi)
        self.assertEqual(
            [json.loads(c.kwargs["body"])["data"]["attributes"]["doi"] for c in transport.post.call_args_list],
            [rejected.doi] * 2,
        )
        self.assertTrue(self.release.datacite_logs.filter(pk=rejected.pk, http_status=422).exists())

    def test_rejected_lookup_keeps_ambiguous_claim_pending(self):
        self.registry.public_doi.side_effect = Timeout()
        with self.assertRaises(Timeout):
            self.mint()
        claim = self.release.datacite_logs.get()
        self.registry.get_metadata.side_effect = DataCiteForbiddenError("lookup forbidden")
        log, ok = self.mint()
        self.assertFalse(ok)
        self.assertEqual(log.http_status, 403)
        claim.refresh_from_db()
        self.assertEqual(claim.http_status, 102)
        with self.assertRaisesRegex(ValidationError, "pending DOI registration"):
            self.release.unpublish()
        self.registry.public_doi.assert_called_once()

    def test_definitive_post_rejection_allows_withdrawal(self):
        transport = self.use_registration_transport()
        transport.post.return_value = self.registration_response(400, "Invalid metadata")
        rejected, ok = self.mint()
        self.assertFalse(ok)
        self.assertEqual(rejected.http_status, 400)
        self.release.unpublish()
        self.release.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertIsNone(self.release.doi)

    def test_ambiguous_http_errors_keep_the_reservation(self):
        transport = self.use_registration_transport()
        for status, media_type in (
            (401, "application/vnd.api+json"),
            (403, "application/vnd.api+json"),
            (429, "application/vnd.api+json"),
            (400, "text/html"),
            (400, "application/vnd.api+json"),
        ):
            with self.subTest(status=status):
                transport.post.return_value = self.registration_response(status, "Access denied", media_type)
                log, ok = self.mint()
                self.assertFalse(ok)
                self.assertEqual(log.http_status, status)
                self.assertTrue(self.release.datacite_logs.filter(http_status=102, doi=log.doi).exists())
                with self.assertRaisesRegex(ValidationError, "pending DOI registration"):
                    self.release.unpublish()
                self.release.datacite_logs.all().delete()

    def test_rate_limit_retries_without_releasing_the_claim(self):
        transport = self.use_registration_transport()
        transport.post.return_value = self.registration_response(429, "Too many requests")
        with patch("library.doi.DataCiteApi", return_value=self.api), self.assertRaisesRegex(RuntimeError, "pending"):
            schedule_mint_public_doi.call_local(self.release.pk)
        self.assertTrue(self.release.datacite_logs.filter(http_status=102).exists())

    def test_conflict_after_timeout_reconciles_the_original_claim(self):
        transport = self.use_registration_transport()
        transport.post.side_effect = [Timeout(), self.registration_response(422, "DOI already exists")]
        with self.assertRaises(Timeout):
            self.mint()
        claim = self.release.datacite_logs.get()
        self.release.datacite_logs.update(timestamp=timezone.now() - DOI_CLAIM_LEASE)
        found = Response()
        found.status_code = 200
        attributes = {"url": self.release.comses_permanent_url, "state": "findable"}
        found._content = json.dumps({"data": {"attributes": attributes}}).encode()
        transport.get.side_effect = [self.registration_response(404, "Missing"), found]
        result, ok = self.mint()
        self.assertTrue(ok)
        self.assertEqual(result.pk, claim.pk)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, claim.doi)
        self.assertEqual(transport.get.call_count, 2)

    def test_expired_claim_reuses_doi_when_registry_has_no_record(self):
        self.registry.public_doi.side_effect = Timeout()
        with self.assertRaises(Timeout):
            self.mint()
        claim = self.release.datacite_logs.get()
        self.release.datacite_logs.update(timestamp=timezone.now() - DOI_CLAIM_LEASE)
        self.registry.get_metadata.side_effect = DataCiteNotFoundError()
        self.registry.public_doi.side_effect = lambda payload, url, doi: doi
        result, ok = self.mint()
        self.assertTrue(ok)
        self.assertEqual(result.pk, claim.pk)
        self.assertEqual([c.kwargs["doi"] for c in self.registry.public_doi.call_args_list], [claim.doi, claim.doi])

    def test_local_codemeta_failure_retries_same_registered_doi(self):
        original_snapshot = self.release.codemeta_snapshot
        remote = {}

        def register(payload, url, doi):
            remote[doi] = {"url": url, "state": "findable"}
            return doi

        self.registry.public_doi.side_effect = register
        self.registry.get_metadata.side_effect = remote.__getitem__
        with (
            patch.object(CodeMetaConverter, "license_to_creative_work", side_effect=ValueError("conversion failed")),
            self.assertRaisesRegex(RuntimeError, "Local CodeMeta generation must be retried"),
        ):
            schedule_mint_public_doi.call_local(self.release.pk)

        claim = self.release.datacite_logs.get()
        self.assertEqual(claim.http_status, 102)
        self.release.refresh_from_db()
        self.assertIsNone(self.release.doi)
        self.assertEqual(self.release.codemeta_snapshot, original_snapshot)

        completed, ok = schedule_mint_public_doi.call_local(self.release.pk)
        self.assertTrue(ok)
        self.assertEqual(completed.pk, claim.pk)
        self.assertEqual(completed.http_status, 200)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, claim.doi)
        self.assertEqual(self.release.codemeta_snapshot["@id"], f"https://doi.org/{claim.doi}")
        self.assertEqual(self.release.datacite_logs.count(), 1)
        self.registry.get_metadata.assert_called_once_with(claim.doi)
        self.registry.public_doi.assert_called_once()

    def test_conflicting_remote_target_is_never_adopted(self):
        self.registry.public_doi.side_effect = Timeout()
        with self.assertRaises(Timeout):
            self.mint()
        self.registry.get_metadata.return_value = {"url": "https://example.org/other", "state": "findable"}
        log, ok = self.mint()
        self.assertFalse(ok)
        self.assertIn("expected public release", log.message)
        self.release.refresh_from_db()
        self.assertIsNone(self.release.doi)
        self.registry.public_doi.assert_called_once()

    def test_existing_doi_without_log_is_preserved(self):
        self.release.doi = f"{settings.DATACITE_PREFIX}/existing"
        self.release.save()
        result, ok = self.mint()
        self.assertTrue(ok)
        self.assertEqual(result.doi, self.release.doi)
        self.registry.public_doi.assert_not_called()
        self.registry.get_metadata.assert_not_called()
        self.assertFalse(self.release.datacite_logs.exists())

    def test_dry_run_creates_no_claim(self):
        _, ok = DataCiteApi(dry_run=True).mint_public_doi(self.release)
        self.assertTrue(ok)
        self.assertFalse(self.release.datacite_logs.exists())
        self.registry.public_doi.assert_not_called()

    def test_parent_doi_command_preserves_legacy_release_identifier(self):
        self.release.doi = "2286.0/legacy"
        self.release.save(rebuild_metadata=False, update_fields=["doi"])
        parent = self.release.codebase
        parent.doi = "10.1234/existing-parent"
        parent.save(rebuild_metadata=False, update_fields=["doi"])
        with patch.object(DataCiteApi, "mint_public_doi") as mint:
            mint_parent_codebases(interactive=False, dry_run=False)
        mint.assert_not_called()
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, "2286.0/legacy")

    def test_release_that_lost_eligibility_cannot_claim(self):
        CodebaseRelease.objects.filter(pk=self.release.pk).update(peer_reviewed=False)
        with self.assertRaisesRegex(ValueError, "eligible"):
            self.api.mint_public_doi(self.release)
        self.assertFalse(self.release.datacite_logs.exists())
        self.registry.public_doi.assert_not_called()
