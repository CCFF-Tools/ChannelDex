from datetime import UTC, date, datetime, time
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase

from pubtv.operations.models import Episode, MediaAsset, Occurrence, RecurrenceSlot, Show, Station
from pubtv.operations.work_workspace import build_work_workspace


class FirstUseNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.station = Station.objects.create(name="PUB-TV")

    def test_blank_work_has_one_start_and_a_single_summary_without_a_deadline(self):
        page = self.client.get("/work/?date=2030-01-02")
        self.assertContains(page, "Plan your first showing")
        self.assertContains(page, ">Add media</a>", count=1)
        self.assertNotContains(page, 'name="station"')
        self.assertNotContains(page, "Needed by")
        self.assertNotContains(page, "No jobs running")
        groups = page.context["groups"]
        self.assertEqual([g["title"] for g in groups], ["Schedule coverage"])
        self.assertEqual(len(groups[0]["items"]), 1)
        url = groups[0]["items"][0]["url"]
        self.assertTrue(url.endswith("#gap-0000"))
        self.assertContains(self.client.get(url), 'id="gap-0000"')
        Station.objects.create(name="Other test channel")
        self.assertContains(self.client.get("/work/"), '<select id="id_active_station"')

    def test_schedule_uses_focus_date_independently_of_monday_in_both_views(self):
        for layer in ("capacity", "schedule"):
            query = f"date=2030-01-02&view={layer}"
            page = self.client.get("/schedule/?mode=week&" + query)
            self.assertEqual(page.context["selected_date"], date(2029, 12, 31))
            self.assertEqual(page.context["focus_date"], date(2030, 1, 2))
            self.assertContains(page, "mode=day&amp;date=2030-01-02")
            self.assertContains(page, "mode=agenda&amp;date=2030-01-02")
            self.assertContains(page, f"/schedule/review/?date=2030-01-02&amp;view={layer}")
            self.assertNotContains(page, 'name="view"')
            self.assertNotContains(page, ">Apply</button>")
            review = self.client.get("/schedule/review/?" + query)
            self.assertContains(review, f"/schedule/?mode=week&amp;date=2030-01-02&amp;view={layer}")
            self.assertNotContains(review, "Check readiness")

    def test_day_gap_prefills_and_returns_to_new_live_item(self):
        path = "/occurrences/new/?date=2030-01-02&time=19:30&origin=day&view=schedule"
        page = self.client.get(path)
        self.assertContains(page, 'value="2030-01-02T19:30"')
        self.assertEqual(page.context["cancel_url"], "/schedule/?mode=day&date=2030-01-02&view=schedule")
        saved = self.client.post(path, {
            "item_type": "live", "label": "Community meeting", "starts_at": "2030-01-02T19:30",
            "planned_duration_seconds_0": "0", "planned_duration_seconds_1": "30",
            "originating_station": self.station.pk,
        }, follow=True)
        pk = Occurrence.objects.get().pk
        self.assertTrue(saved.redirect_chain[0][0].endswith(f"#play-{pk}"))
        self.assertContains(saved, f'id="play-{pk}"')
        self.assertContains(saved, "Live · no video required")
        self.assertContains(saved, "time=20:00&amp;origin=day")
        self.assertEqual(self.client.get("/occurrences/new/?date=2030-01-02&time=99:00").status_code, 400)

    def test_cancel_returns_to_the_same_reusable_record_and_filters(self):
        asset = MediaAsset.objects.create(station=self.station, kind="source", file_name="ID clip.mp4")
        page = self.client.get("/occurrences/new/", {"origin": "reusable", "q": "ID & PSA",
            "asset": asset.pk, "readiness": "missing", "next": "https://example.com/"})
        url = urlsplit(page.context["cancel_url"])
        self.assertEqual((url.netloc, url.path, url.fragment), ("", "/library/", f"asset-{asset.pk}"))
        self.assertEqual(parse_qs(url.query), {"view": ["reusable"], "q": ["ID & PSA"], "readiness": ["missing"]})
        self.assertNotContains(page, 'href="https://example.com/')

    def test_suggested_episode_and_unassigned_reservation_share_one_next_action(self):
        show = Show.objects.create(station=self.station, title="Harbor Hour", code="Harbor")
        RecurrenceSlot.objects.create(station=self.station, show=show, weekday=2, start_time=time(19),
                                      duration_seconds=1800, is_premiere=True)
        episode = Episode.objects.create(show=show, title="Harbor Lights")
        MediaAsset.objects.create(station=self.station, episode=episode, kind="source", file_name="Lights.mp4")
        groups = build_work_workspace(self.station, date(2030, 1, 2))["groups"]
        urls = [i["url"] for g in groups for i in g["items"] if "first_premiere_date=2030-01-02" in i["url"]]
        self.assertEqual(len(urls), 1)
        self.assertEqual(self.client.get(urls[0]).context["suggested"], episode)
        page = self.client.get("/schedule/?mode=recurring&date=2030-01-02")
        self.assertContains(page, 'name="mode" value="recurring"')
        self.assertContains(page, f"/shows/{show.pk}/slots/")

    def test_check_week_and_workbench_return_to_source_view_with_filters_and_anchor(self):
        play = Occurrence.objects.create(station=self.station, label="Town meeting", item_type="live",
            starts_at=datetime(2030, 1, 2, 22, tzinfo=UTC), planned_duration_seconds=1800)
        for origin, options in [("agenda", {"days": "21"}), ("day", {"capacity": "all"}), ("week", {})]:
            params = {"origin": origin, "view": "schedule", "date": "2030-01-02", **options}
            checked = self.client.get("/schedule/review/", params)
            self.assertContains(checked, f'?mode={origin}&amp;date=2030-01-02&amp;view=schedule')
            workbench = self.client.get(f"/occurrences/{play.pk}/", params)
            back = urlsplit(workbench.context["back_url"])
            for key, value in options.items():
                self.assertEqual(parse_qs(back.query)[key], [value])
            self.assertTrue(back.fragment.startswith(f"play-{play.pk}"))
            page = self.client.get(workbench.context["back_url"])
            self.assertContains(page, f'id="{back.fragment}"')

    def test_queue_preserves_fifo_when_receipts_are_entered_out_of_order(self):
        show = Show.objects.create(station=self.station, title="Harbor Hour", code="Harbor")
        second = Episode.objects.create(show=show, title="Received later",
                                        legacy_received_at=datetime(2026, 2, 1, tzinfo=UTC))
        first = Episode.objects.create(show=show, title="Received first",
                                       legacy_received_at=datetime(2026, 1, 1, tzinfo=UTC))
        page = self.client.get(f"/shows/{show.pk}/")
        self.assertEqual(page.context["pending"], [first, second])
