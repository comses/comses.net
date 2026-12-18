import hashlib
import json
from io import StringIO
from unittest.mock import patch
from zipfile import ZipFile

import bagit
import yaml
from core.tests.base import UserFactory
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from library.fs import FileCategories
from library.metadata import CodeMetaConverter
from library.models import OS
from library.tasks import update_fs_release_metadata
from library.tests.base import CodebaseFactory, ReleaseSetup


class PublishedMetadataEditTests(TestCase):
    def setUp(self):
        self.owner = UserFactory().create(first_name="Alex", last_name="Modeler")
        self.parent = CodebaseFactory(submitter=self.owner).create()
        self.release = ReleaseSetup.setUpPublishableDraftRelease(self.parent)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.url = self.release.get_absolute_url()

    def test_workflow_fields_are_server_owned(self):
        fields = {"doi": "10.1234/incorrect", "status": "published", "peerReviewed": True}
        for suffix in ("", "?edit"):
            response = self.client.patch(self.url + suffix, fields, format="json", HTTP_ACCEPT="application/json")
            self.assertEqual(response.status_code, 200, response.data)
            self.release.refresh_from_db()
            self.assertIsNone(self.release.doi)
            self.assertFalse(self.release.peer_reviewed)
            self.assertFalse(self.release.is_published)

    def test_failed_codemeta_refresh_rolls_back_release_and_codebase_edits(self):
        doi = f"{settings.DATACITE_PREFIX}/published"
        self.release.doi = doi
        self.release.save()
        self.release.publish()
        original = self.client.get(self.url, HTTP_ACCEPT="application/ld+json").json()
        self.assertEqual(original["@id"], f"https://doi.org/{doi}")
        self.assertEqual(original["version"], self.release.version_number)
        archive = self.release.get_fs_api().archivepath
        archive_digest = hashlib.sha256(archive.read_bytes()).digest()
        original_notes = self.release.release_notes.raw
        original_title = self.parent.title

        with (
            patch(
                "library.metadata.CodeMetaConverter.license_to_creative_work", side_effect=ValueError("internal error")
            ),
            self.captureOnCommitCallbacks(execute=False) as callbacks,
        ):
            response = self.client.patch(
                self.url, {"releaseNotes": "Corrected notes"}, format="json", HTTP_ACCEPT="application/json"
            )
            parent_response = self.client.patch(
                self.parent.get_absolute_url(),
                {"title": "Corrected title"},
                format="json",
                HTTP_ACCEPT="application/json",
            )
        for failed_response in (response, parent_response):
            self.assertEqual(failed_response.status_code, 400, failed_response.data)
            errors = " ".join(failed_response.json()["nonFieldErrors"])
            self.assertIn("Contact CoMSES support", errors)
            self.assertIn(failed_response.headers["X-Request-ID"], errors)
            self.assertNotIn("internal error", errors)
        self.assertEqual(callbacks, [])
        self.release.refresh_from_db()
        self.parent.refresh_from_db()
        self.assertEqual(self.release.release_notes.raw, original_notes)
        self.assertEqual(self.parent.title, original_title)
        self.assertEqual(self.release.codemeta_snapshot, original)
        self.assertEqual(self.client.get(self.url, HTTP_ACCEPT="application/ld+json").json(), original)
        self.assertEqual(hashlib.sha256(archive.read_bytes()).digest(), archive_digest)

        with (
            patch("library.tasks.update_fs_release_metadata", side_effect=update_fs_release_metadata.call_local),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                self.url, {"releaseNotes": "Corrected notes"}, format="json", HTTP_ACCEPT="application/json"
            )
            self.assertEqual(response.status_code, 200, response.data)
        with ZipFile(archive) as package:
            refreshed = json.loads(package.read("codemeta.json"))
        self.assertEqual(refreshed["releaseNotes"], "Corrected notes")
        self.assertEqual(refreshed["@id"], original["@id"])

    def test_failed_codemeta_conversion_blocks_first_publication(self):
        draft = self.release.codemeta_snapshot
        self.assertNotIn("@id", draft)
        archive = self.release.get_fs_api().archivepath
        with patch(
            "library.metadata.CodeMetaConverter.license_to_creative_work", side_effect=ValueError("conversion failed")
        ):
            response = self.client.post(
                self.url + "publish/",
                {"versionNumber": self.release.version_number},
                format="json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("Could not generate valid citation metadata", str(response.data))
        self.release.refresh_from_db()
        self.parent.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertIsNone(self.release.first_published_at)
        self.assertFalse(self.parent.live)
        self.assertEqual(self.release.codemeta_snapshot, draft)
        self.assertFalse(archive.exists())
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url, HTTP_ACCEPT="application/ld+json").status_code, (403, 404))

    def test_publication_saves_exactly_the_snapshot_validated_in_preflight(self):
        convert = CodeMetaConverter.convert_release
        snapshots = []
        version = "1.2.3"

        def observe_preflight(candidate):
            self.assertTrue(candidate.is_published)
            self.assertEqual(candidate.version_number, version)
            self.assertFalse(self.parent.releases.get(pk=self.release.pk).is_published)
            self.assertIsNotNone(candidate.last_published_on)
            codemeta = convert(candidate)
            snapshots.append(codemeta.dict(serialize=True))
            return codemeta

        with patch.object(CodeMetaConverter, "convert_release", side_effect=observe_preflight) as preflight:
            response = self.client.post(
                self.url + "publish/", {"versionNumber": version}, format="json", HTTP_ACCEPT="application/json"
            )
        self.assertEqual(response.status_code, 200, response.data)
        preflight.assert_called_once()
        self.release.refresh_from_db()
        self.assertEqual(self.release.codemeta_snapshot, snapshots[0])
        with ZipFile(self.release.get_fs_api().archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json")), snapshots[0])

    def test_publication_checks_version_before_conversion(self):
        with patch.object(CodeMetaConverter, "convert_release") as convert:
            for payload in ({}, {"versionNumber": "1.2.3-rc.1"}):
                with self.subTest(payload=payload):
                    response = self.client.post(
                        self.url + "publish/", payload, format="json", HTTP_ACCEPT="application/json"
                    )
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn("versionNumber", response.json())
            convert.assert_not_called()
        self.release.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertFalse(self.release.get_fs_api().archivepath.exists())

    def test_publication_without_generated_cff_schedules_retry_after_commit(self):
        with (
            patch("library.metadata.CitationFileFormatConverter.convert_release", side_effect=ValueError("CFF failed")),
            patch("library.tasks.update_fs_release_metadata") as retry,
            self.assertLogs("library.fs", level="ERROR") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self.url + "publish/",
                {"versionNumber": self.release.version_number},
                format="json",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, 200, response.data)
            retry.assert_not_called()
        retry.assert_called_once_with(self.release.pk)
        self.assertIn(f"Could not generate CITATION.cff for release {self.release.pk}", logs.output[0])
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        api = self.release.get_fs_api()
        with ZipFile(api.archivepath) as archive:
            self.assertNotIn("CITATION.cff", archive.namelist())
            self.assertEqual(json.loads(archive.read("codemeta.json")), self.release.codemeta_snapshot)

        with patch("library.tasks.update_fs_release_metadata") as recovery, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url + "publish/",
                {"versionNumber": self.release.version_number},
                format="json",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, 200)
        recovery.assert_called_once_with(self.release.pk)
        update_fs_release_metadata.call_local(self.release.pk)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(yaml.safe_load(archive.read("CITATION.cff"))["version"], self.release.version_number)
        self.assertFalse((api.sip_contents_dir / "CITATION.cff").exists())

    def test_metadata_refresh_omits_stale_generated_cff_until_retry_succeeds(self):
        self.release.publish()
        api = self.release.get_fs_api()
        self.parent.title = "Corrected citation title"
        self.parent.save()
        with (
            patch("library.metadata.CitationFileFormatConverter.convert_release", side_effect=ValueError("CFF failed")),
            self.assertLogs("library.fs", level="ERROR"),
            self.assertRaisesRegex(RuntimeError, "CITATION.cff generation failed"),
        ):
            update_fs_release_metadata.call_local(self.release.pk)
        with ZipFile(api.archivepath) as archive:
            self.assertNotIn("CITATION.cff", archive.namelist())
            self.assertEqual(json.loads(archive.read("codemeta.json"))["name"], "Corrected citation title")
        self.assertTrue(bagit.Bag(str(api.aip_dir)).validate())

        update_fs_release_metadata.call_local(self.release.pk)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(yaml.safe_load(archive.read("CITATION.cff"))["title"], "Corrected citation title")

    def test_codemeta_failure_reports_invalid_stored_doi(self):
        self.release.publish()
        original = self.release.codemeta_snapshot
        invalid_doi = f"{settings.DATACITE_PREFIX}/invalid?query"
        self.parent.releases.filter(pk=self.release.pk).update(doi=invalid_doi)
        response = self.client.patch(
            self.url, {"releaseNotes": "Corrected notes"}, format="json", HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("stored DOI", " ".join(response.json()["nonFieldErrors"]))
        self.release.refresh_from_db()
        self.assertNotEqual(self.release.release_notes.raw, "Corrected notes")
        self.assertEqual(self.release.codemeta_snapshot, original)
        self.assertEqual(self.release.doi, invalid_doi)

    def test_published_corrections_preserve_payload(self):
        doi = f"{settings.DATACITE_PREFIX}/published"
        self.release.doi = doi
        self.release.save()
        self.release.publish()
        api = self.release.get_fs_api()
        generated = {"codemeta.json", "CITATION.cff", "LICENSE"}

        def payload_digests():
            with ZipFile(api.archivepath) as archive:
                return {
                    name: hashlib.sha256(archive.read(name)).digest()
                    for name in archive.namelist()
                    if name not in generated
                }

        before = payload_digests()
        self.assertIn("code/some_code_file.py", before)
        self.assertIn("docs/some_doc_file.md", before)
        # Staging is not the authority for a published payload.
        (api.sip_contents_dir / "docs/some_doc_file.md").write_text("staging only")
        with (
            patch(
                "library.tasks.update_fs_release_metadata", side_effect=update_fs_release_metadata.call_local
            ) as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                self.parent.get_absolute_url(),
                {"title": "Corrected title", "peerReviewed": True, "doi": "10.1234/incorrect"},
                format="json",
                HTTP_ACCEPT="application/json",
            )
        refresh.assert_called_once_with(self.release.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.parent.refresh_from_db()
        self.assertFalse(self.parent.peer_reviewed)
        self.assertIsNone(self.parent.doi)
        self.assertEqual(before, payload_digests())
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json"))["name"], "Corrected title")

        contributor = {
            "givenName": "River",
            "familyName": "Author",
            "type": "person",
            "email": "river@example.org",
            "user": None,
        }
        with (
            patch(
                "library.tasks.update_fs_release_metadata", side_effect=update_fs_release_metadata.call_local
            ) as refresh,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.put(
                self.url + "contributors/",
                [{"contributor": contributor, "includeInCitation": True, "roles": ["author"]}],
                format="json",
                HTTP_ACCEPT="application/json",
            )
        refresh.assert_called_once_with(self.release.pk)
        self.assertEqual(response.status_code, 204, response.data)
        self.release.refresh_from_db()
        direct = self.client.get(self.url, HTTP_ACCEPT="application/ld+json").json()
        self.assertEqual(direct["author"][0]["familyName"], "Author")
        detail = self.client.get(self.url, HTTP_ACCEPT="application/json").json()
        self.assertIn("River Author", detail["citationText"])
        self.assertEqual(self.release.doi, doi)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json")), direct)
            cff = yaml.safe_load(archive.read("CITATION.cff"))
            self.assertEqual(cff["title"], "Corrected title")
            self.assertEqual(cff["authors"][0]["family-names"], "Author")
        self.assertEqual(before, payload_digests())
        bagit.Bag(str(api.aip_dir)).validate()
        archive_digest = hashlib.sha256(api.archivepath.read_bytes()).digest()
        update_fs_release_metadata.call_local(self.release.pk)
        self.assertEqual(hashlib.sha256(api.archivepath.read_bytes()).digest(), archive_digest)
        api.archivepath.unlink()
        api.build_published_archive()
        self.assertEqual(hashlib.sha256(api.archivepath.read_bytes()).digest(), archive_digest)

        self.parent.title = "Title corrected during recovery"
        self.parent.save()
        self.release.refresh_from_db()
        api.archivepath.unlink()
        self.release.get_fs_api().build_published_archive(force=True)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json"))["name"], self.parent.title)
            self.assertEqual(yaml.safe_load(archive.read("CITATION.cff"))["title"], self.parent.title)
        self.assertEqual(before, payload_digests())

    def test_damaged_archived_source_preserves_manifest_and_download(self):
        self.release.publish()
        api = self.release.get_fs_api()
        manifests = {p: p.read_bytes() for p in api.aip_dir.glob("*manifest-*.txt")}
        self.assertTrue(manifests)
        old_zip = api.archivepath.read_bytes()
        old_record = (api.aip_contents_dir / "codemeta.json").read_bytes()
        source = api.aip_contents_dir / "code/some_code_file.py"
        original = source.read_bytes()
        source.write_bytes(b"X" * len(original))

        with self.captureOnCommitCallbacks(execute=False):
            response = self.client.patch(
                self.parent.get_absolute_url(),
                {"title": "Corrected title"},
                format="json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 200)
        with self.assertRaisesRegex(bagit.BagValidationError, "some_code_file.py"):
            update_fs_release_metadata.call_local(self.release.pk)
        self.assertEqual({p: p.read_bytes() for p in manifests}, manifests)
        self.assertEqual((api.aip_contents_dir / "codemeta.json").read_bytes(), old_record)
        self.assertEqual(api.archivepath.read_bytes(), old_zip)

        source.write_bytes(original)
        update_fs_release_metadata.call_local(self.release.pk)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json"))["name"], "Corrected title")
            self.assertEqual(archive.read("code/some_code_file.py"), original)

    def test_reconcile_aip_repairs_only_verified_generated_manifest_entries(self):
        api = self.release.get_fs_api()
        with (
            patch("library.metadata.CitationFileFormatConverter.convert_release", side_effect=ValueError("CFF failed")),
            self.assertLogs("library.fs", level="ERROR"),
        ):
            self.release.publish()
        saved = bagit.Bag(str(api.aip_dir)).payload_entries()
        self.assertNotIn("data/CITATION.cff", saved)

        self.parent.title = "Updated using the legacy metadata workflow"
        self.parent.save()
        self.release.refresh_from_db()
        snapshot = self.release.codemeta_snapshot
        reordered = json.dumps(dict(reversed(snapshot.items())), indent=2)
        self.assertNotEqual(reordered, self.release.codemeta_json_str)
        (api.aip_contents_dir / "codemeta.json").write_text(reordered, encoding="utf-8")
        (api.aip_contents_dir / "CITATION.cff").write_text(self.release.cff_yaml_str)
        self.assertTrue(api.build_archive_at_dest(api.archivepath))
        before = {p.relative_to(api.aip_dir): p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}
        old_zip = api.archivepath.read_bytes()

        audit = StringIO()
        call_command("reconcile_aip_manifests", release_id=[self.release.pk], stdout=audit)
        report = json.loads(audit.getvalue())
        self.assertEqual(report["status"], "repairable")
        self.assertCountEqual(report["entries"], ["data/codemeta.json", "data/CITATION.cff"])
        self.assertEqual(
            {p.relative_to(api.aip_dir): p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}, before
        )

        result = StringIO()
        call_command("reconcile_aip_manifests", release_id=[self.release.pk], apply=True, stdout=result)
        self.assertEqual(json.loads(result.getvalue())["status"], "repaired")
        repaired = bagit.Bag(str(api.aip_dir))
        self.assertTrue(repaired.validate())
        for name in ("data/code/some_code_file.py", "data/docs/some_doc_file.md", "data/LICENSE"):
            self.assertEqual(repaired.payload_entries()[name], saved[name])
        for path, content in before.items():
            if path.parts[0] == "data":
                self.assertEqual((api.aip_dir / path).read_bytes(), content)
        self.assertEqual(api.archivepath.read_bytes(), old_zip)

        retry = StringIO()
        call_command("reconcile_aip_manifests", release_id=[self.release.pk], apply=True, stdout=retry)
        self.assertEqual(json.loads(retry.getvalue())["status"], "valid")

    def test_reconcile_aip_refuses_submitted_damage_and_unverified_metadata(self):
        self.release.publish()
        api = self.release.get_fs_api()
        self.parent.title = "Updated using the legacy metadata workflow"
        self.parent.save()
        self.release.refresh_from_db()
        (api.aip_contents_dir / "codemeta.json").write_text(self.release.codemeta_json_str)
        old_zip = api.archivepath.read_bytes()

        for name in ("code/some_code_file.py", "CITATION.cff", "codemeta.json"):
            file = api.aip_contents_dir / name
            original = file.read_bytes()
            if name == "codemeta.json":
                # Same size and valid JSON, but the title differs from the frozen snapshot.
                changed = original.replace(b"Updated using", b"Altered using")
                self.assertNotEqual(changed, original)
                file.write_bytes(changed)
            else:
                file.write_bytes(b"X" * len(original))
            before = {p.relative_to(api.aip_dir): p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}
            with self.subTest(path=name):
                report = StringIO()
                with self.assertRaises(CommandError):
                    call_command("reconcile_aip_manifests", release_id=[self.release.pk], apply=True, stdout=report)
                record = json.loads(report.getvalue())
                self.assertEqual(record["status"], "blocked")
                self.assertTrue(any(name in issue for issue in record["issues"]))
                self.assertEqual(
                    {p.relative_to(api.aip_dir): p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}, before
                )
                self.assertEqual(api.archivepath.read_bytes(), old_zip)
            file.write_bytes(original)

    def test_candidate_zip_checksum_failure_preserves_published_package(self):
        self.release.publish()
        api = self.release.get_fs_api()
        old_zip = api.archivepath.read_bytes()
        old_files = {p: p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}
        self.parent.title = "Pending correction"
        self.parent.save()
        original_write = ZipFile.write

        def write_changed_member(archive, path, arcname):
            if str(arcname) == "code/some_code_file.py":
                archive.writestr(str(arcname), b"incorrect bytes with a valid ZIP CRC")
            else:
                original_write(archive, path, arcname=arcname)

        with (
            patch.object(ZipFile, "write", write_changed_member),
            self.assertRaisesRegex(bagit.BagValidationError, "ZIP checksum mismatch: code/some_code_file.py"),
        ):
            update_fs_release_metadata.call_local(self.release.pk)
        self.assertEqual(api.archivepath.read_bytes(), old_zip)
        self.assertEqual({p: p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}, old_files)

    def test_publication_aborts_on_bagit_validation_error(self):
        api = self.release.get_fs_api()
        save = bagit.Bag.save

        def damage_after_manifest(bag, **kwargs):
            save(bag, **kwargs)
            source = api.sip_contents_dir / "code/some_code_file.py"
            source.write_bytes(b"X" * source.stat().st_size)

        with patch.object(bagit.Bag, "save", damage_after_manifest):
            with self.assertRaisesRegex(bagit.BagValidationError, "some_code_file.py"):
                self.release.publish()
        self.release.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertFalse(api.aip_dir.exists())
        self.assertFalse(api.archivepath.exists())

    def test_retry_after_publication_rollback_archives_current_submission(self):
        api = self.release.get_fs_api()
        publish_url = self.url + "publish/"
        payload = {"versionNumber": self.release.version_number}
        with (
            patch("library.tasks.sync_release_submitter_to_discourse", side_effect=RuntimeError("abort publication")),
            self.assertRaisesRegex(RuntimeError, "abort publication"),
        ):
            self.client.post(publish_url, payload, format="json", HTTP_ACCEPT="application/json")

        self.release.refresh_from_db()
        self.assertFalse(self.release.is_published)
        self.assertFalse(api.aip_dir.exists())
        self.assertFalse(api.archivepath.exists())
        category = FileCategories.code
        response = self.client.delete(api.get_absolute_url(category, "some_code_file.py"))
        self.assertEqual(response.status_code, 202, response.data)
        replacement = b"print('updated after failed publication')"
        response = self.client.post(
            api.get_originals_list_url(category),
            {"file": SimpleUploadedFile("replacement.py", replacement)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 202, response.data)

        response = self.client.post(publish_url, payload, format="json", HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200, response.data)
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        bagit.Bag(str(api.aip_dir)).validate()
        self.assertEqual((api.aip_contents_dir / "code/replacement.py").read_bytes(), replacement)
        self.assertFalse((api.aip_contents_dir / "code/some_code_file.py").exists())
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(archive.read("code/replacement.py"), replacement)
            self.assertNotIn("code/some_code_file.py", archive.namelist())

    def test_repeated_same_version_publish_post_is_idempotent(self):
        url = self.url + "publish/"
        payload = {"versionNumber": self.release.version_number}
        self.release.peer_reviewed = True
        self.release.save(update_fields=["peer_reviewed"], rebuild_metadata=False)
        with (
            patch("library.tasks.schedule_mint_public_doi") as mint,
            patch("library.tasks.sync_release_submitter_to_discourse") as sync,
        ):
            first = self.client.post(url, payload, format="json", HTTP_ACCEPT="application/json")
            self.assertEqual(first.status_code, 200, first.data)
            self.release.refresh_from_db()
            published = self.release.last_published_on
            archive = self.release.get_fs_api().archivepath
            original = archive.read_bytes()
            inode = archive.stat().st_ino
            retry = self.client.post(url, payload, format="json", HTTP_ACCEPT="application/json")
            self.assertEqual(retry.status_code, 200, retry.data)
            self.assertEqual(retry.data, first.data)
            conflict = self.client.post(url, {"versionNumber": "9.0.0"}, format="json", HTTP_ACCEPT="application/json")
            self.assertEqual(conflict.status_code, 400, conflict.data)
            sync.assert_called_once()
            mint.assert_called_once()
        self.release.refresh_from_db()
        self.assertEqual(self.release.last_published_on, published)
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(archive.read_bytes(), original)

    def test_publish_uses_the_locked_draft(self):
        edited = self.parent.releases.get(pk=self.release.pk)
        edited.release_notes = "Updated by another editor"
        edited.save()
        self.release.publish()
        self.release.refresh_from_db()
        self.assertEqual(self.release.release_notes.raw, "Updated by another editor")
        with ZipFile(self.release.get_fs_api().archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json"))["releaseNotes"], "Updated by another editor")

    def test_retry_restores_missing_download_from_frozen_files(self):
        self.release.publish()
        api = self.release.get_fs_api()
        api.archivepath.unlink()
        (api.sip_contents_dir / "code/some_code_file.py").write_bytes(b"changed after publication")
        response = self.client.post(
            self.url + "publish/",
            {"versionNumber": self.release.version_number},
            format="json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(archive.read("code/some_code_file.py"), b"print('hello world')")

    def test_withdrawal_allows_editing_and_republishing_same_version(self):
        doi = f"{settings.DATACITE_PREFIX}/withdrawn"
        self.release.doi = doi
        self.release.save()
        self.release.publish()
        first_published_at = self.release.first_published_at
        api = self.release.get_fs_api()
        archive_before = api.archivepath.read_bytes()
        upload_url = api.get_originals_list_url(FileCategories.docs)
        extra_doc = b"# Documentation added after withdrawal"
        response = self.client.post(upload_url, {"file": SimpleUploadedFile("extra.md", extra_doc)}, format="multipart")
        self.assertEqual(response.status_code, 403, response.data)

        self.release.unpublish()
        response = self.client.post(upload_url, {"file": SimpleUploadedFile("extra.md", extra_doc)}, format="multipart")
        self.assertEqual(response.status_code, 202, response.data)
        update_fs_release_metadata.call_local(self.release.pk)
        self.assertEqual(api.archivepath.read_bytes(), archive_before)

        publish_url = self.url + "publish/"
        response = self.client.post(
            publish_url, {"versionNumber": "9.0.0"}, format="json", HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 400, response.data)
        version = self.release.version_number
        response = self.client.post(
            publish_url, {"versionNumber": version}, format="json", HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.release.refresh_from_db()
        self.assertEqual(self.release.version_number, version)
        self.assertEqual(self.release.doi, doi)
        self.assertEqual(self.release.first_published_at, first_published_at)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.first_published_at, first_published_at)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(archive.read("docs/extra.md"), extra_doc)

    def test_full_editor_submission_preserves_assigned_doi(self):
        doi = f"{settings.DATACITE_PREFIX}/model.1"
        self.release.doi = doi
        self.release.os = OS.PLATFORM_INDEPENDENT
        self.release.save()
        self.release.publish()
        url = self.url + "?edit"
        data = self.client.get(url, HTTP_ACCEPT="application/json").json()
        data.update(doi="10.1234/incorrect", status="draft", peerReviewed=True, releaseNotes="Corrected notes")
        response = self.client.put(url, data, format="json", HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200, response.data)
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        self.assertFalse(self.release.peer_reviewed)
        self.assertEqual(self.release.doi, doi)
        self.assertEqual(self.release.release_notes.raw, "Corrected notes")

    def test_published_editor_cannot_replace_file_fields(self):
        self.release.publish()
        response = self.client.patch(
            self.url + "?edit",
            {
                "documentation": SimpleUploadedFile("replacement.pdf", b"replacement"),
                "submitted_package": SimpleUploadedFile("replacement.zip", b"replacement"),
                "release_notes": "Corrected description",
                "status": "draft",
                "doi": "10.1234/incorrect",
            },
            format="multipart",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        self.assertIsNone(self.release.doi)
        self.assertFalse(self.release.documentation)
        self.assertFalse(self.release.submitted_package)
        self.assertEqual(self.release.release_notes.raw, "Corrected description")


class PublicationCommitTests(TransactionTestCase):
    def setUp(self):
        owner = UserFactory().create(first_name="Alex", last_name="Modeler")
        parent = CodebaseFactory(submitter=owner).create()
        self.release = ReleaseSetup.setUpPublishableDraftRelease(parent)

    def test_failed_republication_commit_restores_previous_artifacts(self):
        release = self.release
        release.publish()
        api = release.get_fs_api()
        archive = api.archivepath.read_bytes()

        def aip_files():
            return {p.relative_to(api.aip_dir): p.read_bytes() for p in api.aip_dir.rglob("*") if p.is_file()}

        original = aip_files()
        release.unpublish()
        (api.sip_contents_dir / "code/some_code_file.py").write_bytes(b"republished content")

        def fail_commit():
            self.assertTrue(type(release).objects.get(pk=release.pk).is_published)
            self.assertNotEqual(api.archivepath.read_bytes(), archive)
            raise IntegrityError("publication commit failed")

        with (
            patch.object(connection, "commit", side_effect=fail_commit),
            self.assertRaisesRegex(IntegrityError, "publication commit failed"),
        ):
            release.publish()
        release.refresh_from_db()
        self.assertFalse(release.is_published)
        self.assertEqual(api.archivepath.read_bytes(), archive)
        self.assertEqual(aip_files(), original)

    def test_post_commit_failure_preserves_published_artifacts(self):
        def unavailable():
            raise RuntimeError("queue unavailable")

        def enqueue(release_id):
            transaction.on_commit(unavailable)

        with (
            patch("library.tasks.sync_release_submitter_to_discourse", side_effect=enqueue),
            self.assertRaisesRegex(RuntimeError, "queue unavailable"),
        ):
            self.release.publish()
        self.release.refresh_from_db()
        self.assertTrue(self.release.is_published)
        api = self.release.get_fs_api()
        self.assertTrue(bagit.Bag(str(api.aip_dir)).validate())
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(json.loads(archive.read("codemeta.json")), self.release.codemeta_snapshot)

    def test_republish_cleans_interrupted_swaps_after_commit(self):
        release = self.release
        release.publish()
        release.unpublish()
        api = release.get_fs_api()
        interrupted = api.rootdir / ".publication-interrupted"
        interrupted.mkdir()
        legacy = api.rootdir / "tmpabcdef01"
        (legacy / "previous-aip").mkdir(parents=True)
        api.aip_dir.rename(interrupted / "previous-aip")
        api.archivepath.rename(interrupted / "previous-archive.zip")
        api.archivepath.write_bytes(b"uncommitted zip")
        (api.sip_contents_dir / "code/some_code_file.py").write_bytes(b"latest submission")
        with patch("library.tasks.sync_release_submitter_to_discourse", side_effect=RuntimeError("abort")):
            with self.assertRaisesRegex(RuntimeError, "abort"):
                release.publish()
        self.assertTrue((interrupted / "previous-archive.zip").exists())
        release.refresh_from_db()
        release.publish()
        self.assertFalse(interrupted.exists())
        self.assertFalse(legacy.exists())
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(archive.read("code/some_code_file.py"), b"latest submission")
