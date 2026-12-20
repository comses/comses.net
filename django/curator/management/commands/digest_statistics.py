import csv
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from core.models import MemberProfile
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Count, Q
from django.utils.timezone import now
from library.models import CodebaseReleaseDownload


class Command(BaseCommand):
    help = "Write aggregate CoMSES Digest statistics for the latest completed Digest issue window."

    def add_arguments(self, parser):
        parser.add_argument("--directory", help="Output directory. Defaults to /shared/statistics/digest.")

    def handle(self, *args, **options):
        generated_at = now().astimezone(UTC)
        # Include the entire 15th in the closing issue. The next issue starts at midnight on the 16th.
        cutoffs = [datetime(generated_at.year - 1, month, 16, tzinfo=UTC) for month in (9, 12)]
        cutoffs.extend(datetime(generated_at.year, month, 16, tzinfo=UTC) for month in (3, 6, 9, 12))
        start, end = [cutoff for cutoff in cutoffs if cutoff <= generated_at][-2:]
        last_included = end - datetime.resolution
        year_start = datetime(end.year, 1, 1, tzinfo=UTC)
        quarter = f"{end.year}-Q{end.month // 3}"

        directory = (
            Path(options["directory"]) if options["directory"] else Path(settings.SHARE_DIR) / "statistics/digest"
        )
        destination = directory / f"{quarter}.csv"
        if destination.is_file():
            return

        downloads = (
            CodebaseReleaseDownload.objects.for_published_releases()
            .recorded_between(min(start, year_start), last_included)
            .aggregate(
                quarter_download_requests=Count("pk", filter=Q(date_created__gte=start)),
                year_to_date_download_requests=Count("pk", filter=Q(date_created__gte=year_start)),
            )
        )
        members = MemberProfile.objects.full_members().membership_totals(signup_start=start, signup_end=end)
        row = {
            "quarter": quarter,
            "quarter_start": start.date(),
            "quarter_end": last_included.date(),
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
