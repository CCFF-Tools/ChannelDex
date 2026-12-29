# First-use evidence and verification

[Findings and priorities](README.md) · [Interactive proposal](walkthrough.html) · [Accepted workflow](../WORKFLOW_REDESIGN.md)

**Accepted scope** — Evaluate navigation on the actual product, with extra attention to first use, media, the full day, weekly scheduling, preparation, review, approval and recovery. **Proposed** interactions are illustrated in the walkthrough. They do not change application behavior.

## Method and limits

Application baseline was `58dfd31`, matching remote main at start. A new temporary Django data directory was migrated from empty, with no worker, credentials or hardware. I used the app in a desktop browser over loopback, beginning at Work. I created PUB-TV, Harbor Hour and its premiere time through the interface, inspected a synthetic video through the local path option, and saved the linked showings and a one-time live event. I added a Friday repeat with a local fixture before confirming the episode. I later added an isolated failed preparation item and matching saved review for a sample device, Studio A, without contacting it. The covering tests ran in a separate test database.

This is an expert walkthrough, code review and task rehearsal. There were no first-time study participants. The impact statements and proposed interactions need independent user validation. No Finder interaction, real encoding, live controller read, upload, activation, operational database access, production deployment or hardware qualification formed part of the audit. The walkthrough uses page memory, a single example episode, illustrative older and live entries and preset weekly times. Example selection and Restart reset its state. It cannot authorize or send anything.

## Reproduce the observed problems

Use isolated test data with the worker off. Dates below are anchored to Monday, December 28, 2026 in America/Detroit. When replaying later, pick an equivalent future Wednesday and Friday. Use a file named `Harbor_Episode_1.mp4`. The asset's duration was unknown in the live walkthrough, regardless of the test clip's physical length.

### First channel, first show and first file · N02, N03, N07

1. On an empty instance, select Open station settings and save PUB-TV. Work now contains Add media, Open schedule, and a single attention item listing Dec 28 through Jan 10. Its link opens only Dec 28 with an all-day available interval.
2. Choose Add media → Paste file paths instead → Check files. Select Show episode and try Review before saving. The Show field receives focus and “Please select an item in the list.” There is no actual option and no create-show link. The only setup link in the row is for a destination.
3. In Library create Harbor Hour, code Harbor. In the tested form only title and code were required. Save opens the show. Go to Work → Resume adding media. Choose Harbor Hour and change the suggested title from Harbor to Harbor Lights.
4. Select Set up a premiere time. The slot form carries the show, with the premiere checkbox clear. Set Wednesday 7 PM, 30 minutes, mark premiere and save. The page goes to the show's weekly times. Work → Resume adding media still has the file. Show reverted to Choose a show and the edited title reverted to Harbor.
5. Add a Friday 9 AM replay for the same show. Restore the edits and select Wednesday Dec 30. Check the two dates and Save and schedule with no device. The confirmation correctly says no preparation or transfer will start. View scheduled showings opens both the Dec 30 premiere and Jan 1 repeat.

**Why** — [Intake form](../../pubtv/templates/connected_intake_review.html) and [intake script](../../pubtv/static/connected_intake.js) create a setup link with only the show ID. [Draft handling](../../pubtv/operations/connected_intake.py) reads submitted edits in `_posted_rows`. A normal anchor does not submit them. [Slot creation](../../pubtv/operations/views.py) goes to the show after saving. [Work ordering](../../pubtv/operations/work_workspace.py) sorts the derived [actions](../../pubtv/operations/action_items.py) by date. Generic coverage is dated at the start of the first affected day.

**Proposed acceptance** — A novice can create a show in the current draft and either stop at the catalog or choose the first repeat pattern. Saving or cancelling setup preserves edited title, episode number, row identity and other files. A stale revision presents a recovery choice. Additional devices or a changed channel never silently change the target.

### Scheduling and valid decisions · N04, N06, N08, N09

- From View scheduled showings on Dec 30, open Review week → Back to week. The same week appears as Weekly capacity. Day in the original toolbar links to Monday Dec 28. The original focus date was Wednesday. Availability remains the accepted default for a new visit.
- Select Add to schedule → Live. Show, Episode, Asset and plan status are still visible. Save Town hall on Dec 31, 6:30 PM for 15 minutes with those three associations blank. The resulting page says “Occurrence created”, “No media version selected” and “4 of 6 preparation steps recorded”. Agenda repeats the count. The four satisfied values are marked N/A in [preparation_readiness](../../pubtv/operations/services.py). Week review correctly identifies a live programming check.
- Work → Choose episode on the Jan 6 reservation. The single planned episode, Harbor Lights, is checked. First premiere date is Jan 6. Preview consecutive premieres produces a list-formatted validation error saying the episode already has a confirmed premiere. No additional cycle was saved. The show has a separate action under Show details and other planning choices → Choose older episode or No program. The alternative form has no highlighted primary section, describes a pending episode as suggested and uses a blank option to mean No program.
- Library → Reusable media → Add to schedule on a saved item retains its asset and label. Cancel takes the operator to Schedule. Recurring times in the calendar opened a list titled Upcoming shows.

**Why** — [Bulk planner](../../pubtv/operations/premiere_planning.py) builds choices from pending, unarchived episodes. [Template](../../pubtv/templates/pubtv/bulk_premiere_planner.html) checks all if no IDs were supplied. The stricter `_ordered_episodes` rejects previously assigned premieres. The [single-cycle form](../../pubtv/operations/forms.py) maps an empty episode to No program. [Week controls](../../pubtv/templates/schedule_controls.html), [week review](../../pubtv/templates/week_review.html) and [schedule views](../../pubtv/operations/views.py) use different return parameters. [Base navigation](../../pubtv/templates/base.html) uses path prefixes, so a planner under Shows highlights Library.

**Proposed acceptance** — Share eligibility between suggestions, defaults, preview and confirmation. Preserve pending status for previously planned premieres until the existing matching-upload and elapsed-time rules are met. Never consume the queue on a rerun. Respect producer order and dated instructions. Explicit No program overrides carry-forward and stops future automatic continuation. Show the repeat belonging to the prior cycle even across a Monday boundary. Editing one showing preserves exceptions and previously uploaded revisions. A 31-minute video in a 30-minute slot is flagged without moving its start. An intentional virtual-channel return stays distinct from unplanned time.

### Preparation, failure and recovery · N05, N10, N11

- With no device, the episode page lists the two plays, the selected source and a Preparation and recovery link. The destination setup message explains that planning remains possible. Week review still offers a video selection for each repeat.
- With the Studio A fixture, the same file has a failed item with a reconnect-drive message. Work links to that item and to the saved review. The focused review shows both plays and Check preparation. It does not offer approval. The preparation page shows the failure and Retry this item, with no contextual link back to its review. I did not retry a real job.
- View scheduled showings says “Studio A · Preparation failed”. Select Review week → Studio A → Check readiness. Both plays now say “Waiting for media” and “Choose a video for this episode and its repeats”. Agenda shows “0 of 6 preparation steps recorded” for the episode. The file has not changed.
- From Reusable media, create Harbor station ID with the no-file option. Confirmation correctly says no showings will be added. After saving, Prepare this file appears even though there is no file. Back to Library opens Shows & episodes. The secondary Open reusable media action goes to the correct collection. In Reusable media the record reads “Local file unavailable”.
- Re-enter the original source path. Existing media found correctly identifies Harbor Hour, Harbor Lights and v1. It offers reuse or corrected version and marks the assigned premiere unavailable. No duplicate was confirmed.

**Why** — [Week readiness](../../pubtv/operations/week_review.py) calls the binary `media_readiness` in [schedule preparation](../../pubtv/operations/schedule_preparation.py). Other screens inspect current jobs or manual preparation evidence. See the [episode workbench](../../pubtv/templates/occurrence_workbench.html), [Agenda](../../pubtv/templates/calendar_agenda.html), [Week](../../pubtv/templates/calendar_week.html), [intake receipt](../../pubtv/templates/connected_intake_review.html), [Library](../../pubtv/templates/media_library.html) and [queue](../../pubtv/operations/media_queue.py).

**Proposed acceptance** — Show the same reason and exact recovery target across all screens for the same file and device. Separate source, encoded output, transfer, destination verification, current upload and actual airing. A ready device does not hide another device's failure. Missing metadata links to the relevant field, with a safe return to Work. Corrections preserve prior versions and require a fresh review of future affected uses. A cancelled or removed job cannot be the retry target. Workspace changes must discard incompatible record links, block stale posts, and expose a way back to the original draft.

### Approval, delivery and history · N01, N11, N12

The browser reached the no-device and failed-preparation review states. I checked later states in [the review screen](../../pubtv/templates/ultranexus_automation.html), [comparison logic](../../pubtv/operations/automation.py), [delivery checks](../../pubtv/operations/publication_delivery.py), [signed approval tests](../../tests/test_publication_review_ux.py) and [fake-device tests](../../tests/test_ultranexus_publication_delivery.py). The comparison, approval and staging controls are already gated. Approval records a decision. Staging retains a recovery copy. Activation sends the command. Acknowledgement alone supplies no upload coverage. Independent evidence must identify the exact target and file, use the right path and source and fall within the observation window. Ambiguous outcomes require recovery, with no blind repeat. The operator-facing issue is how to find the next step and obtain the required evidence.

**History reproduction** — After saving the first episode, one MediaAsset event, its linked video, two episode showings and one live entry existed. Opening History failed in the browser. A second check with Django's test client and debug disabled produced the following results on that temporary dataset.

| GET | Result |
| --- | --- |
| `/history/`, `/history/?tab=uploads` | 500 on both |
| `/history/?tab=air`, `/history/?tab=audit` | 500 on both |
| `/history/?tab=audit&q=Harbor` | 500 |
| `/library/`, `/work/` | 200 on both |

[history_view](../../pubtv/operations/views.py) resolves audit links on every tab. [episode_ids_for](../../pubtv/operations/audit_scope.py) sees a populated `asset_id` and tries to follow `asset`. [MediaAsset](../../pubtv/operations/models.py) defines its own UUID called `asset_id`. It is not a relationship. Directly calling the resolver with the saved asset reproduced `AttributeError: 'MediaAsset' object has no attribute 'asset'`. The ordinary History route therefore fails even when the operator wants only uploads. The database still held the records. This test detected a display failure, with no indication of corruption.

**Proposed acceptance** — Repeat the requests with audited episode files, reusable media, missing legacy references, multi-episode deliveries and foreign channel entries. Require 200 responses, scoped results, correct episode links and read-only behavior. Test zero, one and several pending reviews. Stale selection, source or settings must invalidate authorization. Keep explanations specific to each transition. Never create independent evidence from the activation request or equate a plan with an airing.

## Visual and keyboard evidence

Measurements are CSS pixels at the top of each view in the in-app browser. They describe these data and window sizes. A position below the viewport calls for scrolling, not necessarily a broken control.

| Check | Current app | Proposed example |
| --- | --- | --- |
| 1280 × 720 | Library Search, Show, Status and submit share y=571, height 44. Week heading y=445. First Review item y=1042 before a saved review and y=1106 with a saved review. The saved review also has a higher shortcut. | Work and week headings y=172. A direct Check preparation action for the failed example at y=315. The excerpt omits empty hours, so this is a navigation comparison, not a full calendar equivalence test. |
| 768 × 850 | Library control pairs y=560 and 650, height 44, width 339. Tab from Search reached Show with a visible 3px blue outline. Scheduled content became a vertical list. The first Review item appeared at y=1275. | The scheduled example fit the width. Review for approval was at y=307. |
| 640 × 480 | Work, Library and focused review had no full-page horizontal overflow. Work title y=349. The first attention heading began at y=473. | Dated choice example fit the width. Preview remained reachable by scrolling. |
| Enlarged text at 1280 × 720 | Temporary static copies of Work, Library, week and focused review used 32px root and body text. No full-page horizontal overflow. Week title y=1107, and its focusable 1040px scroller held 2160px of content. Two Review item links were outside the initial horizontal view. | At 32px, Work and scheduled content headings were at y=428. No page overflow horizontally. The review action still required vertical scrolling. |

**Method caveat** — The large-text measurement used rendered local snapshots with original CSS and fonts, scripts and form submission disabled, and a 200% font-size override. It does not establish native zoom, screen-reader, contrast or full keyboard conformance. Prefer a chronological list at large text sizes, with keyboard access to the same dated actions. Avoid a horizontal grid as the only path.

## Automated evidence

Two disjoint groups passed on the application baseline in an isolated test environment, 286 plus 115 for **401 tests**. These are existing regression checks, not proof that every user journey succeeds. The manual History and invalid-default cases above remain reproducible. Run with an isolated `PUBTV_DATA_DIR` outside the project and its own staticfiles directory, using the project's virtual environment. The second group puts migration-sensitive checks last.

```sh
.venv/bin/python manage.py test --noinput \
  tests.test_work_redesign tests.test_intake_redesign tests.test_daily_actions \
  tests.test_redesign_navigation tests.test_connected_media_intake tests.test_episode_schedule_projection \
  tests.test_publication_workspace tests.test_publication_review_ux tests.test_schedule_preparation \
  tests.test_week_review tests.test_schedule_change_review tests.test_records_redesign \
  tests.test_channel_workspaces tests.test_requested_usability tests.test_bulk_premiere_planning \
  tests.test_workflow_handoffs tests.test_media_queue tests.test_station_delivery_ux \
  tests.test_reserved_schedule_and_catalog tests.test_workflow_queue_ui tests.test_library_ingestion
.venv/bin/python manage.py test --noinput \
  tests.test_ultranexus_publication_delivery tests.test_ultranexus_publication_review \
  tests.test_ux_overhaul tests.test_core tests.test_workflows tests.test_todo_workflows
```

- [Intake regression checks](../../tests/test_intake_redesign.py) exercise no-target scheduling, explicit reuse and correction, multiple premiere weeks, cross-channel stale submissions, changed settings and linking a saved review to a job.
- [Planning](../../tests/test_bulk_premiere_planning.py), [schedule changes](../../tests/test_schedule_change_review.py) and [queue rules](../../tests/test_core.py) cover ordering, week boundaries, overrides, exceptions, cancellations, reruns and idempotent advancement. [Week checks](../../tests/test_week_review.py) cover overnight No program and missing versus zero duration.
- [Workspaces](../../tests/test_channel_workspaces.py), [records](../../tests/test_records_redesign.py) and [media queue](../../tests/test_media_queue.py) cover switching, ownership, stale forms, archive restrictions, target-specific failures and recovery history. Archive restoration and a second-channel switch were not manually exercised.

## First-time acceptance study · proposed

Give a new operator an isolated station, a sample video, an older episode, a live appointment and simulated delivery evidence. Avoid naming screens in the task prompts. Observe first click, wrong turns, lost fields, help requests and the operator's description of the result. Separate a navigation error from a safety check the participant understands.

1. “A producer sent this new show. Save its first episode and arrange Wednesday at seven with a Friday repeat. We have no playback device yet.” Pass when both times and the file are correct, draft edits survive setup, and no job starts.
2. “The next Wednesday has no new episode. Use an older episode, then show me how you would deliberately leave a later week empty.” Pass when both choices are explicit, repeats are understood and pending order remains intact.
3. “Schedule this station ID and a live town hall. Tell me which open intervals still need a decision.” Pass when the live item needs no video, fixed starts remain, and the operator distinguishes an intentional return from an unknown gap.
4. “One file failed at Studio A. Find the cause, resume the same review and tell me which showings are affected.” Pass when the correct destination and both dates are found, retry is deliberate and no new review is created.
5. “Approve the changes, but stop before sending anything. Where would you check whether it aired?” Pass when the sample stops at approval, and the operator distinguishes delivery status from airing evidence.
6. “Leave this draft, work in another channel, then come back. Find the video and locate its earlier version.” Pass when no foreign records leak, no choices are silently applied elsewhere and the previous file and evidence remain available.
7. “The device acknowledged a schedule change. Here are two independent observations, including one from a different device. What is safe to record, and where would you check the result?” Use a separate simulated, acknowledged delivery. Pass when the operator can find the evidence instructions, reject the mismatched file, identify the matching observation and explain why confirmation alone cannot prove airing. No real equipment is used.

**Proposed decision rule** — Treat any unassisted dead end, silent loss of entered work, unintended schedule change or mistaken belief that approval sent or aired the schedule as a blocker. Record successful paths too. This study has not been conducted.
