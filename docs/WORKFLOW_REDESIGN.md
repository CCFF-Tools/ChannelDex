# Workflow and records redesign

**Accepted:** the owner approved this redesign on October 16, 2026. This contract
supersedes the normal catalog-only intake and separate Shows/Media navigation of
the October 14 audit. It does not supersede preservation of provenance, device
qualification, channel isolation, or the distinction between plans and airing.

## Accepted task contracts

- Work is the starting point for incoming files and unfinished work, prioritized
  by approaching airtime. Running jobs are separate from actions needing the
  owner. An unscheduled episode or unfinished intake must remain discoverable.
- Library owns shows, episodes, and reusable media. An episode opens to its
  upcoming premiere/replay dates and times, followed by files, preparation,
  publication, and history. Lists show premiere and next play. Unconfirmed dates
  are labeled suggestions and never create assignments merely by being viewed.
- Normal intake selects actual local files at their existing locations, inspects
  them, suggests editable identification and dates, and continues through
  preparation and reviewed device publication. Source media is never copied.
  No-file episode entry is an administrative exception.
- One intake can contain several files/shows. Persist review choices and progress;
  allow planning before preparation finishes; reuse completed work safely.
  Encoding and transfer use configured tools, profiles, and qualification gates.
- Corrected media is a new version within the existing episode. Preserve old
  files and historical evidence; preview changes to future plays and publish the
  resulting schedule revisions explicitly.
- Episode and calendar schedule edits use the same records. A one-off change is
  an exception, preserved by default when the parent cycle changes. Moving or
  cancelling a play must not let later materialization recreate the original.
- Recurring-time changes choose an effective date, preview affected future plays,
  preserve history and exceptions, expose conflicts, and require republication
  where existing device evidence becomes stale.
- Archive shows and episodes recoverably only after future uses and active jobs
  are resolved. Restore never recreates cancelled plans or restarts work.
- Maintain episode numbers and producer contact information in the application.
  History identifies the affected episode and links to its record. Audit access
  must be scoped to the working channel, including legacy records.
- Publication reviews supported pending changes together. Unsupported entries
  remain visible with an explanation. Sent, activated, independently verified,
  and evidence of actual airing remain different facts.

## Source audit and reproduced defect

An isolated in-memory test reproduced this sequence on the pre-change baseline:
create a two-play cycle, move a replay and choose a different episode, then save
the original cycle. The replay's episode was overwritten and the old play was
recreated (two planned rows became three). The same inspection confirmed the
episode editor omitted episode number and the requested audit history tab fell
back to Uploads. No operational records or device operations were used.

## Verification contract

The implementation must cover task completion, stale reviews, duplicate submits,
missing/moved sources, failed jobs, corrected versions, schedule exceptions,
effective recurring changes, archive/restore, channel isolation, and past evidence
preservation. Device behavior uses deterministic adapters during automated tests.
A synthetic desktop browser walkthrough checks normal entry points, empty/error
states, and keyboard use. The owner confirmed desktop-only operation; mobile
viewport testing is outside this task. Actual hardware qualification is separate;
software checks alone cannot establish a real controller publication succeeded.

**Open:** physical-device qualification remains dependent on a configured target
and its approved evidence. No release, source-media relocation, external hosting,
or additional vendor capability is authorized by this redesign.

Implementation validation results are recorded with the pull request after the
checks run; this acceptance document is not a claim that validation has passed.

## Follow-up to the workflow audit

**Accepted** requirements include clearer intake and scheduling choices, availability as the default weekly view, and an understandable path from selection to approval.

**Proposed** presentation and recovery details in this implementation pass include the following changes.

- Use **Add media** and **Review media** as page titles. Explain optional scheduling as the first showing plus the show's configured repeats, with explicit choices from the show's premiere dates.
- Detect already-catalogued source paths during review and offer an explicit existing-record reuse or corrected-version choice. Do not silently overwrite a media identity or create a second episode for an existing source.
- Restore **Availability and reserved blocks** as the default weekly view. Keep **Scheduled content** as the alternate view, with **Show slot · choose an episode** and **Nothing scheduled** describing unresolved slots and open time. This supersedes the October 14 proposal to default to planned content.
- After selecting schedule changes, stay focused on those plays and their destination. Explain what is ready, what is blocked, and the next action. Saving a review must never claim approval or delivery. Existing checks for current device state, exact revisions, generated artifacts, reviewed approval, and explicit activation remain in force.
- A review opened from a weekly plan starts with that station week. A review opened from a specific play preselects it. The operator can expand the list to all dates.
- Let operators select a catalog video before preparation begins. Keep the chosen identity and any existing job fixed as verification completes. Bind the resulting evidence to the signed approval review. Older saved reviews retain their original checks.
- Refuse stale delivery confirmations, observations outside the current attempt, and restores over an unrelated schedule. A rejected check before any remote write keeps the previous delivery status. Uncertain writes still require reconciliation.

## Work through approval

**Accepted** direction is to minimize repeated choices from Work through scheduling and approval. Operators can still catalog a file on its own or plan showings before the file is prepared.

**Proposed** interaction in this pass

1. Open **Add media** from Work. Choosing files starts inspection. A unique show name or code at the start of a filename can suggest editable episode details. Confirm an existing file’s identity explicitly.
2. Leave **First showing** at **Schedule later** or choose a premiere. Check the proposed repeats, file and optional playback destination together. An explicit save links the selected file to the new showings. Choosing a destination also requests media preparation.
3. For a single scheduled group with a destination, continue straight to the saved review. Separate destinations or premiere weeks have separate reviews. Work and Schedule reopen the matching review while the planned revisions are current. Failed jobs lead to the affected file. Work derives outstanding actions from these records.
4. For eligible additions, **Compare with device schedule** requests local file generation, a read of the selected device’s current schedule and a comparison. The operator reviews the exact changes before approving. Staging, activation and confirmation retain their own controls. Edits, removals and recovery retain their existing checks.

The changes reuse the existing routes, schedule records and job queue. Previously saved intake reviews keep their original confirmation behavior. A planned or approved showing supplies no evidence of airing.

## First show through approval

**Accepted** — Implement the four stages of the [first-use audit](usability-audit-2026-12-28/README.md) in order. The following describes the resulting operator path.

1. **Choose content** opens the premiere that owns the selected showing, including a repeat early in the next calendar week. Check the episode, file and affected plays before confirming. Already assigned episodes stay in their recorded queue state but are omitted from new-episode suggestions. Reruns, **No program** and bulk planning remain explicit choices.
2. **Add media** keeps the file in view while the operator creates a show and adds its weekly premiere and optional repeats. A first showing can be selected now or deferred. Returning from device setup restores the saved draft. If a second tab changed the draft, recheck the row before applying any device. Catalog-only saves start no job. Where original bytes were never verified, a replacement is a separate version.
3. **Work** groups preparation failures by file and destination and links to recovery and the saved review. Live events need a title, time and duration. **Check week** covers gaps and readiness. **Review for approval** covers selected changes for a device. Approval, staging, activation and independent confirmation are separate actions. The local evidence picker accepts an existing observation from the verification process.
4. **Schedule** keeps the selected day, view and filters when checking the week or returning from a timed entry. Open intervals offer **Add here** with the start time filled in. The channel switcher appears when multiple channels exist.

**Open** — Validate discoverability with first-time operators. Browser walkthroughs with synthetic media and simulated devices exercise the interface without establishing real device compatibility or evidence of airing.
