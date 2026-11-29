#!/usr/bin/env python3
"""Read-only checklist for a staged FusionAL credential rotation.

This utility intentionally never discovers, generates, reads, prints, writes,
revokes, or restarts with credentials. The receiving operator provisions and
verifies each scoped alias before clients are migrated.
"""
import argparse
import sys

RECEIVERS = {
    "business-intelligence": [
        "BI receiver read alias", "FusionAL BI gateway read alias", "Christopher FUSIONAL_BI_READ_KEY",
    ],
    "api-read": [
        "API receiver read alias", "FusionAL API gateway read alias", "Christopher FUSIONAL_API_READ_KEY",
    ],
    "api-write": [
        "API receiver write alias", "FusionAL API gateway write alias", "Christopher FUSIONAL_API_WRITE_KEY",
    ],
    "content": [
        "content receiver read alias", "FusionAL content gateway read alias", "Christopher FUSIONAL_CONTENT_READ_KEY",
    ],
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Never let argparse echo a value supplied through the retired secret option.
    if any(arg == "--key" or arg.startswith("--key=") for arg in argv):
        sys.stderr.write("error: direct key input is disabled; no credential was read or changed\n")
        return 2
    parser = argparse.ArgumentParser(
        description="Print a read-only staged rotation checklist; performs no credential changes"
    )
    parser.add_argument("--service", choices=tuple(RECEIVERS), help="scope the checklist to one receiver")
    parser.add_argument("--dry-run", action="store_true", help="accepted for compatibility; this tool is always read-only")
    parser.add_argument("--restart", action="store_true", help="retired; services are never restarted by this tool")
    args = parser.parse_args(argv)
    if args.restart:
        sys.stderr.write("error: automated restart is disabled; deploy through the approved operator procedure\n")
        return 2
    selected = [args.service] if args.service else list(RECEIVERS)
    print("Read-only rotation checklist (no credentials accessed or changed):")
    for name in selected:
        print(f"- {name}: " + " -> ".join(RECEIVERS[name]))
    print("Order: receiver accepts new scoped alias; gateway switches; clients switch; verify allow/deny; revoke old alias.")
    print("Record operator, overlap expiry, receiver receipts, tested rollback, and revocation confirmation externally.")
    print("Provisioning, canary, deployment, revocation, and restart remain operator actions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
