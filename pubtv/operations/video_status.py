"""Read-only, per-file and per-destination status for operator-facing pages."""
from django.urls import reverse

from .automation import schedule_ready_binding
from .media_queue import _current_job_ids, effective_preparation_status
from .models import MediaBinding, PreparationBatchItem

RUNNING = {"queued", "encoding", "validating", "transferring", "verifying"}
LABELS = {
    "queued": "Preparation queued", "failed": "Preparation failed", "blocked": "Preparation blocked",
    "ready": "Video verified", "waiting": "Transfer not verified", "encoding": "Encoding",
    "validating": "Checking encoded video", "transferring": "Transferring", "verifying": "Verifying transfer",
}


def current_jobs(station, assets=None):
    items = PreparationBatchItem.objects.filter(pk__in=_current_job_ids(station))
    if assets is not None:
        items = items.filter(asset_id__in=assets)
    return {(item.asset_id, item.batch.target_id): item for item in
            items.select_related("batch__target", "asset__episode__show").order_by("pk")}


def describe(asset, target, job):
    binding = schedule_ready_binding(asset, target) if asset else None
    state, reason = effective_preparation_status(job) if job else ("waiting", "")
    if binding:
        state, reason = "ready", ""
    elif job and job.approval_1_status == "stale":
        state = "blocked"
        reason = reason or "The source changed. Review the file again."
    url = action = ""
    if state != "ready" and job:
        url = reverse("media-queue") + f"?batch={job.batch_id}#item-{job.pk}"
        action = "View progress" if state in RUNNING else "Check preparation"
    elif state != "ready" and asset:
        if not target.ultranexus_settings.filter(is_current=True).exists():
            url, action = reverse("device-settings", args=[target.pk]), "Set up the playback device"
        elif not asset.local_path and not asset.episode_id:
            url, action = reverse("library") + f"?view=reusable#asset-{asset.pk}", "Check source file"
        else:
            url = reverse("connected-intake") + f"?asset={asset.pk}&target={target.pk}"
            action = "Prepare video"
    return {"target": target, "state": state, "label": LABELS[state], "reason": reason,
            "job": job, "url": url, "action": action, "running": state in RUNNING, "binding": binding}


def for_assets(station, assets, target=None):
    """One presentation per asset/device, including verified media without an active job."""
    assets = {asset.pk: asset for asset in assets if asset}
    jobs = current_jobs(station, assets)
    devices = {key: job.batch.target for key, job in jobs.items()}
    for binding in MediaBinding.objects.filter(asset_id__in=assets, target__station=station,
                                                binding_type="encoded").select_related("target"):
        devices[binding.asset_id, binding.target_id] = binding.target
    if target:
        devices = {(pk, target.pk): target for pk in assets}
    elif assets:
        known = {key[0] for key in devices}
        configured = list(station.devices.filter(ultranexus_settings__is_current=True)[:2])
        if len(configured) == 1:
            device = configured[0]
            for pk in assets.keys() - known:
                devices[pk, device.pk] = device
    result = {pk: [] for pk in assets}
    for key, device in devices.items():
        result[key[0]].append(describe(assets[key[0]], device, jobs.get(key)))
    return result


def set_play_status(station, plays, target=None):
    if not plays or not station:
        return
    statuses = for_assets(station, (p.asset for p in plays if p.item_type != "live"), target)
    for play in plays:
        play.video_states = statuses.get(play.asset_id, []) if play.item_type != "live" else []
