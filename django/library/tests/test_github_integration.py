from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from core.tests.base import UserFactory
from django.conf import settings
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from github.GithubException import UnknownObjectException
from rest_framework.test import APIClient

from library.github_integration import (
    GitHubApi,
    GitHubReleaseImporter,
    GitHubRepoValidator,
    _serialize_github_release_listing_item,
    extract_semver,
)
from library.models import (
    CodebaseGitRemote,
    CodebaseRelease,
    GithubIntegrationAppInstallation,
    ImportedReleaseSyncState,
    License,
    ProgrammingLanguage,
    ReleaseLanguage,
)
from library.tests.base import CodebaseFactory

SAMPLE_PAYLOAD = {
    "action": "released",
    "release": {
        "id": 12345,
        "tag_name": "v1.0.0",
        "name": "Version 1.0.0",
        "body": "Initial release",
        "draft": False,
        "prerelease": False,
        "zipball_url": "https://api.github.com/repos/testuser/test-repo/zipball/v1.0.0",
        "html_url": "https://github.com/testuser/test-repo/releases/tag/v1.0.0",
    },
    "repository": {
        "name": "test-repo",
        "owner": {"login": "testuser"},
        "private": False,
    },
    "installation": {"id": 54321},
}


class GitHubRepoValidatorTests(TestCase):
    def setUp(self):
        # set up a user and installation for testing validator methods
        self.user = UserFactory().create()
        self.installation = GithubIntegrationAppInstallation.objects.create(
            user=self.user,
            github_login="testuser",
            installation_id=1,
            github_user_id=123,
        )

    def test_validate_format(self):
        # test valid repo names
        for name in ["repo", "repo-1", "repo.1", "my_repo"]:
            with self.subTest(name=name):
                validator = GitHubRepoValidator(name)
                self.assertIsNone(validator.validate_format())

        # test invalid repo names
        for name in [
            "repo with space",
            "repo!",
            "a" * 101,
            "repo.git",
            "contains-github",
        ]:
            with self.subTest(name=name):
                validator = GitHubRepoValidator(name)
                with self.assertRaises(ValueError):
                    validator.validate_format()


class GitHubReleaseImporterTests(TransactionTestCase):
    def setUp(self):
        # set up a user, codebase, and remote for importing releases
        self.user = UserFactory().create()
        self.installation = GithubIntegrationAppInstallation.objects.create(
            user=self.user,
            github_login="testuser",
            installation_id=54321,
            github_user_id=123,
        )
        self.codebase = CodebaseFactory(submitter=self.user).create()
        self.remote = CodebaseGitRemote.objects.create(
            codebase=self.codebase,
            owner="testuser",
            repo_name="test-repo",
            is_user_repo=True,
            is_active=True,
        )
        self.payload = SAMPLE_PAYLOAD.copy()
        # create sync state from payload
        self.sync_state = ImportedReleaseSyncState.for_github_release(self.remote, self.payload["release"])

    @staticmethod
    def mock_archive(download, contents=b"original", *, citation=None):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("project/model.py", contents)
            archive.writestr("project/guide.md", contents)
            if citation is not None:
                archive.writestr("project/CITATION.cff", citation)
        response = download.return_value.__enter__.return_value
        response.headers = {}
        response.iter_content.return_value = [stream.getvalue()]

    def create_importer(self, github_release_id="12345"):
        return GitHubReleaseImporter(self.remote, github_release_id)

    def test_init_success(self):
        # should initialize successfully with a valid remote and release id
        importer = self.create_importer("12345")
        self.assertEqual(importer.github_release_id, "12345")
        self.assertEqual(importer.codebase, self.codebase)

    def test_init_failures(self):
        # test various invalid scenarios that should raise ValueError
        # missing sync state
        with self.assertRaises(ValueError):
            self.create_importer("99999")

        # sync state without download_url
        ImportedReleaseSyncState.objects.create(
            remote=self.remote,
            github_release_id="88888",
            download_url="",  # empty download url
        )
        with self.assertRaises(ValueError):
            self.create_importer("88888")

    def test_extract_semver(self):
        # delegate test, see ExtractSemverTests for exhaustive coverage
        importer = self.create_importer("12345")
        self.assertEqual(importer.extract_semver("v1.2.3"), "1.2.3")

    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_user_installation_access_token")
    def test_import_new_release(self, mock_get_token, mock_download, mock_get_repo):
        # mock GitHub responses
        mock_get_token.return_value = "fake-token"
        mock_get_repo.return_value = {
            "name": "test-repo",
            "full_name": "testuser/test-repo",
        }
        citation = (
            b"cff-version: 1.2.0\nmessage: Cite the original project.\n"
            b"title: Original project\nauthors:\n  - family-names: Original author\n"
        )
        self.mock_archive(mock_download, citation=citation)

        tag = "models/v1.0.0-rc.1+model"
        self.sync_state.tag_name = tag
        self.sync_state.save(update_fields=["tag_name"])
        importer = self.create_importer("12345")
        success = importer.import_new_release()

        # check that it was successful and objects were created
        self.assertTrue(success)
        release = self.codebase.releases.get()
        self.assertEqual(release.version_number, tag)
        self.assertEqual(release.imported_release_sync_state.github_release_id, "12345")
        self.assertEqual(release.submitter, self.codebase.submitter)
        mock_download.assert_called_once()

        release.license, _ = License.objects.get_or_create(name="MIT")
        release.os = "linux"
        language, _ = ProgrammingLanguage.objects.get_or_create(name="Python")
        ReleaseLanguage.objects.create(release=release, programming_language=language)
        release.save()
        api = release.get_fs_api()
        editor = APIClient()
        editor.force_authenticate(self.user)
        with patch("library.metadata.CitationFileFormatConverter.convert_release") as convert_cff:
            response = editor.post(
                release.get_absolute_url() + "publish/",
                {"version_number": release.version_number},
                format="json",
                HTTP_ACCEPT="application/json",
            )
            self.assertEqual(response.status_code, 200, response.data)
            release.refresh_from_db()
            release.get_fs_api().rebuild_metadata()
            convert_cff.assert_not_called()
        self.assertEqual((api.sip_contents_dir / "CITATION.cff").read_bytes(), citation)
        self.assertEqual((api.aip_contents_dir / "CITATION.cff").read_bytes(), citation)
        with ZipFile(api.archivepath) as archive:
            self.assertEqual(archive.read("CITATION.cff"), citation)

    @patch("library.github_integration.GitHubApi.get_user_installation_access_token", return_value="token")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote")
    @patch("library.github_integration.GitHubApi.get_release_raw_for_remote")
    def test_publication_during_reimport(self, get_release, get_repo, download, _get_token):
        self.mock_archive(download)
        get_repo.return_value = {}
        self.assertTrue(self.create_importer().import_or_reimport())
        release = self.codebase.releases.get()
        release.license, _ = License.objects.get_or_create(name="MIT")
        release.os = "linux"
        release.doi = f"{settings.DATACITE_PREFIX}/race"
        language, _ = ProgrammingLanguage.objects.get_or_create(name="Python")
        ReleaseLanguage.objects.create(release=release, programming_language=language)
        release.save()
        fs_api = release.get_fs_api()
        original_zip = (fs_api.originals_dir / "release.zip").read_bytes()
        old_url = self.sync_state.download_url
        get_release.return_value = {**self.payload["release"], "zipball_url": old_url + "-new"}
        self.mock_archive(download, b"replacement")
        staged, resume = Event(), Event()

        def pause_after_extraction(remote):
            self.assertFalse(connection.in_atomic_block)
            staged.set()
            self.assertTrue(resume.wait(timeout=30))
            return {}

        def reimport():
            try:
                return self.create_importer().import_or_reimport()
            finally:
                connections.close_all()

        get_repo.side_effect = pause_after_extraction
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(reimport)
            try:
                self.assertTrue(staged.wait(timeout=15))
                self.assertEqual((fs_api.sip_contents_dir / "model.py").read_bytes(), b"original")
                self.assertEqual((fs_api.originals_dir / "release.zip").read_bytes(), original_zip)
                editor = APIClient()
                editor.force_authenticate(self.user)
                response = editor.post(
                    release.get_absolute_url() + "publish/",
                    {"version_number": release.version_number},
                    format="json",
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(response.status_code, 200, response.data)
                release.refresh_from_db()
                published = (release.first_published_at, release.last_published_on, release.codemeta_snapshot)
                digest = sha256(fs_api.archivepath.read_bytes()).digest()
            finally:
                resume.set()
            self.assertFalse(worker.result(timeout=15))

        release.refresh_from_db()
        self.assertTrue(release.is_published)
        self.assertEqual(release.version_number, "v1.0.0")
        self.assertEqual(release.doi, f"{settings.DATACITE_PREFIX}/race")
        self.assertEqual((release.first_published_at, release.last_published_on, release.codemeta_snapshot), published)
        self.codebase.refresh_from_db()
        self.assertEqual(self.codebase.latest_version_id, release.pk)
        response = APIClient().get(release.get_absolute_url(), HTTP_ACCEPT="application/ld+json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), published[2])
        self.assertEqual(sha256(fs_api.archivepath.read_bytes()).digest(), digest)
        with ZipFile(fs_api.archivepath) as archive:
            for name in ("model.py", "guide.md"):
                self.assertEqual(sha256(archive.read(name)).digest(), sha256(b"original").digest())
                self.assertEqual((fs_api.sip_contents_dir / name).read_bytes(), b"original")
        self.assertEqual((fs_api.originals_dir / "release.zip").read_bytes(), original_zip)
        self.sync_state.refresh_from_db()
        self.assertEqual(self.sync_state.download_url, old_url)
        self.assertEqual(self.sync_state.status, ImportedReleaseSyncState.Status.ERROR)
        self.assertIn("no longer editable", self.sync_state.error_message)
        self.assertIn("codemeta.json", self.sync_state.category_manifest)

    @patch("library.github_integration.GitHubApi.get_release_raw_for_remote")
    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_user_installation_access_token")
    def test_reimport_release(self, mock_get_token, mock_download, mock_get_repo, mock_get_release):
        # mock GitHub responses
        mock_get_token.return_value = "fake-token"
        mock_get_repo.return_value = {
            "name": "test-repo",
            "full_name": "testuser/test-repo",
        }
        self.mock_archive(mock_download)

        # first, import a new release
        importer = self.create_importer("12345")
        importer.import_or_reimport()

        self.assertEqual(CodebaseRelease.objects.count(), 1)
        release = CodebaseRelease.objects.first()
        self.assertEqual(
            release.imported_release_sync_state.download_url,
            "https://api.github.com/repos/testuser/test-repo/zipball/v1.0.0",
        )

        # now, create a new importer with an updated payload for an "edited" event
        reimport_payload = self.payload.copy()
        reimport_payload["action"] = "edited"
        reimport_payload["release"] = reimport_payload["release"].copy()
        new_url = "https://api.github.com/repos/testuser/test-repo/zipball/v1.0.0-updated"
        reimport_payload["release"]["zipball_url"] = new_url
        # mock get_release_raw_for_remote to return the updated payload
        mock_get_release.return_value = reimport_payload["release"]

        self.mock_archive(mock_download, b"updated")
        importer2 = self.create_importer("12345")
        success = importer2.import_or_reimport()

        # assert that the re-import was successful and the release was updated
        self.assertTrue(success)
        self.assertEqual(mock_download.call_count, 2)

        release.refresh_from_db()
        self.assertEqual(release.imported_release_sync_state.download_url, new_url)
        api = release.get_fs_api()
        self.assertEqual((api.sip_contents_dir / "model.py").read_bytes(), b"updated")
        with ZipFile(api.originals_dir / "release.zip") as archive:
            self.assertEqual(archive.read("project/model.py"), b"updated")
        # release version number should NOT have changed
        self.assertEqual(release.version_number, "v1.0.0")

    @patch("library.github_integration.GitHubApi.get_user_installation_access_token", return_value="token")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote", return_value={})
    @patch("library.github_integration.GitHubApi.get_release_raw_for_remote")
    def test_failed_file_install_restores_previous_import(self, get_release, _get_repo, download, _get_token):
        self.mock_archive(download)
        self.assertTrue(self.create_importer().import_or_reimport())
        release = self.codebase.releases.get()
        api = release.get_fs_api()
        original_zip = (api.originals_dir / "release.zip").read_bytes()
        self.mock_archive(download, b"replacement")
        get_release.return_value = {
            **self.payload["release"],
            "zipball_url": self.sync_state.download_url + "-new",
            "body": "new release notes",
        }
        rename = Path.rename

        def fail_install(source, dest):
            if source.name == "data" and dest == api.sip_contents_dir:
                raise OSError("cannot install staged files")
            return rename(source, dest)

        with patch.object(Path, "rename", fail_install):
            self.assertFalse(self.create_importer().import_or_reimport())
        release.refresh_from_db()
        self.assertEqual(release.release_notes.raw, self.payload["release"]["body"])
        self.assertEqual(release.imported_release_sync_state.download_url, self.sync_state.download_url)
        self.assertEqual((api.originals_dir / "release.zip").read_bytes(), original_zip)
        self.assertEqual((api.sip_contents_dir / "model.py").read_bytes(), b"original")

    @patch("library.github_integration.GitHubApi.get_release_raw_for_remote")
    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_user_installation_access_token")
    def test_reimport_skips_when_download_url_unchanged(
        self, mock_get_token, mock_download, mock_get_repo, mock_get_release
    ):
        # when the zipball URL has not changed, reimport_release should detect no
        # changes and return without downloading another archive
        mock_get_token.return_value = "fake-token"
        mock_get_repo.return_value = {
            "name": "test-repo",
            "full_name": "testuser/test-repo",
        }
        self.mock_archive(mock_download)

        # perform an initial import so a linked release exists
        importer = self.create_importer("12345")
        first_success = importer.import_or_reimport()
        self.assertTrue(first_success)
        self.assertEqual(mock_download.call_count, 1)

        # mock get_release to return the same zipball_url as the cached sync state
        original_url = self.sync_state.download_url
        mock_get_release.return_value = {
            "id": 12345,
            "tag_name": "v1.0.0",
            "name": "Version 1.0.0",
            "zipball_url": original_url,
            "html_url": "https://github.com/testuser/test-repo/releases/tag/v1.0.0",
        }

        importer2 = self.create_importer("12345")
        success = importer2.import_or_reimport()

        # An unchanged release needs only the original download
        self.assertTrue(success)
        self.assertEqual(mock_download.call_count, 1)

    @patch("library.github_integration.GitHubApi.get_repo_raw_for_remote")
    @patch("library.fs.requests.get")
    @patch("library.github_integration.GitHubApi.get_user_installation_access_token")
    def test_import_new_release_version_collision(self, mock_get_token, mock_download, mock_get_repo):
        # even with valid metadata/api mocks, import should fail when version already exists
        mock_get_token.return_value = "fake-token"
        mock_get_repo.return_value = {
            "name": "test-repo",
            "full_name": "testuser/test-repo",
        }
        self.mock_archive(mock_download)

        existing_release = self.codebase.create_release()
        existing_release.version_number = "v1.0.0"
        existing_release.save()

        importer = self.create_importer("12345")
        success = importer.import_new_release()

        self.assertFalse(success)
        self.assertEqual(
            CodebaseRelease.objects.filter(codebase=self.codebase, version_number="v1.0.0").count(),
            1,
        )
        mock_download.assert_not_called()


class ExtractSemverTests(TestCase):
    def test_standard_version(self):
        self.assertEqual(extract_semver("1.2.3"), "1.2.3")

    def test_leading_v(self):
        self.assertEqual(extract_semver("v1.2.3"), "1.2.3")

    def test_embedded_in_string(self):
        self.assertEqual(extract_semver("version 1.2.3-beta"), "1.2.3")

    def test_two_part_version_returns_none(self):
        self.assertIsNone(extract_semver("1.2"))

    def test_non_version_string_returns_none(self):
        self.assertIsNone(extract_semver("invalid-version"))

    def test_empty_string_returns_none(self):
        self.assertIsNone(extract_semver(""))

    def test_non_string_returns_none(self):
        self.assertIsNone(extract_semver(None))
        self.assertIsNone(extract_semver(123))

    def test_oversized_input_returns_none(self):
        self.assertIsNone(extract_semver("1.2.3" * 300))


class GitHubIntegrationHelpersTests(TestCase):
    def test_serialize_github_release_listing_item_prefers_raw_data(self):
        release = MagicMock()
        release.id = 999
        release.raw_data = {
            "id": 12345,
            "tag_name": "v1.2.3",
            "name": "Release 1.2.3",
            "html_url": "https://github.com/acme/repo/releases/tag/v1.2.3",
            "zipball_url": "https://api.github.com/repos/acme/repo/zipball/v1.2.3",
            "draft": False,
            "prerelease": False,
            "created_at": "2025-01-01T00:00:00Z",
            "published_at": "2025-01-02T00:00:00Z",
        }

        data, raw = _serialize_github_release_listing_item(release)

        self.assertEqual(raw["id"], 12345)
        self.assertEqual(data["id"], "12345")
        self.assertEqual(data["tag_name"], "v1.2.3")
        self.assertEqual(data["version"], "v1.2.3")
        self.assertTrue(data["has_semantic_versioning"])

    def test_serialize_github_release_listing_item_falls_back_to_attributes(self):
        release = MagicMock()
        release.raw_data = {}
        release.id = 555
        release.tag_name = "2.0.1"
        release.title = None
        release.name = "Project Release 2.0.1"
        release.html_url = "https://github.com/acme/repo/releases/tag/2.0.1"
        release.zipball_url = "https://api.github.com/repos/acme/repo/zipball/2.0.1"
        release.draft = True
        release.prerelease = False
        release.created_at = "2025-03-01T00:00:00Z"
        release.published_at = "2025-03-02T00:00:00Z"

        data, _ = _serialize_github_release_listing_item(release)

        self.assertEqual(data["id"], "555")
        self.assertEqual(data["name"], "Project Release 2.0.1")
        self.assertEqual(data["version"], "2.0.1")
        self.assertTrue(data["has_semantic_versioning"])
        self.assertTrue(data["draft"])

    def test_create_release_for_tag_skips_when_release_exists(self):
        api = GitHubApi.__new__(GitHubApi)
        api._github_repo = MagicMock()
        local_repo = MagicMock()

        api._github_repo.get_release.return_value = MagicMock()

        api.create_release_for_tag(local_repo, "v1.0.0")

        api._github_repo.get_release.assert_called_once_with("v1.0.0")
        api._github_repo.create_git_release.assert_not_called()

    def test_create_release_for_tag_creates_with_tag_message(self):
        api = GitHubApi.__new__(GitHubApi)
        api._github_repo = MagicMock()
        local_repo = MagicMock()

        api._github_repo.get_release.side_effect = UnknownObjectException(404, {"message": "Not Found"}, None)
        tag = MagicMock()
        tag.name = "v1.0.0"
        tag.commit.message = "Release notes"
        local_repo.tags = [tag]

        api.create_release_for_tag(local_repo, "v1.0.0")

        api._github_repo.create_git_release.assert_called_once_with(
            "v1.0.0",
            name="v1.0.0",
            message="Release notes",
            draft=False,
            prerelease=False,
        )
