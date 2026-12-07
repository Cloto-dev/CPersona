---
name: billing-export-rewrite-deadline
description: "Billing-export rewrite must ship before the January 15, 2027 invoice run; depends on staging deploy"
metadata:
  node_type: memory
  type: project
  originSessionId: 6ccca2e0-d76b-4133-9380-6282bf4f1de0
  modified: 2026-12-07T12:42:54.097Z
---

The billing-export rewrite has to ship before the January 15, 2027 invoice run.

**Why:** Invoices go out in that run, so a late ship means the rewritten export is not ready for it.

**How to apply:** Treat this as a hard deadline when prioritizing work on the billing export. The rewrite depends on the staging deploy from [[staging-deploy-reference]] working, so verify that deploy path early.
