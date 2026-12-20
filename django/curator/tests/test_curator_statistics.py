import csv
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

from core.models import ComsesGroups, MemberProfile
from core.tests.base import EventFactory, JobFactory, UserFactory
from django.contrib.auth.models import Group
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from library.models import Codebase, CodebaseRelease, CodebaseReleaseDownload, Contributor, PeerReview, ReviewStatus
from library.tests.base import CodebaseFactory

from django.core.management import call_command


class CuratorStatisticsValidationTests(SimpleTestCase):
    def test_invalid_arguments_do_not_create_output_directory(self):
        for args, error in [
            (["--from", "2026-12-31", "--to", "2026-01-01"], "--from must be on or before --to"),
            (["-a", "download-total,download-totals"], "Unknown aggregation.*'download-totals'"),
        ]:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "reports"
                with self.assertRaisesRegex(CommandError, error):
                    call_command("curator_statistics", *args, directory=destination)
                self.assertFalse(destination.exists())


class CuratorStatisticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.full_member_group, _ = Group.objects.get_or_create(name=ComsesGroups.FULL_MEMBER.value)
        # Keep the group's cached test database identity scoped to this class.
        cls.enterClassContext(patch.object(ComsesGroups.FULL_MEMBER, "group", None, create=True))

    def setUp(self):
        self.enterContext(
            patch("curator.management.commands.curator_statistics.now", return_value=datetime(2027, 1, 2, tzinfo=UTC))
        )

    @override_settings(DOWNLOAD_ANALYTICS_HMAC_KEY="11" * 32)
    def test_default_exports_include_both_totals_with_no_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            call_command("curator_statistics", directory=directory)
            with (Path(directory) / "total_model_downloads.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [{"from_date": "2027-01-01", "to_date": "2027-01-02", "total_model_downloads": "0"}],
                )
            with (Path(directory) / "total_full_members.csv").open(newline="") as stream:
                self.assertEqual(list(csv.DictReader(stream)), [{"as_of_utc": "2027-01-02", "total_full_members": "0"}])

    def test_exports_download_total_and_full_members_with_independent_cutoff(self):
        user_factory = UserFactory()
        for joined, is_active, is_full_member in [
            (datetime(2025, 5, 31, tzinfo=UTC), True, True),
            (datetime(2026, 2, 1, tzinfo=UTC), True, True),
            (datetime(2026, 6, 1, tzinfo=UTC), True, True),
            (datetime(2026, 6, 2, tzinfo=UTC), False, True),
            (datetime(2026, 6, 3, tzinfo=UTC), True, False),
        ]:
            user = user_factory.create(date_joined=joined, is_active=is_active)
            MemberProfile.objects.get_or_create(user=user)
            if is_full_member:
                user.groups.add(self.full_member_group)

        joined_in_2026 = MemberProfile.objects.filter(user__date_joined__year=2026).full_members()
        self.assertEqual(joined_in_2026.membership_totals()["total"], 2)

        codebase = CodebaseFactory(user).create()
        first_release = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        second_release = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        draft = codebase.create_release(initialize=False)
        for release, downloaded_at in [
            (first_release, datetime(2025, 12, 31, 23, 59, tzinfo=UTC)),
            (first_release, datetime(2026, 1, 1, tzinfo=UTC)),
            (first_release, datetime(2026, 2, 1, tzinfo=UTC)),
            (second_release, datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)),
            (second_release, datetime(2027, 1, 1, tzinfo=UTC)),
            (draft, datetime(2026, 6, 1, tzinfo=UTC)),
        ]:
            download = CodebaseReleaseDownload.objects.create(release=release)
            CodebaseReleaseDownload.objects.filter(pk=download.pk).update(date_created=downloaded_at)

        with tempfile.TemporaryDirectory() as directory:
            call_command(
                "curator_statistics",
                "--from",
                "2026-01-01",
                "--to",
                "2026-12-31",
                "--members-since",
                "2026-06-01",
                "-a",
                "download-total,full-members",
                "-d",
                directory,
            )
            with (Path(directory) / "total_model_downloads.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [{"from_date": "2026-01-01", "to_date": "2026-12-31", "total_model_downloads": "3"}],
                )
            with (Path(directory) / "total_full_members.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [
                        {
                            "as_of_utc": "2027-01-02",
                            "total_full_members": "3",
                            "account_created_cutoff": "2026-06-01",
                            "full_members_with_accounts_created_since": "1",
                        }
                    ],
                )

    def test_existing_reports_include_the_last_microsecond_of_the_end_date(self):
        last_included = datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
        first_excluded = datetime(2027, 1, 1, tzinfo=UTC)
        user_factory = UserFactory()
        submitter = user_factory.create(date_joined=last_included)
        profile, _ = MemberProfile.objects.get_or_create(user=submitter)
        submitter.groups.add(self.full_member_group)
        user_factory.create(date_joined=first_excluded)
        codebase_factory = CodebaseFactory(submitter)
        for title, published_at, changed_at in (
            ("New model", last_included, last_included),
            ("Updated model", datetime(2026, 12, 30, tzinfo=UTC), last_included),
            ("Outside the report", first_excluded, first_excluded),
        ):
            codebase = codebase_factory.create(title=title, live=True, first_published_at=published_at)
            release = codebase.create_release(
                status=CodebaseRelease.Status.PUBLISHED, initialize=False, first_published_at=published_at
            )
            Codebase.objects.filter(pk=codebase.pk).update(date_created=published_at, last_modified=changed_at)
            review = PeerReview.objects.create(
                codebase_release=release, submitter=profile, status=ReviewStatus.COMPLETE
            )
            PeerReview.objects.filter(pk=review.pk).update(last_modified=changed_at)
        for timestamp in (last_included, first_excluded):
            JobFactory(submitter).create(date_created=timestamp)
            EventFactory(submitter).create(date_created=timestamp)

        with tempfile.TemporaryDirectory() as directory:
            call_command(
                "curator_statistics",
                "--from",
                "2026-12-31",
                "--to",
                "2026-12-31",
                "-a",
                "new,reviewed,summary",
                directory=directory,
            )
            for filename, titles in (
                ("new_codebases.csv", ["New model"]),
                ("updated_codebases.csv", ["Updated model"]),
                ("reviewed-releases.csv", ["New model v1.0.0", "Updated model v1.0.0"]),
            ):
                with self.subTest(filename=filename), (Path(directory) / filename).open(newline="") as stream:
                    self.assertCountEqual([row["title"] for row in csv.DictReader(stream)], titles)
            with (Path(directory) / "summary.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [
                        {
                            "New Users": "1",
                            "Full Members": "1",
                            "Jobs": "1",
                            "Events": "1",
                            "Date Range": f"{date(2026, 12, 31):%x} to {date(2026, 12, 31):%x}",
                        }
                    ],
                )

    @override_settings(DATACITE_PREFIX="10.1234")
    def test_download_breakdowns_load_metadata_in_bulk(self):
        user = UserFactory(first_name="Avery", last_name="Lee").create()
        MemberProfile.objects.get_or_create(user=user)
        codebase = CodebaseFactory(user).create(doi="10.1234/curator-export")
        first = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        second = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        contributor = Contributor.objects.create(given_name="Morgan", family_name="Patel", type="person")
        first.add_contributor(contributor)
        for release in (first, first, second):
            download = CodebaseReleaseDownload.objects.create(release=release)
            CodebaseReleaseDownload.objects.filter(pk=download.pk).update(date_created=datetime(2026, 4, 1, tzinfo=UTC))

        with tempfile.TemporaryDirectory() as directory:
            with self.assertNumQueries(5):
                call_command(
                    "curator_statistics",
                    "--from",
                    "2026-01-01",
                    "--to",
                    "2026-12-31",
                    "-a",
                    "release,codebase",
                    directory=directory,
                )
            with (Path(directory) / "release_download_counts.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [
                        {"url": first.get_absolute_url(), "count": "2", "authors": "Avery Lee, Morgan Patel"},
                        {"url": second.get_absolute_url(), "count": "1", "authors": "Avery Lee"},
                    ],
                )
            with (Path(directory) / "codebase_download_counts.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [{"url": "https://doi.org/10.1234/curator-export", "count": "3", "title": codebase.title}],
                )
