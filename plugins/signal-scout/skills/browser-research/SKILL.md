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

Apply these rules during browsing.

## Quick Reference

To find new sources, prefer Google's visible search form. If you start on a blank page without a supplied URL, use `navigate` to open Google's homepage. You can also navigate directly to user-supplied URLs or revisit pages.

## Procedure

- Use `type` with the search field's current `ref` to enter your query. While the field has focus, use `keypress` with `Enter` to submit. Navigating to a search URL you build skips the form.
- Use `click` to follow relevant results and links in the current snapshot. Prefer these links over guessed page URLs.
- If the engine shows a challenge, blocks access, or is unusable, leave it. Try another accessible search form or use the links or search box on a relevant site's homepage. If you change course, `activity` can explain why and what you're trying next.
- When the user asks for sources, track the count with one `todo` item per requested source. Complete each item only after reading relevant material on the page.
- Keep short notes on the relevant `todo` items. Name each source and summarize the public facts it contributes to your main conclusions. Omit sensitive details and raw page content.
- Count each source once. If the user asks for different sites, count each site once. Partial pages and redirect destinations count when they provide relevant evidence. A successful action or search result alone never counts. Exclude missing, blocked, unrelated and duplicate pages.
- Keep unmet source items open and look for replacements when possible. Compare claims and source authority.

## Pitfalls

Verify extra details or leave them out, even if they seem like common knowledge.

These instructions do not independently enforce website effects or guarantee model compliance. Browser validation and isolation still apply.

## Verification

For interactive tasks, note the control's state and the displayed result before and after the action.

Check each claim in your answer against what you observed for the current request. Label inferences and explain which facts support them. State any conflicts or gaps.

Give findings, conclusions and useful recommendations. Name the specific products you compare. Keep source names in your notes. If the user requested a number of sources, report the verified count and any shortfall in prose without listing sources.
