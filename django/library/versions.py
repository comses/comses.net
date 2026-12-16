"""Release labels, their URL representation, and release ordering."""

import base64
import binascii
import re

from django.http import Http404
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

VERSION_LABEL_MAX_LENGTH = 128
_PLAIN_LABEL = r"[A-Za-z0-9][A-Za-z0-9._+-]*"
VERSION_URL_PATTERN = rf"(?:{_PLAIN_LABEL}|~[A-Za-z0-9_-]+)"
_NUMBERED_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_RESERVED_URL_LABELS = {"add", "draft"}


def validate_version_label(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > VERSION_LABEL_MAX_LENGTH
        or not value.isprintable()
        or value != value.strip()
    ):
        raise ValidationError(
            _("Enter a version label of 1 to 128 printable characters without surrounding whitespace.")
        )


def version_url_segment(label):
    # Keep existing paths and readable labels. Encode labels that could be split
    # by proxies or mistaken for a named route.
    if label not in _RESERVED_URL_LABELS and re.fullmatch(_PLAIN_LABEL, label):
        return label
    return "~" + base64.urlsafe_b64encode(label.encode()).decode().rstrip("=")


def version_from_url(segment):
    if not segment.startswith("~"):
        return segment
    encoded = segment[1:]
    try:
        label = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        validate_version_label(label)
    except (ValueError, binascii.Error, ValidationError):
        raise Http404 from None
    if version_url_segment(label) != segment:
        raise Http404
    return label


def order_releases(releases, *, reverse=False):
    releases = list(releases)
    if all(_NUMBERED_VERSION.fullmatch(release.version_number) for release in releases):
        # Retain numeric precedence for existing collections of numbered releases.
        return sorted(
            releases,
            key=lambda release: (tuple(map(int, release.version_number.split("."))), release.pk),
            reverse=reverse,
        )
    return sorted(
        releases,
        key=lambda release: (release.first_published_at or release.date_created, release.pk),
        reverse=reverse,
    )


def releases_after(releases, reference, *, reverse=False):
    ordered = order_releases([*(release for release in releases if release != reference), reference], reverse=reverse)
    return ordered[ordered.index(reference) + 1 :]
