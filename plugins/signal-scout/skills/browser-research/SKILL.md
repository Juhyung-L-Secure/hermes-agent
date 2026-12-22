---
name: browser-research
description: Discover source pages for browser research.
---

# Browser Research Skill

Find and assess source pages with Scout's browser. These preferences guide research strategy and allow judgment and user overrides.

## When to Use

Scout missions that use webpages as evidence.

## Prerequisites

An active Scout browser binding with the `browser_scout` tool.

## How to Run

While gathering evidence across sources, track the question in one `todo` item. If the user sets a target, start its `content` with the question and `0 of N sources` or `0 of N sites`. Skip placeholders for sources you haven't found.

## Quick Reference

To find new sources, prefer Google's visible search form. If you start on a blank page without a supplied URL, use `navigate` to open Google's homepage. You can also navigate directly to user-supplied URLs or revisit pages.

## Procedure

- Submit your query through the visible field and use `click` to follow relevant links in the current snapshot. Prefer this route over constructing search URLs or guessing page addresses.
- If the engine shows a challenge, blocks access, or is unusable, leave it. Try another accessible search form or use the links or search box on a relevant site's homepage. If you change course, `activity` can explain why and what you're trying next.
- Ask what the page you reached lets you answer. Use relevant facts even from a partial page or a redirect destination. Treat search results and general topic matches as leads.
- As you read, update the same `todo` item's `content`. Before counting a source, add its name, the specific facts you observed and what they answer. Keep earlier notes. Omit sensitive details and raw page content.
- Count distinct sources with supporting notes. Count each site once if the user wants different sites. If a page is missing, blocked or offers only clues, leave the count unchanged and follow a promising link or look for a replacement when possible.

## Pitfalls

A route map can show where a ferry runs. To explain why service stopped, a useful note would be "Port notice says high winds halted crossings."

These instructions do not independently enforce website effects or guarantee model compliance. Browser validation and isolation still apply.

## Verification

For interactive tasks, note the control's state and the displayed result before and after the action.

Before answering, check each claim and the count against your notes for this request. Verify unsupported details or omit them. Label inferences and explain which facts support them. Compare source authority and state conflicts or gaps.

Keep your notes when updating the `todo` item. Mark it `completed` when you can answer the question and have met any source target.

Give findings, conclusions and useful recommendations without citations or a source list. Name the specific products you compare. Keep source names in your notes. If the user requested a number of sources, report the verified count and any shortfall in prose.
