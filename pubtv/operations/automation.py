"""Pure, fail-closed helpers for the two-approval UltraNEXUS workflow."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import struct
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings as django_settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .media_identity import batch_asset_claims, file_metadata, measured_runtime
from .models import (PreparationBatch, PreparationBatchItem, ResearchGate, MediaInspection,
                     MediaBinding, MediaIdAllocation, TransferAttempt, UltraNexusTargetSettings, ArtifactRevision,
                     SchedulePublicationBatch, Device)
from pubtv.ultranexus.exceptions import CompatibilityError
from pubtv.ultranexus.ame_bridge import AMEBridge
from pubtv.ultranexus.encoding import FFmpegEncoder, discover_ffmpeg
from pubtv.ultranexus.media import parse_ffprobe_json, validate_nexus_mono
from pubtv.ultranexus.ftp import StdlibFTPAdapter
from pubtv.ultranexus.secrets import KeychainSecretStore, SecretReference
from pubtv.ultranexus.nmg import NMGImage, SCHEDULE_BASE, SCHEDULE_STRIDE
from pubtv.ultranexus.bin import BinImage, SCHEDULE_BASE as BIN_SCHEDULE_BASE, SCHEDULE_STRIDE as BIN_SCHEDULE_STRIDE
from pubtv.ultranexus.bin import (RESOURCE_BASE as BIN_RESOURCE_BASE,
                                  RESOURCE_STRIDE as BIN_RESOURCE_STRIDE,
                                  week_seconds)
from pubtv.ultranexus.parity import analyze_nmg_timeline, validate_nmg_bin_parity
from pubtv.ultranexus.mutation import MutationPlan


def canonical_json(value) -> str:
    """Return the one JSON representation used for approval snapshots."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def canonical_hash(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def approval_snapshot(value):
    return {"snapshot": value, "hash": canonical_hash(value)}


def approve_snapshot(instance, payload, *, approval=1, actor="owner", at=None):
    """Persist an approval only when its exact snapshot and digest are present."""
    at = at or timezone.now()
    prefix = f"approval_{approval}_"
    setattr(instance, prefix + "snapshot", payload)
    setattr(instance, prefix + "hash", canonical_hash(payload))
    setattr(instance, prefix + "status", "approved")
    setattr(instance, prefix + "at", at)
    setattr(instance, prefix + "actor", actor)
    instance.save()
    return instance


def invalidate_snapshot(instance, *, approval=1, reason="changed"):
    prefix = f"approval_{approval}_"
    setattr(instance, prefix + "status", "stale")
    notes = getattr(instance, "notes", "")
    if notes and reason not in notes:
        instance.notes = f"{notes}\n{reason}"
    elif not notes and hasattr(instance, "notes"):
        instance.notes = reason
    instance.save(update_fields=[prefix + "status"] + (["notes"] if hasattr(instance, "notes") else []))
    return instance


SCHEDULE_RESEARCH_GATES = {
    "nmg_bin_relationship",
    "schedule_bin_format",
    "schedule_bin_activation",
}


def _gate_status(target, required=SCHEDULE_RESEARCH_GATES):
    gates = list(ResearchGate.objects.filter(target=target)) if target is not None else []
    by_key = {gate.key: gate for gate in gates}
    open_keys = [key for key in sorted(required) if key not in by_key or by_key[key].status != "passed"]
    return gates, open_keys


def schedule_ready_binding(asset, target):
    if not asset or not target:
        return None
    return asset.ultranexus_bindings.filter(target=target, binding_type="encoded").filter(
        Q(verification_basis="locally_verified", local_inspection__status="passed")
        | Q(verification_basis="legacy", legacy_attestation_hash__gt="", legacy_attested_at__isnull=False,
            legacy_attested_by__gt="", external_reference__gt="")
    ).order_by("pk").first()


def preview_schedule(occurrences, *, target=None, research_passed=False, workflow_mode="selected_changes"):
    """Build a reviewable schedule preview without writing uploads or coverage."""
    gates, open_gates = _gate_status(target)
    rows, blockers = [], ([f"research gate: {key}" for key in open_gates] if not research_passed else [])
    ordered = sorted(occurrences, key=lambda item: item.starts_at)
    week_start = week_end = None
    if workflow_mode == "full_week":
        if not ordered:
            blockers.append("a full-week preview requires at least one planned occurrence")
        else:
            try:
                station_zone = ZoneInfo(ordered[0].station.timezone)
            except (AttributeError, ZoneInfoNotFoundError):
                station_zone = ZoneInfo("America/Detroit")
            first_local = ordered[0].starts_at.astimezone(station_zone)
            week_date = first_local.date() - timedelta(days=first_local.weekday())
            week_start = datetime.combine(week_date, datetime.min.time(), station_zone)
            week_end = datetime.combine(week_date + timedelta(days=7), datetime.min.time(), station_zone)
            if week_start.utcoffset() != week_end.utcoffset():
                blockers.append("DST-transition week")
            if any(not week_start <= item.starts_at.astimezone(station_zone) < week_end for item in ordered):
                blockers.append("full-week selections span more than one scheduling week")
    for item in ordered:
        item_blockers = []
        if item.item_type == "live": item_blockers.append("live item requires manual review")
        if item.item_type == "episode" and not item.episode_id: item_blockers.append("unassigned episode")
        if not item.asset_id and item.item_type in {"episode", "media", "filler", "psa", "station_id"}:
            item_blockers.append("media asset is not assigned")
        if item.asset_id and target is not None and not schedule_ready_binding(item.asset, target):
            item_blockers.append("verified media transfer is missing")
        if item.starts_at.date() != item.ends_at.date(): item_blockers.append("midnight-crossing item")
        # A timezone offset change between endpoints is an explicit DST review.
        if item.starts_at.utcoffset() != item.ends_at.utcoffset(): item_blockers.append("DST-transition item")
        previous = next((row for row in reversed(rows) if row.get("occurrence") is not None), None)
        if previous and item.starts_at < previous["ends_at"]:
            item_blockers.append("Switchback/overlap")
        elif previous and item.starts_at > previous["ends_at"]:
            rows.append({
                "occurrence": None,
                "starts_at": previous["ends_at"],
                "ends_at": item.starts_at,
                "readiness": "switchback",
                "blockers": [],
                "is_gap": True,
            })
        readiness = "ready" if not item_blockers else "blocked"
        rows.append({"occurrence": item, "starts_at": item.starts_at, "ends_at": item.ends_at, "readiness": readiness, "blockers": item_blockers, "is_gap": False})
        blockers.extend(f"{item.label}: {reason}" for reason in item_blockers)
    if workflow_mode == "full_week" and week_start is not None:
        if rows and rows[0]["starts_at"] > week_start:
            rows.insert(0, {"occurrence": None, "starts_at": week_start, "ends_at": rows[0]["starts_at"], "readiness": "switchback", "blockers": [], "is_gap": True})
        if rows and rows[-1]["ends_at"] < week_end:
            rows.append({"occurrence": None, "starts_at": rows[-1]["ends_at"], "ends_at": week_end, "readiness": "switchback", "blockers": [], "is_gap": True})
    return {"rows": rows, "blockers": blockers, "research_gates": gates, "ready": not blockers}


def comparison_key(batch, *, generated=None):
    """Bind a first comparison to the displayed additions, media and device."""
    if (batch.status != "previewed" or batch.approval_2_status != "pending"
            or batch.workflow_mode != "selected_changes" or batch.reconciliation_mode != "preserve"
            or batch.controller_snapshot_id or batch.requested_activation_at or batch.activated_at
            or batch.delivery_operations.exists() or batch.artifact_revisions.exclude(pk=generated.pk if generated else None).exists()
            or getattr(batch, "guided_delivery", None)):
        return None
    selections = list(batch.occurrence_selections.select_related("occurrence__asset"))
    if not selections or any(
        s.operation != "add" or s.occurrence.status != "planned" or s.occurrence.starts_at <= timezone.now()
        or s.occurrence.station_id != batch.target.station_id or s.occurrence_revision != s.occurrence.revision
        for s in selections
    ):
        return None
    settings = batch.target.ultranexus_settings.filter(is_current=True).first()
    if (not settings or restricted_target_blockers(settings)
            or not (settings.host and settings.port and settings.secret_reference)
            or settings.settings.get("bin_resource_template_reference") is None
            or settings.settings.get("bin_schedule_template_slot") is None
            or publication_cycle_provenance_blockers(batch)
            or preview_schedule([s.occurrence for s in selections], target=batch.target, research_passed=True)["blockers"]):
        return None
    snapshot = publication_snapshot(batch)
    if generated:
        if generated.manifest.get("target_settings") != snapshot["target_settings"]:
            return None
        snapshot["artifacts"] = []
    # A first comparison always reads a new copy. Another review's snapshot is irrelevant.
    snapshot.pop("controller_snapshot_hash", None)
    return canonical_hash([batch.pk, batch.target.station_id, snapshot])


def _prepare_comparison(job, batch):
    """One explicitly requested device read and two local checks. No delivery."""
    from .publication_review import pull_current_controller_schedule

    step = "selection"
    try:
        key = job.result["comparison_key"]
        if not key or comparison_key(batch) != key:
            raise ValueError("The selected changes are out of date.")
        step = "schedule"
        nmg = generate_nmg_artifact(batch)
        batch.refresh_from_db()
        if comparison_key(batch, generated=nmg) != key:
            raise ValueError("The review changed during preparation.")
        step = "comparison"
        snapshot = pull_current_controller_schedule(batch, automatic=False,
            expected_settings_hash=canonical_hash(nmg.manifest["target_settings"]))
        batch.refresh_from_db()
        if (batch.controller_snapshot_id != snapshot.pk or batch.status != "previewed"
                or batch.delivery_operations.exists()):
            raise ValueError("The comparison changed during preparation.")
        step = "delivery_file"
        binary = generate_bin_artifact(batch)
        job.result = {**job.result, "nmg_artifact_id": nmg.pk, "bin_artifact_id": binary.pk,
                      "controller_snapshot_hash": snapshot.snapshot_hash}
        job.status = "succeeded"
        job.error = ""
    except Exception as exc:  # noqa: BLE001 - isolate adapter failures from the long-running worker
        job.status = "failed"
        job.result = {**job.result, "failed_step": step}
        job.error = str(exc)
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "result", "error", "finished_at"])
    return job


def process_due_job_state(job, *, now=None, already_claimed=False):
    """Advance a queued publication job once; repeated calls are harmless.

    Preparation and comparison can run before schedule approval. Delivery
    still requires the approved, unchanged review and its device checks.
    """
    now = now or timezone.now()
    # Helpers are also called directly by tests and recovery tooling. Claim a
    # queued row here when the worker has not already claimed it; terminal
    # rows are immutable and duplicate invocations become no-ops.
    from .models import PublicationJob
    if isinstance(job, PublicationJob):
        with transaction.atomic():
            locked_job = PublicationJob.objects.select_for_update().select_related("publication_batch").get(pk=job.pk)
            if locked_job.status in {"succeeded", "failed", "cancelled"}:
                return locked_job
            requested = locked_job.publication_batch.requested_activation_at
            if requested and requested > now:
                return locked_job
            if locked_job.status == "running" and not already_claimed:
                return locked_job
            if locked_job.status == "queued":
                locked_job.status = "running"
                locked_job.started_at = now
                locked_job.save(update_fields=["status", "started_at"])
            job = locked_job
    if getattr(job, "status", None) in {"succeeded", "failed", "cancelled"}:
        return job
    requested = getattr(getattr(job, "publication_batch", None), "requested_activation_at", None)
    if requested and requested > now:
        return job
    publication = getattr(job, "publication_batch", None)
    if (publication and getattr(job, "kind", "") == "prepare_publication"
            and isinstance(getattr(job, "result", None), dict) and job.result.get("comparison_key")):
        return _prepare_comparison(job, publication)
    if publication and getattr(job, "kind", "") in {"prepare_publication", "generate_nmg", "generate_bin"}:
        # The local worker owns execution; this helper is intentionally
        # conservative and never falls back to configured static BIN bytes.
        from .models import Station
        auto_pull = Station.objects.order_by("pk").values_list("auto_pull_controller_schedule", flat=True).first()
        guided = getattr(publication, "guided_delivery", None)
        manual_guided_pull = bool(
            guided is not None and job.kind == "prepare_publication"
            and isinstance(job.result, dict) and job.result.get("manual_pull_requested")
        )
        if auto_pull or manual_guided_pull:
            try:
                from .publication_review import pull_current_controller_schedule
                snapshot = pull_current_controller_schedule(publication, automatic=bool(auto_pull))
                publication.refresh_from_db()
                job.result = {**(job.result or {}), "controller_snapshot_hash": snapshot.snapshot_hash}
            except Exception as exc:
                job.status = "failed"; job.error = str(exc); job.finished_at = now
                job.save(update_fields=["status", "error", "finished_at"])
                return job
        elif guided is not None and job.kind == "prepare_publication":
            job.status = "failed"
            job.error = "A fresh manual controller pull must be explicitly authorized for this guided delivery"
            job.finished_at = now
            job.save(update_fields=["status", "error", "finished_at"])
            return job
        if not publication.controller_snapshot_id:
            job.status = "failed"; job.error = "Successful manual controller pull is required"; job.finished_at = now
            job.save(update_fields=["status", "error", "finished_at"])
            return job
        if getattr(job, "kind", "") == "prepare_publication" and guided is not None:
            try:
                nmg = generate_nmg_artifact(publication)
                binary = generate_bin_artifact(publication)
                from .publication_review import publication_review
                review = publication_review(publication)
                if review.get("blockers"):
                    raise ValueError("; ".join(review["blockers"]))
                GuidedEpisodeDelivery = __import__(
                    "pubtv.operations.models", fromlist=["GuidedEpisodeDelivery"]
                ).GuidedEpisodeDelivery
                GuidedEpisodeDelivery.objects.filter(pk=guided.pk).update(
                    state="change_review", change_review=review,
                    change_review_hash=review["review_hash"],
                    current_hash=review["captured_hash"],
                    candidate_hash=review["proposed_hash"], last_error="")
                job.status = "succeeded"
                job.result = {"controller_snapshot_hash": publication.controller_snapshot_hash,
                    "nmg_artifact_id": nmg.pk, "bin_artifact_id": binary.pk,
                    "review_hash": review["review_hash"]}
                job.error = ""; job.finished_at = now
            except Exception as exc:
                job.status = "failed"; job.error = str(exc); job.finished_at = now
                guided.state = "blocked"; guided.last_error = str(exc)
                guided.save(update_fields=["state", "last_error", "updated_at"])
            job.save(update_fields=["status", "error", "result", "finished_at"])
            return job
        if getattr(job, "kind", "") in {"generate_nmg", "generate_bin"}:
            try:
                artifact = (generate_nmg_artifact(publication) if job.kind == "generate_nmg"
                            else generate_bin_artifact(publication))
                job.status = "succeeded"; job.result = {"artifact_id": artifact.pk}; job.finished_at = now
            except Exception as exc:
                job.status = "failed"; job.error = str(exc); job.finished_at = now
            job.save(update_fields=["status", "error", "result", "finished_at"])
            return job
        # Preparation is complete once the exact live snapshot is captured;
        # Approval 2 remains a later human action.
        job.status = "succeeded"
        job.result = {**(job.result or {}), "controller_snapshot_hash": publication.controller_snapshot_hash,
                      "prepared": True}
        job.finished_at = now
        job.save(update_fields=["status", "result", "finished_at"])
        return job
    if publication and getattr(job, "kind", "") == "guided_delivery":
        from .guided_delivery import process_guided_delivery_job
        return process_guided_delivery_job(job, already_claimed=True)
    if publication and (publication.approval_2_status != "approved" or publication.approval_2_hash == ""):
        if hasattr(job, "status"):
            job.status = "failed"; job.error = "Approval 2 is required"
            fields = ["status", "error"]
            if hasattr(job, "finished_at"): job.finished_at = now; fields.append("finished_at")
            job.save(update_fields=fields)
        return job
    if hasattr(job, "status"):
        if getattr(job, "kind", "") in {"deliver", "reconcile", "verify"}:
            job.status = "failed"; job.error = "Delivery and activation remain blocked pending qualified capability"; job.finished_at = now; job.save(update_fields=["status", "error", "finished_at"]); return job
        job.status = "succeeded"
        if hasattr(job, "finished_at"): job.finished_at = now
        fields = ["status"] + (["finished_at"] if hasattr(job, "finished_at") else [])
        job.save(update_fields=fields)
    return job


def preparation_snapshot(item: PreparationBatchItem):
    asset = item.asset
    snapshot = {"asset_id": str(asset.asset_id), "file_name": asset.file_name, "version": asset.version,
            "encode_before_transfer": item.encode_before_transfer, "occurrence_id": item.occurrence_id,
            "selected_input_path": item.selected_input_path, "selected_input_hash": item.selected_input_hash}
    if item.reviewed_file_size is not None:
        snapshot["reviewed_file_size"] = item.reviewed_file_size
        snapshot["reviewed_mtime_ns"] = item.reviewed_mtime_ns
    if item.batch.submission_token and asset.episode_id:
        snapshot["episode_id"] = str(asset.episode_id)
    return snapshot


def settings_record_snapshot(target_settings):
    settings_snapshot = None
    if target_settings:
        settings_snapshot = {
            "id": target_settings.pk,
            "version": target_settings.version,
            "settings_hash": target_settings.settings_hash,
            "settings": target_settings.settings,
            "host": target_settings.host,
            "port": target_settings.port,
            "media_directory": target_settings.media_directory,
            "schedule_path": target_settings.schedule_path,
            "secret_reference": target_settings.secret_reference,
            "reconciliation_mode": target_settings.reconciliation_mode,
            "capability_flags": target_settings.capability_flags,
            "base_nmg_path": target_settings.base_nmg_path,
            "base_nmg_hash": target_settings.base_nmg_hash,
            "base_bin_path": target_settings.base_bin_path,
            "base_bin_hash": target_settings.base_bin_hash,
            "command_port": target_settings.command_port,
            "command_username": target_settings.command_username,
            "command_secret_reference": target_settings.command_secret_reference,
            "controller_family": target_settings.controller_family,
            "firmware_version": target_settings.firmware_version,
            "output_number": target_settings.output_number,
            "media_profile": target_settings.media_profile,
            "profile_identity_hash": target_settings.profile_identity_hash,
            "ame_preset_sha256": target_settings.ame_preset_sha256,
            "ffmpeg_profile_sha256": target_settings.ffmpeg_profile_sha256,
            "nmg_template_sha256": target_settings.nmg_template_sha256,
            "bin_template_sha256": target_settings.bin_template_sha256,
            "qualification_status": target_settings.qualification_status,
            "qualification_evidence_hash": target_settings.qualification_evidence_hash,
        }
    return settings_snapshot


def target_settings_snapshot(target):
    return settings_record_snapshot(UltraNexusTargetSettings.objects.filter(target=target, is_current=True).first())


def preparation_batch_snapshot(batch: PreparationBatch):
    return {"target_id": batch.target_id, "target_settings": target_settings_snapshot(batch.target),
            "items": [preparation_snapshot(item) for item in batch.items.select_related("asset").order_by("position", "pk")]}


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _gate_passed(target, key):
    return ResearchGate.objects.filter(target=target, key=key, status="passed").exists()


def restricted_target_blockers(target_settings):
    """Return exact restricted-target contract violations without inferring qualification."""
    if not target_settings:
        return ["current UltraNEXUS target settings are unavailable"]
    expected = {
        "controller_family": "UltraNEXUS-HD",
        "firmware_version": "7.0.3.48",
        "output_number": 1,
        "media_profile": "Nexus Mono",
        "qualification_status": "passed",
        "schedule_path": "/internal/schedule/schedule.bin",
    }
    blockers = [f"qualified target {field} must be {value!r}"
                for field, value in expected.items()
                if getattr(target_settings, field) != value]
    for field in ("profile_identity_hash", "nmg_template_sha256", "bin_template_sha256",
                  "qualification_evidence_hash", "base_nmg_hash", "base_bin_hash"):
        value = getattr(target_settings, field, "") or ""
        if len(value) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in value):
            blockers.append(f"qualified target {field} must be an exact SHA-256")
    if not target_settings.media_directory:
        blockers.append("qualified FTP-visible media directory spelling is required")
    return blockers


def _run_ffprobe(path, *, runner=subprocess.run, executable="ffprobe"):
    result = runner(
        (executable, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)),
        check=False,
        capture_output=True,
        text=True,
    )
    if getattr(result, "returncode", 1) != 0:
        raise RuntimeError("ffprobe failed")
    return parse_ffprobe_json(result.stdout)


def _next_media_id(target):
    used = set(MediaBinding.objects.filter(target=target, media_id_uint16__isnull=False).values_list("media_id_uint16", flat=True))
    used.update(MediaIdAllocation.objects.filter(target=target).values_list("media_id_uint16", flat=True))
    for settings_record in UltraNexusTargetSettings.objects.filter(target=target):
        if settings_record.base_nmg_path and settings_record.base_nmg_hash:
            image = NMGImage.from_file(settings_record.base_nmg_path, expected_sha256=settings_record.base_nmg_hash)
            used.update(resource.media_id for resource in image.resources() if resource.media_id)
        if settings_record.base_bin_path and settings_record.base_bin_hash:
            image = BinImage.from_file(settings_record.base_bin_path, expected_sha256=settings_record.base_bin_hash)
            used.update(resource.media_id for resource in image.resources if resource.media_id)
    return next((value for value in range(1, 65536) if value not in used), None)


def _resource_reference(target, digest):
    used = set(MediaBinding.objects.filter(target=target, resource_reference_uint32__isnull=False).values_list("resource_reference_uint32", flat=True))
    used.update(MediaIdAllocation.objects.filter(target=target).values_list("resource_reference_uint32", flat=True))
    for settings_record in UltraNexusTargetSettings.objects.filter(target=target):
        if settings_record.base_nmg_path and settings_record.base_nmg_hash:
            image = NMGImage.from_file(settings_record.base_nmg_path, expected_sha256=settings_record.base_nmg_hash)
            used.update(resource.reference for resource in image.resources())
        if settings_record.base_bin_path and settings_record.base_bin_hash:
            image = BinImage.from_file(settings_record.base_bin_path, expected_sha256=settings_record.base_bin_hash)
            used.update(resource.reference for resource in image.resources)
    value = int(digest[:8], 16) or 1
    while value in used:
        value = 1 if value == 0xFFFFFFFF else value + 1
    return value


def _reserve_media_identifiers(target, digest, casefold_key):
    """Permanently reserve a target-scoped ID pair with collision retries."""
    existing = MediaIdAllocation.objects.filter(target=target, casefold_key=casefold_key).first()
    if existing:
        if existing.media_hash != digest:
            raise RuntimeError("controller filename is already reserved for different media")
        return existing
    for _ in range(65535):
        try:
            with transaction.atomic():
                Device.objects.select_for_update().get(pk=target.pk)
                media_id = _next_media_id(target)
                if media_id is None:
                    raise RuntimeError("target Media ID space is exhausted")
                return MediaIdAllocation.objects.create(
                    target=target, media_id_uint16=media_id,
                    resource_reference_uint32=_resource_reference(target, digest),
                    casefold_key=casefold_key, media_hash=digest,
                )
        except IntegrityError:
            existing = MediaIdAllocation.objects.filter(
                target=target, casefold_key=casefold_key).first()
            if existing:
                if existing.media_hash != digest:
                    raise RuntimeError("controller filename is already reserved for different media")
                return existing
    raise RuntimeError("unable to reserve collision-free controller identifiers")


def controller_filename(original_name, digest, *, encoded):
    """Return a deterministic, ASCII UltraNEXUS filename with a <=27-byte stem."""
    original = Path(original_name)
    suffix = ".mp4" if encoded else (original.suffix or ".mp4")
    stem = original.stem.encode("ascii", "ignore").decode("ascii")
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-_") or "media"
    marker = f"-{digest[:8]}"
    stem = stem[: max(1, 27 - len(marker))] + marker
    return stem + suffix


def _target_config(target):
    record = UltraNexusTargetSettings.objects.filter(target=target, is_current=True).first()
    if not record:
        raise RuntimeError("current UltraNEXUS target settings are unavailable")
    return record, {
        **record.settings,
        "host": record.host,
        "port": record.port or 21,
        "media_directory": record.media_directory,
        "schedule_path": record.schedule_path,
        "secret_reference": record.secret_reference,
        "base_nmg_path": record.base_nmg_path,
        "base_nmg_hash": record.base_nmg_hash,
        "base_bin_path": record.base_bin_path,
        "base_bin_hash": record.base_bin_hash,
        "command_port": record.command_port,
        "command_username": record.command_username,
        "command_secret_reference": record.command_secret_reference,
        "ame_preset_sha256": record.ame_preset_sha256,
        "ffmpeg_profile_sha256": record.ffmpeg_profile_sha256,
    }


def _keychain_password(reference):
    try:
        service, account = reference.split(":", 1)
    except ValueError as exc:
        raise RuntimeError("secret reference must use service:account") from exc
    return KeychainSecretStore().get(SecretReference(service, account))


def approve_preparation_batch(batch, *, actor="owner", at=None):
    """Capture local source paths and hashes before the immutable Approval 1."""
    items = list(batch.items.select_related("asset"))
    if not items:
        raise ValueError("Approval 1 requires at least one media item.")
    if not UltraNexusTargetSettings.objects.filter(target=batch.target, is_current=True).exists():
        raise ValueError("Approval 1 requires current UltraNEXUS target settings.")
    for item in items:
        path = item.selected_input_path or item.asset.local_path or item.asset.smb_reference
        if not path or not Path(path).is_file():
            raise ValueError(f"{item.asset}: selected local source file is unavailable")
        item.selected_input_path = str(Path(path).resolve())
        item.selected_input_hash = _sha256_file(item.selected_input_path)
        item.save(update_fields=["selected_input_path", "selected_input_hash"])
    return approve_snapshot(batch, preparation_batch_snapshot(batch), approval=1, actor=actor, at=at)


def _establish_library_inputs(batch, *, probe_runner=None, runner=subprocess.run, item_ids=None):
    """Acquire identity/runtime in the worker before qualification or transfer."""
    from .models import MediaAsset, Episode
    items = batch.items.select_related("asset__episode")
    if item_ids is not None:
        items = items.filter(pk__in=item_ids)
    for item in items:
        if item.reviewed_file_size is None or item.execution_status in {"ready", "blocked", "failed"}:
            continue
        try:
            if item.approval_1_status == "stale":
                raise ValueError("Source input changed; fresh owner review required.")
            path = item.selected_input_path
            expected = (item.reviewed_file_size, item.reviewed_mtime_ns)
            if file_metadata(path) != expected:
                raise ValueError("Reviewed source changed; fresh intake review required.")
            digest = _sha256_file(path)
            if file_metadata(path) != expected:
                raise ValueError("Reviewed source changed during inspection; fresh intake review required.")
            if item.selected_input_hash and digest != item.selected_input_hash:
                raise ValueError("Source bytes changed; fresh intake review required.")
            asset = item.asset
            if asset.local_path != path or (asset.content_identity and asset.content_identity != digest):
                raise ValueError("Library input identity or location changed; fresh review required.")
            runtime = measured_runtime(path, probe_runner=probe_runner, runner=runner)
            if file_metadata(path) != expected:
                raise ValueError("Reviewed source changed during inspection; fresh intake review required.")
            # Inputs are claimed by the shared asset lock. Preserve an existing
            # identity, and never substitute prepared-output identity for it.
            if not asset.content_identity:
                MediaAsset.objects.filter(pk=asset.pk, content_identity="", local_path=path).update(content_identity=digest)
            item.selected_input_hash = digest
            item.save(update_fields=["selected_input_hash"])
            if runtime is not None:
                MediaAsset.objects.filter(pk=asset.pk).update(runtime_seconds=runtime, runtime_provenance="measured")
                if asset.episode_id:
                    Episode.objects.filter(pk=asset.episode_id, runtime_seconds__isnull=True).update(runtime_seconds=runtime, runtime_provenance="measured")
        except (OSError, ValueError, RuntimeError) as exc:
            item.execution_status = "blocked"
            item.blocker = str(exc)
            item.approval_1_status = "stale"
            item.save(update_fields=["execution_status", "blocker", "approval_1_status"])


def process_preparation_batch(batch, **kwargs):
    # Relink and preparation use the same cross-process file claims, so SQLite
    # cannot allow a path/identity change between review and worker IO.
    with batch_asset_claims(batch):
        _establish_library_inputs(batch, probe_runner=kwargs.get("probe_runner"),
            runner=kwargs.get("runner", subprocess.run), item_ids=kwargs.get("item_ids"))
        return _process_claimed_preparation_batch(batch, **kwargs)


def _process_claimed_preparation_batch(batch, *, runner=subprocess.run, credential_resolver=None,
                              ftp_factory=StdlibFTPAdapter, ame_bridge=None,
                              ffmpeg_discoverer=discover_ffmpeg, probe_runner=None,
                              item_ids=None):
    """Execute a prepared batch through injected, inspectable boundaries.

    Missing paths/tools/credentials/capabilities become durable blockers; this
    function never infers success from environment variables alone.
    """
    blockers = []
    try:
        target_settings, config = _target_config(batch.target)
    except RuntimeError as exc:
        batch.status = "blocked"
        batch.notes = str(exc)
        batch.save(update_fields=["status", "notes"])
        for item in batch.items.filter(execution_status__in=("pending", "queued")):
            item.execution_status = "blocked"
            item.blocker = f"Needs attention: {exc}"
            item.save(update_fields=["execution_status", "blocker"])
        return {"batch": batch, "blockers": [str(exc)], "complete": False}
    artifact_root = Path(django_settings.DATA_DIR) / "ultranexus" / "renditions"
    artifact_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    approved_items = batch.approval_1_snapshot.get("items", [])
    approved_ids = {entry.get("asset_id") for entry in approved_items}
    current_ids = {str(value) for value in batch.items.values_list("asset__asset_id", flat=True)}
    approval_invalid = (
        batch.approval_1_status != "approved"
        or batch.approval_1_hash != canonical_hash(batch.approval_1_snapshot)
        or batch.approval_1_snapshot.get("target_id") != batch.target_id
        or batch.approval_1_snapshot.get("target_settings") != preparation_batch_snapshot(batch).get("target_settings")
        or approved_ids != current_ids
    )
    if approval_invalid:
        message = "Approval 1 is missing, invalid, or stale"
        if batch.approval_1_status == "approved":
            batch.approval_1_status = "stale"
        batch.status = "blocked"
        batch.notes = message
        batch.save(update_fields=["approval_1_status", "status", "notes"])
        batch.items.exclude(execution_status="ready").update(execution_status="blocked", blocker=message)
        return {"batch": batch, "blockers": [message], "complete": False}
    items = list(batch.items.select_related("asset"))
    live_snapshots = {}
    approved_by_asset = {entry["asset_id"]: entry for entry in approved_items}
    wanted_ids = {int(value) for value in item_ids} if item_ids is not None else None
    for item in items:
        if wanted_ids is not None and item.pk not in wanted_ids:
            # An explicit item job cannot read, invalidate or replay siblings.
            live_snapshots[str(item.asset.asset_id)] = approved_by_asset.get(str(item.asset.asset_id), preparation_snapshot(item))
            continue
        if item.execution_status == "ready" and item.resulting_binding_id:
            # Finished transfer evidence remains valid when source moves.
            live_snapshots[str(item.asset.asset_id)] = approved_by_asset.get(str(item.asset.asset_id), preparation_snapshot(item))
            continue
        path = item.selected_input_path or item.asset.local_path or item.asset.smb_reference
        metadata = {}
        if item.reviewed_file_size is not None:
            try:
                size, mtime = file_metadata(path)
                metadata = {"reviewed_file_size": size, "reviewed_mtime_ns": mtime}
            except (OSError, ValueError):
                metadata = {"reviewed_file_size": None, "reviewed_mtime_ns": None}
        live_snapshots[str(item.asset.asset_id)] = {
            **preparation_snapshot(item), **metadata,
            "selected_input_path": str(Path(path).resolve()) if path else "",
            "selected_input_hash": (_sha256_file(path) if item.selected_input_hash and path and Path(path).is_file() else ""),
        }
    persisted_hashes = {str(item.asset.asset_id): item.selected_input_hash or "" for item in items}
    def snapshot_matches(approved, current):
        if not current or approved.get("asset_id") != current.get("asset_id"):
            return False
        for key, value in approved.items():
            if key == "selected_input_hash" and not value:
                persisted = persisted_hashes.get(approved.get("asset_id"), "")
                if not persisted:
                    continue
                if current.get(key) != persisted:
                    return False
                continue
            if current.get(key) != value:
                return False
        return True
    changed_assets = [entry.get("asset_id") for entry in approved_items
        if not snapshot_matches(entry, live_snapshots.get(entry.get("asset_id")))]
    if changed_assets:
        message = "Approval 1 snapshot is stale; source input changed and needs a fresh review"
        batch.approval_1_status = "stale"
        batch.status = "blocked"
        batch.notes = message
        batch.save(update_fields=["approval_1_status", "status", "notes"])
        batch.items.filter(asset__asset_id__in=changed_assets).exclude(execution_status="ready").update(
            execution_status="blocked", blocker=message, approval_1_status="stale")
        return {"batch": batch, "blockers": [message], "complete": False}
    if item_ids is not None:
        wanted = {int(value) for value in item_ids}
        items = [item for item in items if item.pk in wanted]
    for item in items:
        if item.approval_1_status == "stale":
            blockers.append(f"{item.asset}: {item.blocker or 'fresh source review required'}")
            continue
        if item.resulting_inspection_id and item.resulting_inspection.status == "passed" and item.resulting_binding_id:
            continue
        if item.execution_status in {"blocked", "failed"} and not item_ids:
            # A later batch run must never silently retry an operator decision.
            continue
        # Keep UI progress granular while the worker advances one item at a
        # time.  Unknown future states are harmless to older schemas.
        item.execution_status = "encoding" if item.encode_before_transfer else "validating"
        item.save(update_fields=["execution_status"])
        attempt = None
        path = item.selected_input_path or item.asset.local_path or item.asset.smb_reference
        current = live_snapshots[str(item.asset.asset_id)]
        if not path or not Path(path).is_file():
            item.execution_status = "blocked"; item.blocker = "Needs attention: source path unavailable"; item.save(update_fields=["execution_status", "blocker"])
            blockers.append(f"{item.asset}: source path unavailable"); continue
        if not item.selected_input_hash:
            item.execution_status = "validating"
            item.save(update_fields=["execution_status"])
            try:
                item.selected_input_path = str(Path(path).resolve())
                item.selected_input_hash = _sha256_file(item.selected_input_path)
                item.save(update_fields=["selected_input_path", "selected_input_hash"])
                current["selected_input_path"] = item.selected_input_path
                current["selected_input_hash"] = item.selected_input_hash
            except OSError as exc:
                item.execution_status = "blocked"
                item.blocker = f"Needs attention: source file could not be hashed ({exc})"
                item.save(update_fields=["execution_status", "blocker"])
                blockers.append(f"{item.asset}: source file could not be hashed")
                continue
        secret_ref = config.get("secret_reference")
        if not config.get("host") or not config.get("media_directory") or not secret_ref:
            item.execution_status = "blocked"; item.blocker = "Needs attention: target host, media directory, or secret reference is unavailable"; item.save(update_fields=["execution_status", "blocker"])
            blockers.append(f"{item.asset}: target host, media directory, or secret reference is unavailable")
            continue
        approved_digest = current["selected_input_hash"]
        remote_filename = controller_filename(item.asset.file_name, approved_digest, encoded=item.encode_before_transfer)
        output = artifact_root / f"{item.asset.asset_id}-{uuid.uuid4().hex}-{remote_filename}"
        source_path = Path(path).resolve()
        probe_executable = str(Path(config.get("ffmpeg_executable") or "ffprobe").with_name("ffprobe"))
        try:
            if item.resulting_inspection_id and item.resulting_inspection.status == "passed" and item.resulting_binding_id:
                continue
            if _sha256_file(source_path) != approved_digest:
                raise RuntimeError("approved source changed before encoding")
            existing_binding = MediaBinding.objects.filter(asset=item.asset, target=batch.target,
                binding_type="encoded").select_related("local_inspection").first()
            if existing_binding:
                prior_inspection = existing_binding.local_inspection
                if (existing_binding.verification_basis != "locally_verified" or not prior_inspection
                        or prior_inspection.status != "passed" or existing_binding.bare_filename != remote_filename):
                    raise RuntimeError("Existing media binding requires separate reconciliation")
                output = Path(prior_inspection.local_path)
                if not output.is_file() or _sha256_file(output) != prior_inspection.media_hash:
                    raise RuntimeError("Retained prepared media changed; reconcile before retry")
                encoder_backend = prior_inspection.details.get("encoder_backend", "retained")
                command = ()
            elif item.encode_before_transfer:
                preset_path = Path(config.get("ame_preset") or "")
                bridge = ame_bridge or AMEBridge(django_settings.DATA_DIR)
                if preset_path.is_file() and bridge.available():
                    preset_hash = _sha256_file(preset_path)
                    encoder_backend = "adobe_media_encoder_uxp"
                    command = ("ame-uxp", "RenderQueue.renderFile", str(source_path),
                               str(preset_path.resolve()), str(output))
                    result = bridge.render(
                        source_path, preset_path, output,
                        source_sha256=approved_digest, preset_sha256=preset_hash,
                    )
                else:
                    encoder_backend = "ffmpeg"
                    executable = ffmpeg_discoverer(
                        (config.get("ffmpeg_executable"),) if config.get("ffmpeg_executable") else ()
                    )
                    if not executable:
                        bridge_detail = bridge.status().get("detail", "ChannelDex AME panel is unavailable")
                        raise RuntimeError(f"{bridge_detail} FFmpeg is not configured or executable.")
                    probe_executable = str(Path(executable).with_name("ffprobe"))
                    command = FFmpegEncoder(executable=executable).command(str(source_path), str(output)).argv
                    result = runner(command, check=False, capture_output=True, text=True)
                if getattr(result, "returncode", 1) != 0 or not output.is_file():
                    detail = (getattr(result, "stderr", "") or "").strip()
                    raise RuntimeError(detail or "encoder failed or produced no output")
            else:
                encoder_backend = "bypass"
                command = ()
                output = source_path
            item.execution_status = "validating"
            item.save(update_fields=["execution_status"])
            probe = (parse_ffprobe_json(probe_runner(str(output))) if probe_runner
                     else _run_ffprobe(output, runner=runner, executable=probe_executable))
            validate_nexus_mono(probe)
            digest = _sha256_file(output)
            if _sha256_file(source_path) != approved_digest:
                raise RuntimeError("approved source changed during preparation")
            if _sha256_file(output) != digest:
                raise RuntimeError("prepared media changed before transfer")
            inspection = MediaInspection.objects.create(
                asset=item.asset,
                target=batch.target,
                local_path=str(output),
                file_size=output.stat().st_size,
                probe_json=probe.raw,
                tool="ffprobe",
                profile="Nexus Mono",
                status="passed",
                media_hash=digest,
                details={"duration_units": probe.duration_units,
                         "nominal_frames": probe.nominal_frames, "duration": str(probe.duration),
                         "encoder_backend": encoder_backend, "encoder_command": list(command)},
            )
            item.execution_status = "transferring"
            item.save(update_fields=["execution_status"])
            allocation = _reserve_media_identifiers(batch.target, digest, remote_filename.casefold())
            resolver = credential_resolver or _keychain_password
            secret = resolver(secret_ref)
            if not secret:
                raise RuntimeError("target credentials unavailable")
            credentials = secret if isinstance(secret, dict) else {"password": secret}
            adapter = ftp_factory(
                config["host"],
                port=config.get("port") or 21,
                username=credentials.get("username") or config.get("ftp_username"),
                password=credentials.get("password"),
            )
            remote_path = posixpath.join(config["media_directory"].rstrip("/"), remote_filename)
            if isinstance(adapter, StdlibFTPAdapter):
                def transfer_progress(stage):
                    item.execution_status = stage
                    item.save(update_fields=["execution_status"])
                adapter.progress_callback = transfer_progress
            attempt = TransferAttempt.objects.create(item=item, target=batch.target, status="started")
            transfer_options = {"overwrite": False}
            if isinstance(adapter, StdlibFTPAdapter):
                owner_token = f"item-{item.pk}-{batch.approval_1_hash[:16]}"
                transfer_options["owner_token"] = owner_token
                attempt.evidence = {"owner_token": owner_token,
                                    "staging_path": adapter._staging_path(remote_path, owner_token)}
                attempt.save(update_fields=["evidence"])
            transfer = adapter.upload(str(output), remote_path, **transfer_options)
            if transfer.sha256.lower() != digest.lower():
                raise RuntimeError("remote transfer verification hash does not match the approved local bytes")
            item.execution_status = "verifying"
            item.save(update_fields=["execution_status"])
            with transaction.atomic():
                Device.objects.select_for_update().get(pk=batch.target_id)
                binding = MediaBinding.objects.filter(asset=item.asset, target=batch.target,
                    binding_type="encoded").select_related("local_inspection").first()
                if binding:
                    if (binding.verification_basis != "locally_verified" or not binding.local_inspection
                            or binding.local_inspection.media_hash != digest
                            or binding.external_reference != transfer.remote_path
                            or binding.bare_filename != remote_filename
                            or binding.media_id_uint16 != allocation.media_id_uint16
                            or binding.resource_reference_uint32 != allocation.resource_reference_uint32):
                        raise RuntimeError("Existing binding differs from verified transfer; reconcile before retry")
                    inspection = binding.local_inspection
                else:
                    binding = MediaBinding(asset=item.asset, target=batch.target, binding_type="encoded",
                        media_id_uint16=allocation.media_id_uint16,
                        resource_reference_uint32=allocation.resource_reference_uint32,
                        bare_filename=remote_filename, profile="Nexus Mono", verification_basis="locally_verified",
                        local_inspection=inspection, external_reference=transfer.remote_path, notes="Verified FTP transfer")
                    binding.full_clean()
                    binding.save()
                attempt.status = "succeeded"
                attempt.external_reference = transfer.remote_path
                attempt.artifact_hash = transfer.sha256
                attempt.evidence = {**attempt.evidence, "reused": transfer.reused,
                                    "verified_sha256": transfer.sha256}
                attempt.save(update_fields=["status", "external_reference", "artifact_hash", "evidence"])
                item.resulting_inspection = inspection
                item.resulting_binding = binding
                item.execution_status = "ready"
                item.blocker = ""
                item.save(update_fields=["resulting_inspection", "resulting_binding", "execution_status", "blocker"])
        except Exception as exc:
            if attempt is not None:
                # A rolled-back success write leaves the Python object stale.
                TransferAttempt.objects.filter(pk=attempt.pk, status="started").update(
                    status="failed", notes=str(exc)
                )
            item.execution_status = "blocked" if isinstance(exc, CompatibilityError) else "failed"; item.blocker = str(exc); item.save(update_fields=["execution_status", "blocker"]); blockers.append(f"{item.asset}: {exc}")
    remaining = batch.items.exclude(execution_status="ready")
    batch.status = "blocked" if remaining.exists() else "complete"
    batch.notes = "; ".join(dict.fromkeys(blockers))
    batch.save(update_fields=["status", "notes"])
    return {"batch": batch, "blockers": blockers, "complete": not blockers}


def process_preparation_job(job, **kwargs):
    """Run one durable Approval-1 job and retain its terminal result."""
    if job.status in {"succeeded", "failed", "cancelled"}:
        return job
    now = timezone.now()
    job.status = "running"
    job.started_at = now
    job.save(update_fields=["status", "started_at"])
    try:
        item_ids = job.result.get("item_ids") if isinstance(job.result, dict) else None
        result = process_preparation_batch(job.batch, item_ids=item_ids, **kwargs)
    except Exception as exc:
        result = {"complete": False, "blockers": [str(exc)]}
    job.finished_at = timezone.now()
    prior = job.result if isinstance(job.result, dict) else {}
    job.result = {"complete": result["complete"], "blockers": result["blockers"], **({"item_ids": prior["item_ids"]} if prior.get("item_ids") else {})}
    job.status = "succeeded" if result["complete"] else "failed"
    job.error = "" if result["complete"] else "; ".join(result["blockers"])
    job.save(update_fields=["status", "finished_at", "result", "error"])
    if result["complete"]:
        try:
            from .guided_delivery import advance_guided_after_media
            advance_guided_after_media(job.batch)
        except ValueError as exc:
            from .models import GuidedEpisodeDelivery
            GuidedEpisodeDelivery.objects.filter(preparation_batch=job.batch).update(
                state="blocked", last_error=str(exc))
    return job


def generate_nmg_artifact(batch):
    """Generate one immutable, locally validated selected-change NMG revision."""
    if batch.status == "cancelled":
        raise ValueError("Cancelled publications cannot generate artifacts")
    if batch.workflow_mode != "selected_changes":
        raise ValueError("Full-week NMG generation remains disabled pending qualification.")
    cycle_blockers = publication_cycle_provenance_blockers(batch)
    if cycle_blockers:
        raise ValueError("Cycle selection is stale: " + "; ".join(cycle_blockers))
    target_settings, config = _target_config(batch.target)
    target_blockers = restricted_target_blockers(target_settings)
    if target_blockers:
        raise ValueError("Target qualification is incomplete: " + "; ".join(target_blockers))
    generation_settings = settings_record_snapshot(target_settings)
    base_path = Path(config.get("base_nmg_path") or "")
    if not base_path.is_file() or not config.get("base_nmg_hash"):
        raise ValueError("A readable, hash-qualified base NMG is required.")
    template_reference = target_settings.settings.get("nmg_resource_template_reference")
    schedule_template_base = target_settings.settings.get("nmg_schedule_template_base")
    if not template_reference or schedule_template_base is None:
        raise ValueError("Qualified NMG resource and schedule template identifiers are required.")
    schedule_template_base = int(schedule_template_base)
    if schedule_template_base < SCHEDULE_BASE or (schedule_template_base - SCHEDULE_BASE) % SCHEDULE_STRIDE:
        raise ValueError("The NMG schedule template offset is not aligned.")

    selections = list(batch.occurrence_selections.select_related(
        "occurrence", "occurrence__station", "occurrence__asset"
    ).order_by("occurrence__starts_at", "pk"))
    stale = [entry.occurrence.label for entry in selections if entry.occurrence_revision != entry.occurrence.revision]
    if stale:
        raise ValueError("Occurrence revisions changed: " + ", ".join(stale))
    preview = preview_schedule([entry.occurrence for entry in selections if entry.operation != "delete"],
                               target=batch.target, research_passed=True)
    if preview["blockers"]:
        raise ValueError("NMG generation blocked: " + "; ".join(preview["blockers"]))
    image = NMGImage.from_file(base_path, expected_sha256=config["base_nmg_hash"])
    image.validate_restricted()
    base_image = image
    base_timeline = analyze_nmg_timeline(image)
    bin_base = None
    if any(item.operation != "add" for item in selections):
        if not config.get("base_bin_path") or not config.get("base_bin_hash"):
            raise ValueError("Selected edits require the exact qualified controller BIN base")
        bin_base = BinImage.from_file(config["base_bin_path"], expected_sha256=config["base_bin_hash"])
    schedule_template_record = image.data[schedule_template_base:schedule_template_base+SCHEDULE_STRIDE]
    template_resource = next((item for item in image.resources() if item.reference == int(template_reference)), None)
    if not template_resource:
        raise ValueError("Qualified Nexus Mono resource template is absent from the base NMG.")
    nmg_template_hash = hashlib.sha256(
        image.data[template_resource.base:template_resource.base + BIN_RESOURCE_STRIDE]
        + schedule_template_record
    ).hexdigest()
    if nmg_template_hash != target_settings.nmg_template_sha256.lower():
        raise ValueError("Qualified NMG template identity changed")
    next_occurrence_id = max((item.occurrence_id for item in image.schedules()), default=0) + 1
    manifest_items = []
    for selection in selections:
        occurrence = selection.occurrence
        source_info = {}
        if selection.operation != "add":
            slot = selection.source_bin_slot
            source = next((item for item in bin_base.schedules if item.slot == slot), None)
            if source is None:
                raise ValueError(f"{occurrence.label}: selected source BIN slot is not active")
            bin_record = bin_base.data[source.offset:source.offset + BIN_SCHEDULE_STRIDE]
            if hashlib.sha256(bin_record).hexdigest() != selection.source_bin_record_hash.lower():
                raise ValueError(f"{occurrence.label}: selected source BIN record changed")
            matches = [item for item in image.schedules() if not item.title.startswith("Switchback")
                       and (item.reference, item.day, item.start) == (source.reference, source.day, source.start)]
            if len(matches) != 1:
                raise ValueError(f"{occurrence.label}: source event cannot be mapped unambiguously to NMG")
            source_nmg = matches[0]
            nmg_record = image.data[source_nmg.base:source_nmg.base + SCHEDULE_STRIDE]
            image = image.remove_schedule(target_base=source_nmg.base,
                                          expected_record_sha256=hashlib.sha256(nmg_record).hexdigest())
            source_info = {"source_bin_slot": slot, "source_bin_record_hash": selection.source_bin_record_hash.lower(),
                           "source_nmg_record_hash": hashlib.sha256(nmg_record).hexdigest()}
            if selection.operation == "delete":
                manifest_items.append({"occurrence_id": occurrence.pk,
                                       "occurrence_revision": selection.occurrence_revision,
                                       "operation": "delete", **source_info})
                continue
        binding = schedule_ready_binding(occurrence.asset, batch.target)
        if not binding or binding.resource_reference_uint32 is None or binding.media_id_uint16 is None:
            raise ValueError(f"{occurrence.label}: a schedule-ready binding with controller IDs is required")
        resource = next((item for item in image.resources() if item.reference == binding.resource_reference_uint32), None)
        if resource and (resource.filename != binding.bare_filename or
                         (resource.media_id not in (0, binding.media_id_uint16))):
            raise ValueError(f"{occurrence.label}: controller resource identity differs from its ChannelDex binding")
        if not resource:
            if binding.verification_basis != "locally_verified" or not binding.local_inspection_id:
                raise ValueError(f"{occurrence.label}: attested legacy resource is absent from the base NMG")
            if any(item.media_id == binding.media_id_uint16 for item in image.resources() if item.media_id):
                raise ValueError(f"{occurrence.label}: Media ID collides with the controller base")
            if any(item.filename.casefold() == binding.bare_filename.casefold() for item in image.resources() if item.filename):
                raise ValueError(f"{occurrence.label}: media filename collides with the controller base")
            probe = parse_ffprobe_json(binding.local_inspection.probe_json)
            bitrate = probe.video.get("bit_rate") or probe.raw.get("format", {}).get("bit_rate")
            image = image.append_resource(
                template=template_resource,
                title=occurrence.label,
                filename=binding.bare_filename,
                storage=template_resource.storage,
                comment="ChannelDex",
                reference=binding.resource_reference_uint32,
                media_id=binding.media_id_uint16,
                duration_units=probe.duration_units,
                rounded_seconds=(probe.duration_units + 29) // 30,
                video_bitrate=int(bitrate) if bitrate else None,
                width=probe.width,
                height=probe.height,
            )
            resource = next(item for item in image.resources() if item.reference == binding.resource_reference_uint32)
        zone = ZoneInfo(occurrence.station.timezone)
        local_start = occurrence.starts_at.astimezone(zone)
        day = (local_start.weekday() + 1) % 7
        start = week_seconds(day, local_start.hour, local_start.minute, local_start.second)
        play_duration = resource.rounded_seconds or ((resource.duration_units + 29) // 30)
        if play_duration <= 0:
            raise ValueError(f"{occurrence.label}: controller resource duration is unavailable")
        if play_duration > occurrence.planned_duration_seconds:
            raise ValueError(f"{occurrence.label}: media exceeds its fixed schedule slot")
        gap = next((item for item in image.schedules()
                    if item.day == day and item.start <= start
                    and item.end >= start + play_duration
                    and item.title.startswith("Switchback")), None)
        if not gap:
            raise ValueError(f"{occurrence.label}: no containing Switchback exists in the qualified base")
        image = image.insert_schedule(
            template_base=schedule_template_base,
            target_base=gap.base,
            resource=resource,
            occurrence_id=next_occurrence_id,
            day=day,
            start=start,
            duration=play_duration,
            title=occurrence.label,
            filename=binding.bare_filename,
            comment="ChannelDex",
            out_frames=resource.duration_units or play_duration * 30,
            template_record=schedule_template_record,
        )
        manifest_items.append({"occurrence_id": occurrence.pk, "occurrence_revision": selection.occurrence_revision,
                               "operation": selection.operation, **source_info,
                               "nmg_occurrence_id": next_occurrence_id,
                               "resource_reference": binding.resource_reference_uint32, "play_duration_seconds": play_duration})
        next_occurrence_id += 1
    image.validate_restricted()
    mutation_plan = MutationPlan.between(base_image.data, image.data, "selected-changes")
    image, audit = base_image.apply(mutation_plan)
    generated_timeline = analyze_nmg_timeline(image)
    if generated_timeline["intentional_uncovered_gaps"] != base_timeline["intentional_uncovered_gaps"]:
        raise ValueError("Selected changes altered qualified intentional virtual-channel gaps")
    output_root = Path(django_settings.DATA_DIR) / "ultranexus" / "schedules"
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = {**image.manifest(), "base_sha256": config["base_nmg_hash"], "items": manifest_items,
                "template_sha256": nmg_template_hash, "timeline": generated_timeline, "audit": audit,
                "target_id": batch.target_id, "target_settings": generation_settings,
                "workflow_mode": batch.workflow_mode, "reconciliation_mode": batch.reconciliation_mode}
    temp_path = None
    output = None
    try:
        with NamedTemporaryFile("wb", suffix=".nmg.part", delete=False, dir=output_root) as handle:
            handle.write(image.data)
            handle.flush()
            os.fsync(handle.fileno())
            temp_path = Path(handle.name)
        reparsed = NMGImage.from_file(temp_path, expected_sha256=manifest["sha256"])
        reparsed.validate_restricted()
        if reparsed.manifest() != image.manifest():
            raise ValueError("NMG disk reparse differs from the reviewed artifact")
        with transaction.atomic():
            Device.objects.select_for_update().get(pk=batch.target_id)
            locked = SchedulePublicationBatch.objects.select_for_update().get(pk=batch.pk)
            if locked.status == "cancelled":
                raise ValueError("Publication cancelled during generation")
            current_settings = UltraNexusTargetSettings.objects.select_for_update().filter(
                target_id=batch.target_id, is_current=True
            ).first()
            if settings_record_snapshot(current_settings) != generation_settings:
                raise ValueError("UltraNEXUS target settings changed during NMG generation.")
            revision = (locked.artifact_revisions.filter(artifact_type="nmg").order_by("-revision").values_list("revision", flat=True).first() or 0) + 1
            output_candidate = output_root / f"publication-{batch.pk}-r{revision}-{manifest['sha256']}-{uuid.uuid4().hex}.nmg"
            if output_candidate.exists():
                raise ValueError("Refusing to replace an existing immutable NMG artifact.")
            os.replace(temp_path, output_candidate)
            temp_path = None
            output = output_candidate
            artifact = ArtifactRevision.objects.create(
                publication_batch=locked, artifact_type="nmg", revision=revision,
                file_reference=str(output), content_hash=manifest["sha256"], manifest=manifest,
                scope="change_set", base_controller_bin_hash=((locked.controller_snapshot.payload if locked.controller_snapshot_id else {}) or {}).get("captured_sha256", ""),
                validation={"status": "passed", "layout": image.header.version, "audit": audit},
            )
            if locked.approval_2_status == "approved":
                invalidate_snapshot(locked, approval=2, reason="generated schedule artifact changed")
        return artifact
    except Exception:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        if output:
            output.unlink(missing_ok=True)
        raise


def generate_bin_artifact(batch):
    if batch.status == "cancelled":
        raise ValueError("Cancelled publications cannot generate artifacts")
    cycle_blockers = publication_cycle_provenance_blockers(batch)
    if cycle_blockers:
        raise ValueError("Cycle selection is stale: " + "; ".join(cycle_blockers))
    """Build a paired target-specific BIN from a reviewed NMG mutation set."""
    if batch.workflow_mode != "selected_changes" or batch.reconciliation_mode != "preserve":
        raise ValueError("Restricted BIN creation supports selected preserved changes only")
    target_settings, config = _target_config(batch.target)
    target_blockers = [item for item in restricted_target_blockers(target_settings)
                       if "base_bin_hash" not in item and "base_nmg_hash" not in item]
    if target_blockers:
        raise ValueError("Target qualification is incomplete: " + "; ".join(target_blockers))
    settings_snapshot = settings_record_snapshot(target_settings)
    if config.get("schedule_path") != "/internal/schedule/schedule.bin":
        raise ValueError("Qualified controller schedule path must be reviewed and saved")
    snapshot = batch.controller_snapshot if batch.controller_snapshot_id else None
    if not snapshot or batch.controller_snapshot_hash != snapshot.snapshot_hash:
        raise ValueError("A fresh batch-bound controller BIN pull is required")
    captured_path = snapshot.source_reference
    captured_hash = snapshot.payload.get("captured_sha256", "")
    if not captured_path or not captured_hash:
        raise ValueError("Controller snapshot is incomplete")
    nmg_artifact = batch.artifact_revisions.filter(artifact_type="nmg").order_by("-revision").first()
    if not nmg_artifact or nmg_artifact.manifest.get("target_settings") != settings_snapshot:
        raise ValueError("Generate a current NMG artifact before its paired BIN")
    if _sha256_file(nmg_artifact.file_reference) != nmg_artifact.content_hash:
        raise ValueError("NMG artifact bytes changed")
    nmg = NMGImage.from_file(nmg_artifact.file_reference, expected_sha256=nmg_artifact.content_hash)
    nmg.validate_restricted()
    base = BinImage.from_file(captured_path, expected_sha256=captured_hash)
    image = base
    items = nmg_artifact.manifest.get("items", [])
    selections = list(batch.occurrence_selections.order_by("occurrence__starts_at", "pk"))
    if [(x.occurrence_id, x.occurrence_revision, x.operation) for x in selections] != [
        (x.get("occurrence_id"), x.get("occurrence_revision"), x.get("operation", "add")) for x in items
    ]:
        raise ValueError("NMG selected changes no longer match this publication batch")
    removed = set()
    for selection, item in zip(selections, items):
        if selection.operation == "add":
            continue
        slot = selection.source_bin_slot
        old = next((record for record in base.schedules if record.slot == slot), None)
        if old is None or old.title.startswith("Switchback") or slot in removed:
            raise ValueError("Selected source BIN record is absent or ambiguous")
        old_bytes = base.data[old.offset:old.offset + BIN_SCHEDULE_STRIDE]
        if hashlib.sha256(old_bytes).hexdigest() != selection.source_bin_record_hash.lower():
            raise ValueError("Selected source BIN record hash changed")
        removed.add(slot)
    template_ref = target_settings.settings.get("bin_resource_template_reference")
    template = next((r for r in image.resources if r.reference == template_ref), None)
    if template is None:
        raise ValueError("Qualified BIN resource template is unavailable")
    template_slot = target_settings.settings.get("bin_schedule_template_slot")
    schedule_template = next((s for s in image.schedules if s.slot == template_slot), None)
    if schedule_template is None or schedule_template.title.startswith("Switchback"):
        raise ValueError("Qualified BIN schedule template is unavailable")
    bin_template_hash = hashlib.sha256(
        image.data[template.offset:template.offset + BIN_RESOURCE_STRIDE]
        + image.data[schedule_template.offset:schedule_template.offset + BIN_SCHEDULE_STRIDE]
    ).hexdigest()
    if bin_template_hash != target_settings.bin_template_sha256.lower():
        raise ValueError("Qualified BIN template identity changed")
    new_events = []
    affected_ranges = []
    data = bytearray(image.data)
    for selection, item in zip(selections, items):
        ref = item.get("resource_reference")
        if selection.operation != "delete" and not ref:
            raise ValueError("Selected NMG resource reference is missing")
        nmg_resource = next((r for r in nmg.resources() if r.reference == ref), None)
        if selection.operation != "delete" and nmg_resource is None:
            raise ValueError("Selected NMG resource is missing")
        current = next((r for r in image.resources if r.reference == ref), None)
        if selection.operation != "delete" and current is None:
            source = nmg.data[nmg_resource.base:nmg_resource.base + BIN_RESOURCE_STRIDE]
            if image.data[template.offset + 0x3e:template.offset + 0x43] != source[0x3e:0x43]:
                raise ValueError("NMG and BIN technical templates are not profile-compatible")
            image, _ = image.append_resource_from_template(
                template, reference=ref, title=nmg_resource.title,
                filename=nmg_resource.filename, media_id=nmg_resource.media_id,
                storage=nmg_resource.storage, comment=nmg_resource.comment,
                group=struct.unpack_from("<I", source)[0],
                duration_units=nmg_resource.duration_units,
                rounded_seconds=nmg_resource.rounded_seconds,
                bitrate=struct.unpack_from("<I", source, 0x3a)[0],
                width=struct.unpack_from("<H", source, 0x150)[0],
                height=struct.unpack_from("<H", source, 0x152)[0],
            )
            data = bytearray(image.data)
            current = next(r for r in image.resources if r.reference == ref)
        if selection.operation != "delete" and (current.filename, current.media_id) != (nmg_resource.filename, nmg_resource.media_id):
            raise ValueError("BIN resource identity differs from reviewed NMG")
        lineage = item.get("nmg_occurrence_id")
        matched = [s for s in nmg.schedules() if s.occurrence_id == lineage and not s.title.startswith("Switchback")]
        if selection.operation != "delete" and (len(matched) != 1 or matched[0].reference != ref):
            raise ValueError("Selected NMG schedule event is missing or ambiguous")
        if selection.operation == "delete":
            start = BIN_SCHEDULE_BASE + selection.source_bin_slot * BIN_SCHEDULE_STRIDE
            data[start:start + BIN_SCHEDULE_STRIDE] = b"\0" * BIN_SCHEDULE_STRIDE
            continue
        event = matched[0]
        raw = nmg.data[event.base:event.base + BIN_SCHEDULE_STRIDE]
        target_slot = selection.source_bin_slot
        if selection.operation == "add":
            blank = next((i for i in range(3000)
                          if data[BIN_SCHEDULE_BASE + i * BIN_SCHEDULE_STRIDE:
                                 BIN_SCHEDULE_BASE + (i + 1) * BIN_SCHEDULE_STRIDE] == b"\0" * BIN_SCHEDULE_STRIDE), None)
            if blank is None:
                raise ValueError("BIN schedule capacity exhausted")
            target_slot = blank
        start = BIN_SCHEDULE_BASE + target_slot * BIN_SCHEDULE_STRIDE
        data[start:start + BIN_SCHEDULE_STRIDE] = raw
        new_events.append(raw)
        affected_ranges.append((event.start, event.end))
    image, audit = image._schedule_result(data, "selected-changes")
    affected = []
    excluded_slots = {s.source_bin_slot for s in selections
                       if s.operation != "add" and s.source_bin_slot is not None}
    affected_slots = set()
    for selection, item in zip(selections, items):
        if selection.operation == "delete":
            continue
        event = next((s for s in nmg.schedules() if s.occurrence_id == item.get("nmg_occurrence_id")
                      and not s.title.startswith("Switchback")), None)
        found = next((s for s in image.executable_schedules
                      if event and s.reference == event.reference and s.occurrence == event.occurrence_id), None)
        nmg_raw = nmg.data[event.base:event.base + BIN_SCHEDULE_STRIDE] if event else b""
        nmg_storage = (nmg_raw[0xb7:0xb7 + 32].split(b"\0", 1)[0].decode("ascii")
                       if event else "")
        expected_contract = (
            event.reference, event.occurrence_id, event.day, event.start, event.end,
            event.duration, struct.unpack_from("<I", nmg_raw, 0x3b)[0],
            struct.unpack_from("<I", nmg_raw, 0x3f)[0], event.title, event.filename,
            nmg_storage, event.comment,
        ) if event else None
        actual_contract = (
            found.reference, found.occurrence, found.day, found.start, found.end,
            found.duration, found.in_point, found.out_point, found.title,
            found.filename, found.storage, found.comment,
        ) if found else None
        if event is None or found is None or actual_contract != expected_contract:
            raise ValueError("Affected NMG event did not survive BIN serialization")
        affected.append((found.start, found.end))
        affected_slots.add(found.slot)
    live = [(s.start, s.end, s.slot) for s in image.executable_schedules
            if s.slot not in excluded_slots and s.slot not in affected_slots]
    for start, end in affected:
        if any(start < other_end and other_start < end
               for other_start, other_end, _slot in live):
            raise ValueError("Affected NMG/BIN event overlaps retained live event")
    parity = {"status": "passed", "scope": "change_set", "semantics": "affected-only",
              "event_count": len(affected), "affected_intervals": affected}
    introduced_resources = sorted({resource.reference for resource in image.resources}
                                  - {resource.reference for resource in base.resources})
    manifest = {**image.manifest(), "base_sha256": captured_hash,
                "base_controller_bin_hash": captured_hash, "scope": "change_set",
                "source_nmg_hash": nmg_artifact.content_hash, "items": items,
                "target_settings": settings_snapshot, "audit": audit,
                "removed_source_slots": sorted(removed),
                "introduced_resource_references": introduced_resources,
                "template_sha256": bin_template_hash, "parity": parity}
    mutation_plan = {"scope": "change_set", "controller_snapshot_hash": snapshot.snapshot_hash,
                     "items": items, "affected_intervals": affected}
    mutation_plan_hash = canonical_hash(mutation_plan)
    manifest["mutation_plan_hash"] = mutation_plan_hash
    root = Path(django_settings.DATA_DIR) / "ultranexus" / "schedules"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = output = None
    try:
        with NamedTemporaryFile("wb", suffix=".bin.part", delete=False, dir=root) as stream:
            stream.write(image.data); stream.flush(); os.fsync(stream.fileno())
            temporary = Path(stream.name)
        BinImage.from_file(temporary, expected_sha256=manifest["sha256"])
        with transaction.atomic():
            Device.objects.select_for_update().get(pk=batch.target_id)
            locked = SchedulePublicationBatch.objects.select_for_update().get(pk=batch.pk)
            if locked.status == "cancelled":
                raise ValueError("Publication cancelled during generation")
            if settings_record_snapshot(UltraNexusTargetSettings.objects.filter(target=batch.target, is_current=True).first()) != settings_snapshot:
                raise ValueError("Target settings changed during BIN generation")
            if (locked.controller_snapshot_id != snapshot.pk or
                    locked.controller_snapshot_hash != snapshot.snapshot_hash):
                raise ValueError("Controller snapshot changed during BIN generation")
            locked.mutation_plan = mutation_plan
            locked.mutation_plan_hash = mutation_plan_hash
            locked.save(update_fields=["mutation_plan", "mutation_plan_hash"])
            revision = (locked.artifact_revisions.filter(artifact_type="bin").order_by("-revision").values_list("revision", flat=True).first() or 0) + 1
            output = root / f"publication-{batch.pk}-r{revision}-{manifest['sha256']}-{uuid.uuid4().hex}.bin"
            if output.exists():
                raise ValueError("Refusing to replace an existing BIN artifact")
            os.replace(temporary, output); temporary = None
            artifact = ArtifactRevision.objects.create(
                publication_batch=locked, artifact_type="bin", revision=revision,
                file_reference=str(output), content_hash=manifest["sha256"], manifest=manifest,
                scope="change_set", base_controller_bin_hash=captured_hash,
                validation={"status": "passed", "target_id": batch.target_id,
                            "source_nmg_hash": nmg_artifact.content_hash,
                            "occurrences": items, "audit": audit, "parity": parity},
            )
            if locked.approval_2_status == "approved":
                invalidate_snapshot(locked, approval=2, reason="generated schedule artifact changed")
        return artifact
    except Exception:
        if temporary: temporary.unlink(missing_ok=True)
        if output: output.unlink(missing_ok=True)
        raise


def publication_cycle_provenance_blockers(batch):
    """Reject changed cycle/media contracts, including detached occurrences."""
    from .schedule_preparation import _assignment_snapshot, matches_planned_video
    blockers = []
    for choice in batch.cycle_selections.select_related("assignment__show__station", "asset", "preparation_item__batch"):
        snapshot = choice.reviewed_snapshot
        if snapshot.get("target_settings") != target_settings_snapshot(batch.target):
            blockers.append("Target settings changed since cycle review")
        if snapshot.get("assignment") != _assignment_snapshot(choice.assignment):
            blockers.append(f"Cycle {choice.assignment_id} changed; review a new schedule plan")
        if not matches_planned_video(choice):
            blockers.append(f"Cycle {choice.assignment_id} media version changed")
        selected = list(batch.occurrence_selections.filter(
            occurrence_id__in=[entry["id"] for entry in snapshot.get("occurrences", [])]
        ).select_related("occurrence"))
        if len(selected) != len(snapshot.get("occurrences", [])) or any(
            entry.occurrence.weekly_assignment_id != choice.assignment_id
            or entry.occurrence.asset_id != choice.asset_id for entry in selected if entry.operation != "delete"
        ):
            blockers.append(f"Cycle {choice.assignment_id} occurrence or media selection changed")
    return blockers


def publication_artifact_blockers(batch):
    """Rehash artifacts and confirm the generated schedule matches this batch."""
    blockers = publication_cycle_provenance_blockers(batch)
    artifacts = []
    for artifact_type in ("nmg", "bin"):
        artifact = batch.artifact_revisions.filter(artifact_type=artifact_type).order_by("-revision").first()
        if artifact:
            artifacts.append(artifact)
    if not artifacts:
        return blockers + ["validated NMG/BIN artifact is required"]
    if not any(item.artifact_type == "nmg" for item in artifacts):
        blockers.append("a validated NMG review artifact is required")
    if not any(item.artifact_type == "bin" for item in artifacts):
        blockers.append("a separately validated BIN delivery artifact is required")
    expected_items = [
        {"occurrence_id": entry.occurrence_id, "occurrence_revision": entry.occurrence_revision,
         "operation": entry.operation, "source_bin_slot": entry.source_bin_slot,
         "source_bin_record_hash": entry.source_bin_record_hash.lower()}
        for entry in batch.occurrence_selections.order_by("occurrence__starts_at", "pk")
    ]
    current_settings = target_settings_snapshot(batch.target)
    selected_nmg = next((item for item in artifacts if item.artifact_type == "nmg"), None)
    for artifact in artifacts:
        path = Path(artifact.file_reference)
        if not path.is_file():
            blockers.append(f"{artifact.artifact_type.upper()} revision {artifact.revision} file is unavailable")
            continue
        if _sha256_file(path) != artifact.content_hash:
            blockers.append(f"{artifact.artifact_type.upper()} revision {artifact.revision} hash changed")
        if artifact.validation.get("status") != "passed":
            blockers.append(f"{artifact.artifact_type.upper()} revision {artifact.revision} lacks passed validation")
        if artifact.artifact_type == "nmg":
            actual_items = [
                {"occurrence_id": item.get("occurrence_id"), "occurrence_revision": item.get("occurrence_revision"),
                 "operation": item.get("operation", "add"), "source_bin_slot": item.get("source_bin_slot"),
                 "source_bin_record_hash": item.get("source_bin_record_hash", "").lower()}
                for item in artifact.manifest.get("items", [])
            ]
            if actual_items != expected_items:
                blockers.append("NMG occurrence revisions do not match the publication batch")
            if artifact.manifest.get("target_id") != batch.target_id or artifact.manifest.get("target_settings") != current_settings:
                blockers.append("NMG target settings changed after generation")
            if artifact.manifest.get("workflow_mode") != batch.workflow_mode or artifact.manifest.get("reconciliation_mode") != batch.reconciliation_mode:
                blockers.append("NMG workflow or reconciliation mode changed after generation")
        if artifact.artifact_type == "bin":
            actual_items = [
                {"occurrence_id": item.get("occurrence_id"), "occurrence_revision": item.get("occurrence_revision"),
                 "operation": item.get("operation", "add"), "source_bin_slot": item.get("source_bin_slot"),
                 "source_bin_record_hash": item.get("source_bin_record_hash", "").lower()}
                for item in artifact.validation.get("occurrences", [])
            ]
            if actual_items != expected_items:
                blockers.append("BIN occurrence revisions do not match the publication batch")
            if artifact.validation.get("target_id") != batch.target_id:
                blockers.append("BIN target does not match the publication batch")
            captured_hash = ((batch.controller_snapshot.payload if batch.controller_snapshot_id else {})
                             or {}).get("captured_sha256", "")
            if not captured_hash or artifact.base_controller_bin_hash != captured_hash:
                blockers.append("BIN was generated from a different controller snapshot")
            if artifact.manifest.get("mutation_plan_hash") != batch.mutation_plan_hash:
                blockers.append("BIN mutation plan no longer matches the publication batch")
            if not selected_nmg or artifact.validation.get("source_nmg_hash") != selected_nmg.content_hash:
                blockers.append("BIN validation is not linked to the selected NMG revision")
    return blockers


def publication_snapshot(batch):
    selections = batch.occurrence_selections.select_related("occurrence").order_by("occurrence__starts_at", "pk")
    controller = (batch.controller_snapshot if batch.controller_snapshot_id else None) or batch.target.controller_snapshots.order_by("-revision").first()
    controller_hash = batch.controller_snapshot_hash or (controller.snapshot_hash if controller else "")
    artifacts = []
    for artifact_type in ("nmg", "bin"):
        artifact = batch.artifact_revisions.filter(artifact_type=artifact_type).order_by("-revision").values(
            "artifact_type", "revision", "content_hash"
        ).first()
        if artifact:
            artifacts.append(artifact)
    media = []
    for selection in selections:
        binding = schedule_ready_binding(selection.occurrence.asset, batch.target)
        if binding:
            media.append({"asset_id": str(binding.asset.asset_id), "binding_id": binding.pk,
                          "verification_basis": binding.verification_basis,
                          "inspection_hash": binding.local_inspection.media_hash if binding.local_inspection_id else "",
                          "legacy_attestation_hash": binding.legacy_attestation_hash})
    from .schedule_preparation import _assignment_snapshot, _asset_snapshot
    cycles = [{"assignment": _assignment_snapshot(choice.assignment),
               "asset": _asset_snapshot(choice.asset), "reviewed_snapshot": choice.reviewed_snapshot}
              for choice in batch.cycle_selections.select_related("assignment__show__station", "asset")]
    result = {"target_id": batch.target_id, "target_settings": target_settings_snapshot(batch.target),
            "workflow_mode": batch.workflow_mode,
            "reconciliation_mode": batch.reconciliation_mode,
            "requested_activation_at": batch.requested_activation_at.isoformat() if batch.requested_activation_at else None,
            "controller_snapshot_hash": controller_hash,
            "mutation_plan_hash": batch.mutation_plan_hash,
            "preparation_kind": batch.preparation_kind,
            "artifacts": artifacts,
            "media": media, "cycles": cycles,
            "occurrences": [{"id": s.occurrence_id, "revision": s.occurrence_revision,
                             "operation": s.operation, "source_bin_slot": s.source_bin_slot,
                             "source_bin_record_hash": s.source_bin_record_hash.lower()} for s in selections]}
    if batch.approval_2_snapshot.get("review_hash"):
        result["review_hash"] = batch.approval_2_snapshot["review_hash"]
    return result


# Descriptive aliases keep callers decoupled from the storage field names.
canonical_snapshot_hash = canonical_hash
approve_approval_snapshot = approve_snapshot
invalidate_approval_snapshot = invalidate_snapshot
preview_schedule_batch = preview_schedule
process_due_job = process_due_job_state
