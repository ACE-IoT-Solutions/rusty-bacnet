---
section: Fixed
---
- The two-slot Audit Log file backend now refuses journaled images even when
  the other slot loads. This prevents restoring an earlier state without
  replaying the journal.
