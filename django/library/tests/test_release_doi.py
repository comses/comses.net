from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from core.tests.base import UserFactory
from curator.management.commands.doi_mint_parent_codebases import mint_parent_codebases
from datacite.errors import DataCiteNotFoundError
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from requests.exceptions import Timeout

from library.doi import RELEASE_CLAIM_LEASE, DataCiteApi
from library.models import CodebaseRelease
from library.tasks import schedule_mint_public_doi
from library.tests.base import CodebaseFactory


class ReleaseDoiRegistrationTests(TransactionTestCase):
    def setUp(self):
        factory = CodebaseFactory(UserFactory().create(first_name="Alex", last_name="Modeler"))
        self.release = factory.create_published_release(factory.create())
        self.release.peer_reviewed = True
        self.release.save(update_fields=["peer_reviewed"], rebuild_metadata=False)
        self.registry = self.enterContext(patch("library.doi.DataCiteRESTClient", autospec=True)).return_value
        self.enterContext(patch.object(DataCiteApi, "is_datacite_available", return_value=True))
        self.api = DataCiteApi(dry_run=False)

    def mint(self):
        return self.api.mint_public_doi(CodebaseRelease.objects.get(pk=self.release.pk))

    def test_concurrent_mints_leave_release_editable(self):
        posting = Event()
        resume = Event()

        def post(payload, url, doi):
            self.assertFalse(connection.in_atomic_block)
            posting.set()
            self.assertTrue(resume.wait(timeout=15))
            return doi

        def worker():
            try:
                return self.mint()
            finally:
                connections.close_all()

        self.registry.public_doi.side_effect = post
        self.registry.get_metadata.side_effect = DataCiteNotFoundError()
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(worker)
            try:
                self.assertTrue(posting.wait(timeout=15))
                claim, ok = self.mint()
                self.assertFalse(ok)
                self.assertEqual(claim.http_status, 102)
                self.assertIsNone(CodebaseRelease.objects.get(pk=self.release.pk).doi)
                self.release.release_notes = "Edited during registration"
                self.release.save()
            finally:
                resume.set()
            completed, ok = first.result(timeout=15)
        self.assertTrue(ok)
        self.assertEqual(claim.pk, completed.pk)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, claim.doi)
        self.assertEqual(self.release.release_notes.raw, "Edited during registration")
        again, ok = self.mint()
        self.assertTrue(ok)
        self.assertEqual(again.pk, completed.pk)
        self.registry.public_doi.assert_called_once()
        self.assertEqual(self.release.datacite_logs.count(), 1)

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
        result, ok = schedule_mint_public_doi.call_local(self.release.pk)
        self.assertTrue(ok)
        self.assertEqual(result.pk, claim.pk)
        self.assertEqual(result.http_status, 200)
        self.release.refresh_from_db()
        self.assertEqual(self.release.doi, claim.doi)
        self.registry.get_metadata.assert_called_once_with(claim.doi)
        self.registry.public_doi.assert_called_once()

    def test_expired_claim_reuses_doi_when_registry_has_no_record(self):
        self.registry.public_doi.side_effect = Timeout()
        with self.assertRaises(Timeout):
            self.mint()
        claim = self.release.datacite_logs.get()
        self.release.datacite_logs.update(timestamp=timezone.now() - RELEASE_CLAIM_LEASE)
        self.registry.get_metadata.side_effect = DataCiteNotFoundError()
        self.registry.public_doi.side_effect = lambda payload, url, doi: doi
        result, ok = self.mint()
        self.assertTrue(ok)
        self.assertEqual(result.pk, claim.pk)
        self.assertEqual([c.kwargs["doi"] for c in self.registry.public_doi.call_args_list], [claim.doi, claim.doi])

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
        self.release.doi = "10.1234/existing"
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
        self.release.save()
        parent = self.release.codebase
        parent.doi = "10.1234/existing-parent"
        parent.save()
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
