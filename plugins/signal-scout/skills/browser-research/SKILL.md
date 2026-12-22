---
name: browser-research
description: Discover source pages for browser research.
---

# Browser Research Skill

Find and assess source pages with Scout's browser. These preferences guide research strategy and allow judgment and user overrides.

## When to Use

Scout research missions needing source discovery.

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
- When the user asks for sources, use one `todo` item per requested source. Complete it only after reading relevant material on the page. In the item, name the site and briefly state one specific public fact you learned. Omit sensitive details.
- Count each source once. If the user asks for different sites, count each site once. Partial pages and redirect destinations count when they provide relevant evidence. A successful action or search result alone never counts. Exclude missing, blocked, unrelated and duplicate pages.
- Keep unmet source items open and look for replacements when possible. Compare claims and source authority. Explain any conflicts or gaps.

## Pitfalls

These instructions do not independently enforce website effects or guarantee model compliance. Browser validation and isolation still apply.

## Verification

Check your conclusions and source count against what you observed for the current request. For interactive tasks, note the control's state and the displayed result before and after the action.

Give findings, conclusions and useful recommendations without citations or a source list. If the user requested a number of sources, report the actual count and any shortfall.
