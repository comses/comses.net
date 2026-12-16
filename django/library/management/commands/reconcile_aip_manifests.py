import json

import bagit
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from library.models import CodebaseRelease


class Command(BaseCommand):
    help = "Audit published BagIt packages and optionally repair verified legacy generated-file manifest entries."

    def add_arguments(self, parser):
        parser.add_argument(
            "--release-id", type=int, action="append", help="Limit the operation to a published release ID. Repeatable."
        )
        parser.add_argument("--apply", action="store_true", help="Install verified repairs. The default is audit only.")

    def handle(self, *args, release_id, apply, **options):
        releases = CodebaseRelease.objects.public().order_by("pk")
        if release_id:
            releases = releases.filter(pk__in=release_id)
            missing = set(release_id) - set(releases.values_list("pk", flat=True))
            if missing:
                ids = ", ".join(map(str, sorted(missing)))
                raise CommandError(f"Release IDs are missing or unpublished: {ids}")

        blocked = 0
        for pk in releases.values_list("pk", flat=True).iterator():
            result = self.inspect_release(pk, apply)
            self.stdout.write(json.dumps(result))
            blocked += result["status"] == "blocked"
        if blocked:
            raise CommandError(f"{blocked} AIP(s) could not be verified. See the report for details.")

    @staticmethod
    @transaction.atomic
    def inspect_release(pk, apply):
        # Publication and metadata refreshes also hold this lock while changing the AIP.
        release = CodebaseRelease.objects.public().select_for_update().filter(pk=pk).first()
        if release is None:
            return {"release_id": pk, "status": "blocked", "issues": ["Release is no longer published"]}

        result = {"release_id": pk, "codebase": release.codebase.identifier, "version": release.version_number}
        try:
            entries = release.get_fs_api(initialize=False).reconcile_aip_manifests(apply=apply)
        except (bagit.BagError, OSError, ValueError) as exc:
            return {
                **result,
                "status": "blocked",
                "issues": [str(detail) for detail in getattr(exc, "details", None) or [exc]],
            }
        if not entries:
            return {**result, "status": "valid"}
        return {**result, "status": "repaired" if apply else "repairable", "entries": entries}
