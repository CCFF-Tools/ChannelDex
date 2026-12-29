"""Guard a first file attachment to an existing reusable catalog record."""

from .models import MediaAsset, MediaRelinkReview


def attachment_record(asset):
    return {"id": asset.pk, "name": asset.file_name, "kind": asset.kind, "version": asset.version}


def has_file_reference(asset):
    return bool(asset.local_path or asset.content_identity or asset.smb_reference)


def unattached_reusable_assets(station):
    return MediaAsset.objects.filter(
        station=station, episode__isnull=True, local_path="", content_identity="", smb_reference="",
    )


def reviewed_attachment(station, attachment):
    return unattached_reusable_assets(station).filter(
        pk=attachment["id"], file_name=attachment["name"],
        kind=attachment["kind"], version=attachment["version"],
    )


def require_reviewed_attachment(station, attachment):
    asset = reviewed_attachment(station, attachment).first()
    if asset is None:
        raise ValueError("The reusable item changed. Open it in the Library and review it again.")
    return asset


def replacement_review(station, token):
    """An unverified move creates a separate version with no inherited proof."""
    from uuid import UUID

    try:
        token = UUID(str(token))
    except ValueError:
        return None
    return MediaRelinkReview.objects.select_related("asset").filter(
        asset__station=station, asset__episode=None, token=token, status="new_version",
    ).first()


def check_replacement(station, row):
    ref = row["replacement"]
    review = replacement_review(station, ref["token"])
    facts = row.get("file") or {}
    if (not review or attachment_record(review.asset) != ref["asset"]
            or (review.asset.local_path, review.asset.content_identity) != (review.original_path, review.original_identity)
            or (facts.get("path"), facts.get("size"), facts.get("mtime_ns")) != (
                review.proposed_path, review.file_size, review.mtime_ns)):
        raise ValueError("The reusable item or its file changed. Review its location again in Library.")
    return review.asset
