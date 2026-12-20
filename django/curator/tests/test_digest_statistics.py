import csv
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.models import ComsesGroups, MemberProfile
from core.tests.base import UserFactory
from django.contrib.auth.models import Group
from django.test import TestCase
from home.metrics import Metrics
from library.models import CodebaseRelease, CodebaseReleaseDownload
from library.tests.base import CodebaseFactory

from django.core.management import call_command


class DigestStatisticsTests(TestCase):
    def test_completed_quarter_matches_public_metrics_and_keeps_the_first_export(self):
        full_members, _ = Group.objects.get_or_create(name=ComsesGroups.FULL_MEMBER.value)
        self.enterContext(patch.object(ComsesGroups.FULL_MEMBER, "group", None, create=True))
        user_factory = UserFactory()
        for timestamp in (
            datetime(2026, 2, 1, tzinfo=UTC),
            datetime(2026, 10, 1, tzinfo=UTC),
            datetime(2027, 1, 1, tzinfo=UTC),
        ):
            user = user_factory.create(date_joined=timestamp)
            MemberProfile.objects.get_or_create(user=user)
            user.groups.add(full_members)

        published_at = datetime(2026, 2, 1, tzinfo=UTC)
        codebase = CodebaseFactory(user).create(live=True, first_published_at=published_at)
        published = codebase.create_release(
            status=CodebaseRelease.Status.PUBLISHED, first_published_at=published_at, initialize=False
        )
        draft = codebase.create_release(initialize=False)
        for release, timestamp in (
            (published, published_at),
            (published, datetime(2026, 10, 1, tzinfo=UTC)),
            (published, datetime(2026, 12, 31, 23, 59, tzinfo=UTC)),
            (published, datetime(2027, 1, 1, tzinfo=UTC)),
            (draft, datetime(2026, 12, 15, tzinfo=UTC)),
        ):
            download = CodebaseReleaseDownload.objects.create(release=release)
            CodebaseReleaseDownload.objects.filter(pk=download.pk).update(date_created=timestamp)

        with TemporaryDirectory() as directory:
            destination = Path(directory) / "2026-Q4.csv"
            output = StringIO()
            clock = "curator.management.commands.digest_statistics.now"
            with patch(clock, return_value=datetime(2027, 1, 1, 6, 25, tzinfo=UTC)):
                call_command("digest_statistics", "--directory", directory, stdout=output)
            with destination.open(newline="", encoding="utf-8") as stream:
                [row] = list(csv.DictReader(stream))
            self.assertEqual(
                row,
                {
                    "quarter": "2026-Q4",
                    "quarter_start": "2026-10-01",
                    "quarter_end": "2026-12-31",
                    "generated_at_utc": "2027-01-01T06:25:00+00:00",
                    "quarter_download_requests": "2",
                    "year_to_date_download_requests": "3",
                    "current_full_members": "3",
                    "current_full_members_with_quarter_signups": "1",
                },
            )

            model_metrics, _ = Metrics().get_model_metrics_timeseries()
            annual_downloads = model_metrics["totalDownloads"]
            self.assertEqual(annual_downloads["startYear"], 2026)
            self.assertEqual(annual_downloads["series"][0]["data"], [int(row["year_to_date_download_requests"]), 1])
            member_metrics, _ = Metrics().get_members_by_year_timeseries()
            self.assertEqual(sum(member_metrics["fullMembers"]["series"][0]["data"]), int(row["current_full_members"]))

            original = destination.read_bytes()
            user.groups.remove(full_members)
            with patch(clock, return_value=datetime(2027, 1, 2, 6, 25, tzinfo=UTC)):
                call_command("digest_statistics", "--directory", directory, stdout=output)
            self.assertEqual(destination.read_bytes(), original)
            self.assertEqual(list(Path(directory).iterdir()), [destination])
