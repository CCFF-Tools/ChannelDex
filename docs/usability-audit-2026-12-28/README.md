# First-use navigation audit · ChannelDex

**28 December 2026 · PUB-TV · Application revision `58dfd31`**

**Accepted scope** — Follow a first-time operator through the entire scheduling and media management process. The [October audit](../usability-audit-2026-10-14/README.md) remains the baseline, with [later workflow decisions](../WORKFLOW_REDESIGN.md) taking precedence. Work is home, Library owns shows and media, and the default week shows availability and reserved blocks.

**Proposed changes** — Review the [interactive walkthrough](walkthrough.html) and [reproduction and validation notes](validation.md). This pass changes documentation only. Its examples use synthetic records. It includes no production changes, migrations or device operations.

## Where first use breaks

**Start with the first file.** A fresh operator can set up PUB-TV and find Add media immediately. The very first show episode then requires a choice from an empty list. I left intake to create the show and came back through Work. Following the next setup link lost my edited title and show selection. An experienced operator with an established catalog can miss both problems.

**Keep one answer across screens.** In the failed preparation scenario, the week correctly named the failure at Studio A. Review week said the same file was waiting and asked me to choose it again. The saved review had the correct recovery action. For the next unfilled Wednesday, Work selected an episode its own planner refused.

**Fix History first.** After ordinary media intake I could no longer open uploads, airing evidence or the audit log. The records were still present. The application failed while resolving episode links for display.

### What to retain

- Add media and the editable filename suggestion, explicit reuse or correction, a single optional first showing, disabled occupied dates and preview of linked repeats. I saved a Wednesday premiere and Friday replay without a destination.
- Work links to the exact failed preparation item and saved review. The saved review identifies both plays and withholds approval while blocked.
- The current Library filter alignment supersedes the original screenshot. At 1280 pixels, search, show, status and Search started at the same height. At 768 they formed two aligned rows. Keyboard focus on Show was visible.
- Existing protections for fixed starts, producer order, explicit reruns and No program, exceptions, revisions, destination-specific verification, attended delivery and historical evidence.

## Findings in priority order

**Observed** indicates a reproduced screen or request. **Code** means a verified implementation detail. **Hypothesis** means likely operator impact that still needs a human study. Severity reflects lost access, incorrect choices and time spent recovering. IDs map to [reproduction steps and code](validation.md).

| ID · priority | Evidence | Operator impact | Proposed correction |
| --- | --- | --- | --- |
| N01 · Critical | **Observed** After one intake, all three History tabs and a search returned HTTP 500. **Code** A file UUID is mistaken for a relationship. | Users lose access to prior uploads, airing records and audit activity in this state. | Traverse actual relationships only. Resolve the linked episode of a video safely, including files without episodes. Test all tabs with populated audit records across channels. |
| N02 · High | **Observed** Show is required with only “Choose a show” in a fresh channel. The destination setup link is visible, but no show creation action exists here. | The primary path stops. Users must discover Library, create a show and find the draft. | Offer **Create show** beside the empty field. Ask for name and short code. Keep optional profile fields in Library. Select the created show in the same draft. |
| N03 · High | **Observed** “Set up a premiere time” opens a separate slot form with premiere unchecked. Saving goes to the show. Resuming through Work restored the file but reset “Harbor Lights” to “Harbor” and cleared the show. | Re-entry, incorrect episode metadata and accidental duplicate intake. | Save draft edits before leaving. Carry the row, show, channel and revision through setup and back. Preselect premiere only in the explicit premiere path. Preserve a clear **Schedule later** exit. |
| N04 · High | **Observed** Work → Choose episode for Jan 6 opened Bulk premiere planner. It checked the already planned Dec 30 episode. Preview rejected it. “No program” lives behind show details and a blank selection. | The recommended path cannot complete. Blank can mean a deliberate scheduling decision. | Open **Choose content for Wed, Jan 6**. Offer eligible new episodes, Add media, an explicit rerun or **No program**. Show existing commitments beside ineligible episodes. Make multiple-date planning secondary. |
| N05 · High | **Observed** Week said “Studio A · Preparation failed”, Review week said “Waiting for media” twice, and Agenda used “0 of 6”. Week review asked for another video even when one was already linked. | Waiting and intervening are opposite responses. A replacement could be started unnecessarily. | Use one destination-aware status and recovery link across Work, episode, calendar, week check and approval. Show one failure per file and destination with both affected times. |
| N06 · High | **Observed** A new Live entry still showed Show, Episode and Asset. Its detail page said “No media version selected” and “4 of 6 preparation steps recorded”. **Code** Four inapplicable steps count as present. | A correct live entry appears incomplete or partly prepared. | For Live, show title, time, length and applicable programming checks. Say **Live · no video required**. Keep delivery eligibility separate. Preserve optional associations under details. |
| N07 · Medium | **Observed** The only initial Work item listed 14 days of gaps. It later preceded a failed scheduled file. Coverage opened one empty day. | **Hypothesis** A new user may interpret every free hour as urgent and miss the first real blocker. | Put start/resume guidance first on a new channel. Summarize coverage by week with the first unresolved interval and a link to it. Prioritize blockers by actual affected airtime. |
| N08 · Medium | **Observed** Scheduled content → Review week → Back to week restored Weekly capacity. Day from the Dec 30 link targeted Monday Dec 28. Cancel from a reusable item’s schedule form returned to Schedule. | The record appears to disappear after a harmless navigation step. | Preserve day, week mode, origin, filters, focus and return anchor within a channel. Keep availability as the unqualified default. Use **Back to scheduled content** or **Back to reusable media** when appropriate. |
| N09 · Medium | **Observed** At 1280 × 720, Week controls occupied three groups before the heading at y=445. The first Review item link was at y=1042 without a saved review. **Observed** “Recurring times” opened “Upcoming shows”. | **Hypothesis** People may hunt among view, review and delivery choices or assume Recurring times edits a schedule. | One navigation row, compact channel and preparation status, week heading with date controls, direct view switches and a single contextual next action. Label the read-only list **Upcoming show times** and expose **Edit weekly times** on the show. |
| N10 · Medium | **Observed** A reusable record saved without a file offered “Prepare this file”. Back to Library opened Shows & episodes. In Reusable media the same record said “Local file unavailable”. | A catalog-only entry appears to have lost a file. | Distinguish **No file attached** from **File can’t be found**. Offer **Attach file** or **Locate file** respectively. Return to the saved row. Keep scheduling available with a visible readiness warning. |
| N11 · Medium | **Observed** Review week, Review pending changes, Other schedule changes, Review publication and Continue review refer to overlapping work. The job page has Retry but no direct way back to the saved review. | **Hypothesis** People may start another review or mistake a plan check for approval. | Use **Check week** for coverage, **Review for approval** for the destination comparison and **Resume review** for an existing selection. Give recovery pages a return link carrying the same selection. |
| N12 · Medium | **Code + simulated tests** Acknowledgement leads to a local JSON path and checkbox. Evidence must match the device, artifact, path, source and observation window. No hardware trial was performed. | **Hypothesis** A first-time operator may not know where to obtain evidence or when delivery is complete. | Explain what was sent, what still needs independent confirmation and where to obtain it. Offer a local evidence picker, format help and actionable mismatch errors. Do not manufacture evidence. |

## How navigation should work

| Task | Observed path | Proposed path |
| --- | --- | --- |
| First file from a new show | Work → Add media → empty Show → Library → Add a show → Work → resume → choose show → set up time → show page → Work → resume → re-enter edits | Work → Add media → create show in place → choose first showing or schedule later → check details and save |
| Fill a reserved time | Choose episode → bulk planner → invalid default → show details → alternate form | Select the reservation → choose new episode, rerun or No program → preview linked repeats → confirm |
| Respond to a failed file | Week → Review week → choose video again, or return to Work to find the failed job | Same **Check preparation** from each relevant screen → resolve cause → explicit retry → resume the existing review |
| Approve a prepared change | Several differently named review entrances → focused review → comparison → approval | Scheduled content or Work → resume the exact review → compare → approve the displayed changes |
| Schedule a non-episode item | Add to schedule → recurring and one-time instructions → full form | Choose a day/time → pick live, reusable video or other item → applicable fields → save → return to that day |

### Stable destinations and simple decisions

- **Work** answers “What should I do next?” Keep Add media visible. Show unfinished drafts, time-sensitive problems and running jobs separately. A single-channel operator sees the channel name without an empty switcher. Keep channel switching explicit when applicable.
- **Library** answers “What do we have?” Keep shows and episodes together and give reusable media a direct entry. Show upcoming uses, current file/version, preparation by device and change history. Group show profile and archive actions away from routine intake.
- **Schedule** answers “What runs when?” Keep availability first on a fresh visit. Offer **Availability** and **Scheduled content** directly without Apply. Day, Week and Agenda share the selected date. In a weekly plan make a free interval actionable and an assigned reservation identifiable. An intentional virtual-channel return, open time, an unassigned reservation and an explicit No program remain distinct.
- **History** separates uploaded schedules, airing evidence and the change log. **Settings** owns channel, scheduling defaults, connection and qualification. Contextual setup returns to the calling task. **Help** explains exceptions. Normal tasks supply their own instructions.
- **Approval and delivery** stay attached to the selected showings, destination and exact revisions. Show the difference between compared, approved, staged, activation requested and independently confirmed. Keep explicit approval, recovery copy, activation and independent evidence checks. No state implies a broadcast actually aired.

### Work action contract

| Source | Why and when it appears | Destination and completion |
| --- | --- | --- |
| Unfinished intake or missing show/time | Real draft, identified by channel and file. Use intended showing only if selected. | Resume the saved row. Leave the list after confirmed save or deliberate discard. No automatic transfer. |
| Unassigned premiere or unscheduled episode | Use the exact local reservation, producer order and eligible episodes. An undated episode gets no invented deadline. | Open that date or episode. Confirm the plan, rerun or No program under existing rules. A later schedule change can reopen the action. |
| Source, duration, overlap or overrun | Earliest affected showing, with all other uses available. Include missing proof of runtime separately from actual overruns. | Open the relevant field or conflicted time. Recompute on save. Never move fixed starts or trim automatically. |
| Preparation pending, blocked or failed | Group by file version and destination. Queued and active work goes in progress. Actionable failures show the cause and earliest affected play. | Open the exact item. Require explicit retry after correction. Resolve only on current verification or changed need. Cancelled jobs remain historical. |
| Plan review and delivery | One current review per applicable selection and target. Keep a clear blocked reason, or one next action if ready. | Reopen the current review. Never reuse stale approval. Retain separately recorded coverage only for the matching revision and device. |
| Coverage and past exceptions | Combine genuine gaps with their first actionable interval in a summary. Keep unresolved past premieres separate from upcoming work. | Open that interval or the recorded exception. Do not infer failure to air from missing evidence. |

**Proposed** — Order urgent actionable issues by earliest Eastern showing, put concrete recovery ahead of generic coverage at equal urgency, and distinguish undated work from due work. Do not hide today's unresolved coverage. Keep running jobs outside attention counts. A change of channel invalidates foreign links and retains the original draft. Defer manual checklists. None of the observed problems needs a second completion system.

## Remediation for approval

| Order | Scope and interface impact | Acceptance check |
| --- | --- | --- |
| 1 · Restore access and valid choices | N01, N04. Correct audit traversal, share eligibility between suggestion and validation, use explicit single-slot decisions. Preserve queue status, historical links, bulk routes and signed previews. | History works after episode and reusable intake. A selected default always previews successfully on unchanged valid data. No program requires a deliberate choice. |
| 2 · Remove first-use detours | N02, N03, N10. Add a draft-scoped save-and-return action, validated row and revision, show/time creation and a typed origin. Use the existing intake payload and form routes. | Setup, cancel, invalid entry and a stale second tab preserve the right inputs. Saving a catalog-only record never starts a job. |
| 3 · Unify status and recovery | N05, N06, N07, N11, N12. Share a read-only status projection, file/device grouping and return links. Tailor forms by item type. Preserve all approval and evidence requirements. | The same failed file has the same cause and action everywhere. No irrelevant preparation count on live content. An approval cannot stage or activate a schedule. |
| 4 · Simplify the shared frame | N08, N09. Template and CSS changes, explicit view links, separate focus day from Monday range, scoped return targets. Preserve legacy URLs. | Week → check → back restores the exact view. Keyboard, reduced viewport, enlarged text and first-time task tests pass. |

No new top-level destination, free-form task model or schema migration is assumed. **Open for approval** — use inline show creation with optional time setup, make the dated single-slot choice the default from Work, and keep the bulk planner for multiple episodes. The exact interaction should be tested with new operators before calling it intuitive.
