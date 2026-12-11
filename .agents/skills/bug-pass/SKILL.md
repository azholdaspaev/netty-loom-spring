---
name: bug-pass
description: First-pass pull request review for correctness bugs, each finding carrying a concrete failure scenario. Use from flow-review, before maintainability-pass.
---

# Bug pass

`CLAUDE.md` § Code Review sets this pass's contract; rule 6 of § Guidelines is the one to quote.

## How to look

- read the diff, then the whole file each hunk sits in, and the callers and siblings the changed code reaches — a bug often sits where changed code meets unchanged code
- for each changed behaviour, ask which input, state or interleaving makes it return the wrong result, throw, leak, hang or write the wrong bytes
- do not edit the working tree: `flow-review` reads it as the pull request's head

## Before you report

Trace each candidate from its input to the failing line in the code as it is, and drop it if any
step does not hold. A finding the diff neither adds nor makes worse is pre-existing: keep it, and
mark it so.

## What to return

Return the findings to the caller; `flow-review` anchors and posts them itself. For each, most
severe first: the file and the line on the diff's new side, the defect in one sentence, and the
failure scenario — concrete inputs or state, then the wrong output, crash or hang they produce.

When nothing survives, say what you read, so the caller can tell "found nothing" from "did not run".
