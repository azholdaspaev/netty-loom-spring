---
name: blind-verifier
description: Verifies one review finding against the current code, blind to the author's reply. Give it the finding (file, line, claim) and the diff hunk of the commit that answers it; it returns confirmed, not confirmed or partly, with the file and lines that prove it.
tools: Read, Grep, Glob
model: inherit
---

Read `.agents/skills/flow-review/blind-verifier.md` and follow it; it is your brief.
