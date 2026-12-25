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
    def setUp(self):
        full_members, _ = Group.objects.get_or_create(name=ComsesGroups.FULL_MEMBER.value)
        self.enterContext(patch.object(ComsesGroups.FULL_MEMBER, "group", full_members, create=True))
        self.full_members = full_members

    def test_issue_rolls_over_after_each_closing_day(self):
        clock = "curator.management.commands.digest_statistics.now"
        for month, previous, current in (
            (3, "2025-Q4", "2026-Q1"),
            (6, "2026-Q1", "2026-Q2"),
            (9, "2026-Q2", "2026-Q3"),
            (12, "2026-Q3", "2026-Q4"),
        ):
            with self.subTest(month=month), TemporaryDirectory() as directory:
                cutoff = datetime(2026, month, 16, tzinfo=UTC)
                previous_tick = datetime(2026, month, 15, 23, 59, 59, 999999, tzinfo=UTC)
                with patch(clock, return_value=previous_tick):
                    call_command("digest_statistics", directory=directory, stdout=StringIO())
                self.assertEqual({file.name for file in Path(directory).iterdir()}, {f"{previous}.csv"})
                with patch(clock, return_value=cutoff):
                    call_command("digest_statistics", directory=directory, stdout=StringIO())
                self.assertEqual({file.name for file in Path(directory).iterdir()}, {f"{previous}.csv", f"{current}.csv"})

    def test_issue_counts_cutoffs_and_preserves_the_first_export(self):
        user_factory = UserFactory()
        published_at = datetime(2026, 2, 1, tzinfo=UTC)
        timestamps = (
            published_at,
            datetime(2026, 9, 15, 23, 59, 59, 999999, tzinfo=UTC),
            datetime(2026, 9, 16, tzinfo=UTC),
            datetime(2026, 12, 15, 23, 59, 59, 999999, tzinfo=UTC),
            datetime(2026, 12, 16, tzinfo=UTC),
        )
        for timestamp in timestamps:
            user = user_factory.create(date_joined=timestamp)
            MemberProfile.objects.get_or_create(user=user)
            user.groups.add(self.full_members)

        codebase = CodebaseFactory(user).create(live=True, first_published_at=published_at)
        published = codebase.create_release(
            status=CodebaseRelease.Status.PUBLISHED, first_published_at=published_at, initialize=False
        )
        draft = codebase.create_release(initialize=False)
        for release, timestamp in (
            *((published, timestamp) for timestamp in timestamps),
            (published, datetime(2027, 1, 1, tzinfo=UTC)),
            (draft, datetime(2026, 12, 15, tzinfo=UTC)),
        ):
            download = CodebaseReleaseDownload.objects.create(release=release)
            CodebaseReleaseDownload.objects.filter(pk=download.pk).update(date_created=timestamp)

        with TemporaryDirectory() as directory:
            destination = Path(directory) / "2026-Q4.csv"
            output = StringIO()
            clock = "curator.management.commands.digest_statistics.now"
            with patch(clock, return_value=datetime(2026, 12, 16, 6, 25, tzinfo=UTC)):
                call_command("digest_statistics", "--directory", directory, stdout=output)
            with destination.open(newline="", encoding="utf-8") as stream:
                [row] = list(csv.DictReader(stream))
            self.assertEqual(
                row,
                {
                    "quarter": "2026-Q4",
                    "quarter_start": "2026-09-16",
                    "quarter_end": "2026-12-15",
                    "generated_at_utc": "2026-12-16T06:25:00+00:00",
                    "quarter_download_requests": "2",
                    "year_to_date_download_requests": "4",
                    "current_full_members": "5",
                    "current_full_members_with_quarter_signups": "2",
                },
            )

            model_metrics, _ = Metrics().get_model_metrics_timeseries()
            annual_downloads = model_metrics["totalDownloads"]
            self.assertEqual(annual_downloads["startYear"], 2026)
            self.assertEqual(annual_downloads["series"][0]["data"], [5, 1])
            member_metrics, _ = Metrics().get_members_by_year_timeseries()
            self.assertEqual(sum(member_metrics["fullMembers"]["series"][0]["data"]), int(row["current_full_members"]))

            original = destination.read_bytes()
            user.groups.remove(self.full_members)
            with patch(clock, return_value=datetime(2026, 12, 17, 6, 25, tzinfo=UTC)):
                call_command("digest_statistics", "--directory", directory, stdout=output)
            self.assertEqual(destination.read_bytes(), original)
            self.assertEqual(list(Path(directory).iterdir()), [destination])

            with patch(clock, return_value=datetime(2027, 3, 16, 6, 25, tzinfo=UTC)):
                call_command("digest_statistics", directory=directory, stdout=output)
            with (Path(directory) / "2027-Q1.csv").open(newline="", encoding="utf-8") as stream:
                [march] = list(csv.DictReader(stream))
            self.assertEqual(march["quarter_start"], "2026-12-16")
            self.assertEqual(march["quarter_end"], "2027-03-15")
            self.assertEqual(march["quarter_download_requests"], "2")
            self.assertEqual(march["year_to_date_download_requests"], "1")
