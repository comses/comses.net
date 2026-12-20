import csv
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from core.models import MemberProfile
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Count, Q
from django.utils.timezone import now
from library.models import CodebaseReleaseDownload


class Command(BaseCommand):
    help = "Write aggregate CoMSES Digest statistics for the latest completed UTC calendar quarter."

    def add_arguments(self, parser):
        parser.add_argument("--directory", help="Output directory. Defaults to /shared/statistics/digest.")

    def handle(self, *args, **options):
        generated_at = now().astimezone(UTC)
        current_quarter_month = 1 + ((generated_at.month - 1) // 3) * 3
        end = datetime(generated_at.year, current_quarter_month, 1, tzinfo=UTC)
        last_day = end - timedelta(days=1)
        start = last_day.replace(month=last_day.month - 2, day=1)
        year_start = start.replace(month=1)
        quarter = f"{start.year}-Q{last_day.month // 3}"

        directory = (
            Path(options["directory"]) if options["directory"] else Path(settings.SHARE_DIR) / "statistics/digest"
        )
        destination = directory / f"{quarter}.csv"
        if destination.is_file():
            return

        downloads = (
            CodebaseReleaseDownload.objects.for_published_releases()
            .recorded_between(year_start, end - datetime.resolution)
            .aggregate(
                quarter_download_requests=Count("pk", filter=Q(date_created__gte=start)),
                year_to_date_download_requests=Count("pk"),
            )
        )
        members = MemberProfile.objects.full_members().membership_totals(signup_start=start, signup_end=end)
        row = {
            "quarter": quarter,
            "quarter_start": start.date(),
            "quarter_end": last_day.date(),
            "generated_at_utc": generated_at.isoformat(),
            **downloads,
            "current_full_members": members["total"],
            "current_full_members_with_quarter_signups": members["signups"],
        }

        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory) as temporary_directory:
            pending = Path(temporary_directory) / destination.name
            with pending.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(row))
                writer.writeheader()
                writer.writerow(row)

            # Publish only a complete file and keep the first successful snapshot on concurrent runs.
            try:
                os.link(pending, destination)
            except FileExistsError:
                if not destination.is_file():
                    raise
                return
        self.stdout.write(f"Wrote Digest statistics to {destination}")
