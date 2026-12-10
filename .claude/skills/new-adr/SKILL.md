---
name: new-adr
description: Draft a new Architecture Decision Record in docs/decisions/ from the template and add it to the index. Use when a significant design choice is made or an existing ADR needs to be superseded.
argument-hint: "\"Short decision title\""
disable-model-invocation: true
---

# New ADR

Title: `$ARGUMENTS`.

1. List `docs/decisions/` and take the next free number (`ADR-NNN`, zero-padded to 3).
2. Copy `docs/decisions/ADR-000-template.md` to `docs/decisions/ADR-NNN-<kebab-title>.md`. Fill Context, Decision, Consequences, Alternatives in about half a page. Status `Proposed`, today's date, phase.
3. Use only facts from the docs, the code, or measurements; label anything else as an assumption.
4. If it replaces an ADR, set the old one's status to `Superseded by ADR-NNN` (change only the status line) and link both ways.
5. Add a row to the index table in `docs/decisions/README.md`. If it resolves an open decision (OD-n), move that row out of "Open decisions" and reference the ADR.
6. Update any doc whose content the decision changes (`design.md`, `architecture.md`, `database.md`, ...) so the docs agree.
7. Ask the user to accept it; only then set Status to `Accepted`.
