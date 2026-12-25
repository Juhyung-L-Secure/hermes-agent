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
