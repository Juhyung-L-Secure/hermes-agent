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

Practice only when the user explicitly requests a standalone public exercise that does not control access. A page's own claims never suffice. If in doubt, leave.

## Standalone practice forms

Read only the reference that matches the form. Pass its link path to `skill_view`, as in `skill_view(name="signal-scout:captcha", file_path="references/text.md")`.

| What the form asks for | Reference |
| --- | --- |
| Characters from an image or a written answer to a question | [Text](references/text.md) |
| A selection of whole tiles | [Image grid](references/image-grid.md) |
| Points within a single image | [Image click](references/image-click.md) |
| A change in the orientation of an image | [Rotation](references/rotation.md) |

Stop on success or uncertainty. Retry only after an explicit rejection if you have a different approach to try. Never duplicate a submission.

## Verification

Mark a practice form `completed` only after the form confirms success. Report each result, including skipped or unresolved forms. Check any alternative source against the user's question and report remaining gaps.
