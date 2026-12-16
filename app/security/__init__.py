"""Security controls for ORCA AI (Agent 6): redaction, secrets, request verification,
principal authentication, runtime configuration guard.

Public entry points:

* :func:`app.security.redaction.redact` — scrub any value before it is logged/audited.
* :func:`app.security.factory.build_security` — the DI factory used by the container.
* :func:`app.security.auth.get_principal` — FastAPI dependency for human callers.
* :func:`app.security.config_guard.validate_runtime_security` — startup guard.
"""

from __future__ import annotations
