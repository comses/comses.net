import csv
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from core.models import ComsesGroups, MemberProfile
from core.tests.base import UserFactory
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from library.models import CodebaseRelease, CodebaseReleaseDownload
from library.tests.base import CodebaseFactory

from django.core.management import call_command


class CuratorStatisticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.full_member_group, _ = Group.objects.get_or_create(name=ComsesGroups.FULL_MEMBER.value)
        # Keep the group's cached test database identity scoped to this class.
        cls.enterClassContext(patch.object(ComsesGroups.FULL_MEMBER, "group", None, create=True))

    @override_settings(DOWNLOAD_ANALYTICS_HMAC_KEY="11" * 32)
    def test_default_exports_include_both_totals_with_no_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            call_command(
                "curator_statistics",
                "--from",
                "2026-01-01",
                "--to",
                "2026-12-31",
                directory=directory,
            )
            with (Path(directory) / "total_model_downloads.csv").open(newline="") as stream:
                self.assertEqual(
                    list(csv.DictReader(stream)),
                    [{"from_date": "2026-01-01", "to_date": "2026-12-31", "total_model_downloads": "0"}],
                )
            with (Path(directory) / "total_full_members.csv").open(newline="") as stream:
                self.assertEqual(list(csv.DictReader(stream)), [{"total_full_members": "0"}])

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

        codebase = CodebaseFactory(user).create()
        first_release = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        second_release = codebase.create_release(status=CodebaseRelease.Status.PUBLISHED, initialize=False)
        draft = codebase.create_release(initialize=False)
        for release, downloaded_at in [
            (first_release, datetime(2025, 12, 31, 23, 59, tzinfo=UTC)),
            (first_release, datetime(2026, 1, 1, tzinfo=UTC)),
            (first_release, datetime(2026, 2, 1, tzinfo=UTC)),
            (second_release, datetime(2026, 12, 31, 23, 59, tzinfo=UTC)),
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
                            "total_full_members": "3",
                            "account_joined_since": "2026-06-01",
                            "full_members_joined_since": "1",
                        }
                    ],
                )
