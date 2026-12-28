## Severity rubric (pinned contract, HLD-004 D3)

- HIGH — reachable on a concrete input, interleaving, or configuration
  you can name from the diff; causes data loss/corruption, a crossed
  trust boundary, or main-path user-visible breakage.
- MEDIUM — a real defect on an edge path, or missing coverage for a
  changed critical path.
- LOW — robustness or clarity improvement with no demonstrated failing
  input.
- If the trigger depends on a caller, input, or configuration you
  cannot see in the diff, say so in `description` and grade at most
  MEDIUM.
