import argparse
import logging

from django.core.management.base import BaseCommand
from library.doi import (
    VERIFICATION_MESSAGE,
    DataCiteApi,
    get_welcome_message,
    is_valid_doi,
)
from library.models import CodebaseRelease

logger = logging.getLogger(__name__)


def mint_parent_codebases(interactive=True, dry_run=True):
    """
    Mint missing concept DOIs for the parents of releases that already have a DOI.
    """
    print(get_welcome_message(dry_run))

    datacite_api = DataCiteApi(dry_run=dry_run)

    peer_reviewed_releases = CodebaseRelease.objects.reviewed().with_doi()
    total_peer_reviewed_releases_count = peer_reviewed_releases.count()

    logger.info(
        "Updating DOIs for parent Codebases of %s peer reviewed CodebaseReleases with DOIs",
        total_peer_reviewed_releases_count,
    )

    for i, release in enumerate(peer_reviewed_releases):
        logger.debug(
            "Processing release %s (%s / %s)...",
            release.pk,
            i + 1,
            total_peer_reviewed_releases_count,
        )
        if interactive:
            input("Press Enter to continue or CTRL+C to quit...")

        # always refresh from DB in case a previous operation changed a parent Codebase's DOI
        release.refresh_from_db()
        codebase = release.codebase
        codebase.refresh_from_db()
        codebase_doi = codebase.doi

        """
        Mint DOI for codebase(parent) if it doesn't exist. 
        All Codebase DOIs should be reset before this operation
        """
        if not codebase_doi:
            # request to DataCite API
            logger.debug("Minting DOI for parent codebase: %s", codebase.pk)
            log, ok = datacite_api.mint_public_doi(codebase)

            if not ok:
                logger.error(
                    "Unable to mint DOI for parent codebase %s of release %s: %s",
                    codebase.pk,
                    release.pk,
                    log.http_status,
                )
                if interactive:
                    input("Press Enter to continue or CTRL+C to quit...")
                continue

            logger.debug("Parent codebase DOI: %s", log.doi)
        else:
            logger.debug(
                "Parent codebase %s already has a DOI %s - Skipping...",
                codebase.pk,
                codebase_doi,
            )

        if not is_valid_doi(release.doi):
            logger.warning("Release %s retains its existing identifier %s", release.pk, release.doi)

    """
    assert correctness
    """
    if not dry_run:
        print(VERIFICATION_MESSAGE)
        logger.info(
            "Checking that all existing peer reviewed releases with DOIs (and their parent codebases) have valid DOIs"
        )
        for i, release in enumerate(peer_reviewed_releases):
            logger.debug(
                "Processing Codebase %s/%s - %s",
                i,
                peer_reviewed_releases.count(),
                "" if (i + 1) % 8 == 0 else "." * ((i + 1) % 8),
            )
            if release.codebase.doi is None:
                logger.error(
                    "Codebase DOI should not be None for codebase %s",
                    release.codebase.pk,
                )

            if release.doi is None:
                logger.error("DOI should not be None for release %s", release.pk)

            if not is_valid_doi(release.codebase.doi):
                logger.error(
                    "%s Codebase DOI doesn't match DataCite pattern!",
                    release.codebase.doi,
                )

            if not is_valid_doi(release.doi):
                logger.error(
                    "%s CodebaseRelease DOI doesn't match DataCite pattern!",
                    release.doi,
                )

        logger.info("Finished checking release and parent codebase DOIs.")


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument(
            "--interactive",
            action=argparse.BooleanOptionalAction,
            help="Wait for user to press enter to continue.",
            default=False,
        )
        parser.add_argument(
            "--dry-run",
            action=argparse.BooleanOptionalAction,
            help="Output what would have happened.",
        )

    def handle(self, *args, **options):
        interactive = options["interactive"]
        dry_run = options["dry_run"]
        mint_parent_codebases(interactive, dry_run)
