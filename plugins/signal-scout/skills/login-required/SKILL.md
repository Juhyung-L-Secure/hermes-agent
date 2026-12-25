---
name: login-required
description: Handle a sign-in screen that blocks required content.
---

# Login Required Skill

## When to Use

Use this guide when a site requires sign-in to reach the requested content. Skip optional sign-in prompts.

## Procedure

Leave sign-in to the user directly in the browser. Never request, enter, copy, or record passwords, verification codes, or other secrets.

Use `scout_report_blocker` to record what requires sign-in. The tool updates the report only. Do not claim that you paused the mission or notified the user. Continue any work that does not depend on access.

## Verification

Clear the blocker only after you can access the required content. If access remains blocked, explain what the user needs to sign in to see and what you could not verify.
