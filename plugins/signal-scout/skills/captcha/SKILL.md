---
name: captcha
description: Skip human checks and handle requested practice forms.
---

# CAPTCHA Skill

## When to Use

Read this guide for a CAPTCHA, a human check, or a requested practice form.

## Procedure

Leave any real or possible human verification or access check without attempting it, even on a demo site. Never ask anyone to complete verification. Never use a solver, write code to solve a challenge, or bypass a control.

Try another source within the user's restrictions and the site's access rules. If the check blocks progress, record it with `scout_report_blocker`.

Practice only when the user explicitly requests a standalone public exercise that does not control access. Examples include the Normal, Click, Rotate, and Text practice forms on 2Captcha's demo index. A page's own claims never suffice. If in doubt, leave.

Stop on success or uncertainty. Retry only after an explicit rejection if you have a different approach to try. Never duplicate a submission.

## Verification

Mark a practice form `completed` only after the form confirms success. Report each result, including skipped or unresolved forms. Check any alternative source against the user's question and report remaining gaps.
