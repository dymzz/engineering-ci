"""Shared native execution launch facts, report aggregation and independent reading.

This package owns the cycle-free evidence boundary for IP07.B1 and IP07.B3:

- ``process``: single-attempt pre-bound runner invocation and honest separation
  of spawn failure from real native process exit codes (stdlib-only).
- ``report``: native Check result attachment, pure report-fact reduction,
  compatible Host/Dagger exit projections, and strict independent report/exit
  validation without claiming Admission or Required authority.
"""

from __future__ import annotations
