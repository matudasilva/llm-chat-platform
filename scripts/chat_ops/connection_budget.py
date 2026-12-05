#!/usr/bin/env python3
"""ORQ-46 T2: connection budget gate (spec.md "Connection budget").

    other + declared + 5 spare + instances x 15 x enabled non-operational engines
        + 5 (chat_ops)
    must be at most 80% of the usable limit: max_connections - reserved, further
    capped by the database connection limit when one is set. The application
    role's own limit, when set, must hold instances x 15 x engines + declared.

15 is one SQLAlchemy pool at its defaults (5 + 10 overflow) in the single
server process of an instance.

`other` is the observed count of connections that belong neither to the
application nor to chat_ops (preflight.sql). `declared` is the peak of every
consumer the snapshot can miss: migrations, ingestion, local tools, consoles,
anything idle now or sharing the application login.

Every value is required: if one is unknown, the gate does not pass.
Exit 0 fits, 1 does not fit, 2 missing or invalid input. Run before every
activation step.
"""
from __future__ import annotations

import argparse
import sys

SPARE = 5
# Activation has revision overlap: the serving revision (max 3) plus a new one (max 1).
# Stricter than the spec formula (3).
MIN_INSTANCES = 4
ENGINE_POOL = 15
CHAT_OPS_LIMIT = 5
UNLIMITED = -1


def budget(*, max_connections: int, reserved: int, other: int, declared: int, engines: int,
           instances: int, chat_ops_limit: int, database_limit: int,
           app_role_limit: int) -> dict:
    if (max_connections <= 0 or reserved < 0 or other < 0 or declared < 0 or engines < 1
            or instances < MIN_INSTANCES
            or database_limit < UNLIMITED or app_role_limit < UNLIMITED):
        raise ValueError("invalid budget input")
    if not 0 <= chat_ops_limit <= CHAT_OPS_LIMIT:
        raise ValueError("chat_ops connection limit is unlimited or above the contract")
    usable = max_connections - reserved
    if database_limit != UNLIMITED:
        usable = min(usable, database_limit)
    if usable <= 0:
        raise ValueError("no usable connections")
    application = instances * ENGINE_POOL * engines
    total = other + declared + SPARE + application + CHAT_OPS_LIMIT
    app_role_fits = app_role_limit == UNLIMITED or application + declared <= app_role_limit
    # Integer arithmetic: total <= 0.8 * usable.
    return {"usable": usable, "ceiling": usable * 4 // 5, "total": total,
            "app_role_fits": app_role_fits,
            "fits": app_role_fits and total * 5 <= usable * 4}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for name, help_text in (
        ("max-connections", "preflight: max_connections"),
        ("reserved", "preflight: reserved"),
        ("other", "preflight: other"),
        ("declared", "peak connections of consumers the snapshot can miss"),
        ("engines", "enabled non-operational engines (primary, retrieval)"),
        ("instances", "instances that can exist during the step; never below 4"),
        ("chat-ops-limit", "preflight: rolconnlimit of chat_ops; 5 if the role is absent"),
        ("database-limit", "preflight: database_connection_limit (-1 unlimited)"),
        ("app-role-limit", "preflight: app_role_limit (-1 unlimited)"),
    ):
        parser.add_argument(f"--{name}", type=int, required=True, help=help_text)
    args = parser.parse_args(argv)
    try:
        result = budget(**vars(args))
    except ValueError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(" ".join(f"{key}={value}" for key, value in result.items()))
    return 0 if result["fits"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
