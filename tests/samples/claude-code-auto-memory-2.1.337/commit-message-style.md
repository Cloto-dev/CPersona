---
name: commit-message-style
description: "Commit messages must use imperative mood, subject ≤72 chars, and a body explaining why"
metadata:
  node_type: memory
  type: feedback
  originSessionId: 6ccca2e0-d76b-4133-9380-6282bf4f1de0
  modified: 2026-12-07T12:42:52.022Z
---

Write commit messages in the imperative mood ("Add retry to export job", not "Added" or "Adds"). Keep the subject line to 72 characters or fewer. Include a body that explains why the change was made.

**Why:** The user objected to a commit titled "fixed stuff" that said nothing about what changed or why.

**How to apply:** Every time a commit is created in this project, check the subject for imperative mood and length, and add a body that gives the reason for the change. This applies to the deploy and release work described in [[staging-deploy-reference]] too.
