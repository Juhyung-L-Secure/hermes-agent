# Check types throughout Scout

Developers should be able to read a signature and know what they can pass and what comes back. For example, `decide(facts: RequestFacts, previous: BrowserUse) -> TriageDecision` keeps the existing decision order and public result. A mistaken call with swapped arguments should fail a static check. The user requested stricter typing. I chose to include Scout tests and development tools as well as the plugin and Docker scripts.

## Scope and decisions

- Follow [IN_002](plugins/signal-scout/specs.json) for the local developer check. Preserve BT_001 through BT_007, the [browser contracts](plugins/signal-scout/browser_tools/specs.json), [mission contracts](plugins/signal-scout/missions/specs.json), [security contracts](plugins/signal-scout/security/specs.json), [reports](plugins/signal-scout/reporting/specs.json) and [improvement workflow](.agents/skills/improve-scout/specs.json). Keep the Hermes source, public commands, data on the wire, error handling, test scenarios and credentials unchanged.
- Use the repository's pinned Ruff annotation rules and ty checker. Keep Python 3.11 compatibility. Infer local variables where their types are clear. Type every function's parameters and return, including private helpers and test fixtures. Python supplies the receiver type for ordinary instance and class methods.
- Use existing domain classes, precise collection elements, callback signatures and typed records beside their producers. Keep dynamic input at the edge. Use type-only imports to avoid runtime cycles. Preserve import-time behavior for isolated Docker modules and dynamically loaded dataclasses. Avoid blanket suppressions, pervasive dynamic types or validation added only for the checker.

## Order and proof

1. Record the baseline. Run the triage and mission tests. Confirm that the proposed type check detects missing signatures and a caller passing the wrong domain object. Check the tool against a working import and a broken one.
2. Type the browser facts, commands, action results and recovery paths. In parallel, type mission, reporting and provider boundaries, and migrate test fixtures and callers. Split work by file ownership. Keep test discovery and assertions intact.
3. Type host commands and verification tooling. Check dynamic imports using the same names Scout uses. Run each check over all Scout sources, including new files.
4. Review the combined diff and compare test results with the baseline. Run the Scout test runner and targeted offline Docker checks with the assigned worker. Check spec links separately. Investigate any new failure before declaring completion.

# Use viewport screenshots for mouse input

Scout needs to operate visible controls such as a drawing surface that have no useful element reference. The user wants these six actions grouped as vision actions and requires a screenshot first. Keep the existing browser tool, reference clicks, keyboard, scroll, screenshot and compact snapshot intact. No new browser service, model call, site-specific behavior or Hermes core change is needed.

## How a gesture works

- An automatic navigation screenshot or an explicit screenshot supplies the viewport image, its pixel width and height and a view ID. A text snapshot cannot authorize a gesture. Omit the ID when the model receives only text, including after a provider rejects image input. Prefer an element reference when it identifies the control.
- Use the ID with one gesture. The pixel origin is the top left of the PNG. Supply `view,x,y` for `mouse_move_xy`, `mouse_click_xy` and `mouse_down`. For `mouse_drag_xy` add `to_x,to_y`. For `mouse_wheel` add signed `delta_x,delta_y` in CSS pixels. Use `mouse_up` with `view` to release at the last confirmed position. Fields follow the tool's existing string convention. Use the primary button.
- As engineering defaults, enable each action in the shipped policy and keep missing permissions blocked. Require screenshot permission and respect click and scroll restrictions. Require permission to release before starting a hold. Reuse the image only for moves and release during that hold. A new gesture needs a fresh screenshot. A rejected proposal that sends no input can be corrected.
- Verify the selected document and visible viewport before acting. Scale PNG pixels to browser coordinates. A moving page can still change what is under a point. Prefer observed element clicks for identity-sensitive actions. Never replay an interrupted gesture or silently release on a different page.

## Implementation and checks

Follow [browser action specs](plugins/signal-scout/browser_tools/specs.json) AG_011 and AG_012 alongside AG_001, AG_002, AG_006, AG_008, AG_010, BR_003 and BR_008. First check that the tool accepts a well-formed proposal and rejects missing evidence or invalid pixels before input. Wire both screenshot delivery paths to the same view identity. Carry acknowledged holds across accepted requests and include the incoming press in interruption handling. Verify the lifecycle with fault injection and exercise trusted events and visible effects on a controlled page in Chromium, including scaled screenshots. Run existing browser and observation regressions and check all linked tests separately.

The browser fixture checks scaling against the PNG and the actual mouse events Chrome delivers. A separate retry test checks the outgoing requests when a provider drops image support.

# Control a Scout mission from Discord

Run one opt-in controller alongside the existing foreground launcher. In AI Lab, anyone who can use the configured channel can start, stop or redirect research and see the current tasks. The operator chose channel access without a separate role or user list. The existing command line, saved reports and periodic and final Discord delivery remain available independently.

## What the user sees

- Open the bot's live task board or use `/scout status`. The bot stays online while idle. The board shows what Scout is doing and the latest native tasks. A completed task list alone cannot declare a mission successful.
- Submit a complete request with `/scout start` or the Start form. The controller owns only the mission it launched. Stop requests go through the normal cancellation and cleanup path.
- Submit a revised goal with `/scout change` or the Change form. Scout distinguishes a waiting change from an applied one. The new goal replaces the research request in this mission. The browser, conversation, evidence and remaining limits carry over. A result for the old goal cannot approve the new one.
- The existing report channel is the default. The operator can select another control channel in the same server. This choice avoids requiring another channel for a single-person server. The bot uses Discord's Gateway, so it needs no public incoming endpoint.

## Delivery and checks

1. Verify the existing CLI on the merged source and keep it usable without Discord dependencies. Check both the reporting tests and the controlled Docker cases.
2. Connect a single owned launcher process to the bot. Exercise start, status, concurrent commands, stale controls, cancellation and cleanup with an offline transport. See [mission contracts MI_042 and MI_043](plugins/signal-scout/missions/specs.json).
3. Deliver goal changes at a safe research boundary. Test native steering, late changes during review, compaction and the original budget under [MI_038, MI_039, MI_040 and MI_044](plugins/signal-scout/missions/specs.json). Preserve both goals in the saved report.
4. Feed native task revisions into a single edited image and test the actual Discord command and message payloads. Check empty, busy, long and final states, slow or failed edits and separate report delivery under [RP_030 and RP_037 through RP_042](plugins/signal-scout/reporting/specs.json).
5. Run the controlled launcher with the real browser and fixture inference. Inspect the PNG, review the linked assertions and run the standalone spec checker. Test without posting to the live server. Installing or starting the listener in AI Lab is a separate operator action.

The bot uses the existing checkout token and assigned worker environment. It never gives the model a Discord tool. Commands work only in the configured channel. Another member with channel access would have the same mission controls. A disconnected bot cannot accept commands. Manual missions and resuming after a host crash remain outside this change.
