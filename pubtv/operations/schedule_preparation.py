"""Reviewed cycle/media selection, independent of the media worker."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import uuid

from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Max, Q
from django.shortcuts import render, redirect
from django.utils import timezone

from .automation import canonical_hash, schedule_ready_binding, target_settings_snapshot
from .models import (Device, MediaAsset, Occurrence, OccurrenceRevisionSelection,
    PreparationBatchItem, PublicationCycleSelection, SchedulePublicationBatch,
    UploadedOccurrenceCoverage, WeeklyEpisodeAssignment)
from .services import audit
from .active_station import resolve_active_station

SALT = "channeldex.schedule-cycle-review.v1"


class SchedulePreparationError(ValueError):
    pass


class SchedulePreparationStale(SchedulePreparationError):
    pass


@dataclass
class PreparationRow:
    assignment: WeeklyEpisodeAssignment
    asset: MediaAsset | None
    occurrences: tuple
    excluded: tuple
    readiness: str
    blockers: tuple
    entries: tuple
    job: PreparationBatchItem | None


def _assignment_snapshot(assignment):
    return {"id": assignment.pk, "show_id": assignment.show_id,
        "week_start": str(assignment.week_start), "premiere_date": str(assignment.premiere_date),
        "episode_id": assignment.episode_id, "selection_type": assignment.selection_type,
        "timezone": assignment.show.station.timezone}


def _asset_snapshot(asset):
    if asset is None:
        return None
    return {"id": asset.pk, "asset_id": str(asset.asset_id), "episode_id": asset.episode_id,
        "version": asset.version, "file_name": asset.file_name, "kind": asset.kind,
        "source_reference_hash": canonical_hash(asset.smb_reference),
        "inputs": list(asset.preparation_batch_items.order_by("pk").values(
            "pk", "selected_input_hash", "batch__target_id"))}


def _planned_video(asset, job):
    """Capture what the operator chose, independently of later worker progress."""
    if asset is None:
        return None
    return {"id": asset.pk, "asset_id": str(asset.asset_id), "episode_id": asset.episode_id,
        "version": asset.version, "file_name": asset.file_name, "kind": asset.kind,
        "source_reference_hash": canonical_hash([asset.smb_reference, asset.local_path]),
        "content_identity": asset.content_identity,
        "job": None if not job else {"id": job.pk, "target": job.batch.target_id,
            "asset": job.asset_id, "path_hash": canonical_hash(job.selected_input_path),
            "encode": job.encode_before_transfer, "size": job.reviewed_file_size,
            "mtime": job.reviewed_mtime_ns, "input_hash": job.selected_input_hash}}


def matches_planned_video(choice):
    reviewed = choice.reviewed_snapshot.get("asset") or {}
    if "inputs" in reviewed:
        # Previously saved reviews keep their original verification contract.
        return reviewed == _asset_snapshot(choice.asset)
    current = _planned_video(choice.asset, choice.preparation_item)
    # The worker may establish a previously unknown source identity. A recorded
    # digest, file choice, or selected preparation contract may never change.
    if not reviewed.get("content_identity"):
        current["content_identity"] = ""
    if current["job"] and reviewed.get("job") and not reviewed["job"].get("input_hash"):
        if current["job"]["input_hash"] and current["job"]["input_hash"] != choice.asset.content_identity:
            return False
        current["job"]["input_hash"] = ""
    return reviewed == current


def cycle_occurrences(assignment, **kwargs):
    return list(assignment.occurrences.select_related("asset", "station").order_by("starts_at", "pk"))


def _active_covered_ids(occurrences, target):
    return set(UploadedOccurrenceCoverage.objects.filter(
        occurrence__in=occurrences, upload__device=target, upload__state="active",
        occurrence_revision=F("occurrence__revision"),
    ).values_list("occurrence_id", flat=True))


def media_readiness(asset, target):
    binding = schedule_ready_binding(asset, target) if asset else None
    return {"state": "ready" if binding else "waiting", "label": "Ready" if binding else "Waiting for media", "binding": binding}


def prepared_asset_suggestions(assignment, target):
    """Prefer versions with destination jobs, while allowing planning before preparation."""
    return (MediaAsset.objects.filter(episode_id=assignment.episode_id)
            .filter(Q(station_id=assignment.show.station_id) | Q(station__isnull=True))
            .annotate(destination_job=Max("preparation_batch_items__pk",
                filter=Q(preparation_batch_items__batch__target=target)))
            .order_by(F("destination_job").desc(nulls_last=True), "-pk"))


def preview_schedule_preparation(target, selections, *, now=None):
    now = now or timezone.now()
    rows, included, excluded, blockers, snapshots = [], [], [], [], []
    seen = set()
    for choice in selections:
        assignment, asset = choice["assignment"], choice.get("asset")
        errors = []
        if assignment.pk in seen:
            errors.append("Choose each cycle only once")
        seen.add(assignment.pk)
        if assignment.selection_type not in {"premiere", "rerun"} or not assignment.episode_id:
            errors.append("Choose a confirmed episode cycle")
        if asset is None:
            errors.append("an explicit media version is required")
        elif asset.episode_id != assignment.episode_id:
            errors.append("Media must belong to this cycle's episode")
        occurrences = cycle_occurrences(assignment)
        covered = _active_covered_ids(occurrences, target)
        use, skip, entries = [], [], []
        for item in occurrences:
            reason = (item.get_status_display() if item.status != "planned" else
                "Past" if item.starts_at <= now else "Already covered" if item.pk in covered else "Included")
            (use if reason == "Included" else skip).append(item)
            mappings = list(item.publication_selections.filter(publication_batch__target=target)
                .order_by("-pk").values("publication_batch_id", "operation", "source_bin_slot", "source_bin_record_hash")[:3])
            entries.append({"occurrence": item, "reason": reason, "mappings": mappings,
                "replacement": bool(item.asset_id and asset and item.asset_id != asset.pk)})
            if reason == "Included" and (item.episode_id != assignment.episode_id or item.item_type != "episode"):
                errors.append("A linked occurrence no longer matches this cycle's episode")
        if not use:
            errors.append("no future uncovered planned occurrences")
        ready = bool(asset and schedule_ready_binding(asset, target))
        job = PreparationBatchItem.objects.filter(asset=asset, batch__target=target).order_by("-pk").first() if asset else None
        rows.append(PreparationRow(assignment, asset, tuple(use), tuple(skip),
            "ready" if ready else "waiting", tuple(errors), tuple(entries), job))
        included.extend(use); excluded.extend(skip); blockers.extend(errors)
        snapshots.append({"assignment": _assignment_snapshot(assignment), "asset": _planned_video(asset, job),
            "occurrences": [{"id": entry["occurrence"].pk, "revision": entry["occurrence"].revision,
                "reason": entry["reason"], "mappings": entry["mappings"]} for entry in entries]})
    if not rows:
        blockers.append("Choose at least one confirmed cycle")
    snapshot = {"target_id": target.pk, "target_settings": target_settings_snapshot(target),
        "reviewed_at": now.isoformat(), "cycles": snapshots}
    snapshot["hash"] = canonical_hash(snapshot)
    return {"rows": rows, "included": tuple(included), "excluded": tuple(excluded),
        "blockers": tuple(dict.fromkeys(blockers)), "ready": bool(rows) and not blockers and all(r.readiness == "ready" for r in rows),
        "snapshot": snapshot}


@transaction.atomic
def confirm_schedule_preparation(target, selections, reviewed_snapshot, *, actor="owner",
        reconciliation_mode="preserve", confirm_replacements=False, review_token=None):
    if reconciliation_mode != "preserve":
        raise SchedulePreparationError("Cycle preparation requires preservation of unrelated controller records")
    target = Device.objects.select_for_update().get(pk=target.pk)
    if review_token:
        existing = SchedulePublicationBatch.objects.filter(review_token=review_token).first()
        if existing:
            original = existing.cycle_selections.first()
            if existing.target_id != target.pk or not original or original.reviewed_snapshot.get("review_hash") != reviewed_snapshot.get("hash"):
                raise SchedulePreparationStale("Review token belongs to another proposal")
            return existing
    fresh = []
    for choice in selections:
        assignment = WeeklyEpisodeAssignment.objects.select_for_update().select_related("show__station").get(pk=choice["assignment"].pk)
        asset = MediaAsset.objects.select_for_update().get(pk=choice["asset"].pk) if choice.get("asset") else None
        list(Occurrence.objects.select_for_update().filter(weekly_assignment=assignment))
        fresh.append({"assignment": assignment, "asset": asset})
    try:
        reviewed_at = datetime.fromisoformat(reviewed_snapshot["reviewed_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SchedulePreparationStale("Review time is missing or invalid; preview again") from exc
    preview = preview_schedule_preparation(target, fresh, now=reviewed_at)
    if reviewed_snapshot != preview["snapshot"]:
        raise SchedulePreparationStale("Cycles, media, target settings or occurrences changed; preview again")
    if preview["blockers"]:
        raise SchedulePreparationError("; ".join(preview["blockers"]))
    if any(e["replacement"] for row in preview["rows"] for e in row.entries if e["reason"] == "Included") and not confirm_replacements:
        raise SchedulePreparationError("Replacing existing cycle media requires explicit confirmation")
    batch = SchedulePublicationBatch.objects.create(target=target, review_token=review_token,
        workflow_mode="selected_changes", reconciliation_mode="preserve", created_by=actor)
    for row in preview["rows"]:
        for occurrence in row.occurrences:
            if occurrence.asset_id != row.asset.pk:
                occurrence.asset = row.asset
                occurrence.save(update_fields=["asset", "revision"])
                occurrence.refresh_from_db()
                audit("update", "Occurrence", occurrence, f"Reviewed cycle media version {row.asset.pk}", actor)
            OccurrenceRevisionSelection.objects.create(publication_batch=batch, occurrence=occurrence,
                occurrence_revision=occurrence.revision)
        PublicationCycleSelection.objects.create(publication_batch=batch, assignment=row.assignment,
            asset=row.asset, preparation_item=row.job, reviewed_snapshot={
                "review_hash": reviewed_snapshot["hash"], "assignment": _assignment_snapshot(row.assignment),
                "target_settings": reviewed_snapshot["target_settings"],
                "asset": _planned_video(row.asset, row.job),
                "occurrences": [{"id": o.pk, "revision": o.revision} for o in row.occurrences]})
    audit("create", "SchedulePublicationBatch", batch, "Reviewed confirmed cycles and exact media versions", actor)
    return batch


def publication_readiness(batch):
    choices = list(batch.cycle_selections.select_related("asset", "assignment__episode", "preparation_item").order_by("pk"))
    waiting = [choice for choice in choices if not schedule_ready_binding(choice.asset, batch.target)]
    states = []
    for choice in waiting:
        choice.current_job = (choice.asset.preparation_batch_items.filter(
            batch__target=batch.target, batch__removed_from_list=False,
        ).exclude(batch__status__in=("draft", "cancelled", "in_progress")).order_by("-pk").first())
        job = choice.current_job
        choice.running = bool(job and job.approval_1_status != "stale" and job.execution_status in {
            "pending", "encoding", "validating", "transferring", "verifying",
        })
        states.append([choice.pk, job.pk if job else None, choice.running])
    return {"label": "Waiting for media" if waiting else "Media ready" if choices else "Selected changes",
        "waiting": waiting, "ready": not waiting, "running": bool(waiting) and all(c.running for c in waiting),
        "waiting_key": canonical_hash(states) if states else ""}


def _choices_from_ids(ids, asset_ids, *, station=None):
    if not ids or len(ids) != len(set(ids)):
        raise SchedulePreparationError("Choose one or more distinct confirmed cycles")
    choices = []
    for pk in ids:
        assignment_query = WeeklyEpisodeAssignment.objects.select_related("show__station")
        if station is not None:
            assignment_query = assignment_query.filter(show__station=station)
        assignment = assignment_query.get(pk=pk)
        asset = MediaAsset.objects.get(pk=asset_ids[str(pk)], episode_id=assignment.episode_id)
        if station is not None and asset.station_id not in (None, station.pk):
            raise SchedulePreparationError("The selected media belongs to another channel")
        choices.append({"assignment": assignment, "asset": asset})
    return choices


def _selected_week(request):
    """Return the Monday represented by date context, tolerating bad links."""
    value = request.POST.get("date") if request.method == "POST" else request.GET.get("date")
    try:
        selected = date.fromisoformat(value) if value else timezone.localdate()
    except (TypeError, ValueError):
        raise ValueError("Choose a valid calendar date.")
    return selected - timedelta(days=selected.weekday())


def _cycle_options(station, selected_date):
    """Cycles with an occurrence that actually overlaps the selected station week."""
    if station is None:
        return []
    try:
        zone = ZoneInfo(station.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("America/Detroit")
    begins = datetime.combine(selected_date, time.min, zone)
    ends = datetime.combine(selected_date + timedelta(days=7), time.min, zone)
    assignments = WeeklyEpisodeAssignment.objects.filter(
        show__station=station, selection_type__in=("premiere", "rerun"), episode__isnull=False,
        occurrences__starts_at__lt=ends,
    ).select_related("show", "episode").distinct().order_by("-week_start", "pk")
    options = []
    for assignment in assignments:
        occurrences = assignment.occurrences.filter(starts_at__lt=ends).select_related("station")
        if any(item.ends_at > begins for item in occurrences):
            options.append(assignment)
    return options


def schedule_prepare(request):
    station = resolve_active_station(request)
    date_error = None
    try:
        selected_date = _selected_week(request)
    except ValueError as exc:
        selected_date = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
        date_error = str(exc)
    context = {"targets": Device.objects.filter(station=station).order_by("name"),
               "selected_date": selected_date}
    if date_error:
        context["error"] = date_error
    try:
        if date_error:
            raise SchedulePreparationError(date_error)
        if request.method == "POST":
            if request.POST.get("action") == "confirm":
                payload = signing.loads(request.POST.get("review_token", ""), salt=SALT, max_age=3600)
                target = Device.objects.get(pk=payload["target_id"], station=station)
                choices = _choices_from_ids(payload["ids"], payload["assets"], station=station)
                batch = confirm_schedule_preparation(target, choices, payload["snapshot"],
                    review_token=payload["uuid"], confirm_replacements=request.POST.get("confirm_replacements") == "on")
                messages.success(request, "Video choices saved. No schedule was sent.")
                return redirect(f"/schedule/publish/?batch={batch.pk}&date={selected_date.isoformat()}#publication-{batch.pk}")
            target = Device.objects.get(pk=request.POST.get("target"), station=station)
            ids = request.POST.getlist("assignment")
            assets = {str(pk): request.POST.get(f"asset_{pk}") for pk in ids}
            if not ids:
                raise SchedulePreparationError("Select at least one episode to review.")
            if not all(assets.values()):
                raise SchedulePreparationError("Choose a video for each selected episode.")
            choices = _choices_from_ids(ids, assets, station=station)
            review = preview_schedule_preparation(target, choices)
            context.update(target=target, review=review, rows=review["rows"],
                replacing=any(e["replacement"] and e["reason"] == "Included" for row in review["rows"] for e in row.entries),
                review_token=signing.dumps({
                "target_id": target.pk, "ids": ids, "assets": assets,
                "snapshot": review["snapshot"], "uuid": str(uuid.uuid4())}, salt=SALT))
            return render(request, "schedule_preparation.html", context)
    except (SchedulePreparationError, signing.BadSignature, ValidationError, ValueError, TypeError,
            KeyError, Device.DoesNotExist, WeeklyEpisodeAssignment.DoesNotExist, MediaAsset.DoesNotExist) as exc:
        context["error"] = str(exc) if isinstance(exc, SchedulePreparationError) else "The proposal or selection is invalid or expired. Select all cycles and media versions again."
    assignments = _cycle_options(station, selected_date)
    requested_target_id = request.POST.get("target") if request.method == "POST" else request.GET.get("target")
    requested_target = None
    if requested_target_id and str(requested_target_id).isdigit():
        requested_target = Device.objects.filter(pk=int(requested_target_id), station=station).first()
    if requested_target:
        context["target"] = requested_target
    elif requested_target_id:
        context["error"] = "Choose a destination configured for the current channel."
    context["connected_assignments"] = request.POST.getlist("assignment") if request.method == "POST" else request.GET.getlist("assignment")
    assignments.sort(key=lambda a: str(a.pk) not in context["connected_assignments"])
    context["cycle_options"] = []
    for assignment in assignments:
        assets = list(prepared_asset_suggestions(assignment, requested_target))
        selected_asset = request.POST.get(f"asset_{assignment.pk}") or request.GET.get(f"asset_{assignment.pk}")
        for asset in assets:
            asset.selected = str(asset.pk) == selected_asset
        context["cycle_options"].append((assignment, assets))
    if request.method == "GET" and context["connected_assignments"]:
        available = {str(assignment.pk) for assignment in assignments}
        if any(value not in available for value in context["connected_assignments"]):
            context["error"] = "The selected cycle is unavailable for this channel or selected week. Choose a cycle from the refreshed list."
    return render(request, "schedule_preparation.html", context)


build_schedule_preparation_review = preview_schedule_preparation
review_schedule_preparation = preview_schedule_preparation
commit_schedule_preparation = confirm_schedule_preparation
schedule_preparation_readiness = media_readiness
