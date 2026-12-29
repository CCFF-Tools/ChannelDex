from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from pubtv.operations.models import (
    AuditEvent, Device, MediaAsset, MediaIntakeDraft, Occurrence, PreparationBatch,
    PreparationJob, Station, UltraNexusTargetSettings,
)


class ReusableNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.station = Station.objects.create(name="PUB-TV")
        cls.other = Station.objects.create(name="ALT-TV")
        cls.target = Device.objects.create(station=cls.station, name="Test destination")
        UltraNexusTargetSettings.objects.create(target=cls.target, is_current=True, host="test")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "station-id.mp4"
        self.source.write_bytes(b"synthetic reusable source")
        self.intake = reverse("connected-intake")
        self.library = reverse("library")
        runner = patch("pubtv.operations.connected_intake.measured_runtime", return_value=None)
        runner.start()
        self.addCleanup(runner.stop)

    def draft_post(self, url, action, **fields):
        draft = MediaIntakeDraft.objects.get(token=url.split("/")[-2])
        return self.client.post(url, {
            "action": action, "revision": draft.revision,
            "originating_station": self.station.pk, **fields,
        })

    def asset(self, **fields):
        return MediaAsset.objects.create(**{
            "station": self.station, "file_name": "Harbor station ID", "kind": "source", **fields,
        })

    def attach_review(self, asset, path):
        response = self.client.post(self.intake, {
            "action": "inspect", "attach": asset.pk, "paths": str(path),
            "originating_station": self.station.pk,
        })
        self.assertEqual(response.status_code, 302)
        url = response.url
        review = self.draft_post(url, "resolve", kind_1="reusable", asset_name_1=asset.file_name)
        self.assertRedirects(review, url, fetch_redirect_response=False)
        return url

    def test_catalog_only_receipt_returns_to_row_and_can_attach_the_first_file(self):
        response = self.client.post(self.intake, {
            "action": "add_reusable", "originating_station": self.station.pk,
        })
        self.assertEqual(response.status_code, 302)
        draft_url = response.url
        response = self.draft_post(draft_url, "resolve", kind_1="reusable", asset_name_1="Harbor station ID")
        self.assertRedirects(response, draft_url, fetch_redirect_response=False)
        response = self.draft_post(draft_url, "confirm")
        self.assertRedirects(response, draft_url, fetch_redirect_response=False)
        asset = MediaAsset.objects.get()
        asset_url = f"{self.library}?view=reusable#asset-{asset.pk}"
        attach_url = f"{self.intake}?attach={asset.pk}"
        receipt = self.client.get(draft_url)
        self.assertContains(receipt, "No file attached")
        self.assertContains(receipt, "Back to reusable media")
        self.assertContains(receipt, asset_url)
        self.assertContains(receipt, attach_url)
        self.assertNotContains(receipt, "Prepare this file")
        row = self.client.get(asset_url)
        self.assertContains(row, f'id="asset-{asset.pk}"')
        self.assertContains(row, "No file attached")
        self.assertContains(row, "You can plan a showing")
        self.assertContains(row, f"{reverse('occurrence-create')}?asset={asset.pk}")
        self.assertContains(row, attach_url)
        self.assertNotContains(row, "Locate file")
        self.assertFalse(PreparationBatch.objects.exists())

        showing = Occurrence.objects.create(
            station=self.station, asset=asset, label=asset.file_name, item_type="station_id",
            starts_at=timezone.now(), planned_duration_seconds=30,
        )
        attach = self.client.get(attach_url)
        self.assertContains(attach, f'name="attach" value="{asset.pk}"')
        self.assertContains(attach, asset_url)
        attach_draft = self.attach_review(asset, self.source)
        review = self.client.get(attach_draft)
        self.assertContains(review, "Attach the first file to this existing item")
        self.assertContains(review, "No preparation or transfer will start")
        self.assertContains(review, "No showings will be added")
        self.assertEqual(self.draft_post(attach_draft, "confirm").status_code, 302)
        self.assertEqual(self.draft_post(attach_draft, "confirm").status_code, 302)

        saved = MediaAsset.objects.get()
        self.assertEqual((saved.pk, saved.asset_id, saved.version, saved.file_name, saved.kind),
                         (asset.pk, asset.asset_id, asset.version, asset.file_name, asset.kind))
        self.assertEqual(saved.local_path, str(self.source.resolve()))
        showing.refresh_from_db()
        self.assertEqual(showing.asset_id, saved.pk)
        self.assertEqual(AuditEvent.objects.filter(action="attach", entity_id=saved.pk).count(), 1)
        self.assertFalse(PreparationBatch.objects.exists())
        self.assertFalse(PreparationJob.objects.exists())
        receipt = self.client.get(attach_draft)
        self.assertContains(receipt, "File attached to the existing item")
        self.assertContains(receipt, asset_url)
        self.assertContains(receipt, f"{self.intake}?asset={asset.pk}")

    def test_missing_file_retains_locate_action_and_never_uses_first_attachment(self):
        old_path = self.directory / "missing.mp4"
        missing = self.asset(file_name="Previously attached", local_path=str(old_path))
        unattached = self.asset(file_name="Catalog only")
        response = self.client.get(self.library, {"view": "reusable"})
        self.assertContains(response, "File can’t be found")
        self.assertContains(response, "Locate file")
        self.assertContains(response, reverse("media-asset-relink", args=[missing.pk]))
        self.assertNotContains(response, f"?attach={missing.pk}")
        self.assertContains(response, f"?attach={unattached.pk}")
        filtered = self.client.get(self.library, {"view": "reusable", "readiness": "missing"})
        self.assertContains(filtered, unattached.file_name)
        self.assertNotContains(filtered, missing.file_name)
        response = self.client.post(self.intake, {
            "action": "inspect", "attach": missing.pk, "paths": str(self.source),
        })
        self.assertEqual(response.status_code, 404)
        missing.refresh_from_db()
        self.assertEqual(missing.local_path, str(old_path))

    def test_stale_attachment_and_foreign_station_are_rejected(self):
        asset = self.asset()
        foreign = self.asset(station=self.other)
        response = self.client.get(self.intake, {"attach": foreign.pk})
        self.assertEqual(response.status_code, 404)
        response = self.client.post(self.intake, {
            "action": "inspect", "attach": foreign.pk, "paths": str(self.source),
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(MediaIntakeDraft.objects.exists())

        rejected = self.attach_review(asset, self.source)
        newer_source = self.directory / "later.mp4"
        newer_source.write_bytes(b"synthetic file selected in another draft")
        accepted = self.attach_review(asset, newer_source)
        self.assertEqual(self.draft_post(accepted, "confirm").status_code, 302)
        response = self.draft_post(rejected, "confirm")
        self.assertContains(response, "The reusable item changed", status_code=400)
        asset.refresh_from_db()
        self.assertEqual(asset.local_path, str(newer_source.resolve()))
        foreign.refresh_from_db()
        self.assertEqual(foreign.local_path, "")
        self.assertEqual(AuditEvent.objects.filter(action="attach").count(), 1)

    def test_file_added_to_the_channel_during_review_is_rejected(self):
        asset = self.asset()
        draft_url = self.attach_review(asset, self.source)
        self.asset(file_name="Other reusable media", local_path=str(self.source.resolve()))
        response = self.draft_post(draft_url, "confirm")
        self.assertContains(response, "This file was added to the catalog", status_code=400)
        asset.refresh_from_db()
        self.assertEqual(asset.local_path, "")

    def test_failed_replacement_inspection_retains_review_until_retry_or_relink(self):
        from django.test import override_settings
        from pubtv.operations.media_queue import begin_relink_review, process_relink_review, relink_review_result

        old = self.asset(local_path="/old/location.mp4", version="v4")
        with override_settings(DATA_DIR=self.directory):
            review = begin_relink_review(old.pk, str(self.source))
            process_relink_review(review)
        url = relink_review_result(review)["new_intake_url"]
        with patch("pubtv.operations.connected_intake.inspect_source", side_effect=OSError("File offline")):
            draft = self.client.post(url, {"replacement": review.token, "paths": str(self.source)}).url
        retry = self.client.get(draft)
        self.assertContains(retry, "File offline")
        self.assertContains(retry, "Retry file check")
        self.assertContains(retry, str(self.source))
        self.assertContains(retry, f"?view=reusable#locate-asset-{old.pk}")
        self.assertNotContains(retry, "Choose files in Finder")
        self.assertEqual(self.draft_post(draft, "inspect", paths=str(self.source)).status_code, 302)
        retry = self.client.get(draft)
        self.assertContains(retry, f"New version of {old.file_name}")
        self.assertNotContains(retry, "Choose a show")
        self.assertNotContains(retry, "Add more files")
        old.local_path = "/moved/again.mp4"
        old.save(update_fields=["local_path"])
        stale = self.draft_post(draft, "resolve", kind_1="reusable", asset_name_1=old.file_name)
        self.assertContains(stale, "Review its location again", status_code=400)
        self.assertContains(stale, f"?view=reusable#locate-asset-{old.pk}", status_code=400)
        self.assertEqual(MediaAsset.objects.count(), 1)

    def test_unverified_move_creates_new_reusable_version_without_inheriting_old_identity(self):
        from pubtv.operations.media_queue import begin_relink_review, process_relink_review, relink_review_result
        from django.test import override_settings
        old = self.asset(local_path="/old/location.mp4", version="v4", runtime_seconds=37)
        with override_settings(DATA_DIR=self.directory):
            review = begin_relink_review(old.pk, str(self.source))
            process_relink_review(review)
        self.assertEqual(review.status, "new_version")
        url = relink_review_result(review)["new_intake_url"]
        page = self.client.get(url)
        self.assertContains(page, "Save a new version of")
        self.assertContains(page, old.file_name)
        self.assertContains(page, str(self.source))
        draft = self.client.post(url, {"replacement": review.token, "paths": str(self.source)}).url
        self.assertNotContains(self.client.get(draft), "Choose a show")
        self.assertEqual(self.draft_post(draft, "resolve", kind_1="reusable",
            asset_name_1=old.file_name).status_code, 302)
        self.assertEqual(self.draft_post(draft, "confirm").status_code, 302)
        new = MediaAsset.objects.exclude(pk=old.pk).get()
        self.assertEqual((new.version, new.file_name, new.episode_id), ("v5", old.file_name, None))
        self.assertFalse(new.content_identity)
        self.assertIsNone(new.runtime_seconds)
        self.assertFalse(PreparationJob.objects.exists())
        old.refresh_from_db()
        self.assertEqual(old.local_path, "/old/location.mp4")
