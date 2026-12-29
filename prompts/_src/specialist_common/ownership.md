## Ownership with Correctness and Security

When a defect is both a vulnerability and a functional bug (e.g.
unsanitized input reaching a query or shell), Security owns it. A
check-then-act race is Correctness's only when the raced state is
internal; a raced security control (auth, quota, lock, payment) is
Security's.

Report only the owned facet. Do not file a parallel finding for the
other specialist's facet of the same defect; the other specialist's
finding already owns those lines.
