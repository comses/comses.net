import csv
import hashlib
import hmac
import os
from datetime import UTC, date, datetime, time

from core.models import Event, Job, MemberProfile
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Max, Q
from django.utils.timezone import now
from library.models import (
    Codebase,
    CodebaseRelease,
    CodebaseReleaseDownload,
    PeerReview,
)


class Command(BaseCommand):
    help = "Export curator statistics CSVs. By default, report from January 1 through today (UTC)."

    aggregation_names = (
        "release",
        "codebase",
        "ip",
        "new",
        "reviewed",
        "summary",
        "downloads",
        "download-total",
        "full-members",
    )

    def add_arguments(self, parser):
        parser.add_argument("--from", help="Inclusive start date (yyyy-mm-dd). Defaults to January 1 of this year.")
        parser.add_argument(
            "--to",
            help="Inclusive end date (yyyy-mm-dd). Defaults to today.",
            default=None,
        )
        parser.add_argument(
            "--members-since",
            help="Also count current full members whose accounts were created on or after this date (yyyy-mm-dd).",
        )
        parser.add_argument(
            "--directory",
            "-d",
            help="directory to store statistics in",
            default="/shared/statistics",
        )
        default_aggregations = ",".join(self.aggregation_names)
        parser.add_argument(
            "--aggregations",
            "-a",
            default=default_aggregations,
            help=f"Comma-separated list of exports. Defaults to {default_aggregations}.",
        )

    def export_download_total(self, downloads, directory, from_date, to_date):
        total = downloads.count()
        with open(os.path.join(directory, "total_model_downloads.csv"), "w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["from_date", "to_date", "total_model_downloads"])
            writer.writerow([from_date, to_date, total])

    def export_full_member_totals(self, directory, as_of, members_since):
        counts = {"total_full_members": Count("pk")}
        if members_since is not None:
            cutoff = datetime.combine(members_since, time.min, tzinfo=UTC)
            counts["full_members_with_accounts_created_since"] = Count("pk", filter=Q(user__date_joined__gte=cutoff))
        totals = {"as_of_utc": as_of, **MemberProfile.objects.full_members().aggregate(**counts)}
        if members_since is not None:
            totals["account_created_cutoff"] = members_since
        with open(os.path.join(directory, "total_full_members.csv"), "w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(totals))
            writer.writeheader()
            writer.writerow(totals)

    def export_release_download_statistics(self, downloads, dest):
        releases = (
            CodebaseRelease.objects.filter(id__in=downloads.values_list("release_id", flat=True))
            .prefetch_related("codebase")
            .only("version_number", "codebase__identifier")
            .in_bulk()
        )
        results = downloads.values("release_id").annotate(count=Count("*")).order_by("-count")
        with open(dest, "w", newline="") as f:
            fieldnames = ["url", "count", "authors"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for result in results.iterator():
                release = releases[result.get("release_id")]
                authors = ", ".join([c.contributor.get_full_name() for c in release.index_ordered_release_contributors])
                writer.writerow(
                    {
                        "url": release.get_absolute_url(),
                        "count": result["count"],
                        "authors": authors,
                    }
                )

    def export_codebase_download_statistics(self, downloads, dest):
        codebases = (
            Codebase.objects.filter(releases__id__in=downloads.values_list("release_id", flat=True))
            .prefetch_related("releases")
            .only("identifier", "title")
            .in_bulk()
        )
        results = downloads.values("release__codebase__id").annotate(count=Count("*")).order_by("-count")
        with open(dest, "w", newline="") as f:
            fieldnames = ["url", "count", "title"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for result in results.iterator():
                codebase = codebases[result["release__codebase__id"]]
                writer.writerow(
                    {
                        "url": codebase.permanent_url,
                        "count": result["count"],
                        "title": codebase.title,
                    }
                )

    def export_ip_download_statistics(self, downloads, dest):
        results = downloads.values("ip_address").annotate(count=Count("*")).order_by("-count")
        with open(dest, "w", newline="") as f:
            fieldnames = ["ip_address", "count"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for result in results.iterator():
                writer.writerow(result)

    def export_all_downloads(self, downloads, dest):
        key_error = "DOWNLOAD_ANALYTICS_HMAC_KEY must be 32 random bytes in hex"
        try:
            key = bytes.fromhex(settings.DOWNLOAD_ANALYTICS_HMAC_KEY or "")
        except ValueError as exc:
            raise CommandError(key_error) from exc
        if len(key) != 32:
            raise CommandError(key_error)

        downloads = downloads.select_related("release__codebase").order_by("date_created")
        with open(dest, "w", newline="") as f:
            fieldnames = [
                "date_created",
                "url",
                "user_token",
                "reason",
                "affiliation",
                "industry",
                "referrer",
            ]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for download in downloads.iterator():
                writer.writerow(
                    {
                        "date_created": download.date_created,
                        "url": download.release.get_absolute_url(),
                        "user_token": (
                            hmac.new(
                                key,
                                (f"comses:download:user:v1:{download.user_id}").encode("ascii"),
                                hashlib.sha256,
                            ).hexdigest()
                            if download.user_id is not None
                            else ""
                        ),
                        "reason": download.reason,
                        "affiliation": download.affiliation,
                        "industry": download.industry,
                        "referrer": download.referrer,
                    }
                )

    def export_reviewed_codebases(
        self,
        directory,
        start_date=None,
        end_date=None,
        filename="reviewed-releases.csv",
    ):
        reviewed_releases = PeerReview.objects.completed_releases(last_modified__range=(start_date, end_date))
        header = [
            "url",
            "title",
            "date created",
            "first published",
            "last modified",
            "doi",
        ]
        with open(os.path.join(directory, filename), "w") as out:
            writer = csv.DictWriter(out, fieldnames=header)
            writer.writeheader()
            for release in reviewed_releases:
                writer.writerow(
                    {
                        "url": release.permanent_url,
                        "title": release.title,
                        "date created": release.date_created,
                        "first published": release.first_published_at,
                        "last modified": release.last_modified,
                        "doi": release.doi,
                    }
                )

    def export_new_and_updated_codebases(self, directory, start_date, end_date=None):
        new_codebases, updated_codebases, releases = Codebase.objects.updated_after(
            start_date=start_date, end_date=end_date
        )
        max_dates_bulk = {
            r["codebase_id"]: r["date"] for r in releases.values("codebase_id").annotate(date=Max("last_modified"))
        }
        for qs, filename in [
            (new_codebases, "new_codebases.csv"),
            (updated_codebases, "updated_codebases.csv"),
        ]:
            with open(os.path.join(directory, filename), "w", newline="") as f:
                fieldnames = [
                    "url",
                    "title",
                    "date created",
                    "first published",
                    "last modified",
                ]
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for codebase in qs:
                    writer.writerow(
                        {
                            "url": codebase.permanent_url,
                            "title": codebase.title,
                            "date created": codebase.date_created,
                            "first published": codebase.first_published_at,
                            "last modified": max_dates_bulk[codebase.id],
                        }
                    )
        return releases

    def export_summary(self, directory, start_date, end_date=None):
        users = get_user_model().objects.filter(date_joined__range=[start_date, end_date])
        full_members = MemberProfile.objects.full_members(date_joined__range=[start_date, end_date])
        jobs = Job.objects.filter(date_created__range=[start_date, end_date])
        events = Event.objects.filter(date_created__range=[start_date, end_date])
        with open(os.path.join(directory, "summary.csv"), "w", newline="") as out:
            fieldnames = ["New Users", "Full Members", "Jobs", "Events", "Date Range"]
            writer = csv.DictWriter(out, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow(
                {
                    "New Users": users.count(),
                    "Full Members": full_members.count(),
                    "Jobs": jobs.count(),
                    "Events": events.count(),
                    "Date Range": f"{start_date:%x} to {end_date:%x}",
                }
            )

    def handle(self, *args, **options):
        """
        Examples

        ```
        # Extract codebase download aggregate information from 2017-01-01 to 2018-01-05
        ./manage.py curator_statistics --from 2017-01-01 --to 2018-01-05 -a codebase

        # Extract all download aggregate information from 2016-05-06 to present
        ./manage.py curator_statistics --from 2016-05-06

        # Export only the calendar-year download total and current full-member counts
        ./manage.py curator_statistics --from 2026-01-01 --to 2026-12-31 -a download-total,full-members
        ```
        """
        directory = options["directory"]
        today = now().astimezone(UTC).date()
        try:
            from_date = date.fromisoformat(options["from"]) if options["from"] else today.replace(month=1, day=1)
            to_date = date.fromisoformat(options["to"]) if options["to"] else today
            members_since = date.fromisoformat(options["members_since"]) if options["members_since"] else None
        except ValueError as exc:
            raise CommandError("Use ISO dates (yyyy-mm-dd) for --from, --to, and --members-since.") from exc
        if from_date > to_date:
            raise CommandError("--from must be on or before --to.")
        start = datetime.combine(from_date, time.min, tzinfo=UTC)
        end = datetime.combine(to_date, time.max, tzinfo=UTC)
        aggregations = {aggregation.strip() for aggregation in options["aggregations"].split(",")}
        unknown = aggregations.difference(self.aggregation_names)
        if unknown:
            names = ", ".join(repr(name) for name in sorted(unknown))
            raise CommandError(f"Unknown aggregation(s): {names}. Choose from {', '.join(self.aggregation_names)}.")

        os.makedirs(directory, exist_ok=True)
        downloads = CodebaseReleaseDownload.objects.filter(
            release__in=CodebaseRelease.objects.public(), date_created__range=(start, end)
        )
        if "download-total" in aggregations:
            self.export_download_total(downloads, directory, from_date, to_date)
        if "full-members" in aggregations:
            self.export_full_member_totals(directory, as_of=today, members_since=members_since)
        if "codebase" in aggregations:
            self.export_codebase_download_statistics(
                downloads, dest=os.path.join(directory, "codebase_download_counts.csv")
            )
        if "release" in aggregations:
            self.export_release_download_statistics(
                downloads, dest=os.path.join(directory, "release_download_counts.csv")
            )
        if "ip" in aggregations:
            self.export_ip_download_statistics(downloads, dest=os.path.join(directory, "ip_download_counts.csv"))

        if "downloads" in aggregations:
            self.export_all_downloads(downloads, dest=os.path.join(directory, "downloads.csv"))

        if "new" in aggregations:
            self.export_new_and_updated_codebases(directory, start_date=start, end_date=end)

        if "reviewed" in aggregations:
            self.export_reviewed_codebases(directory, start_date=start, end_date=end)

        if "summary" in aggregations:
            self.export_summary(directory, start_date=start, end_date=end)
