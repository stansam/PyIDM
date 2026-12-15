"""Helper script to register or unregister PyIDM Native Messaging Host across all browsers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Ensure repository root is on sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from app.infrastructure.browser.registration import (
    get_registration_diagnostics,
    register_all_browsers,
    resolve_chromium_allowed_origins,
    unregister_all_browsers,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Register PyIDM Native Messaging Host for Chrome, Edge, Brave, Opera, Firefox"
    )
    parser.add_argument("--unregister", action="store_true", help="Unregister from all browsers")
    parser.add_argument("--status", action="store_true", help="Display current registration status")
    parser.add_argument(
        "--extension-id",
        action="append",
        dest="extension_ids",
        default=[],
        help="Additional Chromium extension ID or chrome-extension://<id>/ origin to authorize",
    )
    args = parser.parse_args()

    if args.status:
        diagnostics = get_registration_diagnostics()
        print("PyIDM Native Messaging Registration Status:")
        for browser, detail in diagnostics.items():
            state = "REGISTERED" if detail.registered else "NOT REGISTERED"
            print(f"  [{browser.upper()}]: {state}")
            if detail.manifest_path:
                print(f"    manifest: {detail.manifest_path}")
            if detail.launcher_path:
                print(f"    launcher: {detail.launcher_path}")
            for issue in detail.issues:
                print(f"    issue: {issue}")
        return 0 if all(d.registered for d in diagnostics.values()) else 1

    if args.unregister:
        print("Unregistering PyIDM from all browsers...")
        results = unregister_all_browsers()
        for browser, ok in results.items():
            print(f"  {browser}: {'OK' if ok else 'FAILED'}")
        return 0 if all(results.values()) else 1

    print("Registering PyIDM Native Messaging Host for all browsers...")
    origins = resolve_chromium_allowed_origins(extension_ids=args.extension_ids or None)
    print(f"Authorized Chromium origins: {', '.join(origins)}")
    results = register_all_browsers(extension_ids=args.extension_ids or None)
    for browser, ok in results.items():
        print(f"  {browser}: {'REGISTERED' if ok else 'FAILED'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
