import hashlib
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import TestCase
from django.utils import timezone

from pubtv.operations.models import (
    ActivationEvidence, AiringEvidence, ArtifactRevision, Device, Occurrence,
    ScheduleDeliveryOperation, SchedulePublicationBatch, Station, UploadedOccurrenceCoverage,
)
from pubtv.ultranexus.command import LOADSCH_PATH


class ActivationEvidenceGuidanceTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.evidence_path = Path(directory.name) / "test evidence.json"
        self.station = Station.objects.create(name="PUB-TV")
        self.target = Device.objects.create(name="Test Device", station=self.station)
        self.batch = SchedulePublicationBatch.objects.create(target=self.target)
        self.artifact = ArtifactRevision.objects.create(
            publication_batch=self.batch, artifact_type="bin",
            file_reference=str(Path(directory.name) / "test.bin"), content_hash="a" * 64,
        )
        self.operation = ScheduleDeliveryOperation.objects.create(
            publication_batch=self.batch, target=self.target, artifact=self.artifact,
            approval_hash="b" * 64, base_hash="c" * 64, state="activation_acknowledged",
        )
        occurrence = Occurrence.objects.create(
            station=self.station, item_type="filler", label="Sample filler",
            starts_at=timezone.now() + timedelta(days=1), planned_duration_seconds=60,
        )
        self.batch.occurrence_selections.create(
            occurrence=occurrence, occurrence_revision=occurrence.revision,
        )
        self.url = f"/schedule/publish/?batch={self.batch.pk}"
        self.observation = {
            "target_id": self.target.pk, "artifact_sha256": self.artifact.content_hash,
            "schedule_path": LOADSCH_PATH, "status": "observed_active",
            "observed_at": timezone.now().isoformat(), "source": "operator_observation",
        }
        self.form = {
            "action": "observe_publication", "originating_station": self.station.pk,
            "batch": self.batch.pk, "operation_id": self.operation.pk,
            "operation_state": self.operation.state, "expected_hash": self.artifact.content_hash,
            "evidence_file": str(self.evidence_path), "confirm_observation": "on",
        }

    def test_acknowledged_delivery_shows_guidance_picker_and_manual_path(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Independent verification required")
        self.assertContains(response, 'data-evidence-picker="/settings/browse/"')
        self.assertContains(response, 'for="activation-evidence-%s"' % self.operation.pk)
        self.assertContains(response, "paste its full path")
        self.assertContains(response, "Evidence file format")
        self.assertContains(response, LOADSCH_PATH)
        self.assertContains(response, "/history/?tab=uploads")
        self.assertContains(response, "Airing evidence is recorded separately")
        self.assertFalse(UploadedOccurrenceCoverage.objects.exists())

    def test_mismatch_tells_operator_what_to_check_and_never_records_coverage(self):
        cases = (
            ("target_id", self.target.pk + 1, "evidence device ID"),
            ("artifact_sha256", "d" * 64, "schedule fingerprint"),
            ("schedule_path", "/staged/schedule.bin", "active schedule path"),
            ("status", "acknowledged", "must confirm that the schedule is active"),
            ("source", ["controller"], "evidence source is unsupported"),
            ("observed_at", "", "missing its observation time"),
            ("observed_at", "2026-12-24T10:00:00", "must include a UTC offset"),
            ("observed_at", (timezone.now() + timedelta(days=1)).isoformat(), "between device acknowledgement and now"),
        )
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                self.evidence_path.write_text(json.dumps({**self.observation, field: value}))
                response = self.client.post(self.url, self.form, follow=True)
                self.assertContains(response, message)
                self.assertFalse(ActivationEvidence.objects.exists())
                self.assertFalse(UploadedOccurrenceCoverage.objects.exists())
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.state, "activation_acknowledged")

    def test_manual_evidence_requires_confirmation_and_records_exact_bytes(self):
        self.evidence_path.write_text(json.dumps(self.observation, indent=2), encoding="utf-8")
        response = self.client.post(self.url, {**self.form, "confirm_observation": ""}, follow=True)
        self.assertContains(response, "confirm that this exact schedule was active")
        self.assertFalse(UploadedOccurrenceCoverage.objects.exists())

        response = self.client.post(self.url, self.form, follow=True)
        self.assertContains(response, "uploaded schedule coverage recorded")
        evidence = ActivationEvidence.objects.get()
        self.assertEqual(evidence.target, self.target)
        self.assertEqual(evidence.evidence_hash, hashlib.sha256(self.evidence_path.read_bytes()).hexdigest())
        self.assertEqual(UploadedOccurrenceCoverage.objects.count(), 1)
        self.assertFalse(AiringEvidence.objects.exists())
