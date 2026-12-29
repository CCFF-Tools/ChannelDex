"""Durable, file-first media intake.

The browser records local file references; it never uploads or copies the
selected bytes. Inspection is intentionally cheap. Complete-file hashing and
output-profile checks remain worker work after preparation confirmation.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .active_station import resolve_active_station
from .intake_setup import save_setup, setup_form
from .media_identity import measured_runtime
from .models import AuditEvent, Device, Episode, MediaAsset, Occurrence, Show
from .reusable_intake import (
    attachment_record, has_file_reference, require_reviewed_attachment, reviewed_attachment,
    unattached_reusable_assets, check_replacement, replacement_review,
)


def _draft_model():
    from .models import MediaIntakeDraft
    return MediaIntakeDraft


def _draft_url(draft):
    try:
        return reverse("connected-intake-draft", kwargs={"token": draft.token})
    except NoReverseMatch:
        return f"/intake/{draft.token}/"


def inspect_source(path: str, *, probe_runner=None) -> dict:
    """Record cheap facts for an existing file without reading all its bytes."""
    candidate = Path(path).expanduser().resolve(strict=True)
    if not candidate.is_file():
        raise ValueError("Choose a local media file, not a folder.")
    stat = candidate.stat()
    if stat.st_size <= 0:
        raise ValueError("Choose a non-empty local media file.")
    facts = {"path": str(candidate), "name": candidate.name, "size": stat.st_size,
             "mtime_ns": stat.st_mtime_ns}
    # Row identity only. The preparation worker computes a complete-file hash.
    facts["key"] = hashlib.sha256(
        f"{candidate}\0{stat.st_size}\0{stat.st_mtime_ns}".encode()
    ).hexdigest()
    # A missing or wedged probe must not strand a durable intake request.
    runtime = (measured_runtime(candidate, probe_runner=probe_runner, timeout_seconds=8)
               if probe_runner else measured_runtime(candidate, timeout_seconds=8))
    if runtime is not None:
        facts["runtime_seconds"] = runtime
    return facts


def suggest_metadata(filename: str, *, show: Show | None = None, context: str = "") -> dict:
    """Return editable filename suggestions; never assert an episode match."""
    stem = Path(filename).stem
    match = re.search(r"(?:episode|ep|e)[ ._-]*(\d{1,5})\b", stem, re.IGNORECASE)
    number = int(match.group(1)) if match else None
    title_stem = stem if not match else stem[:match.start()] + stem[match.end():]
    cleaned = re.sub(r"[._-]+", " ", title_stem).strip()
    if number and (not cleaned or (show and cleaned.casefold() in {show.title.casefold(), show.code.casefold()})):
        cleaned = f"Episode {number}"
    return {"show_id": show.pk if show else None, "show_title": show.title if show else "",
            "episode_title": cleaned[:160], "episode_number": number or "",
            "context": context[:500], "confidence": "medium" if number else "low"}


def _suggest_show(filename, shows):
    """Suggest only a unique complete show name or code at a word boundary."""
    def words(value):
        return re.findall(r"[^\W_]+", value.casefold())

    stem = words(Path(filename).stem)
    matches = [show for show in shows if any(
        prefix and stem[:len(prefix)] == prefix
        for prefix in (words(show.title), words(show.code or ""))
    )]
    return matches[0] if len(matches) == 1 else None


def _payload(draft):
    value = dict(draft.payload or {})
    value.setdefault("step", "select")
    value.setdefault("rows", [])
    value.setdefault("status", {"state": "draft", "message": ""})
    return value


def _save_payload(draft, payload, *, expected_revision=None, state="draft"):
    if draft.state == "discarded":
        raise ValueError("This draft was discarded.")
    if draft.state == "complete":
        raise ValueError("This media was already saved. Start a new draft to add more files.")
    if expected_revision not in (None, ""):
        try:
            expected = int(expected_revision)
        except (TypeError, ValueError) as exc:
            raise ValueError("This intake revision is invalid; reload the draft.") from exc
        if draft.revision != expected:
            raise ValueError("This intake changed in another tab; reload the draft before saving.")
    payload = dict(payload)
    status = payload.setdefault("status", {})
    status["state"] = state
    if state == "failed":
        status.setdefault("message", "")
    else:
        status["message"] = ""
    draft.payload = payload
    draft.state = state
    draft.revision = (draft.revision or 1) + 1
    draft.save(update_fields=["payload", "state", "revision", "updated_at"])
    return draft


@transaction.atomic
def _save_error(draft, payload, message, *, expected_revision=None):
    locked = _draft_model().objects.select_for_update().get(pk=draft.pk)
    if locked.state in {"complete", "discarded"}:
        return locked, False
    if expected_revision not in (None, ""):
        try:
            expected = int(expected_revision)
        except (TypeError, ValueError):
            return locked, False
        if locked.revision != expected:
            return locked, False
    payload = dict(payload)
    payload.setdefault("status", {}).update(state="failed", message=str(message))
    locked.payload = payload
    locked.state = "failed"
    locked.revision = (locked.revision or 1) + 1
    locked.save(update_fields=["payload", "state", "revision", "updated_at"])
    return locked, True


@transaction.atomic
def create_draft(*, station, payload=None, token=None, actor="owner"):
    if station is None:
        raise ValueError("Create a station before starting media intake.")
    Model = _draft_model()
    token = UUID(str(token)) if token else uuid4()
    existing = Model.objects.filter(token=token).first()
    if existing:
        if existing.station_id != station.pk:
            raise ValueError("This intake token belongs to another station.")
        return existing, False
    initial = {"step": "select", "rows": [], "status": {"state": "draft", "message": ""}, **(payload or {})}
    return Model.objects.create(station=station, token=token, payload=initial, state="draft"), True


def _split_paths(values):
    result = []
    for value in values:
        result.extend(line.strip() for line in str(value or "").splitlines() if line.strip())
    return result


def add_source_paths(draft, paths: Iterable[str], *, expected_revision=None, probe_runner=None,
                     intake_context=None):
    """Persist the selection first, then inspect it without holding a DB transaction.

    A crash, cancelled probe, or unavailable path therefore leaves a resumable draft
    containing the exact paths the operator selected.
    """
    Model = _draft_model()
    selected_paths = _split_paths(paths)
    if not selected_paths:
        raise ValueError("Select one or more local files.")
    with transaction.atomic():
        locked = Model.objects.select_for_update().get(pk=draft.pk)
        payload = _payload(locked)
        context = intake_context or payload.get("intake_context") or {}
        attachment = context.get("attachment")
        replacement = context.get("replacement")
        if replacement and (len(selected_paths) != 1 or payload["rows"]):
            raise ValueError("Review this replacement file on its own.")
        if attachment:
            require_reviewed_attachment(locked.station, attachment)
            if len(selected_paths) != 1 or payload["rows"]:
                raise ValueError("Choose one file for this reusable item. Remove an earlier selection before replacing it.")
        payload.update(pending_paths=selected_paths, review_groups=[], review_tokens=[], step="inspect")
        payload.pop("metadata_binding", None)
        context = intake_context or {}
        if context:
            payload["intake_context"] = {
                key: getattr(context.get(key), "pk", None)
                for key in ("show", "episode", "asset", "target")
            }
            if context.get("first_premiere_date"):
                payload["intake_context"]["first_premiere_date"] = context["first_premiere_date"]
            for key in ("attachment", "replacement"):
                if context.get(key):
                    payload["intake_context"][key] = context[key]
        locked = _save_payload(locked, payload, expected_revision=expected_revision)
        staged_revision = locked.revision

    inspected, failures = [], []
    for path in selected_paths:
        try:
            inspected.append(inspect_source(path, probe_runner=probe_runner))
        except (ValueError, OSError, RuntimeError) as exc:
            failures.append((path, str(exc)))

    with transaction.atomic():
        locked = Model.objects.select_for_update().get(pk=draft.pk)
        if locked.revision != staged_revision:
            raise ValueError("This intake changed during inspection; reload the draft before saving.")
        payload = _payload(locked)
        rows = list(payload["rows"])
        known = {(row.get("file") or {}).get("key") for row in rows}
        context = intake_context or _draft_context(payload, locked.station)
        shows = list(Show.objects.filter(station=locked.station, archived_at__isnull=True))
        for facts in inspected:
            if facts["key"] in known:
                continue
            if replacement:
                old = replacement["asset"]
                row = {"kind": "reusable", "file": facts, "suggestion": {}, "replacement": replacement,
                       "metadata": {"asset_name": old["name"]}, "dates": {}, "status": "inspected",
                       "encoding_mode": "already_encoded" if old["kind"] == "encoded" else "needs_encoding"}
                check_replacement(locked.station, row)
                rows.append(row)
                continue
            if attachment:
                rows.append({"kind": "reusable", "file": facts, "suggestion": {},
                    "attachment": attachment, "metadata": {"asset_name": attachment["name"]},
                    "dates": {}, "status": "inspected",
                    "encoding_mode": "already_encoded" if attachment["kind"] == "encoded" else "needs_encoding"})
                continue
            episode = context.get("episode")
            asset = context.get("asset")
            show = context.get("show") or (episode.show if episode else _suggest_show(facts["name"], shows))
            suggestion = suggest_metadata(facts["name"], show=show)
            rows.append({"kind": "reusable" if asset and not asset.episode_id else "episode",
                         "file": facts, "suggestion": suggestion,
                         "metadata": {"show_id": show.pk if show else None,
                                      "episode_id": episode.pk if episode else "new",
                                      "episode_title": episode.title if episode else suggestion["episode_title"],
                                      "episode_number": episode.episode_number if episode and episode.episode_number else (suggestion["episode_number"] or ""),
                                      "target_id": context.get("target").pk if context.get("target") else None,
                                      "asset_name": asset.file_name if asset else ""},
                         "dates": {}, "encoding_mode": "needs_encoding", "duplicate_action": "",
                         "status": "inspected"})
            matches = _assets_at_path(rows[-1], locked.station)
            matched = next((item for item in matches if item == asset), None)
            if matched is None and matches:
                matched = matches[0]
            if matched:
                _attach_match(rows[-1], matched)
                if matched == asset:
                    # An explicit Library → prepare link already identifies the version.
                    rows[-1]["duplicate_action"] = "reuse"
            requested = context.get("first_premiere_date")
            if requested and len(rows) == 1 and show and not matched:
                rows[-1]["dates"] = {"premiere_date": requested, "plan": True}
            known.add(facts["key"])
        payload.update(step="inspect" if rows else "select", rows=rows,
                       pending_paths=[path for path, _message in failures])
        if failures:
            message = "; ".join(f"{path}: {message}" for path, message in failures)
            payload.setdefault("status", {}).update(state="failed", message=message)
            locked = _save_payload(locked, payload, expected_revision=staged_revision, state="failed")
        else:
            locked = _save_payload(locked, payload, expected_revision=staged_revision)
    return locked


@transaction.atomic
def add_reusable_row(draft, *, expected_revision=None):
    Model = _draft_model()
    locked = Model.objects.select_for_update().get(pk=draft.pk)
    payload = _payload(locked)
    payload["rows"] = [*payload["rows"], {"kind": "reusable", "file": {}, "suggestion": {},
        "metadata": {"episode_title": ""}, "dates": {}, "encoding_mode": "catalog_only",
        "duplicate_action": "", "status": "inspected"}]
    payload["step"] = "inspect"
    return _save_payload(locked, payload, expected_revision=expected_revision)


def _posted_rows(request, current_rows):
    rows = []
    for index, old in enumerate(current_rows, 1):
        row = dict(old)
        metadata = dict(row.get("metadata") or {})
        metadata.update({"show_id": request.POST.get(f"show_id_{index}", ""),
            "episode_id": request.POST.get(f"episode_id_{index}", ""),
            "episode_title": request.POST.get(f"episode_title_{index}", "").strip(),
            "episode_number": request.POST.get(f"episode_number_{index}", "").strip(),
            "target_id": request.POST.get(f"target_id_{index}", ""),
            "asset_name": request.POST.get(f"asset_name_{index}", "").strip()})
        row.update(kind=request.POST.get(f"kind_{index}", row.get("kind", "episode")),
            metadata=metadata,
            encoding_mode=request.POST.get(f"encoding_mode_{index}", row.get("encoding_mode", "needs_encoding")),
            duplicate_action=request.POST.get(f"duplicate_action_{index}", ""),
            dates={"premiere_date": request.POST.get(f"premiere_date_{index}", "").strip(),
                   "plan": request.POST.get(f"plan_{index}") == "on"})
        if f"schedule_{index}" in request.POST:
            selected = request.POST[f"schedule_{index}"].strip()
            row["dates"] = {"premiere_date": selected, "plan": bool(selected)}
        rows.append(row)
    return rows


@transaction.atomic
def _remove_draft_row(draft, request):
    """Remove a file reference from an open draft, retaining the other edits."""
    locked = _draft_model().objects.select_for_update().get(pk=draft.pk)
    payload = _payload(locked)
    position = request.POST.get("remove_row", "")
    revision = request.POST.get("revision")
    if not revision or position not in {str(i) for i in range(1, len(payload["rows"]) + 1)}:
        raise ValueError("Reload this draft before removing a file.")
    rows = _posted_rows(request, payload["rows"])
    rows.pop(int(position) - 1)
    payload.update(rows=rows, step="inspect" if rows else "select", review_groups=[], review_tokens=[])
    payload.pop("metadata_binding", None)
    return _save_payload(locked, payload, expected_revision=revision)


def _attach_match(row, asset):
    episode = asset.episode
    row["matched_media"] = {
        "asset_id": asset.pk, "asset_name": asset.file_name, "version": asset.version,
        "episode_id": asset.episode_id, "episode_title": episode.title if episode else "",
        "show_id": episode.show_id if episode else None,
        "show_title": episode.show.title if episode else "",
    }
    row["existing_asset_id"] = asset.pk
    row["encoding_mode"] = "already_encoded" if asset.kind == "encoded" else "needs_encoding"
    row["kind"] = "episode" if episode else "reusable"
    if episode:
        row["metadata"].update(show_id=episode.show_id, episode_id=episode.pk,
                               episode_title=episode.title, episode_number=episode.episode_number or "")
    else:
        row["metadata"]["asset_name"] = asset.file_name


def _assets_at_path(row, station):
    file_path = (row.get("file") or {}).get("path", "")
    if not file_path:
        return []
    selected = Path(file_path).resolve()
    matches = []
    for asset in (MediaAsset.objects.filter(station=station).exclude(local_path="")
                  .select_related("episode__show").order_by("-pk")):
        try:
            if Path(asset.local_path).resolve() == selected:
                matches.append(asset)
        except (OSError, RuntimeError):
            continue
    return matches


def _validate_rows(rows, station):
    if not rows:
        raise ValueError("Select a file or add a reusable catalog item.")
    validated = []
    for index, row in enumerate(rows, 1):
        item = dict(row)
        metadata = dict(item.get("metadata") or {})
        kind = item.get("kind")
        attachment = item.get("attachment")
        if attachment and (kind != "reusable" or len(rows) != 1 or metadata.get("target_id")):
            raise ValueError("Review the first file attachment on its own before preparing it.")
        if kind not in {"episode", "reusable"}:
            raise ValueError(f"Row {index}: choose episode media or reusable station media.")
        episode = None
        if kind == "episode":
            show_id = str(metadata.get("show_id") or "")
            show = Show.objects.filter(pk=show_id, station=station, archived_at__isnull=True).first() if show_id.isdigit() else None
            if show is None:
                raise ValueError(f"Row {index}: choose a show from the active station.")
            episode_id = str(metadata.get("episode_id") or "")
            if not episode_id:
                raise ValueError(f"Row {index}: explicitly choose an existing episode or create a new episode.")
            episode = Episode.objects.filter(pk=episode_id, show=show, archived_at__isnull=True).first() if episode_id.isdigit() else None
            if episode_id != "new" and episode is None:
                raise ValueError(f"Row {index}: the selected episode is unavailable in this station.")
            title = episode.title if episode else str(metadata.get("episode_title") or "").strip()
            if episode is None and not title:
                raise ValueError(f"Row {index}: enter an episode title or choose an existing episode.")
            if episode:
                metadata["episode_number"] = episode.episode_number or ""
            else:
                number = str(metadata.get("episode_number") or "")
                if number and (not number.isascii() or not number.isdigit() or len(number) > 10 or int(number) > 2147483647):
                    raise ValueError(f"Row {index}: enter a whole episode number or leave it blank.")
            metadata["asset_name"] = ""
            metadata.update(episode_title=title[:160], show_id=show.pk,
                            episode_id=episode.pk if episode else None)
        else:
            metadata.update(show_id=None, episode_id=None)
            name = str(metadata.get("asset_name") or (item.get("file") or {}).get("name") or "").strip()
            if not name:
                raise ValueError(f"Row {index}: enter a reusable asset name.")
            metadata["asset_name"] = Path(name).name[:255]
            item["dates"] = {"premiere_date": "", "plan": False}
        target_id = str(metadata.get("target_id") or "")
        if target_id:
            target = Device.objects.filter(pk=target_id, station=station).first() if target_id.isdigit() else None
            if target is None:
                raise ValueError(f"Row {index}: the destination is unavailable in this station.")
            metadata["target_id"] = target.pk
        else:
            metadata["target_id"] = None
        facts = item.get("file") or {}
        if kind == "episode" and not facts.get("path"):
            raise ValueError(f"Row {index}: episode media requires a local file.")
        if facts.get("path"):
            try:
                path = Path(facts["path"]).resolve(strict=True); stat = path.stat()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Row {index}: the selected file is unavailable; choose it again.") from exc
            if (stat.st_size, stat.st_mtime_ns) != (facts.get("size"), facts.get("mtime_ns")):
                raise ValueError(f"Row {index}: the file changed. Remove it from this draft and add it again.")
            if item.get("encoding_mode") not in {"needs_encoding", "already_encoded"}:
                raise ValueError(f"Row {index}: choose whether the file needs encoding.")
        path_matches = _assets_at_path(item, station)
        if item.get("replacement"):
            old = check_replacement(station, item)
            if kind != "reusable" or path_matches:
                raise ValueError("Review this file as a separate reusable version. It may already be in the Library.")
            metadata["asset_name"] = old.file_name
            item.update(metadata=metadata, status="resolved", duplicate_action="new_version")
            validated.append(item)
            continue
        if attachment:
            asset = require_reviewed_attachment(station, attachment)
            path = facts.get("path")
            if not path or len(path) > 500:
                raise ValueError("Choose a local file with a path of at most 500 characters.")
            if path_matches:
                raise ValueError("This file already belongs to a catalog record. Choose another file to attach.")
            metadata["asset_name"] = asset.file_name
            item.update(metadata=metadata, status="resolved", existing_asset_id=asset.pk,
                        duplicate_action="attach", encoding_mode="already_encoded" if asset.kind == "encoded" else "needs_encoding")
            validated.append(item)
            continue
        match_id = (item.get("matched_media") or {}).get("asset_id")
        existing = next((asset for asset in path_matches if asset.pk == match_id), None)
        if match_id and not existing:
            raise ValueError(f"Row {index}: the catalog record changed. Remove the file from this draft and add it again.")
        if path_matches and not existing:
            # A file may enter the catalog while an older draft is open.
            _attach_match(row, path_matches[0])
            row["duplicate_action"] = ""
            raise ValueError(f"Row {index}: this file is now in the catalog. Choose how to use it.")
        if existing:
            if existing.episode_id != (episode.pk if episode else None) or (not existing.episode_id and kind != "reusable"):
                raise ValueError(f"Row {index}: this file already belongs to a catalog record. "
                                 "Choose that detected episode or select another file.")
            if item.get("duplicate_action") not in {"reuse", "new_version"}:
                raise ValueError(f"Row {index}: choose whether to reuse this record or add a corrected version.")
            if item["duplicate_action"] == "reuse":
                item["encoding_mode"] = "already_encoded" if existing.kind == "encoded" else "needs_encoding"
        else:
            item["duplicate_action"] = ""
        item["existing_asset_id"] = existing.pk if existing else None
        if episode and item.get("duplicate_action") != "reuse":
            item["future_plays"] = [{"id": occurrence.pk,
                "starts_at": occurrence.starts_at.astimezone(ZoneInfo(station.timezone)).isoformat(),
                "role": occurrence.schedule_role,
                "label": occurrence.label} for occurrence in Occurrence.objects.filter(
                    station=station, episode=episode, starts_at__gte=timezone.now(),
                    status="planned", is_exception=False).order_by("starts_at", "pk")]
        else:
            item["future_plays"] = []
        item["metadata"] = metadata; item["status"] = "resolved"
        validated.append(item)
    return validated


def _destination_hashes(rows, station):
    """Bind all reviewed destinations, including reusable media, before any job starts."""
    from .automation import canonical_hash, target_settings_snapshot

    ids = {row["metadata"]["target_id"] for row in rows
           if row["metadata"].get("target_id") and row.get("file", {}).get("path")}
    targets = Device.objects.select_for_update().filter(station=station, pk__in=ids).order_by("pk")
    hashes = {}
    for target in targets:
        snapshot = target_settings_snapshot(target)
        if not snapshot:
            raise ValueError("The playback destination changed. Check its settings before preparing media.")
        hashes[str(target.pk)] = canonical_hash(snapshot)
    if len(hashes) != len(ids):
        raise ValueError("The playback destination changed. Choose a device in this channel.")
    return hashes


def _groups(rows):
    groups = {}
    for position, row in enumerate(rows):
        metadata = row.get("metadata") or {}
        if row.get("kind") == "episode":
            planned = bool(row.get("dates", {}).get("plan"))
            groups.setdefault((metadata.get("show_id"), metadata.get("target_id"), planned), []).append((position, row))
    return groups


def _review_rows(rows):
    result = []
    for position, row in rows:
        metadata, facts = row.get("metadata") or {}, row.get("file") or {}
        result.append({"source_path": facts.get("path", ""),
            "episode_id": metadata.get("episode_id") or "new", "new_title": metadata.get("episode_title", ""),
            "episode_number": metadata.get("episode_number", ""), "runtime_seconds": facts.get("runtime_seconds", ""),
            "encoding_mode": row.get("encoding_mode"),
            "asset_id": row.get("existing_asset_id") if row.get("duplicate_action") == "reuse" else None,
            "position": position})
    return result


def _binding(rows):
    stable = [{"file": {key: (row.get("file") or {}).get(key) for key in ("path", "size", "mtime_ns", "key")},
        "kind": row.get("kind"), "metadata": row.get("metadata"), "dates": row.get("dates"),
        "existing_asset_id": row.get("existing_asset_id"),
        "encoding_mode": row.get("encoding_mode"), "duplicate_action": row.get("duplicate_action"),
        **({"attachment": row["attachment"]} if row.get("attachment") else {}),
        **({"replacement": row["replacement"]} if row.get("replacement") else {})} for row in rows]
    return hashlib.sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _selected_group_date(group):
    planned = [bool(row.get("dates", {}).get("plan")) for _position, row in group]
    if any(planned) and not all(planned):
        raise ValueError("Choose premiere planning for every file in a show/destination group, or for none of them.")
    dates = [row.get("dates", {}).get("premiere_date") for _position, row in group if row.get("dates", {}).get("plan")]
    if not dates:
        return None
    if any(not value for value in dates):
        raise ValueError("Choose a premiere date for every episode marked for planning.")
    try:
        for value in dates:
            date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose premiere dates from the available show choices.") from exc
    return dates[0]


def _validate_requested_cycles(group, proposal):
    if proposal is None:
        return
    requested = [row.get("dates", {}).get("premiere_date") for _position, row in group]
    proposed = [cycle["premiere_date"] for cycle in proposal.get("cycles", [])]
    if requested != proposed:
        raise ValueError("The selected premiere dates do not form this show's next exact premiere run; use the reviewed suggested dates.")


def _with_requested_dates(show, candidates, values):
    """A reservation link can point beyond the next page of available choices."""
    from .premiere_planning import premiere_candidates

    known = {item["date"].isoformat() for item in candidates}
    for value in set(values) - known:
        try:
            day = date.fromisoformat(value)
        except (TypeError, ValueError):
            continue
        if day < timezone.localdate() or day.year > 9998:
            continue
        extra = premiere_candidates(show, start=day, page_size=1)
        if extra and extra[0]["date"] == day:
            candidates.append(extra[0])
    return sorted(candidates, key=lambda item: item["date"])


def _validate_group_premiere_choices(group, station):
    """Reject typed or stale dates before building an exact schedule proposal."""
    from .premiere_planning import premiere_candidates

    requested = [row.get("dates", {}).get("premiere_date") for _position, row in group
                 if row.get("dates", {}).get("plan")]
    if not requested:
        return
    show = Show.objects.get(pk=group[0][1]["metadata"]["show_id"], station=station)
    candidates = _with_requested_dates(show, premiere_candidates(show, page_size=max(12, len(group))), requested)
    if not candidates:
        raise ValueError(
            f"{show.title} has no active premiere dates. Configure an active premiere slot, "
            "then return to this media draft."
        )
    by_date = {candidate["date"].isoformat(): candidate for candidate in candidates}
    for value in requested:
        candidate = by_date.get(value)
        if candidate is None:
            raise ValueError(
                f"{value} is not one of {show.title}'s available premiere choices. "
                "Choose a date shown for this show."
            )
        if candidate["occupied"] or candidate["replaceable"]:
            raise ValueError(
                f"{value} is already assigned for {show.title}. Choose the next available premiere."
            )


@transaction.atomic
def resolve_rows(draft, rows, *, expected_revision=None):
    Model = _draft_model()
    locked = Model.objects.select_for_update().get(pk=draft.pk)
    validated = _validate_rows(rows, locked.station)
    payload = _payload(locked)
    payload.update(rows=validated, step="resolve", review_tokens=[], review_groups=[])
    locked = _save_payload(locked, payload, expected_revision=expected_revision)
    from .media_queue import (
        _stage_review_rows,
        _store_intake_premiere_proposals,
        create_intake_review,
    )
    binding = _binding(validated)
    review_groups = []
    destination_hashes = _destination_hashes(validated, locked.station)
    planned_shows = set()
    for (show_id, target_id, planned), group in _groups(validated).items():
        if planned:
            # Both proposals would otherwise be based on the same unsaved show schedule.
            if show_id in planned_shows:
                raise ValueError("Schedule this show's premieres for one destination at a time.")
            planned_shows.add(show_id)
        first_date = _selected_group_date(group)
        _validate_group_premiere_choices(group, locked.station)
        if target_id is None:
            proposal = _no_target_preview(group, locked.station) if first_date else None
            _validate_requested_cycles(group, proposal)
            review_groups.append({"show_id": show_id, "target_id": None, "review_token": "",
                "first_premiere_date": first_date, "positions": [p for p, _r in group],
                "proposal_fingerprint": proposal["fingerprint"] if proposal else ""})
            continue
        show = Show.objects.get(pk=show_id, station=locked.station)
        target = Device.objects.get(pk=target_id, station=locked.station)
        token = uuid5(locked.token, f"review:{locked.revision}:{show_id}:{target_id}:{planned}")
        review = create_intake_review(target=target, show=show,
            action="prepare_and_plan" if first_date else "prepare_only", submission_token=token)
        _stage_review_rows(review, _review_rows(group))
        candidates = _store_intake_premiere_proposals(review, start=date.fromisoformat(first_date)) if first_date else []
        selected_proposal = next((candidate.get("proposal") for candidate in candidates
                                  if candidate["date"].isoformat() == first_date), None)
        if first_date and selected_proposal is None:
            raise ValueError("The selected premiere date is unavailable; choose one of the reviewed suggested dates.")
        _validate_requested_cycles(group, selected_proposal)
        review.payload = {**review.payload, "connected_draft_token": str(locked.token),
                          "draft_revision": locked.revision + 1, "metadata_binding": binding}
        review.save(update_fields=["payload"])
        review_groups.append({"show_id": show_id, "target_id": target_id, "review_token": str(review.token),
            "first_premiere_date": first_date, "positions": [p for p, _r in group],
            "premiere_candidates": [{"date": candidate["date"].isoformat(), "reason": candidate["reason"],
                "recommended": candidate.get("recommended", False), "proposal": candidate.get("proposal")}
                for candidate in candidates]})
    payload = _payload(locked)
    payload.update(step="device_review", review_groups=review_groups, link_scheduled_media=True,
        destination_hashes=destination_hashes,
        review_tokens=[g["review_token"] for g in review_groups if g["review_token"]], metadata_binding=binding)
    return _save_payload(locked, payload, expected_revision=locked.revision)


def _next_version(episode, *, station, row):
    if episode:
        versions = MediaAsset.objects.filter(episode=episode).values_list("version", flat=True)
    elif row.get("replacement"):
        versions = MediaAsset.objects.filter(station=station, episode=None,
            file_name=row["replacement"]["asset"]["name"]).values_list("version", flat=True)
    else:
        versions = [asset.version for asset in _assets_at_path(row, station) if not asset.episode_id]
    numbers = [int(value[1:]) for value in versions if value.startswith("v") and value[1:].isdigit()]
    return f"v{max(numbers or [0]) + 1}"


def _assert_file_unchanged(row):
    facts = row.get("file") or {}
    if not facts.get("path"):
        return None
    try:
        path = Path(facts["path"]).resolve(strict=True); stat = path.stat()
    except (OSError, RuntimeError) as exc:
        raise ValueError("A reviewed source file is unavailable; choose it and review again.") from exc
    if (stat.st_size, stat.st_mtime_ns) != (facts.get("size"), facts.get("mtime_ns")):
        raise ValueError("A reviewed source file changed; inspect and review it again.")
    return path


def _save_catalog_row(station, row, *, actor="owner"):
    metadata = row.get("metadata") or {}
    path = _assert_file_unchanged(row)
    if row.get("replacement"):
        check_replacement(station, row)
    if attachment := row.get("attachment"):
        asset = require_reviewed_attachment(station, attachment)
        if path is None or not reviewed_attachment(station, attachment).update(local_path=str(path)):
            raise ValueError("The reusable item changed. Open it in the Library and review it again.")
        asset.local_path = str(path)
        AuditEvent.objects.create(station=station, actor=actor, action="attach", entity="MediaAsset",
                                  entity_id=asset.pk, summary=f"First local file attached: {path.name}")
        return None, asset, False
    episode = Episode.objects.filter(pk=metadata.get("episode_id"), show__station=station,
                                     show__archived_at__isnull=True, archived_at__isnull=True).first() if metadata.get("episode_id") else None
    if row.get("kind") == "episode" and episode is None:
        number = metadata.get("episode_number")
        episode = Episode.objects.create(show_id=metadata["show_id"], title=metadata["episode_title"],
            episode_number=int(number) if str(number).isdigit() else None,
            runtime_seconds=(row.get("file") or {}).get("runtime_seconds"), runtime_provenance="measured")
        AuditEvent.objects.create(station=station, actor=actor, action="create", entity="Episode", entity_id=episode.pk,
                                  summary="Episode created from reviewed connected intake")
    existing = MediaAsset.objects.filter(pk=row.get("existing_asset_id"), station=station).first() if row.get("existing_asset_id") else None
    if existing and row.get("duplicate_action") == "reuse":
        return episode, existing, False
    name = metadata.get("asset_name") or (row.get("file") or {}).get("name")
    asset = MediaAsset.objects.create(station=station, episode=episode, file_name=name,
        kind="encoded" if row.get("encoding_mode") == "already_encoded" else "source",
        version=_next_version(episode, station=station, row=row), local_path=str(path) if path else "",
        runtime_seconds=(row.get("file") or {}).get("runtime_seconds"),
        runtime_provenance="measured" if (row.get("file") or {}).get("runtime_seconds") else "")
    AuditEvent.objects.create(station=station, actor=actor, action="create", entity="MediaAsset", entity_id=asset.pk,
        summary=(f"New reusable version of media {row['replacement']['asset']['id']}" if row.get("replacement")
                 else "Reviewed local reference added as a new media version" if episode
                 else "Reusable media saved from connected intake"))
    return episode, asset, True


def _no_target_preview(group, station):
    from .media_queue import _intake_premiere_proposal
    show = Show.objects.get(pk=group[0][1]["metadata"]["show_id"], station=station)
    first = _selected_group_date(group)
    if not first:
        return None
    rows = [{"position": position, "name": row["file"]["name"],
             "episode_id": row["metadata"].get("episode_id"), "new_title": row["metadata"]["episode_title"],
             "encode_before_transfer": row.get("encoding_mode") == "needs_encoding"} for position, row in group]
    review = SimpleNamespace(show=show, show_id=show.pk, payload={"rows": rows})
    return _intake_premiere_proposal(review, date.fromisoformat(first))


def _save_schedule_reviews(draft, scheduled, actor):
    """Reuse the guarded cycle review for exactly the new, explicitly planned plays."""
    from .schedule_preparation import confirm_schedule_preparation, preview_schedule_preparation

    reviews = []
    for (target, week), choices in scheduled.items():
        preview = preview_schedule_preparation(target, choices)
        if preview["excluded"] or any(
            play.is_exception or play.asset_id != row.asset.pk or play.station_id != draft.station_id
            for row in preview["rows"] for play in row.occurrences
        ):
            raise ValueError("A showing changed or its start time passed. Review the dates again.")
        batch = confirm_schedule_preparation(
            target, choices, preview["snapshot"], actor=actor,
            review_token=uuid5(draft.token, f"publication:{target.pk}:{week}"),
        )
        reviews.append({"id": batch.pk, "week": week.isoformat(), "plays": len(preview["included"])})
    return reviews


@transaction.atomic
def confirm_draft(draft, *, expected_revision, actor="owner"):
    Model = _draft_model()
    locked = Model.objects.select_for_update().select_related("station").get(pk=draft.pk)
    if locked.state == "discarded":
        raise ValueError("This draft was discarded.")
    if locked.state == "complete":
        return _payload(locked).get("results", []), False
    try:
        revision = int(expected_revision)
    except (TypeError, ValueError) as exc:
        raise ValueError("This intake revision is invalid; reload the reviewed draft.") from exc
    if revision != locked.revision:
        raise ValueError("This intake changed after review; reload and review it again.")
    payload = _payload(locked); rows = payload.get("rows") or []
    if payload.get("step") != "device_review" or _binding(rows) != payload.get("metadata_binding"):
        raise ValueError("Metadata or dates changed after review; review the intake again.")
    _assert_active_bindings(rows, locked.station)
    from .media_queue import MediaIntakeReview, confirm_intake_review
    from .models import WeeklyEpisodeAssignment
    # Already reviewed drafts from older versions retain their original contract.
    link_media = bool(payload.get("link_scheduled_media"))
    if link_media and _destination_hashes(rows, locked.station) != payload.get("destination_hashes"):
        raise ValueError("The playback destination changed. Review the media again before saving.")
    scheduled = {}
    results, completed_positions = [], set()
    for group_info in payload.get("review_groups", []):
        positions = group_info["positions"]
        if group_info.get("review_token"):
            review = MediaIntakeReview.objects.select_related("show", "target").get(token=group_info["review_token"])
            if review.show.station_id != locked.station_id or review.target.station_id != locked.station_id:
                raise ValueError("A preparation review belongs to another station.")
            if (review.payload.get("connected_draft_token") != str(locked.token)
                    or review.payload.get("draft_revision") != locked.revision
                    or review.payload.get("metadata_binding") != payload.get("metadata_binding")):
                raise ValueError("The preparation review no longer matches this draft.")
            if link_media and (review.target_id != group_info["target_id"] or review.show_id != group_info["show_id"]):
                raise ValueError("The playback destination changed. Review the media again before saving.")
            batch, created = confirm_intake_review(review, link_scheduled_media=link_media,
                first_premiere_date=group_info.get("first_premiere_date"), actor=actor)
            review.refresh_from_db()
            items = list(batch.items.select_related("asset").order_by("position", "pk"))
            episode_ids = [item.asset.episode_id for item in items]
            if link_media and group_info.get("first_premiere_date"):
                if not created:
                    raise ValueError("This media was prepared separately. Review the current schedule again.")
                assignments = WeeklyEpisodeAssignment.objects.filter(show=review.show).in_bulk(
                    review.payload["assignment_ids"])
                for pk, item in zip(review.payload["assignment_ids"], items, strict=True):
                    assignment = assignments[pk]
                    # The controller uses weekly clock positions. Successive premieres
                    # need separate reviews even when all files arrive together.
                    scheduled.setdefault((review.target, assignment.week_start), []).append(
                        {"assignment": assignment, "asset": item.asset})
            republication_ids = sorted({
                int(play["id"])
                for position in positions
                for play in rows[position].get("future_plays", [])
                if play.get("id")
            })
            results.append({"kind": "prepared", "batch_id": batch.pk, "created": created,
                            "episode_ids": episode_ids,
                            "assignment_ids": review.payload.get("assignment_ids", []),
                            "republication_occurrence_ids": republication_ids})
            completed_positions.update(positions); continue
        group = [(position, rows[position]) for position in positions]
        proposal = _no_target_preview(group, locked.station)
        if proposal and proposal["fingerprint"] != group_info.get("proposal_fingerprint"):
            raise ValueError("The schedule changed. Check the new dates and review your choices again.")
        planned_cycles = proposal["cycles"] if proposal else []
        saved = [_save_catalog_row(locked.station, row, actor=actor) for _position, row in group]
        assignment_ids = []
        if planned_cycles:
            from .services import audit, materialize_assignment
            for (episode, asset, _created), cycle in zip(saved, planned_cycles, strict=True):
                assignment = WeeklyEpisodeAssignment(show=episode.show, week_start=date.fromisoformat(cycle["week_start"]),
                    premiere_date=date.fromisoformat(cycle["premiere_date"]), episode=episode, selection_type="premiere")
                assignment.full_clean()
                assignment.save()
                materialize_assignment(assignment, initial_asset=asset if link_media else None)
                audit("create", "WeeklyEpisodeAssignment", assignment,
                      f"Reviewed connected intake premiere planned: {episode.title}", actor)
                assignment_ids.append(assignment.pk)
        for index, ((_position, row), (episode, asset, created)) in enumerate(zip(group, saved)):
            corrected = bool(row.get("future_plays"))
            future = list(Occurrence.objects.filter(station=locked.station, episode=episode,
                pk__in=[play["id"] for play in row.get("future_plays", [])],
                starts_at__gte=timezone.now(), status="planned", is_exception=False)
                .values_list("pk", flat=True)) if episode and corrected else []
            results.append({"kind": "catalogued", "episode_id": episode.pk if episode else None,
                "episode_ids": [episode.pk] if episode else [],
                "asset_id": asset.pk, "created": created, "preparation_blocked": True,
                "assignment_ids": assignment_ids[index:index + 1], "republication_occurrence_ids": future})
        completed_positions.update(positions)
    for position, row in enumerate(rows):
        if position in completed_positions:
            continue
        _episode, asset, created = _save_catalog_row(locked.station, row, actor=actor)
        target_id = (row.get("metadata") or {}).get("target_id")
        batch_id = None
        preparation_blocked = True
        if target_id and asset.local_path:
            from .media_queue import confirm_existing_asset_review, create_existing_asset_review
            target = Device.objects.get(pk=target_id, station=locked.station)
            batch, _item = create_existing_asset_review(target=target, asset=asset,
                submission_token=uuid5(locked.token, f"reusable:{position}:{target.pk}"), actor=actor)
            batch, _created_batch = confirm_existing_asset_review(batch, actor=actor)
            batch_id = batch.pk; preparation_blocked = False
        results.append({"kind": "prepared" if batch_id else "catalogued", "episode_id": None,
            "asset_id": asset.pk, "episode_ids": [], "batch_id": batch_id,
            "created": created, "attached": bool(row.get("attachment")), "preparation_blocked": preparation_blocked,
            "assignment_ids": [], "republication_occurrence_ids": []})
    if link_media and _destination_hashes(rows, locked.station) != payload.get("destination_hashes"):
        raise ValueError("The playback destination changed. Review the media again before saving.")
    payload.update(step="complete", results=results, schedule_reviews=_save_schedule_reviews(locked, scheduled, actor),
                   completed_at=timezone.now().isoformat(),
                   status={"state": "complete", "message": ""})
    locked.payload = payload; locked.state = "complete"; locked.revision += 1
    locked.save(update_fields=["payload", "state", "revision", "updated_at"])
    return results, True


def _premiere_choice_context(shows, *, include=None):
    """Use the same slot and assignment rules for initial display and show changes."""
    from .premiere_planning import premiere_candidates

    choices = {}
    for show in shows:
        options = []
        recommended = False
        candidates = premiere_candidates(show)
        if include and str(show.pk) in include:
            candidates = _with_requested_dates(show, candidates, include[str(show.pk)])
        for candidate in candidates:
            # Intake cannot replace an existing cycle. The bulk planner can
            # explicitly replace automatic carry-forward with its own review.
            occupied = bool(candidate["occupied_by"])
            options.append({
                "date": candidate["date"].isoformat(),
                "label": candidate["date"].strftime("%A, %B %-d, %Y")
                         + candidate["slot"].start_time.strftime(" at %-I:%M %p"),
                "occupied": occupied,
                "reason": "Already assigned" if occupied else "Available",
                "recommended": not occupied and not recommended,
            })
            recommended = recommended or not occupied
        choices[str(show.pk)] = options
    return choices


def _initial_context(request, station):
    """Resolve canonical intake links without trusting cross-station IDs."""
    source = request.POST if request.method == "POST" else request.GET
    if "replacement" in source:
        review = replacement_review(station, source["replacement"])
        if not review:
            from django.http import Http404
            raise Http404
        return {"path": review.proposed_path, "replacement": {
            "asset": attachment_record(review.asset), "token": str(review.token), "path": review.proposed_path,
        }}
    if "attach" in source:
        value = source["attach"]
        attach_pk = value if value.isascii() and value.isdecimal() and len(value) <= 18 else None
        asset = get_object_or_404(unattached_reusable_assets(station), pk=attach_pk)
        return {"attachment": attachment_record(asset), "path": ""}
    def numeric(key):
        value = source.get(key)
        return value if str(value or "").isdigit() else None
    show = (Show.objects.filter(pk=numeric("show"), station=station, archived_at__isnull=True).first()
            if numeric("show") else None)
    episode = (Episode.objects.filter(pk=numeric("episode"), show__station=station,
                                      show__archived_at__isnull=True, archived_at__isnull=True)
               .select_related("show").first() if numeric("episode") else None)
    asset = (MediaAsset.objects.filter(pk=numeric("asset"), station=station)
             .select_related("episode__show").first() if numeric("asset") else None)
    if asset and asset.episode_id:
        if asset.episode.archived_at or asset.episode.show.archived_at:
            asset = None
        else:
            episode = asset.episode
            show = episode.show
    elif episode:
        show = episode.show
    target = (Device.objects.filter(pk=numeric("target"), station=station,
                                    ultranexus_settings__is_current=True).distinct().first()
              if numeric("target") else None)
    requested = source.get("first_premiere_date")
    if not show or not requested or not any(
        c["date"] == requested and not c["occupied"] for c in _premiere_choice_context([show], include={str(show.pk): [requested]})[str(show.pk)]
    ):
        requested = ""
    manual_path = str(source.get("path") or "").strip()
    path = asset.local_path if asset and asset.local_path else manual_path
    return {"show": show, "episode": episode, "asset": asset, "target": target,
            "first_premiere_date": requested, "path": path, "asset_missing_path": bool(asset and not asset.local_path)}


def _draft_context(payload, station):
    """Rehydrate only active, station-bound context saved with a draft."""
    saved = payload.get("intake_context") or {}
    show = Show.objects.filter(pk=saved.get("show"), station=station,
                               archived_at__isnull=True).first()
    episode = (Episode.objects.filter(pk=saved.get("episode"), show__station=station,
                                      show__archived_at__isnull=True, archived_at__isnull=True)
               .select_related("show").first())
    asset = (MediaAsset.objects.filter(pk=saved.get("asset"), station=station)
             .select_related("episode__show").first())
    if asset and asset.episode_id:
        if asset.episode.archived_at or asset.episode.show.archived_at:
            asset = None
        else:
            episode, show = asset.episode, asset.episode.show
    elif episode:
        show = episode.show
    target = (Device.objects.filter(pk=saved.get("target"), station=station,
                                    ultranexus_settings__is_current=True).distinct().first())
    return {"show": show, "episode": episode, "asset": asset, "target": target,
            "first_premiere_date": saved.get("first_premiere_date", ""),
            "attachment": saved.get("attachment"), "replacement": saved.get("replacement")}


def _assert_active_bindings(rows, station):
    for row in rows:
        metadata = row.get("metadata") or {}
        show_id, episode_id = metadata.get("show_id"), metadata.get("episode_id")
        existing_id = row.get("existing_asset_id")
        matches = _assets_at_path(row, station)
        if attachment := row.get("attachment"):
            require_reviewed_attachment(station, attachment)
            if matches:
                raise ValueError("This file was added to the catalog while you were reviewing it. Choose another file to attach.")
            continue
        if existing_id:
            if not any(asset.pk == existing_id and asset.episode_id == episode_id for asset in matches):
                raise ValueError("The matched record changed. Select the file again before saving.")
        elif matches:
            raise ValueError("This file was added to the catalog while you were reviewing it. Review it again.")
        if show_id and not Show.objects.filter(pk=show_id, station=station,
                                                archived_at__isnull=True).exists():
            raise ValueError("A reviewed show was archived or moved; start a fresh intake review.")
        if episode_id and not Episode.objects.filter(pk=episode_id, show_id=show_id,
                archived_at__isnull=True, show__archived_at__isnull=True).exists():
            raise ValueError("A reviewed episode was archived or moved; start a fresh intake review.")


def connected_intake_view(request, token=None):
    """Select, review and confirm local references with durable resume state."""
    station = resolve_active_station(request)
    if station is None:
        return render(request, "connected_intake.html", {"station_missing": True, "draft": None,
            "rows": [], "error": "Create a station before starting media intake."}, status=400)
    setup_error = None
    Model = _draft_model(); draft = None
    initial = _initial_context(request, station) if token is None else {}
    if token:
        try:
            draft = get_object_or_404(Model.objects.exclude(state="discarded"), token=UUID(str(token)), station=station)
        except (ValueError, TypeError):
            return HttpResponseBadRequest("Invalid intake token.")
    if request.method == "GET" and draft is None:
        recent = Model.objects.filter(station=station).filter(state__in=["draft", "failed"]).order_by("-updated_at")[:12]
        return render(request, "connected_intake.html", {"draft": None, "rows": [], "recent_drafts": recent,
            "error": "", "shows": Show.objects.filter(station=station, archived_at__isnull=True),
            "initial": initial, "initial_path": initial.get("path", "")})
    if request.method == "POST" and draft is None:
        binding = {key: initial[key] for key in ("attachment", "replacement") if initial.get(key)}
        context = {"intake_context": binding} if binding else None
        draft, _created = create_draft(station=station, payload=context)
    payload = _payload(draft); error = payload.get("status", {}).get("message", ""); status = 200
    if request.method == "POST":
        action = ("setup" if "setup" in request.POST else "remove" if "remove_row" in request.POST
                  else request.POST.get("action", "inspect"))
        try:
            if action == "discard":
                with transaction.atomic():
                    locked = Model.objects.select_for_update().get(pk=draft.pk, station=station)
                    if not token or str(locked.revision) != request.POST.get("revision"):
                        raise ValueError("This draft changed. Reload before discarding.")
                    _save_payload(locked, {"rows": []}, state="discarded")
                messages.success(request, "Media draft discarded. Your files and saved records are unchanged.")
                return redirect("work")
            if action == "setup":
                draft, kind, index, invalid_form = save_setup(draft, request)
                if invalid_form:
                    setup_error = (index, kind, invalid_form)
                    error, status = "Check the highlighted setup fields. Your draft has been saved.", 400
                elif kind == "destination":
                    return redirect(f"{reverse('device-list')}?draft={draft.token}&row={index}&revision={draft.revision}")
                elif kind == "resume":
                    messages.success(request, "Draft saved. Resume it from Work.")
                    return redirect("work")
                elif kind == "add":
                    draft = add_source_paths(draft, request.POST.getlist("paths"), expected_revision=draft.revision)
                else:
                    if kind != "cancel":
                        messages.success(request, {"show": "Show created and selected.",
                            "premiere": "Weekly premiere saved. Choose the first date or schedule later.",
                            "repeat": "Repeat saved. You’ll see the linked times before confirming."}[kind])
                    return redirect(f"{_draft_url(draft)}#file-{index}")
            elif action == "remove":
                draft = _remove_draft_row(draft, request)
            elif action == "inspect":
                paths = _split_paths(request.POST.getlist("paths"))
                if not paths:
                    raise ValueError("Select one or more local files.")
                draft = add_source_paths(draft, paths, expected_revision=request.POST.get("revision") or None,
                                         intake_context=initial)
            elif action == "add_reusable":
                if any((payload.get("intake_context") or {}).get(key) for key in ("attachment", "replacement")):
                    raise ValueError("Choose a local file for the reusable item you opened.")
                draft = add_reusable_row(draft, expected_revision=request.POST.get("revision") or None)
            elif action == "resolve":
                posted = _posted_rows(request, payload.get("rows", [])); payload["rows"] = posted
                draft = resolve_rows(draft, posted, expected_revision=request.POST.get("revision") or None)
            elif action == "confirm":
                results, created = confirm_draft(draft, expected_revision=request.POST.get("revision"))
                draft.refresh_from_db()
                reviews = draft.payload.get("schedule_reviews", [])
                if len(reviews) == 1 and all(result.get("assignment_ids") and result.get("batch_id")
                                              and not result.get("republication_occurrence_ids") for result in results):
                    if created:
                        messages.success(request, "Media saved and scheduled. Preparation queued. The schedule still needs approval.")
                    return redirect(f"{reverse('schedule-publish')}?batch={reviews[0]['id']}")
                return redirect(_draft_url(draft))
            else:
                raise ValueError("Unknown intake action.")
            if not setup_error:
                return redirect(_draft_url(draft))
        except (ValueError, ValidationError, OSError, KeyError) as exc:
            payload = _payload(draft); message = "; ".join(getattr(exc, "messages", [str(exc)]))
            if action == "resolve":
                payload["rows"] = posted
                payload.update(step="inspect", review_groups=[], review_tokens=[])
            if action != "setup":
                draft, _preserved = _save_error(draft, payload, message,
                    expected_revision=request.POST.get("revision") or None)
            error = message; status = 400
    draft.refresh_from_db(); payload = _payload(draft)
    review_groups = payload.get("review_groups", [])
    for group_info in review_groups if draft.state != "complete" else []:
        if not group_info.get("review_token"):
            group = [(position, payload["rows"][position]) for position in group_info["positions"]]
            try:
                group_info["selected_proposal"] = _no_target_preview(group, station)
            except (ValueError, ValidationError) as exc:
                group_info["proposal_error"] = "; ".join(getattr(exc, "messages", [str(exc)]))
        else:
            group_info["selected_proposal"] = next((item.get("proposal") for item in group_info.get("premiere_candidates", [])
                if item.get("date") == group_info.get("first_premiere_date")), None)
    rows = payload.get("rows", [])
    draft_context = _draft_context(payload, station)
    editing = draft.state != "complete"
    shows = list(Show.objects.filter(station=station, archived_at__isnull=True)
                 .prefetch_related("slots", "weekly_assignments").order_by("title")) if editing else []
    targets = list(Device.objects.filter(station=station, ultranexus_settings__is_current=True)
                   .distinct().order_by("name"))
    requested_dates = {}
    for row in rows:
        dates = row.get("dates", {})
        if dates.get("plan"):
            requested_dates.setdefault(str(row["metadata"].get("show_id")), []).append(dates.get("premiere_date"))
    premiere_choices = _premiere_choice_context(shows, include=requested_dates)
    show_names = {str(show.pk): show.title for show in shows}
    target_names = {str(target.pk): target.name for target in targets}
    for group_info in review_groups:
        proposal = group_info.get("selected_proposal") or {}
        for position, cycle in zip(group_info["positions"], proposal.get("cycles", [])):
            rows[position]["cycle"] = cycle
    show_lookup = {str(show.pk): show for show in shows}
    for index, row in enumerate(rows, 1):
        metadata = row["metadata"]
        match = row.get("matched_media")
        if match:
            row["kind"] = "episode" if match["episode_id"] else "reusable"
            metadata["show_id"] = match["show_id"]
        show_id = str(metadata.get("show_id") or "")
        row["show_name"] = show_names.get(show_id, "")
        if editing:
            row["show_form"] = setup_form("show", index, station)
            row["time_form"] = setup_form("time", index, station)
            row["slot_length"] = getattr(show_lookup.get(show_id), "slot_duration_label", "")
            if setup_error and setup_error[0] == index:
                row["invalid_setup"] = setup_error[1]
                row["show_form" if setup_error[1] == "show" else "time_form"] = setup_error[2]
        row["destination"] = target_names.get(str(metadata.get("target_id")), "")
        row["premiere_candidates"] = premiere_choices.get(show_id, [])
        row["show_suggested"] = bool(not match and not draft_context.get("show") and show_id
                                     and str(row.get("suggestion", {}).get("show_id")) == show_id)
    first_date = min((g["first_premiere_date"] for g in review_groups if g.get("first_premiere_date")), default="")
    results = payload.get("results", [])
    schedule_reviews = payload.get("schedule_reviews", [])
    reusable_return_id = None
    if results:
        from .models import SchedulePublicationBatch
        batches = SchedulePublicationBatch.objects.filter(target__station=station).select_related("target").in_bulk(
            [review["id"] for review in schedule_reviews])
        for review in schedule_reviews:
            review["batch"] = batches.get(review["id"])
        episodes = Episode.objects.filter(show__station=station).in_bulk(
            [pk for result in results for pk in result.get("episode_ids", [])])
        assets = MediaAsset.objects.filter(station=station).in_bulk(
            [result["asset_id"] for result in results if result.get("asset_id")])
        for result in results:
            result["episodes"] = [episodes[pk] for pk in result.get("episode_ids", []) if pk in episodes]
            asset = assets.get(result.get("asset_id"))
            result["asset"] = asset
            result["file_available"] = bool(asset and asset.local_path and Path(asset.local_path).is_file())
            result["reusable"] = bool(asset and not asset.episode_id)
            result["has_file_reference"] = bool(asset and has_file_reference(asset))
        if all(result["reusable"] for result in results):
            reusable_return_id = results[0]["asset"].pk
    context = {"draft": draft, "rows": rows, "shows": shows, "targets": targets,
        "first_date": first_date, "has_target": any(row["destination"] and row.get("file") for row in rows),
        "reviewing": draft.state == "draft" and payload.get("step") == "device_review",
        "episodes": Episode.objects.filter(show__station=station, show__archived_at__isnull=True,
            archived_at__isnull=True).select_related("show").order_by("show__title", "title"),
        "error": error or payload.get("status", {}).get("message", ""),
        "review_groups": review_groups, "results": results, "schedule_reviews": schedule_reviews,
        "reusable_return_id": reusable_return_id,
        "link_media": payload.get("link_scheduled_media"),
        "premiere_choices": premiere_choices,
        "show_lengths": {str(show.pk): show.slot_duration_label for show in shows if show.slot_duration_seconds},
        "draft_context": draft_context,
        "pending_paths_text": "\n".join(payload.get("pending_paths") or []),
        "complete": draft.state == "complete", "browse_url": reverse("browse-path"),
        "setup_url": "/settings/devices/", "publish_url": "/schedule/publish/"}
    return render(request, "connected_intake_review.html", context, status=status)


connected_intake = connected_intake_view
