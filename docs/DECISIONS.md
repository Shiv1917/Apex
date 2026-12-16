# Decisions

Non-obvious choices and deviations from `SPEC.md`, newest milestone last.

## M1: skeleton and data

- **Repository root is the project root.** The spec's `apex/` folder is this directory.
- **Tests run on a real PostgreSQL 16**, embedded through the `pgserver` dev dependency, so no Docker is
  needed. `APEX_TEST_DATABASE_URL` points them at another server. `scripts/dev_db.py` offers the same
  embedded server for local runs.
- **Two database roles.** `apex_owner` migrates and seeds; the app logs in as `apex_app`, which cannot
  UPDATE, DELETE or TRUNCATE `audit_log`. A trigger also stops the owner editing it by accident.
- **Dates in the synthetic world are fixed around November 2026**, never "today", so a seed always gives
  the same bytes.
- **Every invoice gets its own PO** (duplicates reuse the PO of the historical invoice). Otherwise one
  invoice could change another's correct answer and labels would depend on processing order.
- **Purchase orders used by AUTO_POST scenarios stay below the auto-post limit.** The spec labels
  `clean_match` as AUTO_POST, which would be wrong for a large one.
- **`COST_LIMIT` is added to the reason codes**: section 11 needs it, section 8.2 omits it.
- **`MatchResult` has three extra fields**: `po_status`, `duplicate_similarity`, and
  `LineMatch.qty_previously_invoiced`. The policy needs them to decide `PO_CLOSED`, to apply the
  duplicate threshold itself, and to stop a PO line being billed twice under different invoice numbers.
