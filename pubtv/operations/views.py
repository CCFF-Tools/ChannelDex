from datetime import datetime, timedelta, date
from urllib.parse import urlencode
from django.urls import reverse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.contrib import messages
from django.db import IntegrityError, transaction, connection
from django.db.models import Count, F, Max, Q, Prefetch
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse, FileResponse
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_protect
import os
import signal
import threading
import hashlib
import plistlib
import json
from ftplib import FTP
from django.core.exceptions import ValidationError
from django.core import signing
from django import forms as django_forms
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from .forms import OccurrenceForm, StationForm, CarryForwardSettingsForm, DeviceForm, ShowForm, ShowSlotDurationForm, EpisodeForm, ProducerForm, EpisodeMilestoneForm, AssetForm, DeliveryForm, SlotForm, AssignmentForm, AssetPreparationForm, AssetTargetTransferForm, ProgrammingForm, UploadForm, AiringForm, AutomationPreparationForm, AutomationPublicationForm, UltraNexusSettingsForm
from .models import Episode, EpisodeWorkflowMilestone, Occurrence, Show, Station, Device, Producer, MediaAsset, Delivery, RecurrenceSlot, WeeklyEpisodeAssignment, Preparation, AssetPreparation, AssetTargetTransfer, OccurrenceProgramming, UploadedOccurrenceCoverage, UploadedScheduleRevision, AiringEvidence, AuditEvent, UltraNexusTargetSettings, PreparationBatch, PreparationBatchItem, PreparationJob, SchedulePublicationBatch, ScheduleDeliveryOperation, OccurrenceRevisionSelection, ResearchGate, TransferAttempt, PublicationJob
from .media_queue import begin_relink_review, confirm_relink_review, relink_review_result, effective_preparation_status
from .models import MediaRelinkReview
from .intake_setup import device_origin
from .video_status import for_assets, set_play_status
from .services import has_upcoming_premiere, schedule_alerts, audit, materialize_assignment, ensure_carry_forward_week, next_premiere_date, suggested_pending_episode, confirm_preparation_fact, create_upload_snapshot, revise_airing, sign_upload_preview, load_upload_preview, commit_upload_preview, preparation_readiness, calendar_capacity, pending_episode_reason, pending_episode_sort_key
from .schedule_changes import (
    sign_cycle_review, load_cycle_review, commit_cycle_review,
    sign_recurring_review, load_recurring_review, commit_recurring_review,
    sign_duration_review, load_duration_review, commit_duration_review,
    cycle_change_preview, recurring_change_review, duration_change_review,
    payload_requires_republication,
)
from .episode_schedule import project_episode_schedule
from .automation import approve_snapshot, canonical_hash, invalidate_snapshot, preparation_batch_snapshot, publication_snapshot, preview_schedule, approve_preparation_batch, schedule_ready_binding, generate_nmg_artifact, publication_artifact_blockers
from .publication_delivery import stage_publication, activate_publication, observe_activation, rollback_publication
from .publication_review import capture_controller_snapshot, publication_review, validate_review_token, cancel_publication
from .schedule_preparation import schedule_prepare
from pubtv.ultranexus.exceptions import UltraNexusError, CapabilityError
from pubtv.ultranexus.secrets import device_secret_reference, new_device_secret_reference, KeychainSecretStore
from pubtv.ultranexus.encoding import discover_executables
from pubtv.ultranexus.ame_bridge import AMEBridge, bridge_root, plugin_manifest_path
from .database_portability import export_database, stage_import, PortableDatabaseError
from .active_station import resolve_active_station, switch_station as switch_active_station
from .action_items import build_daily_work
from .week_review import planned_columns
from pathlib import Path
import re
import subprocess
import uuid
from django.conf import settings as django_settings


def _file_evidence(path, approved_hash=""):
    """Return safe local evidence for a diagnostic; never approves it."""
    result = {"path": str(path or ""), "readable": False, "observed_hash": "", "approved_hash": approved_hash or "", "stale": False}
    if not path:
        return result
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result["readable"] = True
        result["observed_hash"] = digest.hexdigest()
        result["stale"] = bool(approved_hash and result["observed_hash"].lower() != approved_hash.lower())
    except (OSError, ValueError):
        result["error"] = "File is unavailable or unreadable."
    return result


def _run_device_diagnostics(target, posted, current, only=None):
    """Probe only the displayed settings; no upload, encoding, or approval."""
    def value(name, fallback=""):
        return posted.get(name) if name in posted else getattr(current, name, fallback) if current else fallback

    config = dict(current.settings) if current else {}
    config.update({key: posted.get(key, config.get(key, "")) for key in ("ame_executable", "ame_preset", "ffmpeg_executable", "ffmpeg_qualification_manifest")})
    username = posted.get("username") or config.get("ftp_username") or (current.command_username if current else "")
    findings = []
    if only in (None, "ftp"):
        ftp = {"name": "FTP login and directory access", "status": "unknown"}
        password = posted.get("password", "")
        connection = None
        try:
            if not password and current and (current.secret_reference or current.command_secret_reference):
                reference = current.secret_reference or current.command_secret_reference
                service, account = reference.split(":", 1)
                password = KeychainSecretStore().get(type(device_secret_reference(target.pk))(service, account))
            if not value("host") or not username or not password:
                ftp.update(status="blocked", detail="Host, username, or Keychain password is unavailable.")
            else:
                connection = FTP()
                connection.connect(value("host"), int(value("port", 21) or 21), timeout=3)
                connection.login(username, password)
                connection.nlst(value("media_directory", ""))
                connection.quit()
                ftp.update(status="pass", detail="Login and directory listing succeeded; no files were changed.", details=["Connection opened with a 3-second timeout.", "Directory listing completed.", "No STOR, DELE, rename, or other write command was issued."])
        except Exception:
            try:
                connection.close()
            except Exception:
                pass
            ftp.update(status="fail", detail="Login or directory listing failed.", details=["The failure was redacted to avoid exposing credentials or server details."])
        findings.append(ftp)

    if only in (None, "ame"):
        ame_path = config.get("ame_executable")
        preset_path = config.get("ame_preset")
        ame = _file_evidence(ame_path)
        preset = _file_evidence(preset_path, current.ame_preset_sha256 if current else "")
        bridge = AMEBridge(django_settings.DATA_DIR).status()
        ame_ok = ame["readable"] and preset["readable"] and bridge.get("ready")
        findings.append({"name": "Adobe Media Encoder UXP bridge", "status": "pass" if ame_ok else "blocked", "detail": "AME, the selected preset, and the supported ChannelDex UXP panel must all be available.", "details": [f"Executable: {'found' if ame['readable'] else 'missing'}.", f"Preset: {'found' if preset['readable'] else 'missing'}.", f"Preset SHA-256: {preset['observed_hash'] or 'unavailable'}.", f"UXP panel: {'connected' if bridge.get('ready') else 'not connected'}."]})

    if only in (None, "ffmpeg"):
        ffmpeg_path = config.get("ffmpeg_executable")
        ffprobe_path = str(Path(ffmpeg_path).with_name("ffprobe")) if ffmpeg_path else ""
        versions = {}
        for name, path in (("FFmpeg", ffmpeg_path), ("ffprobe", ffprobe_path)):
            try:
                completed = subprocess.run((path, "-version"), check=False, capture_output=True, text=True, timeout=3)
                versions[name] = (completed.stdout or completed.stderr).splitlines()[0][:160] if completed.returncode == 0 else "unavailable"
            except (OSError, subprocess.SubprocessError, ValueError):
                versions[name] = "unavailable"
        findings.append({"name": "FFmpeg and ffprobe", "status": "pass" if all(v != "unavailable" for v in versions.values()) else "fail", "detail": "Version probes completed without encoding.", "details": [f"{name}: {version}" for name, version in versions.items()]})

    if only in (None, "evidence"):
        evidence = []
        for label, path, approved in (("base NMG", value("base_nmg_path"), current.base_nmg_hash if current else ""), ("base BIN", value("base_bin_path"), current.base_bin_hash if current else ""), ("qualification manifest", config.get("ffmpeg_qualification_manifest"), config.get("ffmpeg_qualification_sha256", ""))):
            evidence.append({"name": label, **_file_evidence(path, approved)})
        evidence_ok = bool(evidence) and all(item["path"] and item["readable"] and item["approved_hash"] and not item["stale"] for item in evidence)
        unconfirmed = any(item["path"] and item["readable"] and not item["approved_hash"] for item in evidence)
        findings.append({"name": "Evidence-file integrity", "status": "pass" if evidence_ok else "blocked" if unconfirmed else "fail", "detail": "Observed files are compared with approved fingerprints; missing approvals and mismatches remain unconfirmed.", "details": [f"{item['name']}: {'missing' if not item['path'] else 'unreadable' if not item['readable'] else 'approved fingerprint missing' if not item['approved_hash'] else 'stale mismatch' if item['stale'] else 'readable and matching'}" for item in evidence]})
    return findings


@require_POST
def quit_app(request):
    if os.environ.get("PUBTV_ENABLE_QUIT") != "1":
        return HttpResponse("Quit is unavailable.", status=404)
    try:
        master_pid = int(os.environ.get("PUBTV_MASTER_PID", ""))
    except ValueError:
        master_pid = 0
    if master_pid <= 1 or master_pid == os.getpid():
        return HttpResponse("Quit is unavailable.", status=404)
    response = HttpResponse("ChannelDex is shutting down.")
    # Delay until the response has been handed to the browser.
    def terminate_master():
        os.kill(master_pid, signal.SIGTERM)
    threading.Timer(0.1, terminate_master).start()
    return response

def _alerts(occurrences):
    alerts = []
    for kind, first, second in schedule_alerts(occurrences):
        if kind == "overlap": alerts.append(f"Overlap: {first.label} / {second.label}")
        elif kind == "short_gap": alerts.append(f"Short-gap advisory (coverage unknown unless explicitly scheduled) before {second.label}")
        else: alerts.append(f"Over slot: {first.label} runs beyond its fixed slot")
    return alerts

def _human_duration(total_seconds):
    hours, remainder = divmod(max(int(total_seconds), 0), 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours: parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes: parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if seconds: parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")
    return ", ".join(parts) or "0 minutes"


def _coarse_capacity_blocks(day_capacity):
    """Collapse detailed capacity into consecutive Available/Reserved blocks."""
    blocks = []
    for interval in day_capacity.get("intervals", []):
        status = "available" if interval["status"] == "available" else "reserved"
        show_label = interval.get("show_label")
        same_reservation = not blocks or status == "available" or (blocks[-1].get("show_label") == show_label and blocks[-1].get("item") == interval.get("item") and blocks[-1].get("choice_date") == interval.get("choice_date"))
        if blocks and blocks[-1]["status"] == status and blocks[-1]["end"] == interval["start"] and same_reservation:
            blocks[-1]["end"] = interval["end"]
            continue
        blocks.append({
            **interval, "kind": "capacity",
            "start": interval["start"],
            "end": interval["end"],
            "status": status,
            "label": "Available" if status == "available" else "Reserved",
            "show_label": show_label,
        })
    return blocks


def _apply_carry_forward(request, station, week_start):
    created = ensure_carry_forward_week(station, week_start)
    if created:
        show_names = ", ".join(item.show.title for item in created)
        week_label = week_start.strftime("%b %d").replace(" 0", " ")
        messages.info(
            request,
            f"Carried the most recent episode into the week of {week_label}: {show_names}. "
            "Each item is labeled as an automatic carry-forward replay and can be replaced by an explicit plan.",
        )
    return created


@require_POST
@csrf_protect
def switch_station(request):
    return switch_active_station(request)


def _pending_queue(show):
    """Return the premiere queue using only stored fields; receipt is derived."""
    episodes = list(show.episodes.filter(status="pending", archived_at__isnull=True).prefetch_related("deliveries"))
    return sorted(episodes, key=pending_episode_sort_key)


def _station_local_date(value, station):
    """Return an occurrence's calendar date in the station's timezone."""
    try:
        zone = ZoneInfo(station.timezone)
    except (ZoneInfoNotFoundError, AttributeError):
        zone = ZoneInfo("America/Detroit")
    return timezone.localtime(value, zone).date() if timezone.is_aware(value) else value.date()

def dashboard(request):
    station = resolve_active_station(request)
    try:
        selected = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    if station:
        _apply_carry_forward(request, station, selected - timedelta(days=selected.weekday()))
    occurrences = []
    if station:
        try:
            station_tz = ZoneInfo(station.timezone)
        except ZoneInfoNotFoundError:
            station_tz = ZoneInfo("America/Detroit")
        start = timezone.make_aware(datetime.combine(selected, datetime.min.time()), station_tz)
        end = timezone.make_aware(datetime.combine(selected + timedelta(days=1), datetime.min.time()), station_tz)
        occurrences = [item for item in Occurrence.objects.filter(station=station, starts_at__lt=end).select_related("episode", "show", "asset", "weekly_assignment", "recurrence_slot", "preparation").order_by("starts_at") if item.ends_at > start]
    if station:
        try:
            station_tz = ZoneInfo(station.timezone)
        except ZoneInfoNotFoundError:
            station_tz = ZoneInfo("America/Detroit")
        occurrences.sort(key=lambda item: (item.starts_at.astimezone(station_tz), item.pk))
        programmed = [item for item in occurrences if item.status == "planned"]
        for index, item in enumerate(programmed):
            if index == len(programmed) - 1:
                item.gap_to_next_label = "Last item"
                continue
            gap_seconds = int((programmed[index + 1].starts_at - item.ends_at).total_seconds())
            if gap_seconds > 0:
                item.gap_to_next_label = f"{_human_duration(gap_seconds)} gap"
            elif gap_seconds == 0:
                item.gap_to_next_label = "Continuous"
            else:
                item.gap_to_next_label = f"Overlap by {_human_duration(-gap_seconds)}"
        for item in occurrences:
            if item.status != "planned":
                item.gap_to_next_label = "Not applicable"
    covered_ids = set(UploadedOccurrenceCoverage.objects.filter(upload__state="active", occurrence__in=occurrences, occurrence_revision=F("occurrence__revision")).values_list("occurrence_id", flat=True)) if occurrences else set()
    for item in occurrences:
        item.readiness = preparation_readiness(item)
        item.covered = item.pk in covered_ids
    capacity = calendar_capacity(station, selected)[0] if station else {"intervals": []}
    reserved_intervals = [item for item in capacity.get("intervals", []) if item.get("status") == "reserved"]
    return render(request, "dashboard.html", {"station": station, "occurrences": occurrences, "reserved_intervals": reserved_intervals, "selected_date": selected, "previous_date": selected - timedelta(days=1), "next_date": selected + timedelta(days=1), "covered_count": len(covered_ids), "remaining_count": len(occurrences) - len(covered_ids), "alerts": _alerts(occurrences), **build_daily_work(station, selected)})


def _calendar_days(request):
    try:
        return min(max(int(request.GET.get("days", "7")), 1), 31)
    except ValueError:
        return 7


def occurrence_workbench(request, pk):
    from .publication_workspace import pending_reviews
    station = resolve_active_station(request)
    occurrence = get_object_or_404(Occurrence.objects.select_related("station", "show", "episode", "asset", "weekly_assignment", "recurrence_slot", "preparation"), pk=pk, station=station)
    set_play_status(station, [occurrence])
    occurrence.readiness = preparation_readiness(occurrence)
    occurrence.reviews = pending_reviews(station, [occurrence]).get(pk, {}).values()
    preparation = getattr(occurrence, "preparation", None)
    asset_preparation = getattr(occurrence.asset, "preparation_record", None) if occurrence.asset_id else None
    transfers = list(occurrence.asset.target_transfers.select_related("device").order_by("device__name", "pk")) if occurrence.asset_id else []
    legacy_preparation = preparation if preparation and not asset_preparation else None
    programming = OccurrenceProgramming.objects.filter(occurrence=occurrence).order_by("-pk")
    coverage = UploadedOccurrenceCoverage.objects.filter(occurrence=occurrence).select_related("upload").order_by("-upload__uploaded_at")
    uploads = [item for item in coverage if item.upload.state == "active" and item.occurrence_revision == occurrence.revision]
    stale_uploads = [item for item in coverage if item not in uploads]
    evidence = AiringEvidence.objects.filter(occurrence=occurrence).order_by("-aired_at", "-pk")
    activity = AuditEvent.objects.filter(entity="Occurrence", entity_id=occurrence.pk).order_by("-occurred_at")
    origin = request.GET.get("origin")
    mode = origin if origin in ("day", "agenda", "week") else "week"
    focus = _station_local_date(occurrence.starts_at, station)
    if origin in ("day", "agenda", "week") and request.GET.get("date"):
        try:
            focus = date.fromisoformat(request.GET["date"])
        except ValueError:
            pass
    view = "capacity" if request.GET.get("view") == "capacity" else "schedule"
    params = {"mode": mode, "date": focus, "view": view}
    if mode == "agenda":
        params["days"] = _calendar_days(request)
    elif mode == "day":
        params.update({key: request.GET[key] for key in ("show_type", "capacity") if request.GET.get(key)})
    back = reverse("schedule") + "?" + urlencode(params)
    back += f"#play-{occurrence.pk}" + (f"-{focus:%Y%m%d}" if mode == "week" else "")
    return render(request, "occurrence_workbench.html", {"back_url": back, "occurrence": occurrence, "preparation": preparation, "asset_preparation": asset_preparation, "transfers": transfers, "legacy_preparation": legacy_preparation, "programming": programming, "uploads": uploads, "stale_uploads": stale_uploads, "evidence": evidence, "activity": activity, "readiness": occurrence.readiness, "selected_date": _station_local_date(occurrence.starts_at, station)})


def settings_view(request):
    station = resolve_active_station(request)
    station_form = StationForm(request.POST if request.method == "POST" and request.POST.get("action") == "create_station" else None)
    if request.method == "POST" and request.POST.get("action") == "create_station":
        if station_form.is_valid():
            station = station_form.save()
            request.session["active_station_id"] = station.pk
            messages.success(request, f"Channel {station.name} created and selected.")
            return redirect("settings")
    form_data = request.POST if request.method == "POST" else None
    carry_forward_form = CarryForwardSettingsForm(form_data, instance=station) if station else None
    if request.method == "POST" and carry_forward_form and carry_forward_form.is_valid():
        station = carry_forward_form.save()
        audit(
            "update", "Station", station,
            "Automatic episode carry-forward enabled" if station.carry_forward_unassigned_episodes else "Automatic episode carry-forward disabled",
        )
        audit(
            "update", "Station", station,
            "Automatic controller schedule pull enabled" if station.auto_pull_controller_schedule else "Automatic controller schedule pull disabled; manual controller pull required",
        )
        messages.success(request, "Schedule carry-forward setting updated.")
        return redirect("settings")
    pending_import = Path(django_settings.DATA_DIR) / ".staged-channeldex-import.sqlite3"
    return render(request, "settings.html", {"station": station, "devices": Device.objects.filter(station=station).order_by("name"), "carry_forward_form": carry_forward_form, "station_form": station_form, "pending_import": pending_import.exists()})


@require_POST
def database_export(request):
    """Download a consistent SQLite snapshot; credentials and media are not in the DB."""
    audit("export", "DatabasePortability", summary="Portable database export requested")
    data_dir = Path(django_settings.DATA_DIR)
    export_dir = data_dir / ".exports"
    export_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = export_dir / "channeldex-export.sqlite3"
    try:
        export_database(connection.settings_dict["NAME"], destination)
    except (PortableDatabaseError, OSError) as exc:
        return HttpResponse(str(exc), status=400)
    response = FileResponse(destination.open("rb"), as_attachment=True, filename="channeldex-export.sqlite3", content_type="application/vnd.sqlite3")
    response["X-ChannelDex-Portable-Format"] = "1"
    return response


@require_POST
def database_import(request):
    """Stage, validate, and defer activation until the next packaged launch."""
    upload = request.FILES.get("database")
    if not upload:
        messages.error(request, "Choose a ChannelDex export first.")
        return redirect("settings")
    try:
        # Use Django's resolved connection (including the test database), not
        # the configured file path, when checking migration compatibility.
        staged, _metadata = stage_import(upload, django_settings.DATA_DIR, active_database=connection.settings_dict["NAME"])
    except PortableDatabaseError as exc:
        messages.error(request, str(exc))
        return redirect("settings")
    audit("stage", "DatabasePortability", summary=f"Portable database staged for next launch: {staged.name}")
    messages.success(request, "Database validated and staged. Quit and reopen ChannelDex to activate it; the current database will be retained as a recovery copy.")
    return redirect("settings")


def help_page(request):
    return render(request, "help.html")


def device_settings(request, pk):
    target = get_object_or_404(Device, pk=pk, station=resolve_active_station(request))
    current = UltraNexusTargetSettings.objects.filter(target=target, is_current=True).first()
    plugin_manifest = plugin_manifest_path(django_settings.DATA_DIR)
    def page_context(form, **extra):
        return {**device_origin(request, target.station), "target": target, "form": form, "current": current,
                "ame_bridge_root": bridge_root(django_settings.DATA_DIR),
                "ame_plugin_manifest": plugin_manifest, **extra}
    initial = {}
    if current:
        initial = {field: getattr(current, field, "") for field in (
            "host", "port", "media_directory", "schedule_path", "reconciliation_mode",
            "base_nmg_path", "base_nmg_hash", "base_bin_path", "base_bin_hash", "command_port",
            "command_username", "controller_family", "firmware_version", "output_number",
            "media_profile", "profile_identity_hash", "ame_preset_sha256", "ffmpeg_profile_sha256",
            "nmg_template_sha256", "bin_template_sha256", "qualification_status", "qualification_evidence_hash")}
        initial.update({key: current.settings.get(key, "") for key in (
            "ftp_username", "ame_executable", "ame_preset", "ffmpeg_executable", "ffmpeg_build_sha256",
            "ffmpeg_qualification_manifest", "ffmpeg_qualification_sha256", "nmg_resource_template_reference",
            "nmg_schedule_template_base", "bin_resource_template_reference", "bin_schedule_template_slot",
            "capability_flags")})
        initial["settings_version"] = current.version
        initial["capability_flags"] = ",".join(current.capability_flags if isinstance(current.capability_flags, list) else [])
        initial["username"] = current.settings.get("ftp_username") or current.command_username
    else:
        initial["settings_version"] = 0
    detected = discover_executables()
    if not initial.get("ame_executable"):
        initial["ame_executable"] = detected.get("ame") or ""
    if not initial.get("ffmpeg_executable"):
        initial["ffmpeg_executable"] = detected.get("ffmpeg") or ""
    diagnostic_actions = {
        "diagnostics": None, "test_ftp": "ftp", "test_ame": "ame",
        "test_ffmpeg": "ffmpeg", "test_evidence": "evidence",
    }
    if request.method == "POST" and request.POST.get("action") in diagnostic_actions:
        diagnostics = _run_device_diagnostics(target, request.POST, current, diagnostic_actions[request.POST.get("action")])
        form = UltraNexusSettingsForm(request.POST or initial)
        return render(request, "device_settings.html", page_context(form, diagnostics=diagnostics))
    if request.method == "POST":
        form = UltraNexusSettingsForm(request.POST)
        if form.is_valid():
            values = form.cleaned_data
            expected_version = values.get("settings_version")
            displayed_version = current.version if current else 0
            if expected_version is None:
                form.add_error(None, "Reload these device settings before saving.")
                return render(request, "device_settings.html", page_context(form))
            if expected_version != displayed_version:
                form.add_error(None, "These device settings changed in another window. Reload and review them before saving.")
                return render(request, "device_settings.html", page_context(form))
            values["schedule_path"] = current.schedule_path if current and current.schedule_path else "/internal/schedule/schedule.bin"
            values["reconciliation_mode"] = current.reconciliation_mode if current else "preserve"
            values["command_port"] = values.get("command_port") or (
                current.command_port if current else 23
            )
            username = values.get("username", "")
            previous_reference = None
            if current:
                reference_text = current.secret_reference or current.command_secret_reference
                previous_reference = reference_text
                reference = device_secret_reference(target.pk)
                if reference_text and ":" in reference_text:
                    service, account = reference_text.split(":", 1)
                    reference = type(reference)(service, account)
            else:
                reference = device_secret_reference(target.pk)
            if not current and not values.get("password"):
                form.add_error("password", "Enter a password for the first device setup.")
                return render(request, "device_settings.html", page_context(form))
            if values.get("password"):
                reference = new_device_secret_reference(target.pk)
            settings_data = dict(current.settings) if current else {}
            for key in ("ftp_username", "ame_executable", "ame_preset", "ffmpeg_executable", "ffmpeg_qualification_manifest"):
                if key in request.POST:
                    settings_data[key] = values.get(key, "")
                elif not current:
                    settings_data.setdefault(key, "")
            settings_data["ftp_username"] = username or settings_data.get("ftp_username", "")
            settings_data["command_username"] = username or settings_data.get("command_username", "")
            model_values = {field.name: getattr(current, field.name, "") for field in UltraNexusTargetSettings._meta.fields if field.name not in {"id", "target", "version", "settings", "is_current", "created_at", "created_by", "settings_hash"}} if current else {}
            for name in model_values:
                if name in request.POST and name in values:
                    model_values[name] = values[name]
            model_values.update({"secret_reference": reference.service + ":" + reference.account, "command_secret_reference": reference.service + ":" + reference.account, "command_username": username or model_values.get("command_username", "")})
            capability_value = current.capability_flags if current else []
            model_values["capability_flags"] = list(capability_value or [])
            settings_data["capability_flags"] = model_values.get("capability_flags", [])
            hash_payload = {**settings_data, **{key: str(model_values.get(key, "")) for key in ("host", "port", "media_directory", "schedule_path", "secret_reference", "reconciliation_mode", "base_nmg_path", "base_nmg_hash", "base_bin_path", "base_bin_hash", "command_port", "command_username", "command_secret_reference", "controller_family", "firmware_version", "output_number", "media_profile", "profile_identity_hash", "ame_preset_sha256", "ffmpeg_profile_sha256", "nmg_template_sha256", "bin_template_sha256", "qualification_status", "qualification_evidence_hash")}, "capability_flags": model_values.get("capability_flags", [])}
            store = KeychainSecretStore()
            if values.get("password"):
                try:
                    store.set(reference, values["password"])
                except (CapabilityError, OSError, subprocess.CalledProcessError):
                    messages.error(request, "The Keychain password could not be saved.")
                    return render(request, "device_settings.html", page_context(form))
            try:
                with transaction.atomic():
                    locked = UltraNexusTargetSettings.objects.select_for_update().filter(target=target, is_current=True).first()
                    locked_version = locked.version if locked else 0
                    if locked_version != expected_version:
                        raise ValidationError("These device settings changed in another window. Reload and review them before saving.")
                    record = UltraNexusTargetSettings(
                    target=target, version=(locked.version + 1 if locked else 1), is_current=True,
                    host=values.get("host") or model_values.get("host", ""), port=values.get("port") or model_values.get("port"), media_directory=values.get("media_directory") or model_values.get("media_directory", ""),
                    schedule_path=values.get("schedule_path") or model_values.get("schedule_path", ""), secret_reference=reference.service + ":" + reference.account,
                    reconciliation_mode=values.get("reconciliation_mode") or model_values.get("reconciliation_mode", "preserve"), command_port=values.get("command_port") or model_values.get("command_port") or 23,
                    command_username=username or model_values.get("command_username", ""), command_secret_reference=reference.service + ":" + reference.account,
                    controller_family=values.get("controller_family") or model_values.get("controller_family", ""), firmware_version=values.get("firmware_version") or model_values.get("firmware_version", ""),
                    output_number=values.get("output_number") or model_values.get("output_number"), media_profile=values.get("media_profile") or model_values.get("media_profile", ""),
                    profile_identity_hash=values.get("profile_identity_hash") or model_values.get("profile_identity_hash", ""), ame_preset_sha256=values.get("ame_preset_sha256") or model_values.get("ame_preset_sha256", ""), ffmpeg_profile_sha256=values.get("ffmpeg_profile_sha256") or model_values.get("ffmpeg_profile_sha256", ""), nmg_template_sha256=values.get("nmg_template_sha256") or model_values.get("nmg_template_sha256", ""), bin_template_sha256=values.get("bin_template_sha256") or model_values.get("bin_template_sha256", ""),
                    base_nmg_path=values.get("base_nmg_path") or model_values.get("base_nmg_path", ""), base_nmg_hash=values.get("base_nmg_hash") or model_values.get("base_nmg_hash", ""), base_bin_path=values.get("base_bin_path") or model_values.get("base_bin_path", ""), base_bin_hash=values.get("base_bin_hash") or model_values.get("base_bin_hash", ""),
                    qualification_status=values.get("qualification_status") or model_values.get("qualification_status", "open"), qualification_evidence_hash=values.get("qualification_evidence_hash") or model_values.get("qualification_evidence_hash", ""),
                    settings=settings_data, settings_hash=canonical_hash(hash_payload),
                )
                    for field_name, field_value in model_values.items():
                        if field_name not in {"secret_reference", "command_secret_reference", "command_username"} and hasattr(record, field_name):
                            setattr(record, field_name, field_value)
                    record.secret_reference = reference.service + ":" + reference.account
                    record.command_secret_reference = record.secret_reference
                    record.command_username = username or model_values.get("command_username", "")
                    record.settings_hash = canonical_hash({**settings_data, **{field.name: str(getattr(record, field.name, "")) for field in UltraNexusTargetSettings._meta.fields if field.name in hash_payload}})
                    record.full_clean(validate_constraints=False)
                    UltraNexusTargetSettings.objects.filter(target=target, is_current=True).update(is_current=False)
                    record.save()
            except ValidationError as exc:
                if values.get("password"):
                    try:
                        store.delete(reference)
                    except (CapabilityError, OSError, subprocess.CalledProcessError):
                        pass
                form.add_error(None, "; ".join(exc.messages))
                return render(request, "device_settings.html", page_context(form))
            except Exception:
                if values.get("password"):
                    try:
                        store.delete(reference)
                    except (CapabilityError, OSError, subprocess.CalledProcessError):
                        pass
                raise
            if values.get("password") and previous_reference and previous_reference != record.secret_reference:
                try:
                    previous_service, previous_account = previous_reference.split(":", 1)
                    store.delete(type(reference)(previous_service, previous_account))
                except (ValueError, CapabilityError, OSError, subprocess.CalledProcessError):
                    pass
            messages.success(request, "Station device settings saved. Qualification remains explicit and versioned.")
            origin = device_origin(request, target.station)
            return redirect(origin["draft_url"]) if origin else redirect("device-settings", pk=target.pk)
    else:
        form = UltraNexusSettingsForm(initial=initial)
    return render(request, "device_settings.html", page_context(form))


def _resolve_application_executable(selected):
    """Resolve a macOS application bundle to its executable without guessing broadly."""
    selected_path = Path(selected.rstrip("/"))
    if selected_path.suffix.lower() != ".app":
        return str(selected_path) if selected_path.exists() else ""

    macos_dir = selected_path / "Contents" / "MacOS"
    candidates = []
    try:
        with (selected_path / "Contents" / "Info.plist").open("rb") as stream:
            bundle_executable = plistlib.load(stream).get("CFBundleExecutable")
        if isinstance(bundle_executable, str) and bundle_executable and Path(bundle_executable).name == bundle_executable:
            candidates.append(bundle_executable)
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException, TypeError):
        pass
    # Older or malformed bundles commonly use the bundle stem. Keep this as a
    # narrow fallback and never search outside Contents/MacOS.
    candidates.append(selected_path.stem)
    for name in candidates:
        executable = macos_dir / name
        if executable.exists():
            return str(executable)
    return ""


_picker_claim = threading.Lock()


@csrf_protect
def browse_path(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    if not _picker_claim.acquire(blocking=False):
        return JsonResponse({"paths": [], "available": True, "cancelled": False,
                             "error": "A local file chooser is already open. Finish or cancel it before choosing again."}, status=409)
    try:
        return _browse_path(request)
    finally:
        _picker_claim.release()


def _browse_path(request):
    """Open a local Finder chooser; safe JSON response and editable fallback."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    kind = request.POST.get("kind", "file")
    if kind not in {"file", "files", "application"}:
        return JsonResponse({"error": "Unsupported chooser kind"}, status=400)
    if kind == "application":
        script = 'POSIX path of (choose file with prompt "Choose an application" of type {"com.apple.application-bundle"})'
    elif kind == "files":
        script = 'var app = Application.currentApplication(); app.includeStandardAdditions = true; JSON.stringify(app.chooseFile({withPrompt: "Choose media files", multipleSelectionsAllowed: true}).map(function(file) { return file.toString(); }));'
    else:
        script = 'var app = Application.currentApplication(); app.includeStandardAdditions = true; JSON.stringify([app.chooseFile().toString()]);'
    try:
        result = subprocess.run(("osascript", "-l", "JavaScript", "-e", script) if kind in {"files", "file"} else ("osascript", "-e", script), check=False, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return JsonResponse({"path": "", "paths": [], "available": False, "cancelled": False, "resolved": False, "error": "The local picker is unavailable."})
    if result.returncode != 0:
        cancelled = re.search(r"(?<!\d)-128(?!\d)", result.stderr or "") is not None
        return JsonResponse({"path": "", "paths": [], "available": True, "cancelled": cancelled, "resolved": False,
                             "error": "" if cancelled else "The local picker failed."})
    if kind in {"files", "file"}:
        try:
            selected_paths = json.loads(result.stdout or "[]")
            if not isinstance(selected_paths, list) or any(not isinstance(value, str) for value in selected_paths):
                raise ValueError("Invalid picker response")
        except (ValueError, TypeError):
            return JsonResponse({"paths": [], "available": True, "cancelled": False, "resolved": False, "error": "The local picker returned unreadable paths. Use the absolute-path field."})
        entries = []
        for selected in selected_paths:
            error = ""
            candidate = Path(selected)
            try:
                if not candidate.is_absolute():
                    raise ValueError("The selected path is not absolute.")
                candidate = candidate.resolve(strict=True)
                if not candidate.is_file():
                    raise ValueError("The selected path is not a regular file.")
            except (OSError, RuntimeError, ValueError) as exc:
                error = str(exc) or "The selected file is unavailable."
            # Invalid entries stay visible, editable and individually marked.
            entries.append({"path": str(candidate) if not error else selected, "error": error})
        paths = [entry["path"] for entry in entries]
        return JsonResponse({"path": paths[0] if paths else "", "paths": paths, "entries": entries, "available": True,
                             "cancelled": False, "resolved": bool(paths) and not any(entry["error"] for entry in entries), "error": ""})
    selected_paths = [(result.stdout or "").rstrip("\r\n")] if result.stdout else []
    selected = selected_paths[0] if selected_paths else ""
    resolved = _resolve_application_executable(selected) if kind == "application" and selected else (selected if selected and Path(selected).exists() else "")
    if resolved:
        return JsonResponse({"path": resolved, "paths": [resolved], "available": True, "cancelled": False, "resolved": True, "error": ""})
    return JsonResponse({"path": "", "paths": [], "available": True, "cancelled": False, "resolved": False, "error": "The selected application executable could not be resolved."})


def _automation_context(request, *, form_p=None, form_s=None):
    station = resolve_active_station(request)
    from .automation import (
        SCHEDULE_RESEARCH_GATES,
        comparison_key,
        publication_cycle_provenance_blockers,
        restricted_target_blockers,
        settings_record_snapshot,
    )
    from .publication_delivery import DELIVERY_GATES
    from .publication_workspace import build_publication_workspace, review_issues, station_zone
    from .schedule_preparation import publication_readiness

    def safe_pk(value):
        if value and len(value) <= 19 and value.isascii() and value.isdecimal():
            number = int(value)
            if 0 < number <= (1 << 63) - 1:
                return number
        return None

    publication_queryset = SchedulePublicationBatch.objects.filter(target__station=station).select_related(
        "target", "controller_snapshot", "guided_delivery"
    ).prefetch_related(
        "occurrence_selections__occurrence__asset", "artifact_revisions", "delivery_operations__artifact", "jobs"
    ).order_by("-created_at")
    focused_batch_id = safe_pk(request.GET.get("batch"))
    focused_batch = publication_queryset.filter(pk=focused_batch_id).first() if focused_batch_id else None
    targets = Device.objects.filter(station=station).order_by("name")
    target_id = safe_pk(request.GET.get("target") or request.POST.get("target"))
    target = focused_batch.target if focused_batch else targets.filter(pk=target_id).first() if target_id else targets.first()
    gates = list(ResearchGate.objects.filter(target=target).order_by("key")) if target else []
    current_settings = UltraNexusTargetSettings.objects.filter(target=target, is_current=True).first() if target else None
    selected_week = None
    if not focused_batch and station and request.GET.get("date"):
        try:
            day = date.fromisoformat(request.GET["date"])
            selected_week = day - timedelta(days=day.weekday())
            following_week = selected_week + timedelta(days=7)
        except (ValueError, OverflowError):
            selected_week = None

    def focused_progress(batch, card):
        operation = card["operation"]
        state = operation.state if operation else None
        if batch.status == "cancelled" or state == "cancelled":
            return "cancelled", "This schedule review was cancelled."
        if state == "activation_observed":
            return "done", "Independent device confirmation is recorded. No further action is required."
        if state in {"prepared", "promotion_started", "schedule_transferred", "activation_requested"}:
            return "troubleshoot", "A device operation started. Check its status before trying another action."
        if state in {"ambiguous", "rollback_started", "rollback_ambiguous"}:
            return "troubleshoot", "The device state is uncertain. Check the recovery details before continuing."
        if state == "activation_acknowledged":
            return "observe", "Record independent confirmation that the device activated the staged schedule."

        def unavailable(message, blockers=()):
            card["blockers"] = list(blockers)
            if state == "staged":
                return "troubleshoot", "The staged review can no longer be verified. Check the delivery details before continuing."
            return "settings", message

        selections = card["selected_plays"]
        if not selections:
            if state == "staged":
                return "troubleshoot", "Check the staged delivery before changing the selected plays."
            return "review_again", "Choose the planned plays you want to review."
        if any(s.occurrence_revision != s.occurrence.revision or s.occurrence.station_id != station.pk for s in selections):
            if state == "staged":
                return "troubleshoot", "Selected plays changed after staging. Check the delivery details."
            return "review_again", "The selected plays changed. Start a new review from the current plan."
        if batch.workflow_mode != "selected_changes" or batch.reconciliation_mode != "preserve" or batch.requested_activation_at:
            return "review_again", "Start a review for selected changes with attended activation."
        if not card["readiness"]["ready"]:
            if state == "staged":
                return "troubleshoot", "Media preparation changed after staging. Check the delivery details."
            if card["readiness"]["running"]:
                return "blocked", "Preparation is in progress. This review will update when the videos are ready."
            return "blocked", "Check the videos that need attention before continuing."
        if publication_cycle_provenance_blockers(batch):
            if state == "staged":
                return "troubleshoot", "The cycle or device settings changed after staging. Check the delivery details."
            return "review_again", "The cycle, media, or device settings changed. Review the current plan again."
        preview_result = preview_schedule(
            [s.occurrence for s in selections if s.operation != "delete"], target=batch.target, research_passed=True,
        )
        if preview_result["blockers"]:
            if state == "staged":
                card["blockers"] = preview_result["blockers"]
                return "troubleshoot", "The selected plays no longer pass the checks for this staged delivery."
            card["issues"], card["blockers"] = review_issues(
                preview_result, target=batch.target, configured=current_settings is not None,
            )
            return "blocked", "Resolve these issues before approval."

        target_blockers = [
            blocker for blocker in restricted_target_blockers(current_settings)
            if "base_bin_hash" not in blocker and "base_nmg_hash" not in blocker
        ]
        if current_settings is None or target_blockers:
            return unavailable("Finish the playback device setup before continuing.", target_blockers)
        if not all((current_settings.host, current_settings.port, current_settings.secret_reference)):
            return unavailable("Finish the playback device connection settings before continuing.")
        if any(job.kind in {"prepare_publication", "generate_nmg", "generate_bin"}
               and job.status in {"queued", "running"} for job in batch.jobs.all()):
            return "refresh", "Preparing the schedule comparison. This page will update when it finishes."

        nmg_artifact = card["nmg_artifact"]
        bin_artifact = card["bin_artifact"]
        try:
            file_blockers = publication_artifact_blockers(batch) if nmg_artifact or bin_artifact else []
        except (OSError, ValueError):
            return unavailable("The local review files could not be verified. Check the playback device setup.")
        nmg_blocked = any(blocker.startswith("NMG ") for blocker in file_blockers)
        if not nmg_artifact or nmg_blocked:
            if state == "staged":
                return "troubleshoot", "The schedule file changed after staging. Check the delivery details."
            nmg_settings_blockers = restricted_target_blockers(current_settings)
            if (nmg_settings_blockers or not Path(current_settings.base_nmg_path).is_file()
                    or not current_settings.settings.get("nmg_resource_template_reference")
                    or current_settings.settings.get("nmg_schedule_template_base") is None):
                return unavailable("Set up the qualified schedule template before generating the schedule file.", nmg_settings_blockers)
            if any(selection.operation != "add" for selection in selections):
                base = _file_evidence(current_settings.base_bin_path, current_settings.base_bin_hash)
                if not current_settings.base_bin_hash or not base["readable"] or base["stale"]:
                    return unavailable("Restore the verified device schedule file before editing or removing existing plays.")
            if nmg_blocked:
                return "nmg", "The saved schedule file has changed or is unavailable. Generate it again."
            key = comparison_key(batch)
            if key:
                card["comparison_token"] = signing.dumps([batch.pk, key, batch.jobs.count()], salt="schedule.compare")
                failed = any(job.status == "failed" and job.result.get("comparison_key") == key
                             for job in batch.jobs.all())
                if failed:
                    return "compare", "The comparison could not start. Check the schedule and device settings, then retry."
                return "compare", "Check these showings against the current schedule on the playback device."
            return "nmg", "Generate the reviewed schedule file."

        snapshot = batch.controller_snapshot
        settings_snapshot = settings_record_snapshot(current_settings)
        captured_hash = snapshot.payload.get("captured_sha256") if snapshot else None
        snapshot_file = _file_evidence(snapshot.source_reference, captured_hash) if snapshot else {}
        snapshot_payload = dict(snapshot.payload) if snapshot else {}
        snapshot_payload.pop("snapshot_hash", None)
        valid_snapshot = (
            snapshot and snapshot.target_id == batch.target_id
            and snapshot.snapshot_hash == batch.controller_snapshot_hash == canonical_hash(snapshot_payload)
            and snapshot.payload.get("captured_manifest") and captured_hash
            and snapshot.payload.get("captured_settings_hash") == canonical_hash(settings_snapshot)
            and snapshot_file.get("readable") and not snapshot_file.get("stale")
        )
        if state in {"failed", "rolled_back"} and (not snapshot or snapshot.captured_at <= operation.updated_at):
            message = ("The previous delivery failed." if state == "failed" else "The known-good schedule was restored.")
            return "pull", message + " Compare with the current device schedule before continuing."
        if not valid_snapshot:
            if state == "staged":
                return "troubleshoot", "The device comparison changed after staging. Check the delivery details."
            if any(job.status == "failed" and job.result.get("failed_step") == "comparison" for job in batch.jobs.all()):
                return "pull", "The device schedule could not be read. Check the connection and try again."
            return "pull", "Compare with the current device schedule." if not snapshot else "The saved device comparison is out of date or unavailable. Compare again."

        if bin_artifact and not file_blockers:
            try:
                review = publication_review(batch)
            except (OSError, ValueError, UltraNexusError):
                review = {}
            if review.get("review_token") and not review.get("blockers"):
                card["publication_review"] = review
            elif "Controller capture manifest does not match its bytes" in review.get("blockers", ()):
                if state == "staged":
                    return "troubleshoot", "The device comparison can no longer be verified. Check the delivery details."
                return "pull", "The saved device comparison could not be verified. Compare again."
            elif "Proposed NMG could not be read and verified" in review.get("blockers", ()):
                if state == "staged":
                    return "troubleshoot", "The staged schedule file can no longer be read. Check the delivery details."
                return "nmg", "The saved schedule file can no longer be read. Generate it again."
        review = card["publication_review"]
        if not review:
            if state == "staged":
                return "troubleshoot", "The exact changes no longer match the staged delivery. Check the delivery details."
            if (current_settings.settings.get("bin_resource_template_reference") is None
                    or current_settings.settings.get("bin_schedule_template_slot") is None):
                return unavailable("Set up the qualified delivery file template before continuing.")
            latest_bin_job = max((job for job in batch.jobs.all() if job.kind == "generate_bin"
                                  or job.result.get("failed_step") == "delivery_file"),
                                 key=lambda job: job.pk, default=None)
            if latest_bin_job and latest_bin_job.status == "failed":
                return "bin", "Delivery file generation failed. Try generating it again."
            if bin_artifact:
                return "bin", "The delivery file needs to be refreshed. Generate it again before approval."
            return "bin", "Generate the delivery file to see the exact changes before approving."

        passed_gates = {gate.key for gate in gates if gate.status == "passed"}
        if SCHEDULE_RESEARCH_GATES - passed_gates:
            return unavailable("Finish qualifying the playback device before approval.")
        approved = (
            batch.approval_2_status == "approved"
            and batch.approval_2_hash == canonical_hash(batch.approval_2_snapshot)
            and publication_snapshot(batch) == batch.approval_2_snapshot
            and review.get("review_hash") == batch.approval_2_snapshot.get("review_hash")
        )
        if state == "staged":
            rollback_file = _file_evidence(operation.rollback_path, operation.rollback_hash)
            if (not approved or operation.artifact_id != bin_artifact.pk or operation.approval_hash != batch.approval_2_hash
                    or not operation.staging_path or not operation.rollback_hash or operation.rollback_hash != operation.base_hash
                    or not rollback_file["readable"] or rollback_file["stale"]):
                return "troubleshoot", "The staged schedule or its recovery file changed. Check the delivery details."
        if approved:
            if not current_settings.command_username or not current_settings.command_secret_reference:
                return unavailable("Set up device activation before staging the schedule.")
            required_gates = set(DELIVERY_GATES)
            if bin_artifact.manifest.get("introduced_resource_references"):
                required_gates.add("resource_registration")
            if required_gates - passed_gates:
                return unavailable("Finish qualifying the playback device before delivery.")
            if state == "staged":
                return "activate", "Activate the reviewed schedule on the selected device."
            if ScheduleDeliveryOperation.objects.filter(target=batch.target, state__in=ScheduleDeliveryOperation.ACTIVE).exists():
                return "blocked", "Resolve the other delivery in progress on this device before staging."
            return "stage", "Stage the approved delivery file and retain the current device schedule for recovery."
        return "approve", "Review the exact changes and approve them when they look right."

    publication_batches = [focused_batch] if focused_batch else list(
        publication_queryset.prefetch_related(None).prefetch_related("occurrence_selections__occurrence")
    )
    publication_cards = []
    for batch in publication_batches:
        selections = sorted(batch.occurrence_selections.all(), key=lambda s: (s.occurrence.starts_at, s.pk))
        if not focused_batch:
            publication_cards.append({
                "batch": batch, "selected_plays": selections, "next_action_code": "open_review",
                "next_action": "Open this saved schedule review.",
            })
            continue
        artifacts = {item.artifact_type: item for item in sorted(batch.artifact_revisions.all(), key=lambda item: item.revision)}
        operation = max(batch.delivery_operations.all(), key=lambda item: item.pk, default=None)
        card = {
            "batch": batch,
            "readiness": publication_readiness(batch),
            "device_configured": current_settings is not None,
            "publication_review": {},
            "selected_plays": selections,
            "bin_artifact": artifacts.get("bin"),
            "nmg_artifact": artifacts.get("nmg"),
            "operation": operation,
            "blockers": [],
            "auto_pull_on_generation": bool(Station.objects.order_by("pk").values_list("auto_pull_controller_schedule", flat=True).first()) if focused_batch else False,
            "can_rollback": False,
        }
        if focused_batch and not getattr(focused_batch, "guided_delivery", None):
            card["next_action_code"], card["next_action"] = focused_progress(batch, card)
            if selections:
                card["first_date"] = _station_local_date(selections[0].occurrence.starts_at, station)
            if (operation and operation.remote_backup_path and operation.rollback_path and operation.rollback_hash
                    and not ScheduleDeliveryOperation.objects.filter(target=batch.target, pk__gt=operation.pk).exists()
                    and operation.state in {"schedule_transferred", "activation_requested", "activation_acknowledged",
                                            "activation_observed", "ambiguous"}
                    and current_settings and settings_record_snapshot(current_settings) == batch.approval_2_snapshot.get("target_settings")):
                rollback_file = _file_evidence(operation.rollback_path, operation.rollback_hash)
                card["can_rollback"] = rollback_file["readable"] and not rollback_file["stale"]
        else:
            card["next_action_code"] = "open_review"
            card["next_action"] = "Open this saved schedule review."
        publication_cards.append(card)

    dates = [selected_week + timedelta(days=i) for i in range(7)] if selected_week else None
    workspace = None if focused_batch else build_publication_workspace(
        station=station, device=target, selected_dates=dates, include_reviews=False,
    )
    advanced_review = form_s is not None and (
        request.POST.get("advanced") or request.POST.get("workflow_mode") != "selected_changes"
        or request.POST.get("reconciliation_mode") != "preserve" or request.POST.get("requested_activation_at")
    )
    if advanced_review:
        form_s.auto_id = "advanced_%s"
    picker = form_s if form_s is not None and not advanced_review else AutomationPublicationForm(station=station)
    if not focused_batch:
        plays = picker.fields["occurrences"].queryset.select_related("station")
        if selected_week:
            zone = station_zone(station)
            plays = plays.filter(starts_at__gte=datetime.combine(selected_week, datetime.min.time(), zone),
                                 starts_at__lt=datetime.combine(following_week, datetime.min.time(), zone))
        picker.fields["occurrences"].queryset = plays
        if not picker.is_bound:
            if target and (target_id or targets.count() == 1):
                picker.initial["target"] = target.pk
            selected_play = safe_pk(request.GET.get("play"))
            if selected_play and plays.filter(pk=selected_play).exists():
                picker.initial["occurrences"] = [selected_play]
    return {"station": station, "targets": targets, "target": target,
            "publication_workspace": workspace, "selected_week": selected_week,
            "research_gates": gates, "publication_cards": publication_cards,
            "focused_batch": focused_batch, "preparation_form": form_p, "publication_form": picker,
            "advanced_review": advanced_review,
            "advanced_publication_form": form_s if advanced_review else AutomationPublicationForm(station=station, auto_id="advanced_%s")}



def automation_dashboard(request):
    """Review selected plays and run individually confirmed delivery steps."""
    from .automation import restricted_target_blockers

    def review_redirect(batch):
        return redirect(f"/schedule/publish/?batch={batch.pk}#publication-{batch.pk}")

    station = resolve_active_station(request)
    if request.method == "POST":
        action = request.POST.get("action", "")
        transitions = {
            "approve_publication", "review_publication", "cancel_publication", "generate_nmg", "generate_bin", "compare_schedule",
            "stage_publication", "activate_publication", "observe_publication", "rollback_publication",
        }
        if action in transitions:
            batch_id = request.POST.get("batch", "")
            if not (batch_id.isascii() and batch_id.isdecimal()
                    and len(batch_id) <= 19 and 0 < int(batch_id) <= (1 << 63) - 1):
                return HttpResponseBadRequest("Choose a valid schedule review.")
            batch = get_object_or_404(
                SchedulePublicationBatch.objects.select_related("guided_delivery"), pk=batch_id, target__station=station,
            )
            guided = getattr(batch, "guided_delivery", None)
            if guided:
                return redirect(f"/schedule/publish/?guided={guided.pk}")
            if action != "cancel_publication" and batch.jobs.filter(
                    kind="prepare_publication", status__in=("queued", "running"),
                    result__has_key="comparison_key").exists():
                messages.info(request, "The schedule comparison is in progress.")
                return review_redirect(batch)
            if action in {"activate_publication", "observe_publication", "rollback_publication"}:
                operation = batch.delivery_operations.order_by("-pk").first()
                if (not operation or request.POST.get("operation_id") != str(operation.pk)
                        or request.POST.get("operation_state") != operation.state):
                    messages.error(request, "The delivery changed. Check its current status before confirming.")
                    return review_redirect(batch)
            if (action in {"approve_publication", "review_publication", "generate_nmg", "generate_bin"}
                    and batch.delivery_operations.order_by("-pk").values_list("state", flat=True).first() == "activation_observed"):
                messages.info(request, "Independent device confirmation is already recorded for this review.")
                return review_redirect(batch)

        if action == "create_delivery_publication":
            item = get_object_or_404(PreparationBatchItem.objects.select_related("batch", "occurrence"), pk=request.POST.get("item"), batch__target__station=station)
            if not item.occurrence_id:
                messages.info(request, "Select confirmed premiere cycles in Review schedule.")
                return redirect("schedule-prepare")
            if not (item.resulting_binding_id or item.execution_status == "ready"):
                messages.error(request, "Media preparation must be ready before creating a schedule publication.")
                return redirect("schedule-delivery")
            batch = SchedulePublicationBatch.objects.filter(preparation_item=item).first()
            if not batch:
                try:
                    with transaction.atomic():
                        batch = SchedulePublicationBatch.objects.create(preparation_item=item, target=item.batch.target, workflow_mode="selected_changes", reconciliation_mode="preserve")
                except IntegrityError:
                    batch = SchedulePublicationBatch.objects.get(preparation_item=item)
            OccurrenceRevisionSelection.objects.get_or_create(
                publication_batch=batch,
                occurrence=item.occurrence,
                defaults={"occurrence_revision": item.occurrence.revision, "operation": "add"},
            )
            return review_redirect(batch)
        if action == "save_target_settings":
            return redirect("device-settings", pk=request.POST.get("target"))
        if action == "create_preparation":
            form = AutomationPreparationForm(request.POST, station=resolve_active_station(request))
            if form.is_valid():
                batch = PreparationBatch.objects.create(target=form.cleaned_data["target"], label=form.cleaned_data["label"] or "Preparation batch")
                for position, asset in enumerate(form.cleaned_data["assets"]):
                    PreparationBatchItem.objects.create(batch=batch, asset=asset, encode_before_transfer=form.cleaned_data["encode_before_transfer"], position=position)
                messages.success(request, "Media preparation saved. Review and approve each item before execution.")
                return redirect("schedule-delivery")
            return render(request, "ultranexus_automation.html", _automation_context(request, form_p=form))
        if action == "toggle_preparation_item":
            item = get_object_or_404(PreparationBatchItem.objects.select_related("batch"), pk=request.POST.get("item"), batch__target__station=station)
            if item.batch.approval_1_status == "approved":
                messages.error(request, "The encoding choice is frozen by Approval 1. Create a new batch to change it.")
            else:
                item.encode_before_transfer = request.POST.get("encode_before_transfer") == "on"
                item.save(update_fields=["encode_before_transfer"])
                messages.success(request, "Media preparation choice updated.")
            return redirect("schedule-delivery")
        if action == "approve_preparation":
            batch = get_object_or_404(PreparationBatch, pk=request.POST.get("batch"), target__station=station)
            try:
                approve_preparation_batch(batch)
                batch.status = "approved"; batch.save(update_fields=["status"])
                PreparationJob.objects.get_or_create(
                    idempotency_key=f"preparation:{batch.pk}:{batch.approval_1_hash}",
                    defaults={"batch": batch},
                )
                messages.success(request, "Approval 1 recorded. Media preparation and verified transfer are queued for the local worker.")
            except ValueError as exc:
                messages.error(request, str(exc))
            return redirect("schedule-delivery")
        if action == "execute_preparation":
            messages.info(request, "Review and retry individual items in Preparation activity.")
            return redirect("media-queue")
        if action == "create_publication":
            form = AutomationPublicationForm(request.POST, station=resolve_active_station(request))
            if form.is_valid():
                batch = SchedulePublicationBatch(
                    target=form.cleaned_data["target"],
                    reconciliation_mode=form.cleaned_data["reconciliation_mode"],
                    workflow_mode=form.cleaned_data["workflow_mode"],
                    requested_activation_at=form.cleaned_data["requested_activation_at"],
                )
                with transaction.atomic():
                    Device.objects.select_for_update().get(pk=batch.target_id, station=station)
                    chosen = list(form.cleaned_data["occurrences"].select_for_update())
                    if (batch.workflow_mode == "selected_changes" and batch.reconciliation_mode == "preserve"
                            and not request.POST.get("advanced")):
                        from .publication_workspace import matching_open_review
                        existing = matching_open_review(station, batch.target, chosen)
                        if existing:
                            return review_redirect(existing)
                    batch.full_clean()
                    batch.save()
                    for occurrence in chosen:
                        OccurrenceRevisionSelection.objects.create(
                            publication_batch=batch, occurrence=occurrence, occurrence_revision=occurrence.revision,
                        )
                return review_redirect(batch)
            return render(request, "ultranexus_automation.html", _automation_context(request, form_s=form))
        if action == "set_publication_change":
            batch = None
            try:
                with transaction.atomic():
                    selection_ref = get_object_or_404(OccurrenceRevisionSelection.objects.select_related("publication_batch"),
                                                      pk=request.POST.get("selection"), publication_batch__target__station=station)
                    Device.objects.select_for_update().get(pk=selection_ref.publication_batch.target_id)
                    batch = SchedulePublicationBatch.objects.select_for_update().get(pk=selection_ref.publication_batch_id, target__station=station)
                    if batch.status == "cancelled":
                        raise ValueError("Cancelled publications cannot be edited")
                    if batch.jobs.filter(kind="prepare_publication", status__in=("queued", "running")).exists():
                        raise ValueError("Wait for the schedule comparison to finish before editing.")
                    if batch.activated_at or batch.delivery_operations.filter(state__in=ScheduleDeliveryOperation.ACTIVE).exists():
                        raise ValueError("Publication changes are locked after delivery staging")
                    selection = OccurrenceRevisionSelection.objects.select_for_update().get(pk=selection_ref.pk)
                    operation = request.POST.get("operation", "")
                    slot_text = request.POST.get("source_bin_slot", "").strip()
                    selection.operation = operation
                    try:
                        selection.source_bin_slot = int(slot_text) if slot_text else None
                    except ValueError:
                        raise ValueError("BIN slot must be an integer")
                    selection.source_bin_record_hash = request.POST.get("source_bin_record_hash", "").strip().lower()
                    selection.full_clean()
                    selection.save(update_fields=["operation", "source_bin_slot", "source_bin_record_hash"])
                    if batch.approval_2_status == "approved":
                        invalidate_snapshot(batch, approval=2, reason="selected controller change revised")
                messages.success(request, "Selected controller change saved. Generate new artifacts before approval.")
            except (ValidationError, ValueError) as exc:
                messages.error(request, "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
            return review_redirect(batch) if batch else redirect("schedule-publish")
        if action == "approve_publication":
            batch_id = request.POST.get("batch")
            with transaction.atomic():
                initial = get_object_or_404(SchedulePublicationBatch, pk=batch_id, target__station=station)
                Device.objects.select_for_update().get(pk=initial.target_id)
                batch = SchedulePublicationBatch.objects.select_for_update().select_related("target").get(pk=batch_id)
                if batch.delivery_operations.filter(state__in=ScheduleDeliveryOperation.ACTIVE).exists():
                    messages.error(request, "Check the active delivery before approving its schedule again.")
                    return review_redirect(batch)
                selection_ids = list(batch.occurrence_selections.values_list("occurrence_id", flat=True))
                list(Occurrence.objects.select_for_update().filter(pk__in=selection_ids))
                selections = list(batch.occurrence_selections.select_for_update().select_related(
                    "occurrence", "occurrence__station", "occurrence__show",
                    "occurrence__episode", "occurrence__asset",
                ).order_by("occurrence__starts_at", "pk"))
                try:
                    review = validate_review_token(batch, request.POST.get("review_token", ""))
                except (ValueError, UltraNexusError, OSError):
                    snapshot = None
                else:
                    snapshot = publication_snapshot(batch)
                    snapshot["review_hash"] = review["review_hash"]
                preview_result = preview_schedule([selection.occurrence for selection in selections if selection.operation != "delete"],
                                          target=batch.target, workflow_mode=batch.workflow_mode)
                if snapshot is None:
                    preview_result["blockers"].append("controller review snapshot is missing or stale")
                result = preview_result
                for selection in selections:
                    if selection.occurrence_revision != selection.occurrence.revision:
                        result["blockers"].append(f"{selection.occurrence.label}: occurrence revision changed")
                    asset = selection.occurrence.asset
                    if selection.operation != "delete" and asset and not schedule_ready_binding(asset, batch.target):
                        result["blockers"].append(f"{selection.occurrence.label}: media preparation is not verified")
                try:
                    result["blockers"].extend(publication_artifact_blockers(batch))
                except (OSError, ValueError):
                    result["blockers"].append("local schedule files could not be verified")
                if snapshot is not None and not snapshot["controller_snapshot_hash"]:
                    result["blockers"].append("controller snapshot hash is required")
                if result["blockers"]:
                    if batch.approval_2_status == "approved":
                        batch.approval_2_status = "stale"
                        batch.save(update_fields=["approval_2_status"])
                else:
                    # Re-read the signed review immediately before persisting Approval 2;
                    # selection edits are serialized on the same batch/device boundary.
                    try:
                        final_review = validate_review_token(batch, request.POST.get("review_token", ""))
                    except (ValueError, UltraNexusError, OSError):
                        result["blockers"].append("the current comparison could not be verified")
                        batch.approval_2_status = "stale"
                        batch.save(update_fields=["approval_2_status"])
                    else:
                        batch.review_diff = final_review.get("diff", {})
                        batch.save(update_fields=["review_diff"])
                        final_snapshot = publication_snapshot(batch)
                        final_snapshot["review_hash"] = final_review["review_hash"]
                        approve_snapshot(batch, final_snapshot, approval=2)
            if result["blockers"]:
                messages.error(request, "Approval could not be recorded. Check the current review and its next step.")
            else:
                messages.success(request, "Schedule changes approved. Nothing has been sent or activated.")
            return review_redirect(batch)
        if action == "compare_schedule":
            from .automation import comparison_key

            try:
                token = signing.loads(request.POST.get("comparison_token", ""), salt="schedule.compare", max_age=3600)
            except signing.BadSignature:
                token = None
            with transaction.atomic():
                Device.objects.select_for_update().get(pk=batch.target_id)
                current = SchedulePublicationBatch.objects.select_for_update().get(pk=batch.pk, target__station=station)
                key = comparison_key(current)
                attempt = current.jobs.count()
                if not key or token != [batch.pk, key, attempt]:
                    messages.error(request, "The schedule or device changed. Check the current review before comparing.")
                elif not current.jobs.filter(status__in=("queued", "running")).exists():
                    PublicationJob.objects.get_or_create(
                        idempotency_key=f"compare-{batch.pk}-{key}-{attempt}",
                        defaults={"publication_batch": current, "kind": "prepare_publication",
                                  "result": {"comparison_key": key}},
                    )
            return review_redirect(batch)
        if action == "review_publication":
            if batch.delivery_operations.filter(state__in=ScheduleDeliveryOperation.ACTIVE).exists():
                messages.error(request, "Check the active delivery before comparing the device schedule again.")
                return review_redirect(batch)
            try:
                capture_controller_snapshot(batch)
                latest_operation = batch.delivery_operations.order_by("-pk").first()
                if (latest_operation and latest_operation.state in {"failed", "rolled_back"}
                        and batch.approval_2_status == "approved" and batch.approval_2_at
                        and batch.approval_2_at <= latest_operation.updated_at):
                    with transaction.atomic():
                        Device.objects.select_for_update().get(pk=batch.target_id)
                        current = SchedulePublicationBatch.objects.select_for_update().get(pk=batch.pk)
                        if (current.approval_2_status == "approved" and current.approval_2_at
                                and current.approval_2_at <= latest_operation.updated_at):
                            invalidate_snapshot(current, approval=2, reason="device compared after delivery recovery")
                messages.success(request, "Current device schedule saved for comparison.")
            except (ValueError, ValidationError, OSError, UltraNexusError, RuntimeError):
                messages.error(request, "The current device schedule could not be read. Check the device connection and try again.")
            return review_redirect(batch)
        if action == "cancel_publication":
            try:
                cancel_publication(batch.pk)
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, "Publication cancelled. Prepared media and audit records were retained.")
            return review_redirect(batch)
        if action == "generate_nmg":
            current = batch.target.ultranexus_settings.filter(is_current=True).first()
            if restricted_target_blockers(current):
                messages.error(request, "Finish the playback device setup before generating the schedule file.")
            elif batch.delivery_operations.filter(state__in=ScheduleDeliveryOperation.ACTIVE).exists():
                messages.error(request, "Check the active delivery before generating a new schedule file.")
            else:
                try:
                    generate_nmg_artifact(batch)
                    messages.success(request, "Schedule file generated and checked.")
                except (ValueError, ValidationError, OSError, UltraNexusError, RuntimeError) as exc:
                    detail = str(exc) if isinstance(exc, ValueError) else "Check the qualified schedule template and try again."
                    messages.error(request, f"The schedule file could not be generated. {detail}")
            return review_redirect(batch)
        if action == "generate_bin":
            with transaction.atomic():
                Device.objects.select_for_update().get(pk=batch.target_id)
                batch = SchedulePublicationBatch.objects.select_for_update().get(pk=batch.pk)
                nmg = batch.artifact_revisions.filter(artifact_type="nmg").order_by("-revision").first()
                candidate = batch.artifact_revisions.filter(artifact_type="bin").order_by("-revision").first()
                if (batch.status == "cancelled" or not batch.controller_snapshot_id or not nmg
                        or batch.delivery_operations.filter(state__in=ScheduleDeliveryOperation.ACTIVE).exists()):
                    messages.error(request, "Complete the current review step before generating the delivery file.")
                elif batch.jobs.filter(kind__in=("prepare_publication", "generate_nmg", "generate_bin"),
                                       status__in=("queued", "running")).exists():
                    messages.info(request, "File preparation is already in progress.")
                else:
                    try:
                        candidate_ready = bool(candidate and not publication_artifact_blockers(batch)
                                               and publication_review(batch).get("review_token"))
                    except (OSError, ValueError, UltraNexusError):
                        candidate_ready = False
                    if candidate_ready:
                        messages.info(request, "The delivery file is already available for this review.")
                        return review_redirect(batch)
                    key = f"generate-bin-{batch.pk}-{batch.controller_snapshot_id}-{nmg.pk}-{candidate.pk if candidate else 0}"
                    job, created = PublicationJob.objects.get_or_create(
                        idempotency_key=key, defaults={"publication_batch": batch, "kind": "generate_bin"})
                    if not created and job.status in {"failed", "cancelled", "succeeded"}:
                        job.status = "queued"
                        job.error = ""
                        job.started_at = None
                        job.finished_at = None
                        job.save(update_fields=["status", "error", "started_at", "finished_at"])
                    messages.success(request, "Delivery file generation is queued. Refresh this review to check its status.")
            return review_redirect(batch)
        if action == "stage_publication":
            if request.POST.get("confirm_stage") != "on":
                messages.error(request, "Confirm the reviewed BIN hash before staging.")
            else:
                try:
                    stage_publication(batch.pk, expected_hash=request.POST.get("expected_hash", ""),
                                      expected_approval=request.POST.get("approval_hash", ""))
                    messages.success(request, "Delivery file staged. The current device schedule is saved for recovery.")
                except (ValueError, ValidationError, UltraNexusError, OSError, RuntimeError):
                    messages.error(request, "Staging failed. Check the delivery details and device schedule before trying again.")
            return review_redirect(batch)
        if action == "activate_publication":
            if request.POST.get("confirm_activate") != "on":
                messages.error(request, "A staged operation and final confirmation are required.")
            else:
                try:
                    activate_publication(operation.pk, expected_hash=request.POST.get("expected_hash", ""))
                    messages.success(request, "The device acknowledged activation. Record independent device confirmation.")
                except (ValueError, ValidationError, UltraNexusError, OSError, RuntimeError):
                    messages.error(request, "Activation could not be confirmed. Check the delivery details and device evidence.")
            return review_redirect(batch)
        if action == "observe_publication":
            from .publication_delivery import ActivationObservationError

            if request.POST.get("confirm_observation") != "on":
                messages.error(request, "Review the selected evidence and confirm that this exact schedule was active before recording it.")
            elif request.POST.get("expected_hash", "").lower() != operation.artifact.content_hash:
                messages.error(request, "The reviewed schedule changed. Check the current delivery and choose evidence for its exact BIN.")
            else:
                try:
                    observe_activation(operation.pk, evidence_file=request.POST.get("evidence_file", ""))
                    messages.success(request, "Independent device confirmation and uploaded schedule coverage recorded.")
                except ActivationObservationError as exc:
                    messages.error(request, str(exc))
                except (ValueError, ValidationError, UltraNexusError, OSError):
                    messages.error(request, "Activation evidence was not accepted; review the operation.")
            return review_redirect(batch)
        if action == "rollback_publication":
            if request.POST.get("confirm_rollback") != "on":
                messages.error(request, "Confirm a specific known-good rollback before restoring it.")
            else:
                try:
                    rollback_publication(operation.pk, expected_rollback_hash=request.POST.get("rollback_hash", ""),
                                         expected_state=request.POST.get("operation_state"))
                    messages.success(request, "The device acknowledged restoration. Check the device schedule before continuing.")
                except (ValueError, ValidationError, UltraNexusError, OSError, RuntimeError):
                    messages.error(request, "Restoration could not be confirmed. Check the device state before trying again.")
            return review_redirect(batch)
    context = _automation_context(request)
    guided = getattr(context["focused_batch"], "guided_delivery", None)
    if guided:
        return redirect(f"/schedule/publish/?guided={guided.pk}")
    return render(request, "ultranexus_automation.html", context)


def device_list(request):
    station = resolve_active_station(request)
    devices = Device.objects.filter(station=station).select_related("station").prefetch_related(
        Prefetch("ultranexus_settings", queryset=UltraNexusTargetSettings.objects.filter(is_current=True), to_attr="current_connections")
    ).order_by("name")
    return render(request, "device_list.html", {"devices": devices, "station": station, **device_origin(request, station)})


def device_edit(request, pk):
    return _crud(request, Device, DeviceForm, "Edit device", pk=pk)


def schedule_view(request):
    mode = request.GET.get("mode", "week")
    if mode not in {"day", "week", "agenda", "recurring"}:
        mode = "day"
    if mode == "week":
        return week_view(request)
    if mode == "agenda":
        return agenda_view(request)
    if mode == "recurring":
        return reserved_schedule(request)
    return day_view(request)

def scheduling_today(request):
    station = resolve_active_station(request)
    try:
        selected = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    tz = ZoneInfo(station.timezone) if station else ZoneInfo("America/Detroit")
    start = timezone.make_aware(datetime.combine(selected, datetime.min.time()), tz)
    end = timezone.make_aware(datetime.combine(selected + timedelta(days=1), datetime.min.time()), tz)
    occurrences = list(Occurrence.objects.filter(
        station=station, status="planned", starts_at__gte=start, starts_at__lt=end,
    ).select_related("show", "episode", "weekly_assignment", "recurrence_slot", "preparation").order_by("starts_at")) if station else []
    covered_ids = set(UploadedOccurrenceCoverage.objects.filter(
        upload__state="active", occurrence__in=occurrences,
        occurrence_revision=F("occurrence__revision"),
    ).values_list("occurrence_id", flat=True))
    remaining = [item for item in occurrences if item.pk not in covered_ids]
    for item in remaining:
        item.readiness = preparation_readiness(item)
    return render(request, "scheduling_today.html", {
        "selected_date": selected,
        "previous_date": selected - timedelta(days=1),
        "next_date": selected + timedelta(days=1),
        "remaining": remaining,
        "completed_count": len(covered_ids),
        "total_count": len(occurrences),
    })

def reserved_schedule(request):
    """Show upcoming recurring show reservations at their full slot length."""
    station = resolve_active_station(request)
    try:
        selected = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    try:
        days = int(request.GET.get("days", "7"))
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Days must be a whole number from 1 to 31.")
    if not 1 <= days <= 31:
        return HttpResponseBadRequest("Days must be a whole number from 1 to 31.")
    items = []
    if station:
        try:
            station_tz = ZoneInfo(station.timezone)
        except ZoneInfoNotFoundError:
            station_tz = ZoneInfo("America/Detroit")
        slots = RecurrenceSlot.objects.filter(
            station=station, show__isnull=False,
        ).select_related("show").order_by("weekday", "start_time", "pk")
        for offset in range(days):
            item_date = selected + timedelta(days=offset)
            for slot in slots:
                if slot.weekday != item_date.weekday():
                    continue
                if slot.active_from and item_date < slot.active_from:
                    continue
                if slot.active_until and item_date > slot.active_until:
                    continue
                starts_at = timezone.make_aware(datetime.combine(item_date, slot.start_time), station_tz)
                duration_seconds = slot.show.slot_duration_seconds or slot.duration_seconds
                items.append({
                    "date": item_date,
                    "starts_at": starts_at,
                    "ends_at": starts_at + timedelta(seconds=duration_seconds),
                    "show": slot.show,
                    "duration_seconds": duration_seconds,
                })
        items.sort(key=lambda item: (item["starts_at"], item["show"].title))
    return render(request, "reserved_schedule.html", {
        "selected_date": selected,
        "end_date": selected + timedelta(days=days - 1),
        "days": days,
        "items": items,
    })

def show_list(request):
    station = resolve_active_station(request)
    show_type = request.GET.get("show_type", "")
    sort = request.GET.get("sort", "title")
    valid_sorts = {"title", "code", "show_type", "episodes", "weekly_time"}
    if sort not in valid_sorts:
        sort = "title"
    today = timezone.localdate()
    active_slots = RecurrenceSlot.objects.filter(
        Q(active_from__isnull=True) | Q(active_from__lte=today),
        Q(active_until__isnull=True) | Q(active_until__gte=today),
    ).order_by("weekday", "start_time", "pk")
    shows = list(
        station.shows.filter(archived_at__isnull=True).annotate(episode_count=Count("episodes", filter=Q(episodes__archived_at__isnull=True))).prefetch_related(
            Prefetch("slots", queryset=active_slots, to_attr="weekly_slots")
        ) if station else Show.objects.none()
    )
    if show_type in dict(Show.SHOW_TYPES):
        shows = [show for show in shows if show.show_type == show_type]

    def sort_key(show):
        slots = getattr(show, "weekly_slots", [])
        first_slot = (slots[0].weekday, slots[0].start_time, slots[0].pk) if slots else (99, datetime.max.time(), 0)
        if sort == "code":
            return (show.code.casefold(), show.title.casefold())
        if sort == "show_type":
            return ((show.get_show_type_display() or "Unclassified").casefold(), show.title.casefold())
        if sort == "episodes":
            return (show.episode_count, show.title.casefold())
        if sort == "weekly_time":
            return (*first_slot, show.title.casefold())
        return (show.title.casefold(), show.pk)

    shows.sort(key=sort_key)
    return render(request, "show_list.html", {
        "shows": shows,
        "show_types": Show.SHOW_TYPES,
        "show_type_filter": show_type,
        "show_sort": sort,
    })

def show_detail(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(
        Show.objects.prefetch_related(
            "occurrences__episode", "occurrences__programming",
            "occurrences__airing_evidence", "slots"
        ),
        pk=show_id, station=station,
    )
    episodes = sorted(
        list(show.episodes.filter(archived_at__isnull=True).prefetch_related(
            "deliveries", "workflow_milestones", "assets__preparation_record",
            "assets__target_transfers", "occurrences__programming",
            "occurrences__airing_evidence",
        )),
        key=lambda item: (item.intended_air_order is None, item.intended_air_order or 0, item.pk),
    )
    for episode in episodes:
        episode.queue_reason = pending_episode_reason(episode) if episode.status == "pending" else ""
    pending = sorted((item for item in episodes if item.status == "pending"), key=pending_episode_sort_key)
    projection = project_episode_schedule(show, timezone.localdate(), timezone.localdate() + timedelta(days=max(366, len(episodes) * 8)))
    all_future = sorted((item for item in show.occurrences.all() if item.status == 'planned' and item.starts_at >= timezone.now()), key=lambda item: (item.starts_at, item.pk))
    for episode in episodes:
        plays = [item for item in all_future if item.episode_id == episode.pk]
        episode.next_premiere = next((item for item in plays if item.schedule_role == "premiere"), None)
        episode.next_play = plays[0] if plays else None
        episode.unsaved_suggestions = [item for item in projection["suggestions"] if item["episode"] and item["episode"].pk == episode.pk]
    now = timezone.now()
    upcoming = sorted(
        [item for item in show.occurrences.all() if item.starts_at >= now and item.status == "planned"],
        key=lambda item: (item.starts_at, item.pk),
    )[:20]
    past = sorted(
        [item for item in show.occurrences.all() if item.starts_at < now],
        key=lambda item: (item.starts_at, item.pk), reverse=True,
    )[:100]
    from .premiere_planning import premiere_candidates
    next_open = next((item["date"] for item in premiere_candidates(show) if not item["occupied"]), None)
    return render(request, "show_detail.html", {"show": show, "pending": pending, "episodes": episodes,
        "next_open": next_open, "next_eligible": suggested_pending_episode(show, next_open),
        "upcoming_occurrences": upcoming, "past_occurrences": past})


def _recoverable_error(request, status, heading, detail):
    return render(request, "error.html", {"status": status, "heading": heading, "detail": detail}, status=status)


def bad_request(request, exception=None):
    return _recoverable_error(request, 400, "That request could not be used", "Nothing was changed. Return to a safe page and try again.")


def permission_denied(request, exception=None):
    return _recoverable_error(request, 403, "That action is unavailable", "Choose a page in the current working channel.")


def not_found(request, exception=None):
    return _recoverable_error(request, 404, "Page not found", "The item may belong to another working channel or may no longer exist.")


def server_error(request):
    from django.template.loader import render_to_string
    from django.http import HttpResponse
    return HttpResponse(render_to_string("500.html"), status=500)

def episode_queue_reorder(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station)
    if request.method != "POST":
        return HttpResponseBadRequest("Queue changes must be submitted with POST.")
    try:
        raw_ids = request.POST.getlist("episode_ids")
        if len(raw_ids) == 1 and "," in raw_ids[0]:
            raw_ids = raw_ids[0].split(",")
        ordered_ids = [int(value) for value in raw_ids if str(value).strip()]
        positions = request.POST.getlist("queue_positions")
        if positions and len(positions) == len(ordered_ids):
            try:
                ordered_ids = [episode_id for _, episode_id in sorted(zip((int(pos) for pos in positions), ordered_ids), key=lambda pair: (pair[0], pair[1]))]
            except ValueError:
                return HttpResponseBadRequest("Queue positions must be whole numbers.")
    except ValueError:
        return HttpResponseBadRequest("Queue order contains an invalid episode.")
    if len(ordered_ids) != len(set(ordered_ids)):
        return HttpResponseBadRequest("Submit every upcoming episode exactly once.")
    with transaction.atomic():
        episodes = list(Episode.objects.select_for_update().filter(show=show, status="pending", archived_at__isnull=True))
        if not episodes and not ordered_ids:
            messages.success(request, "Upcoming premiere queue is already empty.")
            return redirect("show-detail", show_id=show.pk)
        if not ordered_ids:
            return HttpResponseBadRequest("Submit every upcoming episode exactly once.")
        if {episode.pk for episode in episodes} != set(ordered_ids) or len(episodes) != len(ordered_ids):
            return HttpResponseBadRequest("Queue order must include every upcoming episode exactly once.")
        for position, episode_id in enumerate(ordered_ids, start=1):
            Episode.objects.filter(pk=episode_id).update(intended_air_order=position)
        audit("reorder", "EpisodeQueue", show, f"Upcoming premiere queue reordered: {', '.join(str(i) for i in ordered_ids)}")
    messages.success(request, "Upcoming premiere queue updated.")
    return redirect("show-detail", show_id=show.pk)

def episode_detail(request, pk):
    station = resolve_active_station(request)
    episode = get_object_or_404(
        Episode.objects.select_related("show", "producer").prefetch_related(
            "assets__preparation_record", "assets__target_transfers", "deliveries",
            "occurrences__programming", "occurrences__airing_evidence",
            "workflow_milestones",
        ),
        pk=pk, show__station=station,
    )
    today = timezone.localdate(timezone=ZoneInfo(station.timezone))
    projection = project_episode_schedule(episode.show, today, today + timedelta(days=max(366, episode.show.episodes.count() * 8)))
    episode_future = list(episode.occurrences.filter(status="planned", starts_at__gte=timezone.now()).select_related("station", "weekly_assignment").order_by("starts_at", "pk"))
    from .publication_workspace import occurrence_publication_state, pending_reviews
    episode_reviews = {batch.pk: batch for by_target in pending_reviews(station, episode_future).values()
                       for batch in by_target.values()}
    states = for_assets(station, episode.assets.all())
    for asset in episode.assets.all():
        asset.video_states = states[asset.pk]
    for occurrence in episode_future:
        occurrence.publication_label = occurrence_publication_state(occurrence)
    next_premiere = next((item for item in episode_future if item.schedule_role == "premiere"), None)
    next_play = episode_future[0] if episode_future else None
    cycles = {item.weekly_assignment_id: item.weekly_assignment for item in episode_future if item.weekly_assignment_id}
    return render(request, "episode_detail.html", {"episode": episode,
        "needs_time": not has_upcoming_premiere(episode.show), "episode_future": episode_future, "episode_reviews": episode_reviews.values(),
        "past_plays": episode.occurrences.exclude(pk__in=[item.pk for item in episode_future]).order_by("-starts_at"),
        "cycles": cycles.values(), "next_premiere": next_premiere, "next_play": next_play,
        "schedule_suggestions": [item for item in projection["suggestions"] if item["episode"] and item["episode"].pk == episode.pk]})

def episode_list(request):
    station = resolve_active_station(request)
    episodes = Episode.objects.filter(show__station=station, archived_at__isnull=True, show__archived_at__isnull=True).select_related("show").prefetch_related(
        "deliveries", "workflow_milestones", "assets__preparation_record",
        "assets__target_transfers", "occurrences__programming",
        "occurrences__airing_evidence",
    ).order_by("show__title", F("intended_air_order").asc(nulls_last=True), "pk") if station else Episode.objects.none()
    return render(request, "episode_list.html", {"episodes": episodes})


def media_library(request):
    """Library, local availability and destination evidence stay distinct."""
    station = resolve_active_station(request)
    episodes = Episode.objects.filter(show__station=station, archived_at__isnull=True, show__archived_at__isnull=True).select_related("show").prefetch_related(
        "assets__preparation_batch_items__batch", "assets__ultranexus_bindings__local_inspection", "assets__ultranexus_bindings__target"
    ) if station else Episode.objects.none()
    query = (request.GET.get("q") or "").strip()
    show_id = request.GET.get("show") or ""
    show_type = request.GET.get('show_type') or ''
    readiness = request.GET.get("readiness") or ""
    archived = request.GET.get("archived") == "1"
    episode_scope = Episode.objects.filter(show__station=station)
    episode_scope = (episode_scope.filter(Q(show__archived_at__isnull=False) | Q(archived_at__isnull=False)) if archived
                     else episode_scope.filter(show__archived_at__isnull=True, archived_at__isnull=True))
    episodes = episode_scope.select_related("show").prefetch_related(
        "assets__preparation_batch_items__batch", "assets__ultranexus_bindings__local_inspection", "assets__ultranexus_bindings__target"
    ) if station else Episode.objects.none()
    if query:
        search = Q(title__icontains=query) | Q(show__title__icontains=query) | Q(assets__file_name__icontains=query)
        if query.isdigit():
            search |= Q(episode_number=int(query))
        episodes = episodes.filter(search)
    if show_id.isdigit():
        episodes = episodes.filter(show_id=int(show_id))
    if show_type:
        episodes = episodes.filter(show__show_type=show_type)
    episodes = episodes.distinct().order_by("show__title", F("episode_number").asc(nulls_last=True), "title", "pk")
    next_by_episode, next_by_asset, premiere_by_episode = {}, {}, {}
    for use in Occurrence.objects.filter(station=station, status="planned", starts_at__gte=timezone.now()).order_by("starts_at", "pk"):
        next_use = {"url": f"/occurrences/{use.pk}/", "label": timezone.localtime(use.starts_at, ZoneInfo(station.timezone)).strftime("%a %b %d, %-I:%M %p")}
        if use.episode_id:
            next_by_episode.setdefault(use.episode_id, next_use)
            if use.schedule_role == "premiere":
                premiere_by_episode.setdefault(use.episode_id, next_use)
        if use.asset_id:
            next_by_asset.setdefault(use.asset_id, next_use)
    rows = []
    booked = set(WeeklyEpisodeAssignment.objects.filter(show__station=station, selection_type="premiere")
                 .values_list("episode_id", flat=True))
    def prepare_asset(asset):
        asset.next_planned_use = next_by_asset.get(asset.pk)
        asset.available = bool(asset.local_path and Path(asset.local_path).is_file())
        asset_items = list({item.batch.target_id: item for item in
                            sorted(asset.preparation_batch_items.all(), key=lambda item: item.pk)
                            if not item.batch.removed_from_list and item.batch.target.station_id == station.pk
                            and item.batch.status not in ("draft", "cancelled", "in_progress")}.values())
        for item in asset_items:
            item.effective_state, item.effective_blocker = effective_preparation_status(item)
        asset.latest_item = max(asset_items, key=lambda item: item.pk) if asset_items else None
        asset.ready_targets = [binding.target for binding in asset.ultranexus_bindings.all()
            if binding.target.station_id == station.pk and binding.binding_type == "encoded"
            and schedule_ready_binding(asset, binding.target)]
        for item in asset_items:
            if item.batch.target in asset.ready_targets:
                item.effective_state = "ready"
        asset.attention_items = [item for item in asset_items if item.effective_state in {"failed", "blocked"}]
        asset.readiness = "attention" if asset.attention_items else "ready" if asset.ready_targets else "catalogued"
        return asset, asset_items
    projections = {}
    today = timezone.localdate(timezone=ZoneInfo(station.timezone)) if station else timezone.localdate()
    for episode in episodes:
        assets = list(episode.assets.all())
        items = []
        for asset in assets:
            asset, asset_items = prepare_asset(asset)
            items.extend(asset_items)
        prepared = any(asset.ready_targets for asset in assets)
        available = any(asset.available for asset in assets)
        attention = any(item.effective_state in {"failed", "blocked"} for item in items)
        state = "attention" if attention else "ready" if prepared else "pending" if assets else "missing"
        if readiness in {"ready", "pending", "attention", "missing"} and state != readiness:
            continue
        if readiness == "available" and not available:
            continue
        if episode.show_id not in projections:
            projections[episode.show_id] = project_episode_schedule(episode.show, today, today + timedelta(days=max(366, episode.show.episodes.count() * 8)))
        suggestion = next((item for item in projections[episode.show_id]["suggestions"]
                           if item["episode"].pk == episode.pk and item["slot"].is_premiere), None)
        rows.append({"episode": episode, "booked": episode.pk in booked, "assets": assets, "items": items,
                     "available": available, "prepared": prepared, "readiness": state,
                     "next_premiere": premiere_by_episode.get(episode.pk), "suggested_premiere": suggestion,
                     "next_planned_use": next_by_episode.get(episode.pk)})
    standalone = MediaAsset.objects.filter(station=station, episode__isnull=True).prefetch_related(
        "preparation_batch_items__batch", "ultranexus_bindings__local_inspection", "ultranexus_bindings__target",
    ).order_by("file_name", "pk") if station else MediaAsset.objects.none()
    if query:
        standalone = standalone.filter(Q(file_name__icontains=query) | Q(legacy_label__icontains=query))
    from .reusable_intake import has_file_reference

    standalone_assets = []
    for asset in standalone:
        asset, _items = prepare_asset(asset)
        asset.has_file_reference = has_file_reference(asset)
        if readiness == "ready" and asset.readiness != "ready":
            continue
        if readiness == "attention" and asset.readiness != "attention":
            continue
        if readiness == "pending" and asset.readiness != "catalogued":
            continue
        if readiness == "missing" and asset.has_file_reference:
            continue
        if readiness == "available" and not asset.available:
            continue
        standalone_assets.append(asset)
    library_shows = Show.objects.filter(station=station, archived_at__isnull=not archived).annotate(episode_count=Count("episodes", filter=Q(episodes__archived_at__isnull=not archived))).order_by("title") if station else Show.objects.none()
    if query:
        library_shows = library_shows.filter(Q(title__icontains=query) | Q(code__icontains=query) | Q(episodes__title__icontains=query)).distinct()
    if show_id.isdigit():
        library_shows = library_shows.filter(pk=int(show_id))
    if show_type:
        library_shows = library_shows.filter(show_type=show_type)
    if request.GET.get('sort') == 'episodes':
        library_shows = library_shows.order_by('episode_count', 'title')
    return render(request, "media_library.html", {"rows": rows,
        "standalone_assets": standalone_assets,
        "shows": Show.objects.filter(station=station, archived_at__isnull=True).order_by("title") if station else Show.objects.none(),
        "library_shows": library_shows, "query": query, "show_id": show_id, "readiness": readiness, "archived": archived,
        "library_view_mode": "reusable" if request.GET.get("view") == "reusable" else "episodes"})


def library_view(request):
    """Canonical Library entry point; keeps the legacy media URL compatible."""
    return media_library(request)


@csrf_protect
def media_asset_relink(request, asset_id):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    station = resolve_active_station(request)
    asset = MediaAsset.objects.filter(pk=asset_id).filter(
        Q(station=station) | Q(station__isnull=True, episode__show__station=station)
    ).first()
    if asset is None:
        return JsonResponse({"error": "Asset is outside the active station."}, status=404)
    try:
        action = request.POST.get("action", "review")
        if action == "confirm":
            asset, changed = confirm_relink_review(request.POST.get("review_token"), asset_id=asset.pk)
            review = MediaRelinkReview.objects.get(token=request.POST.get("review_token"), asset_id=asset_id)
            return JsonResponse({**relink_review_result(review), "changed": changed})
        if action == "status":
            review = get_object_or_404(MediaRelinkReview, asset=asset, token=request.POST.get("review_token"))
        elif action == "review":
            review = begin_relink_review(asset.pk, request.POST.get("path", ""))
        else:
            raise ValueError("Unsupported relink action.")
        response = JsonResponse(relink_review_result(review))
        response["Cache-Control"] = "no-store"
        return response
    except (MediaAsset.DoesNotExist, MediaRelinkReview.DoesNotExist, ValidationError, OSError, RuntimeError, ValueError, KeyError) as exc:
        return JsonResponse({"error": str(exc) or "Unable to relink this asset."}, status=400)


def occurrence_create(request):
    station = resolve_active_station(request)
    if not station: return HttpResponseBadRequest("Create a station first")
    initial = {key: request.GET[key] for key in ("show", "episode") if request.GET.get(key, "").isdigit() and (Show.objects.filter(pk=request.GET[key], station=station).exists() if key == "show" else Episode.objects.filter(pk=request.GET[key], show__station=station).exists())}
    asset = MediaAsset.objects.filter(pk=request.GET.get("asset")).filter(
        Q(station=station) | Q(station__isnull=True, episode__show__station=station)
    ).first() if request.GET.get("asset", "").isdigit() else None
    if asset:
        initial.update({"asset": asset.pk, "episode": asset.episode_id,
                        "show": asset.episode.show_id if asset.episode_id else None,
                        "item_type": "episode" if asset.episode_id else "media",
                        "label": asset.file_name,
                        "planned_duration_seconds": asset.runtime_seconds})
    if request.GET.get("date"):
        try:
            selected_day = date.fromisoformat(request.GET["date"])
            start = datetime.strptime(request.GET.get("time", "00:00"), "%H:%M").time()
            initial["starts_at"] = datetime.combine(selected_day, start, ZoneInfo(station.timezone))
        except ValueError:
            return HttpResponseBadRequest("Invalid schedule date")
    form = OccurrenceForm(request.POST or None, station=station, initial=initial, instance=Occurrence(station=station))
    if request.method == "POST" and form.is_valid():
        occurrence = form.save(commit=False); occurrence.station = station
        occurrence.full_clean(); occurrence.save(skip_revision=True)
        audit("create", "Occurrence", occurrence, "Schedule plan created")
        messages.success(request, f"{occurrence.display_label} added to the schedule.")
        if request.GET.get("origin") in {"day", "week", "agenda", "reusable"}:
            day = _station_local_date(occurrence.starts_at, station)
            mode = "day" if request.GET["origin"] == "day" else "agenda" if request.GET["origin"] == "agenda" else "week"
            anchor = f"play-{occurrence.pk}" + (f"-{day:%Y%m%d}" if mode == "week" else "")
            query = urlencode({"mode": mode, "date": day, "view": "schedule"})
            if mode == "agenda":
                query += f"&days={_calendar_days(request)}"
            return redirect(f"{reverse('schedule')}?{query}#{anchor}")
        return redirect("occurrence-workbench", pk=occurrence.pk)
    cancel_url = reverse("schedule")
    if request.GET.get("origin") == "reusable" and asset and not asset.episode_id:
        filters = {k: request.GET[k] for k in ("q", "readiness", "show", "archived") if request.GET.get(k)}
        cancel_url = reverse("library") + "?" + urlencode({"view": "reusable", **filters}) + f"#asset-{asset.pk}"
    elif request.GET.get("date"):
        mode = request.GET.get("origin")
        if mode not in {"day", "agenda", "week", "recurring"}:
            mode = "week"
        view = "schedule" if request.GET.get("view") == "schedule" else "capacity"
        params = {"mode": mode, "date": selected_day, "view": view}
        if mode in ("agenda", "recurring"):
            params["days"] = _calendar_days(request)
        if mode == "day":
            params.update({key: request.GET[key] for key in ("show_type", "capacity") if request.GET.get(key)})
        cancel_url += "?" + urlencode(params)
    return render(request, "occurrence_form.html", {"form": form, "title": "Add to schedule",
                                                     "cancel_url": cancel_url})

def occurrence_edit(request, pk):
    occurrence = get_object_or_404(Occurrence, pk=pk, station=resolve_active_station(request))
    if request.method == "POST":
        expected = request.POST.get("expected_revision")
        form = OccurrenceForm(request.POST, instance=occurrence, station=occurrence.station)
        try: expected_value = int(expected)
        except (TypeError, ValueError): expected_value = None
        if expected_value is None or expected_value < 1 or expected_value != occurrence.revision:
            return HttpResponseBadRequest("This item changed in another tab; reload before saving.")
        if form.is_valid():
            with transaction.atomic():
                # ModelForm validation has already applied cleaned values to
                # its instance. Compare against initial form data, not that
                # mutated instance, so real operator edits become exceptions.
                changed_cycle_fields = bool(set(form.changed_data) & {
                    "starts_at", "episode", "asset", "planned_duration_seconds",
                    "status", "item_type", "show",
                })
                updated = Occurrence.objects.filter(pk=pk, revision=expected_value).update(
                    item_type=form.cleaned_data["item_type"], label=form.cleaned_data["label"],
                    show=form.cleaned_data["show"], episode=form.cleaned_data["episode"],
                    asset=form.cleaned_data["asset"],
                    starts_at=form.cleaned_data["starts_at"], planned_duration_seconds=form.cleaned_data["planned_duration_seconds"],
                    status=form.cleaned_data["status"], reason=form.cleaned_data["reason"], revision=expected_value + 1,
                    is_exception=(occurrence.is_exception or bool(occurrence.recurrence_slot_id and changed_cycle_fields)),
                    exception_of_id=occurrence.exception_of_id,
                    exception_reason=("operator edit" if occurrence.recurrence_slot_id and changed_cycle_fields else occurrence.exception_reason),
                )
                if not updated: return HttpResponseBadRequest("This item changed in another tab; reload before saving.")
            occurrence.refresh_from_db()
            audit("update", "Occurrence", occurrence, "Schedule plan revised")
            messages.success(request, "Occurrence updated."); return redirect("occurrence-workbench", pk=occurrence.pk)
    else:
        form = OccurrenceForm(instance=occurrence, station=occurrence.station, initial={"expected_revision": occurrence.revision})
    return render(request, "occurrence_form.html", {"form": form, "title": "Edit schedule item", "occurrence": occurrence})

def _crud(request, model, form_class, title, pk=None, initial=None, extra_context=None):
    station = resolve_active_station(request)
    if pk and model is Device:
        obj = get_object_or_404(model, pk=pk, station=station)
    elif pk and model is MediaAsset:
        obj = get_object_or_404(model.objects.filter(
            Q(station=station) | Q(station__isnull=True, episode__show__station=station)
        ), pk=pk)
    else:
        obj = get_object_or_404(model, pk=pk) if pk else None
    scoped = {ShowForm, AssetForm, DeliveryForm, DeviceForm}
    kwargs = {"instance": obj}
    if form_class in scoped:
        kwargs["station"] = station
    form = form_class(request.POST or None, initial=initial, **kwargs)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        if isinstance(obj, Show):
            obj.station = station
        if isinstance(obj, Device):
            obj.station = station
        if isinstance(obj, MediaAsset):
            obj.station = station
        obj.full_clean()
        obj.save()
        if hasattr(form, "save_m2m"):
            form.save_m2m()
        audit("update" if pk else "create", model.__name__, obj, title)
        messages.success(request, f"{title} saved.")
        if isinstance(obj, Device) and (origin := device_origin(request, station)):
            return redirect(f"/settings/devices/{obj.pk}/{origin['draft_query']}")
        if isinstance(obj, Show): return redirect("show-detail", show_id=obj.pk)
        if isinstance(obj, MediaAsset):
            if extra_context and extra_context.get("work_url"):
                return redirect(extra_context["work_url"])
            return redirect("episode-detail", pk=obj.episode_id) if obj.episode_id else redirect("media-library")
        if isinstance(obj, Delivery) and obj.episodes.count() == 1: return redirect("episode-detail", pk=obj.episodes.first().pk)
        next_url = request.GET.get("next", "")
        if next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect("dashboard")
    intros = {
        "Create show": "Add the show once, then manage its episodes and weekly air times from the show page.",
        "Edit show": "Delivery method is a preference only; each actual delivery keeps its own provenance.",
        "Add media file": "Add a source or encoded rendition to the library. ChannelDex records the path as private metadata and does not inspect, copy, prepare, or transfer the file.",
        "Edit media file": "Update catalog metadata. File inspection, preparation, and transfer remain separate explicit actions.",
        "Record received media": "Record how media was made available and link one or more episodes. ChannelDex does not fetch it.",
    }
    next_url = request.GET.get("next", "")
    cancel_url = next_url if next_url.startswith("/") and not next_url.startswith("//") else None
    context = {"form": form, "title": title, "intro": intros.get(title),
               "submit_label": "Save changes" if pk else "Add", "cancel_url": cancel_url}
    if model is Device and (origin := device_origin(request, station)):
        context["cancel_url"] = origin["draft_url"]
    context.update(extra_context or {})
    return render(request, "simple_form.html", context)
def setup_station(request):
    existing = resolve_active_station(request)
    if request.method == "POST" and request.POST.get("name") != "PUB-TV":
        form = StationForm(request.POST, instance=existing)
        form.add_error("name", "Station setup remains the PUB-TV boundary. Add another channel from Settings.")
        return render(request, "simple_form.html", {"form": form, "title": "Station setup", "intro": "Edit the PUB-TV station settings."})
    return _crud(request, Station, StationForm, "Station setup", pk=existing.pk if existing else None)
def setup_device(request): return _crud(request, Device, DeviceForm, "Device setup")
def show_create(request):
    return _crud(
        request, Show, ShowForm, "Create show",
        extra_context={"producer_url": "/producers/new/?popup=1"},
    )
def show_edit(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station)
    return _crud(request, Show, ShowForm, "Edit show", pk=show.pk)

@xframe_options_sameorigin
def producer_create(request):
    station = resolve_active_station(request)
    if not station:
        return HttpResponseBadRequest("Create a station first")
    show = Show.objects.filter(pk=request.GET.get("show"), station=station).first()
    episode = Episode.objects.filter(pk=request.GET.get("episode"), show__station=station).first()
    popup = request.GET.get("popup") == "1"
    form = ProducerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        producer = form.save(commit=False)
        producer.station = station
        producer.full_clean()
        producer.save()
        audit("create", "Producer", producer, "Producer added")
        if popup:
            return render(request, "producer_popup_complete.html", {"producer": producer})
        messages.success(request, f"Producer {producer} added and selected.")
        next_url = request.GET.get("next", "")
        if next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url + ("&" if "?" in next_url else "?") + f"producer={producer.pk}")
        if episode:
            return redirect(f"/episodes/{episode.pk}/edit/?producer={producer.pk}")
        suffix = f"?producer={producer.pk}"
        if show:
            suffix += f"&show={show.pk}"
        return redirect(f"/episodes/new/{suffix}")
    return render(request, "producer_popup_form.html" if popup else "simple_form.html", {
        "form": form,
        "title": "Add producer",
        "intro": "Add the producer by name. Contact and membership details remain private local metadata.",
    })


def producer_edit(request, pk):
    """Edit private producer metadata within the active station."""
    station = resolve_active_station(request)
    producer = get_object_or_404(Producer, pk=pk, station=station)
    form = ProducerForm(request.POST or None, instance=producer)
    if request.method == "POST" and form.is_valid():
        producer = form.save()
        audit("update", "Producer", producer, "Producer details updated")
        messages.success(request, "Producer details updated.")
        next_url = request.GET.get("next", "")
        return redirect(next_url if next_url.startswith("/") and not next_url.startswith("//") and "\\" not in next_url else "library")
    return render(request, "simple_form.html", {"form": form, "title": "Edit producer", "intro": "Producer contact details remain private station metadata."})


def _archive_blockers(kind, obj, station):
    now = timezone.now()
    today = timezone.localdate()
    episodes = obj.episodes.all() if kind == "show" else [obj]
    episode_ids = [item.pk for item in episodes]
    occurrence_scope = Occurrence.objects.filter(
        station=station, status__in=("planned", "rescheduled"), starts_at__gte=now,
    )
    future_uses = occurrence_scope.filter(show=obj).count() if kind == "show" else occurrence_scope.filter(episode=obj).count()
    if kind == "show":
        future_uses += obj.slots.filter(Q(active_until__isnull=True) | Q(active_until__gte=today)).count()
        future_uses += obj.weekly_assignments.exclude(selection_type="none").filter(
            Q(premiere_date__isnull=True) | Q(premiere_date__gte=today)
        ).count()
    else:
        future_uses += obj.weeklyepisodeassignment_set.filter(
            Q(premiere_date__isnull=True) | Q(premiere_date__gte=today)
        ).count()
    active_preparation = PreparationJob.objects.filter(
        Q(batch__items__asset__episode_id__in=episode_ids) |
        (Q(batch__show=obj) if kind == "show" else Q(batch__items__asset__episode=obj)),
        status__in=("queued", "running"),
    ).exists()
    active_publication = PublicationJob.objects.filter(
        Q(publication_batch__preparation_item__asset__episode_id__in=episode_ids) |
        Q(publication_batch__occurrence_selections__occurrence__episode_id__in=episode_ids) |
        Q(publication_batch__cycle_selections__assignment__episode_id__in=episode_ids),
        status__in=("queued", "running"),
    ).exists()
    return future_uses, active_preparation or active_publication


@require_POST
@csrf_protect
def archive_show(request, pk):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=pk, station=station)
    future_uses, active_jobs = _archive_blockers("show", show, station)
    if future_uses or active_jobs:
        return HttpResponseBadRequest(
            f'Resolve future schedule uses, end active weekly times, and finish active jobs before archiving this show. '
            f'<a href="/shows/{show.pk}/slots/?legacy=1">Manage weekly times</a> · '
            f'<a href="/shows/{show.pk}/">Review show schedule</a>'
        )
    show.archived_at = timezone.now()
    show.save(update_fields=["archived_at"])
    audit("archive", "Show", show, "Show archived")
    messages.success(request, "Show archived. Existing history remains recoverable.")
    return redirect("show-list")


@require_POST
@csrf_protect
def restore_show(request, pk):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=pk, station=station)
    show.archived_at = None
    show.save(update_fields=["archived_at"])
    audit("restore", "Show", show, "Show restored; no schedule was replanned")
    messages.success(request, "Show restored. Existing plans were left unchanged.")
    return redirect("show-list")


@require_POST
@csrf_protect
def archive_episode(request, pk):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=pk, show__station=station)
    future_uses, active_jobs = _archive_blockers("episode", episode, station)
    if future_uses or active_jobs:
        return HttpResponseBadRequest("Resolve future schedule uses and active jobs before archiving this episode.")
    episode.archived_at = timezone.now()
    episode.save(update_fields=["archived_at"])
    audit("archive", "Episode", episode, "Episode archived")
    messages.success(request, "Episode archived. Existing history remains recoverable.")
    return redirect("show-detail", show_id=episode.show_id)


@require_POST
@csrf_protect
def restore_episode(request, pk):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=pk, show__station=station)
    episode.archived_at = None
    episode.save(update_fields=["archived_at"])
    audit("restore", "Episode", episode, "Episode restored; no schedule was replanned")
    messages.success(request, "Episode restored. Existing plans were left unchanged.")
    return redirect("episode-detail", pk=episode.pk)

def _episode_create(request, reference=None):
    station = resolve_active_station(request)
    show = reference.show if reference else (
        get_object_or_404(Show, pk=request.GET.get("show"), station=station)
        if request.GET.get("show") and station else None
    )
    producer = Producer.objects.filter(pk=request.GET.get("producer"), station=station).first() if station else None
    initial = {
        "show": reference.show_id,
        "title": reference.title,
        "producer": reference.producer_id,
        "intended_air_order": reference.intended_air_order,
        "intended_premiere_date": reference.intended_premiere_date,
        "runtime_seconds": reference.runtime_seconds,
    } if reference else {}
    if show and not reference:
        initial["show"] = show.pk
    if producer:
        initial["producer"] = producer.pk
    if show and not reference:
        current_max = show.episodes.aggregate(value=Max("intended_air_order"))["value"] or 0
        initial["intended_air_order"] = current_max + 1
    form = EpisodeForm(request.POST or None, station=station, initial=initial)
    if request.method == "POST" and form.is_valid():
        episode = form.save()
        summary = f"Episode duplicated from {reference.pk}" if reference else "Episode created"
        audit("create", "Episode", episode, summary)
        messages.success(request, "Duplicate episode saved as a separate record." if reference else "Episode saved. Record its current workflow stage when ready.")
        return redirect("episode-detail", pk=episode.pk)
    producer_url = f"/producers/new/?popup=1&show={show.pk}" if show else "/producers/new/?popup=1"
    return render(request, "simple_form.html", {
        "form": form, "title": "Duplicate episode" if reference else "Add episode", "producer_url": producer_url,
        "queue_preview": _pending_queue(show) if show else None,
        "queue_show": show,
        "intro": (
            f"Review the copied fields from {reference.title}, then save a separate episode record. Deliveries, assets, workflow facts, schedules, and airing evidence are not copied."
            if reference else
            "Create the episode record first; delivery, media, workflow, and scheduling actions remain separate and auditable."
        ),
    })


def episode_create(request):
    return _episode_create(request)


def episode_duplicate(request, pk):
    station = resolve_active_station(request)
    reference = get_object_or_404(
        Episode.objects.select_related("show", "producer"),
        pk=pk,
        show__station=station,
    )
    return _episode_create(request, reference=reference)

def episode_edit(request, pk):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=pk, show__station=station)
    selected_producer = Producer.objects.filter(pk=request.GET.get("producer"), station=station).first()
    form = EpisodeForm(
        request.POST or None,
        instance=episode,
        station=station,
        initial={"producer": selected_producer.pk} if selected_producer else None,
    )
    if request.method == "POST" and form.is_valid():
        episode = form.save()
        audit("update", "Episode", episode, "Episode updated")
        messages.success(request, "Episode updated.")
        return redirect("episode-detail", pk=episode.pk)
    return render(request, "simple_form.html", {
        "form": form, "title": "Edit episode",
        "producer_url": f"/producers/new/?popup=1&episode={episode.pk}",
        "intro": "Queue classification and airing evidence are managed separately from the episode's workflow milestones.",
    })

def episode_milestone_create(request, pk):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=pk, show__station=station)
    if request.method != "GET":
        messages.info(request, "Workflow milestones are now derived from delivery, asset, transfer, programming, and upload facts.")
    return redirect("episode-detail", pk=episode.pk)
    # Kept below as a compatibility reference for migrated installations.
    form = EpisodeMilestoneForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        milestone = form.save(commit=False)
        milestone.episode = episode
        try:
            milestone.full_clean()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            milestone.save()
            audit("create", "EpisodeWorkflowMilestone", milestone, f"{milestone.get_stage_display()} recorded", milestone.actor)
            messages.success(request, f"{milestone.get_stage_display()} milestone recorded.")
            return redirect("episode-detail", pk=episode.pk)
    return render(request, "simple_form.html", {
        "form": form, "title": "Record episode workflow milestone", "episode": episode,
        "intro": "Milestones are progressive manual facts. They do not change queue classification and do not prove airing.",
        "stage_help": EpisodeMilestoneForm.STAGE_HELP,
    })
def asset_create(request):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=request.GET.get("episode"), show__station=station) if request.GET.get("episode") and station else None
    return _crud(request, MediaAsset, AssetForm, "Add media file", initial={"episode": episode.pk} if episode else None,
                 extra_context={"cancel_url": request.GET.get("next") or (f"/episodes/{episode.pk}/" if episode else "/media/library/")})
def asset_edit(request, pk):
    station = resolve_active_station(request)
    asset = get_object_or_404(MediaAsset.objects.filter(
        Q(station=station) | Q(station__isnull=True, episode__show__station=station)
    ), pk=pk)
    context = {"cancel_url": f"/episodes/{asset.episode_id}/" if asset.episode_id else "/media/library/"}
    if request.GET.get("return") == "work":
        try:
            selected = date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            selected = timezone.localdate()
        context["work_url"] = context["cancel_url"] = f"/work/?date={selected.isoformat()}"
    return _crud(request, MediaAsset, AssetForm, "Edit media file", pk=asset.pk, extra_context=context)
def delivery_create(request):
    station = resolve_active_station(request)
    episode = get_object_or_404(Episode, pk=request.GET.get("episode"), show__station=station) if request.GET.get("episode") and station else None
    return _crud(request, Delivery, DeliveryForm, "Record received media", initial={"episode": episode.pk} if episode else None)
def slot_create(request):
    station = resolve_active_station(request)
    if not station:
        return HttpResponseBadRequest("Create a station first")
    show = Show.objects.filter(pk=request.GET.get("show"), station=station).first()
    episode_key = request.GET.get("episode", "")
    episode = (show.episodes.filter(pk=episode_key, archived_at=None, status="pending").first()
               if show and episode_key.isascii() and episode_key.isdigit() and len(episode_key) <= 18 else None)
    initial = {"show": show.pk, "is_premiere": not has_upcoming_premiere(show)} if show else None
    if initial and initial["is_premiere"] and show.slots.filter(is_premiere=True).exists():
        initial["active_from"] = timezone.localdate(timezone=ZoneInfo(station.timezone))
    form = SlotForm(request.POST or None, station=station, show=show, initial=initial)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False); obj.station = station
        if obj.show.slot_duration_seconds:
            obj.duration_seconds = obj.show.slot_duration_seconds
        else:
            obj.show.slot_duration_seconds = obj.duration_seconds
            obj.show.save(update_fields=["slot_duration_seconds"])
        obj.full_clean(); obj.save()
        audit("create", "RecurrenceSlot", obj, "Create recurrence slot")
        messages.success(request, "Weekly time slot added.")
        if episode and episode.show_id == obj.show_id:
            return redirect("episode-detail", pk=episode.pk)
        return redirect("show-slot-manager", show_id=obj.show_id)
    return render(request, "simple_form.html", {"form": form, "title": "Add weekly time slot",
        "cancel_url": reverse("episode-detail", args=[episode.pk]) if episode else reverse("schedule"),
        "advanced_fields": True, "hide_duration": bool(show and show.slot_duration_seconds), "intro": "Add one weekly air time. Mark exactly one active time as the new-episode premiere slot; the other times are replays."})

def slot_edit(request, pk):
    station = resolve_active_station(request)
    slot = get_object_or_404(RecurrenceSlot, pk=pk, station=station)
    original_active_from = slot.active_from
    form = SlotForm(request.POST or None, instance=slot, station=station, show=slot.show)
    if request.method == "POST" and request.POST.get("confirm_review"):
        try:
            payload = load_recurring_review(request.POST.get("review_token", ""))
            if not form.is_valid():
                raise ValueError("The submitted weekly time is invalid; preview it again.")
            if (payload.get("changes") or {}).get("mode") == "end":
                submitted = {
                    "mode": "end",
                    "active_until": form.cleaned_data["active_until"].isoformat() if form.cleaned_data.get("active_until") else None,
                }
            else:
                submitted = {
                    "effective_date": (form.cleaned_data.get("active_from") or timezone.localdate()).isoformat(),
                    "weekday": form.cleaned_data["weekday"],
                    "start_time": form.cleaned_data["start_time"].isoformat(),
                    "duration_seconds": form.cleaned_data["duration_seconds"],
                    "is_premiere": form.cleaned_data["is_premiere"],
                    "active_until": form.cleaned_data["active_until"].isoformat() if form.cleaned_data.get("active_until") else None,
                }
            if submitted != payload.get("changes"):
                raise ValueError("Submitted weekly time does not match the reviewed change.")
            republication_required = payload_requires_republication(payload)
            commit_recurring_review(slot, token_payload=payload)
            messages.success(request, "Weekly time change committed; past plays and exceptions were preserved.")
            if republication_required:
                messages.warning(request, "Previously uploaded plays changed. Review and publish a revised schedule before relying on playout.")
            return redirect("show-slot-manager", show_id=slot.show_id)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, str(exc))
            return render(request, "simple_form.html", {"form": form, "title": "Edit weekly time slot", "advanced_fields": True})
    if request.method == "POST" and form.is_valid():
        if slot.occurrences.exists() and form.changed_data:
            if set(form.changed_data) == {"active_until"} and form.cleaned_data.get("active_until"):
                end_date = form.cleaned_data["active_until"]
                if original_active_from and end_date < original_active_from:
                    form.add_error("active_until", "The end date cannot be before this weekly time begins.")
                    return render(request, "simple_form.html", {"form": form, "title": "Edit weekly time slot", "advanced_fields": True})
                future = list(slot.occurrences.filter(starts_at__date__gt=end_date).order_by("starts_at", "pk"))
                changes = {"mode": "end", "active_until": end_date.isoformat()}
                review = recurring_change_review(slot, future, changes)
                changed_ids = [row["occurrence_id"] for row in review["rows"] if row["occurrence_id"] and row["changes_plan"]]
                token = sign_recurring_review(slot, future, changes, changed_ids)
                return render(request, "simple_form.html", {
                    "form": form, "title": "Review end of weekly time", "advanced_fields": True,
                    "recurring_review_token": token, "recurring_preview": review["rows"],
                    "review_blockers": review["blockers"],
                    "review_requires_republication": review["requires_republication"],
                    "review_required": True,
                })
            boundary = form.cleaned_data.get("active_from") or timezone.localdate()
            if original_active_from and boundary <= original_active_from:
                form.add_error("active_from", "The replacement must start after the preserved slot version begins.")
                return render(request, "simple_form.html", {"form": form, "title": "Edit weekly time slot", "advanced_fields": True, "hide_duration": bool(slot.show.slot_duration_seconds), "intro": "Effective dates preserve historical definitions. Leave them blank for an ongoing time slot."})
            if form.cleaned_data.get("active_until") and form.cleaned_data["active_until"] < boundary:
                form.add_error("active_until", "The replacement end date cannot be before its effective start.")
                return render(request, "simple_form.html", {"form": form, "title": "Edit weekly time slot", "advanced_fields": True, "hide_duration": bool(slot.show.slot_duration_seconds), "intro": "Effective dates preserve historical definitions. Leave them blank for an ongoing time slot."})
            future = list(slot.occurrences.filter(starts_at__date__gte=boundary).order_by("starts_at", "pk"))
            changes = {
                "effective_date": boundary.isoformat(), "weekday": form.cleaned_data["weekday"],
                "start_time": form.cleaned_data["start_time"].isoformat(),
                "duration_seconds": form.cleaned_data["duration_seconds"],
                "is_premiere": form.cleaned_data["is_premiere"],
                "active_until": form.cleaned_data["active_until"].isoformat() if form.cleaned_data.get("active_until") else None,
            }
            review = recurring_change_review(slot, future, changes)
            changed_ids = [row["occurrence_id"] for row in review["rows"] if row["occurrence_id"] and row["changes_plan"]]
            token = sign_recurring_review(slot, future, changes, changed_ids)
            return render(request, "simple_form.html", {
                "form": form, "title": "Review weekly time change", "advanced_fields": True,
                "recurring_review_token": token, "recurring_preview": review["rows"],
                "review_blockers": review["blockers"],
                "review_requires_republication": review["requires_republication"],
                "review_required": True,
            })
        slot = form.save()
        audit("update", "RecurrenceSlot", slot, "Unused weekly time slot updated")
        messages.success(request, "Weekly time slot updated.")
        return redirect("show-slot-manager", show_id=slot.show_id)
    return render(request, "simple_form.html", {"form": form, "title": "Edit weekly time slot", "advanced_fields": True, "hide_duration": bool(slot.show.slot_duration_seconds), "intro": "Effective dates preserve historical definitions. Leave them blank for an ongoing time slot."})

def show_slot_duration_edit(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station)
    form = ShowSlotDurationForm(request.POST or None, instance=show)
    form.fields["effective_date"] = django_forms.DateField(
        label="Effective date", initial=timezone.localdate(),
        widget=django_forms.DateInput(attrs={"type": "date"}),
        help_text="Only planned plays on or after this date are updated.",
    )
    if request.method == "POST" and request.POST.get("confirm_review"):
        try:
            payload = load_duration_review(request.POST.get("review_token", ""))
            if not form.is_valid():
                raise ValueError("The submitted duration is invalid; preview it again.")
            if (
                int(payload.get("duration_seconds") or 0) != form.cleaned_data["slot_duration_seconds"]
                or payload.get("effective_date") != form.cleaned_data["effective_date"].isoformat()
            ):
                raise ValueError("Submitted duration does not match the reviewed change.")
            republication_required = payload_requires_republication(payload)
            commit_duration_review(show, token_payload=payload)
            messages.success(request, "Future eligible plays updated; past plays and exceptions were preserved.")
            if republication_required:
                messages.warning(request, "Previously uploaded plays changed. Review and publish a revised schedule before relying on playout.")
            return redirect("show-slot-manager", show_id=show.pk)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, str(exc))
            return render(request, "simple_form.html", {"form": form, "title": "Review show time slot length"})
    if request.method == "POST" and form.is_valid():
        effective = form.cleaned_data["effective_date"]
        future = list(Occurrence.objects.filter(show=show, starts_at__date__gte=effective).order_by("starts_at", "pk"))
        review = duration_change_review(show, future, form.cleaned_data["slot_duration_seconds"])
        changed_ids = [row["occurrence_id"] for row in review["rows"] if row["occurrence_id"] and row["changes_plan"]]
        token = sign_duration_review(show, future, form.cleaned_data["slot_duration_seconds"], effective, changed_ids)
        return render(request, "simple_form.html", {
            "form": form, "title": "Review show time slot length",
            "recurring_preview": review["rows"], "recurring_review_token": token,
            "review_blockers": review["blockers"],
            "review_requires_republication": review["requires_republication"],
            "review_required": True,
        })
    return render(request, "simple_form.html", {
        "form": form, "title": "Set show time slot length",
        "intro": "Set this once for the show. It applies to every future premiere and replay; existing planned occurrences keep their recorded length.",
    })

def show_slot_manager(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station)
    if request.GET.get("legacy") != "1":
        return redirect(f"/shows/{show.pk}/#weekly-times")
    today = timezone.localdate()
    slots = list(show.slots.order_by("weekday", "start_time", "pk"))
    active = [slot for slot in slots if (not slot.active_from or slot.active_from <= today) and (not slot.active_until or slot.active_until >= today)]
    premiere_count = sum(slot.is_premiere for slot in active)
    warning = None
    if active and premiere_count != 1:
        warning = f"This show currently has {premiere_count} active premiere slots; it needs exactly one."
    return render(request, "slot_manager.html", {"show": show, "slots": slots, "today": today, "warning": warning})
def assignment_create(request):
    station = resolve_active_station(request)
    initial = {}
    selected_show = None
    form_data = request.POST or None
    if request.method == "POST" and request.POST.get("week_start") and not request.POST.get("premiere_date"):
        form_data = request.POST.copy()
        try:
            legacy_week = date.fromisoformat(request.POST["week_start"])
            legacy_show = Show.objects.get(pk=request.POST.get("show"), station=station)
            premiere_slot = legacy_show.slots.filter(is_premiere=True).order_by("pk").first()
            form_data["premiere_date"] = (legacy_week + timedelta(days=premiere_slot.weekday if premiere_slot else 0)).isoformat()
        except (ValueError, Show.DoesNotExist):
            pass
    if station and request.GET.get("show"):
        selected_show = Show.objects.filter(pk=request.GET["show"], station=station).first()
        if selected_show:
            initial["show"] = selected_show.pk
            initial["premiere_date"] = next_premiere_date(selected_show)
            suggestion = suggested_pending_episode(selected_show, initial["premiere_date"])
            if suggestion:
                initial["episode"] = suggestion.pk
    if station and request.GET.get("episode"):
        episode = Episode.objects.filter(pk=request.GET["episode"], show__station=station).first()
        if episode:
            selected_show = episode.show
            initial.update({
                "episode": episode.pk,
                "show": episode.show_id,
                "premiere_date": next_premiere_date(episode.show),
            })
    existing = None
    if request.method == "POST" and station:
        try:
            posted_show_id = int(request.POST.get("show", ""))
            posted_premiere = date.fromisoformat(form_data.get("premiere_date", ""))
        except (TypeError, ValueError):
            pass
        else:
            selected_show = Show.objects.filter(pk=posted_show_id, station=station).first()
            posted_week = posted_premiere - timedelta(days=posted_premiere.weekday())
            # The database identity is show + Monday week. Resolve that exact
            # row even when a legacy or corrected record has a different or
            # missing premiere_date, avoiding a duplicate-key server error.
            existing = WeeklyEpisodeAssignment.objects.filter(
                show_id=posted_show_id,
                show__station=station,
                week_start=posted_week,
            ).first()
    existing_episode_id = existing.episode_id if existing else None
    if existing and request.method == 'POST' and 'premiere_date' in request.POST:
        return cycle_edit(request, pk=existing.pk)
    form = AssignmentForm(
        form_data,
        instance=existing,
        station=station,
        initial=initial,
    )
    if request.method == "POST" and form.is_valid():
        form.instance.is_automatic_carry_forward = False
        if existing:
            blocked = Occurrence.objects.filter(weekly_assignment=existing).filter(Q(uploaded_revisions__isnull=False) | Q(airing_evidence__isnull=False)).exists()
            if blocked:
                form.add_error(None, "This premiere cycle cannot be changed because an upload or airing record already relies on it.")
                return render(request, "assignment_form.html", {"form": form, "title": "Plan the next premiere cycle", "selected_show": selected_show, "queue": _pending_queue(selected_show), "prior_cycle": existing}, status=400)
            episode_changed = existing_episode_id != getattr(form.cleaned_data["episode"], "pk", None)
            programming_recorded = OccurrenceProgramming.objects.filter(
                occurrence__weekly_assignment=existing
            ).exists()
            preparation_recorded = Preparation.objects.filter(
                occurrence__weekly_assignment=existing
            ).filter(
                Q(source_available__in=("yes", "na"))
                | Q(source_available_at__isnull=False)
                | ~Q(ame_preset="")
                | ~Q(legacy_ftp_output_device="")
                | ~Q(library_registration="")
                | ~Q(slot_assignment="")
                | ~Q(legacy_uploaded_schedule_revision="")
            ).exists()
            workflow_recorded = programming_recorded or preparation_recorded
            if episode_changed and workflow_recorded:
                form.add_error(
                    None,
                    "The episode cannot be changed after preparation or programming facts are recorded.",
                )
                return render(
                    request,
                    "assignment_form.html",
                    {"form": form, "title": "Plan the next premiere cycle", "selected_show": selected_show, "queue": _pending_queue(selected_show), "prior_cycle": existing},
                    status=400,
                )
            with transaction.atomic():
                assignment = form.save()
                planned = list(
                    Occurrence.objects.select_for_update().filter(
                        weekly_assignment=assignment,
                        status="planned",
                    )
                )
                for occurrence in planned:
                    # A moved/cancelled recurring play is an operator-owned
                    # exception.  Cycle edits update only the canonical rows;
                    # never overwrite the exception's episode or time.
                    if occurrence.is_exception:
                        continue
                    if assignment.selection_type == "none":
                        occurrence.status = "cancelled"
                        occurrence.reason = "Weekly selection changed to no program."
                    else:
                        occurrence.show = assignment.show
                        occurrence.episode = assignment.episode
                        occurrence.item_type = "episode"
                        occurrence.label = assignment.show.title
                        if episode_changed:
                            # An asset belongs to the prior episode; never silently
                            # carry it across a premiere-cycle correction.
                            occurrence.asset = None
                        occurrence.schedule_role = (
                            "rerun" if assignment.selection_type == "rerun"
                            else ("premiere" if occurrence.recurrence_slot and occurrence.recurrence_slot.is_premiere else "replay")
                        )
                    occurrence.full_clean()
                    occurrence.save()
                materialize_assignment(assignment)
                audit("update", "WeeklyEpisodeAssignment", assignment, "Premiere cycle corrected")
        else:
            assignment = form.save()
            materialize_assignment(assignment)
            audit("create", "WeeklyEpisodeAssignment", assignment, "Premiere cycle planned")
        messages.success(request, "Premiere cycle planned. The premiere and following replays now use the selected episode.")
        return redirect(f"/week/?date={assignment.premiere_date.isoformat()}")
    queue = _pending_queue(selected_show) if selected_show else []
    prior_cycle = selected_show.weekly_assignments.exclude(premiere_date=None).order_by("-premiere_date").first() if selected_show else None
    return render(request, "assignment_form.html", {
        "form": form,
        "title": "Plan the next premiere cycle",
        "selected_show": selected_show,
        "queue": queue,
        "prior_cycle": prior_cycle,
        "premiere_setup_missing": bool(selected_show and not next_premiere_date(selected_show)),
    })


def cycle_edit(request, pk):
    """Review and commit a premiere-cycle correction with a signed snapshot."""
    station = resolve_active_station(request)
    assignment = get_object_or_404(
        WeeklyEpisodeAssignment.objects.select_related("show", "episode"),
        pk=pk, show__station=station,
    )
    form = AssignmentForm(request.POST or None, instance=assignment, station=station)
    future = list(Occurrence.objects.filter(
        weekly_assignment=assignment, starts_at__gte=timezone.now(),
    ).order_by("starts_at", "pk"))
    if request.method == "POST" and request.POST.get("confirm_review"):
        try:
            payload = load_cycle_review(request.POST.get("review_token", ""))
            if not form.is_valid():
                raise ValueError("Review form is invalid; reload and try again.")
            submitted_episode = form.cleaned_data.get("episode")
            submitted_selection = "none" if not submitted_episode else (
                "premiere" if submitted_episode.status == "pending" else "rerun"
            )
            submitted = {
                "show": form.cleaned_data["show"].pk,
                "premiere_date": form.cleaned_data["premiere_date"].isoformat(),
                "episode": submitted_episode.pk if submitted_episode else None,
                "selection_type": submitted_selection,
            }
            if submitted != payload.get("proposal"):
                raise ValueError("Submitted cycle values do not match the reviewed change.")
            republication_required = payload_requires_republication(payload)
            commit_cycle_review(assignment, token_payload=payload)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Premiere cycle changes committed; exceptions and prior evidence were preserved.")
            if republication_required:
                messages.warning(request, "Previously uploaded plays changed. Review and publish a revised schedule before relying on playout.")
            return redirect("show-detail", show_id=assignment.show_id)
    if request.method == "POST" and not request.POST.get("confirm_review") and form.is_valid():
        proposed_episode = form.cleaned_data.get("episode")
        if assignment.show.archived_at or (proposed_episode and proposed_episode.archived_at):
            form.add_error("episode", "Archived shows and episodes cannot be scheduled.")
            return render(request, "assignment_form.html", {
                "form": form, "title": "Edit premiere cycle", "selected_show": assignment.show,
                "prior_cycle": assignment, "queue": _pending_queue(assignment.show),
                "cycle_preview": future,
            }, status=400)
        proposal = {
            "show": form.cleaned_data["show"].pk,
            "premiere_date": form.cleaned_data["premiere_date"].isoformat(),
            "episode": proposed_episode.pk if proposed_episode else None,
            "selection_type": "none" if not proposed_episode else (
                "premiere" if proposed_episode.status == "pending" else "rerun"
            ),
        }
        try:
            review = cycle_change_preview(assignment, future, proposal)
        except (ValueError, ValidationError) as exc:
            form.add_error(None, str(exc))
            return render(request, "assignment_form.html", {
                "form": form, "title": "Edit premiere cycle", "selected_show": assignment.show,
                "prior_cycle": assignment, "queue": _pending_queue(assignment.show),
                "cycle_preview": future,
            }, status=400)
        changed_ids = [row["occurrence_id"] for row in review["rows"] if row["occurrence_id"] and row["changes_plan"]]
        token = sign_cycle_review(assignment, future, proposal, changed_ids)
        return render(request, "assignment_form.html", {
            "form": form, "title": "Review premiere cycle changes", "selected_show": assignment.show,
            "prior_cycle": assignment, "cycle_review_token": token, "cycle_preview": review["rows"],
            "review_blockers": review["blockers"],
            "review_requires_republication": review["requires_republication"],
            "review_required": True,
        })
    return render(request, "assignment_form.html", {
        "form": form, "title": "Edit premiere cycle", "selected_show": assignment.show,
        "prior_cycle": assignment, "queue": _pending_queue(assignment.show),
        "cycle_preview": future,
    })
def day_view(request):
    station = resolve_active_station(request)
    try:
        selected = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    if station:
        _apply_carry_forward(request, station, selected - timedelta(days=selected.weekday()))
    tz = ZoneInfo(station.timezone) if station else ZoneInfo("America/Detroit")
    start = timezone.make_aware(datetime.combine(selected, datetime.min.time()), tz)
    end = timezone.make_aware(datetime.combine(selected + timedelta(days=1), datetime.min.time()), tz)
    qs = Occurrence.objects.filter(
        station=station, status="planned",
        starts_at__lt=end,
    ).select_related("show", "episode", "weekly_assignment", "recurrence_slot", "preparation") if station else Occurrence.objects.none()
    qs = [item for item in qs if item.ends_at > start]
    # Do elapsed-time arithmetic in UTC: subtracting two zone-aware values
    # with the same tzinfo otherwise measures wall-clock time across DST.
    utc = ZoneInfo("UTC")
    local_intervals = sorted((max(item.starts_at, start).astimezone(utc), min(item.ends_at, end).astimezone(utc)) for item in qs)
    covered = 0
    cursor = start.astimezone(utc)
    for interval_start, interval_end in local_intervals:
        if interval_end <= cursor:
            continue
        covered += (interval_end - max(interval_start, cursor)).total_seconds()
        cursor = max(cursor, interval_end)
    show_type = request.GET.get("show_type", "")
    if show_type:
        qs = [item for item in qs if item.show and item.show.show_type == show_type]
    occurrences = list(qs)
    set_play_status(station, occurrences)
    for item in occurrences: item.readiness = preparation_readiness(item)
    total_seconds = int((end.astimezone(utc) - start.astimezone(utc)).total_seconds())
    capacity = calendar_capacity(station, selected)[0] if station else {"intervals": []}
    if station:
        from .week_review import link_reservations
        link_reservations(station, [capacity])
    timeline = [{"kind": "occurrence", "starts_at": item.starts_at, "ends_at": item.ends_at, "occurrence": item} for item in occurrences]
    timeline += [{"kind": "capacity", "starts_at": interval["start"], "ends_at": interval["end"], "interval": interval} for interval in capacity.get("intervals", [])
                 if not (interval["status"] == "reserved" and interval.get("item"))]
    timeline.sort(key=lambda item: (item["starts_at"], 0 if item["kind"] == "occurrence" else 1))
    return render(request, "calendar_day.html", {"title": "Day plan", "occurrences": occurrences, "timeline": timeline, "selected_date": selected, "previous_date": selected - timedelta(days=1), "next_date": selected + timedelta(days=1), "capacity": capacity, "capacity_filter": request.GET.get("capacity", "all"), "show_type_filter": show_type, "show_types": Show.SHOW_TYPES, "coverage_label": _human_duration(covered), "alerts": _alerts(occurrences)})

def week_view(request):
    from .publication_workspace import pending_reviews
    station = resolve_active_station(request)
    try:
        selected = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    focus_date = selected
    selected -= timedelta(days=selected.weekday())
    if station:
        _apply_carry_forward(request, station, selected)
    days = []
    for offset in range(7):
        day = selected + timedelta(days=offset)
        days.append(day)
    tz = ZoneInfo(station.timezone) if station else ZoneInfo("America/Detroit")
    start = timezone.make_aware(datetime.combine(selected, datetime.min.time()), tz)
    end = timezone.make_aware(datetime.combine(selected + timedelta(days=7), datetime.min.time()), tz)
    requested_mode = request.GET.get("view", "capacity")
    # Preserve old bookmarked URLs while presenting only the two clear modes.
    view_mode = {"scheduled": "schedule", "availability": "capacity"}.get(requested_mode, requested_mode)
    if view_mode not in {"schedule", "capacity"}:
        view_mode = "capacity"
    occurrences = Occurrence.objects.filter(
        station=station, status="planned",
        starts_at__lt=end,
    ).select_related("show", "episode", "weekly_assignment", "recurrence_slot", "preparation", "asset").order_by("starts_at") if station else []
    occurrences = [item for item in occurrences if item.ends_at > start]
    reviews = pending_reviews(station, occurrences)
    week_reviews = {}
    if view_mode == "schedule":
        set_play_status(station, occurrences)
    for item in occurrences:
        if view_mode == "schedule" and not item.video_states:
            item.readiness = preparation_readiness(item)
        for review in reviews.get(item.pk, {}).values():
            week_reviews[review.pk] = review
    day_segments = []
    for day in days:
        day_start = timezone.make_aware(datetime.combine(day, datetime.min.time()), tz)
        day_end = timezone.make_aware(datetime.combine(day + timedelta(days=1), datetime.min.time()), tz)
        for item in occurrences:
            if item.starts_at < day_end and item.ends_at > day_start:
                day_segments.append({"date": day, "occurrence": item,
                                     "start": max(item.starts_at, day_start).astimezone(tz),
                                     "end": min(item.ends_at, day_end).astimezone(tz)})
    capacity = calendar_capacity(station, selected, 7) if station else []
    segments_by_day = {day: [] for day in days}
    for segment in day_segments:
        segments_by_day[segment["date"]].append({
            "kind": "occurrence", "start": segment["start"], "end": segment["end"],
            "occurrence": segment["occurrence"],
        })
    if station and view_mode == "capacity":
        from .week_review import link_reservations
        link_reservations(station, capacity)
    capacity_by_day = {item["date"]: _coarse_capacity_blocks(item) for item in capacity}
    week_columns = []
    for day in days:
        blocks = capacity_by_day.get(day, [])
        if view_mode == "capacity":
            items = blocks
        else:
            items = segments_by_day[day] + [item for item in blocks if item["status"] == "available"]
            items.sort(key=lambda item: (item["start"], 0 if item["kind"] == "occurrence" else 1))
        week_columns.append({"date": day, "items": items})
    if view_mode == "schedule" and station:
        week_columns = planned_columns(station, selected, occurrences, capacity)
    return render(request, "calendar_week.html", {
        "week_reviews": week_reviews.values(),
        "title": "Week plan", "view_mode": view_mode, "occurrences": occurrences,
        "day_segments": day_segments, "week_days": days, "week_columns": week_columns,
        "selected_date": selected, "focus_date": focus_date,
        "previous_week": focus_date - timedelta(days=7), "next_week": focus_date + timedelta(days=7), "capacity": capacity,
        "alerts": _alerts(occurrences) if view_mode == "schedule" else [],
    })

def agenda_view(request):
    try:
        days = min(max(int(request.GET.get("days", "7")), 1), 31)
    except ValueError:
        return HttpResponseBadRequest("Invalid range")
    station = resolve_active_station(request)
    try:
        start = date.fromisoformat(request.GET.get("date", "")) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        return HttpResponseBadRequest("Invalid date")
    end = start + timedelta(days=days)
    if station:
        carry_week = start - timedelta(days=start.weekday())
        last_week = (end - timedelta(days=1)) - timedelta(days=(end - timedelta(days=1)).weekday())
        while carry_week <= last_week:
            _apply_carry_forward(request, station, carry_week)
            carry_week += timedelta(days=7)
    tz = ZoneInfo(station.timezone) if station else ZoneInfo("America/Detroit")
    start_at = timezone.make_aware(datetime.combine(start, datetime.min.time()), tz)
    end_at = timezone.make_aware(datetime.combine(end, datetime.min.time()), tz)
    occurrences = Occurrence.objects.filter(
        station=station,
        starts_at__gte=start_at,
        starts_at__lt=end_at,
    ).select_related("show", "episode", "weekly_assignment", "recurrence_slot", "preparation").order_by("starts_at") if station else []
    occurrences = list(occurrences)
    set_play_status(station, occurrences)
    for item in occurrences: item.readiness = preparation_readiness(item)
    return render(request, "calendar_agenda.html", {"title": "Agenda", "occurrences": occurrences, "selected_date": start, "days": days, "alerts": _alerts(occurrences)})
def history_view(request):
    station = resolve_active_station(request)
    tab = request.GET.get("tab", "uploads")
    if tab not in {"uploads", "air", "audit"}: tab = "uploads"
    uploads = UploadedScheduleRevision.objects.filter(device__station=station).select_related('device').prefetch_related('uploadedoccurrencecoverage_set__occurrence__episode').order_by("-uploaded_at") if station else UploadedScheduleRevision.objects.none()
    evidence = AiringEvidence.objects.filter(occurrence__station=station).select_related('occurrence__episode').order_by("-aired_at") if station else AiringEvidence.objects.none()
    audit_events = AuditEvent.objects.none()
    query = request.GET.get("q", "").strip()
    if query:
        episode_matches = Episode.objects.filter(show__station=station).filter(
            Q(title__icontains=query) | Q(show__title__icontains=query) | Q(show__code__icontains=query)
        )
        if query.isdigit():
            episode_matches = episode_matches | Episode.objects.filter(show__station=station, episode_number=int(query))
        episode_ids = episode_matches.values("pk")
        occurrence_filter = Q(occurrence__episode_id__in=episode_ids)
        uploads = uploads.filter(Q(external_reference__icontains=query) | Q(occurrences__episode_id__in=episode_ids)).distinct()
        evidence = evidence.filter(Q(source__icontains=query) | occurrence_filter | Q(occurrence__episode__title__icontains=query) | Q(occurrence__episode__show__title__icontains=query)).distinct()
    from .audit_scope import audit_object, episode_ids_for
    events = AuditEvent.objects.filter(station=station).order_by('-occurred_at', '-pk') if station else AuditEvent.objects.none()
    matches = set(episode_ids.values_list('pk', flat=True)) if query else set()
    audit_events = []
    for event in events:
        ids = episode_ids_for(audit_object(event.entity, event.entity_id))
        event.linked_episodes = list(Episode.objects.filter(pk__in=ids, show__station=station))
        if not query or matches.intersection(ids) or query.casefold() in f"{event.summary} {event.entity} {event.action} {event.actor}".casefold():
            audit_events.append(event)
    return render(request, "history.html", {"title": "History: evidence and audit", "tab": tab, "query": query, "uploads": uploads, "evidence": evidence, "audit_events": audit_events})
def preparation_edit(request, pk):
    station = resolve_active_station(request)
    occurrence = get_object_or_404(Occurrence, pk=pk, station=station)
    if not occurrence.asset_id:
        messages.info(request, "This occurrence has no asset. Live items are N/A; select an asset for media preparation.")
        return redirect("occurrence-workbench", pk=occurrence.pk)
    asset = occurrence.asset
    prep, _ = AssetPreparation.objects.get_or_create(asset=asset)
    transfer = AssetTargetTransfer.objects.filter(asset=asset).first()
    prep_form = AssetPreparationForm(request.POST or None, instance=prep, prefix="prep")
    if request.method == "POST" and "save_preparation" in request.POST:
        if prep_form.is_valid():
            prep_form.save()
            audit("update", "AssetPreparation", prep, "Canonical asset preparation updated")
            messages.success(request, "Canonical asset preparation saved.")
            return redirect("occurrence-workbench", pk=occurrence.pk)
    transfer_form = AssetTargetTransferForm(station=occurrence.station, prefix="transfer")
    return render(request, "asset_preparation_form.html", {"occurrence": occurrence, "asset": asset, "prep_form": prep_form, "transfer_form": transfer_form})


def transfer_create(request, asset_id):
    station = resolve_active_station(request)
    asset = get_object_or_404(MediaAsset.objects.select_related("episode__show").filter(
        Q(station=station) | Q(station__isnull=True, episode__show__station=station)
    ), pk=asset_id)
    form = AssetTargetTransferForm(request.POST or None, station=station, prefix="transfer")
    if request.method == "POST" and form.is_valid():
        transfer = form.save(commit=False); transfer.asset = asset
        transfer.full_clean(); transfer.save()
        audit("create", "AssetTargetTransfer", transfer, "Canonical asset transfer created")
        messages.success(request, "Transfer record saved.")
        return redirect("episode-detail", pk=asset.episode_id) if asset.episode_id else redirect("media-library")
    return render(request, "asset_transfer_form.html", {"asset": asset, "form": form, "title": "Add asset transfer"})


def transfer_edit(request, asset_id, pk):
    station = resolve_active_station(request)
    asset = get_object_or_404(MediaAsset.objects.select_related("episode__show").filter(
        Q(station=station) | Q(station__isnull=True, episode__show__station=station)
    ), pk=asset_id)
    transfer = get_object_or_404(AssetTargetTransfer, pk=pk, asset=asset, device__station=station)
    form = AssetTargetTransferForm(request.POST or None, instance=transfer, station=station, prefix="transfer")
    if request.method == "POST" and form.is_valid():
        transfer = form.save(commit=False); transfer.asset = asset; transfer.full_clean(); transfer.save()
        audit("update", "AssetTargetTransfer", transfer, "Canonical asset transfer updated")
        messages.success(request, "Transfer record updated.")
        return redirect("episode-detail", pk=asset.episode_id) if asset.episode_id else redirect("media-library")
    return render(request, "asset_transfer_form.html", {"asset": asset, "form": form, "title": "Edit asset transfer", "transfer": transfer})
def programming_create(request, pk):
    station = resolve_active_station(request)
    occurrence = get_object_or_404(Occurrence, pk=pk, station=station); form = ProgrammingForm(request.POST or None, station=station)
    if request.method == "POST" and form.is_valid():
        obj, created = OccurrenceProgramming.objects.update_or_create(
            occurrence=occurrence,
            device=form.cleaned_data["device"],
            defaults={"slot_assignment": form.cleaned_data.get("slot_assignment", ""), "note": form.cleaned_data.get("note", ""), "actor": request.POST.get("actor", "owner") or "owner", "provenance": request.POST.get("provenance", "manual") or "manual"},
        )
        audit("create" if created else "update", "OccurrenceProgramming", obj, "Programming record saved"); return redirect("occurrence-workbench", pk=occurrence.pk)
    return render(request, "simple_form.html", {"form": form, "title": "Record device programming", "occurrence": occurrence, "device_url": "/setup/device/?next=/occurrences/%s/programming/" % occurrence.pk})
def upload_create(request):
    station = resolve_active_station(request)
    initial = None
    if station:
        raw_occurrences = request.GET.getlist("occurrence") + request.GET.getlist("occurrences")
        requested_ids = []
        for value in raw_occurrences:
            requested_ids.extend(part.strip() for part in value.split(",") if part.strip())
        try:
            requested_ids = list(dict.fromkeys(int(value) for value in requested_ids))
        except ValueError:
            requested_ids = []
        selected = list(Occurrence.objects.filter(pk__in=requested_ids, station=station, status="planned"))
        if selected:
            initial = {"occurrences": [item.pk for item in selected]}
    form = UploadForm(request.POST or None, station=station, initial=initial)
    if request.method == "POST" and form.is_valid():
        submitted = list(form.cleaned_data["occurrences"])
        if any(item.status != "planned" for item in submitted):
            form.add_error("occurrences", "Only current planned occurrences may be recorded.")
            return render(request, "simple_form.html", {"form": form, "title": "Record schedule upload"})
        selected = submitted
        if not selected:
            form.add_error("occurrences", "Select at least one current planned occurrence.")
            return render(request, "simple_form.html", {"form": form, "title": "Record schedule upload"})
        token = sign_upload_preview(
            device_id=form.cleaned_data["device"].pk,
            external_reference=form.cleaned_data["external_reference"],
            occurrences=selected,
        )
        try:
            signed = load_upload_preview(token)
            upload, committed_occurrences = commit_upload_preview(
                device=form.cleaned_data["device"],
                external_reference=form.cleaned_data["external_reference"],
                token_payload=signed,
                submitted_ids=[item.pk for item in submitted],
                station_id=station.pk,
            )
        except (ValidationError, KeyError, TypeError, ValueError):
            return HttpResponseBadRequest("Upload preview is invalid, expired, or stale.")
        for occurrence in committed_occurrences:
            from .services import advance_passed_premiere
            advance_passed_premiere(occurrence)
        messages.success(request, "Schedule upload snapshot committed.")
        return redirect("occurrence-workbench", pk=committed_occurrences[0].pk if committed_occurrences else submitted[0].pk)
    return render(request, "simple_form.html", {"form": form, "title": "Record schedule upload"})

def upload_transition(request, pk, state):
    if request.method != "POST" or state not in {"superseded", "invalidated"}:
        return HttpResponseBadRequest("Use POST with a valid upload transition.")
    upload = get_object_or_404(UploadedScheduleRevision, pk=pk, device__station=resolve_active_station(request))
    reason = request.POST.get("reason", "").strip()
    if not reason:
        return HttpResponseBadRequest("A transition reason is required.")
    try:
        expected_revision = int(request.POST.get("expected_revision", ""))
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Expected upload revision is required.")
    with transaction.atomic():
        if UploadedScheduleRevision.objects.filter(pk=pk, state="active", revision=expected_revision).update(
            state=state, supersession_reason=reason, revision=expected_revision + 1) != 1:
            return HttpResponseBadRequest("Upload is no longer active or changed; reload before transitioning.")
        upload.refresh_from_db()
        audit("transition", "UploadedScheduleRevision", upload, f"{state}: {reason}", request.POST.get("actor", "owner"))
    return redirect("history")
def airing_create(request, pk):
    station = resolve_active_station(request)
    occurrence = get_object_or_404(Occurrence, pk=pk, station=station); form = AiringForm(request.POST or None, occurrence=occurrence)
    if request.method == "POST" and form.is_valid():
        obj=form.save(commit=False); obj.occurrence=occurrence; obj.actor="owner"
        if obj.supersedes_id:
            obj = revise_airing(obj.supersedes, status=obj.status, source=obj.source, aired_at=obj.aired_at, actor=obj.actor, notes=obj.notes)
        else:
            obj.save()
        audit("create", "AiringEvidence", obj, "Airing evidence"); return redirect("history")
    return render(request, "simple_form.html", {"form": form, "title": "Airing evidence"})
