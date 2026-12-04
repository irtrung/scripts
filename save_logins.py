"""Save all portal logins to the OS credential vault in one go (Windows Credential Manager / macOS Keychain).

Usage: python save_logins.py [--only tab revolution luna vcp eyefinity] [--clear]
Press Enter at the first prompt of any site to skip it. Secrets are never printed or written to disk.
"""

from __future__ import annotations

import argparse

from shared_creds import SITES, clear_site, load_site, prompt_and_save_site

ALIASES = {
    "tab": "scripts.tab",
    "revolution": "scripts.revolution",
    "luna": "scripts.luna",
    "vcp": "assignment_verifier.vcp",
    "eyefinity": "assignment_verifier.eyefinity",
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", nargs="+", choices=sorted(ALIASES), help="Limit to these sites.")
    ap.add_argument("--clear", action="store_true", help="Remove saved logins instead of saving.")
    args = ap.parse_args()
    names = args.only or list(ALIASES)
    for name in names:
        service = ALIASES[name]
        label = SITES[service].label
        if args.clear:
            print(f"{label}: {'cleared' if clear_site(service) else 'nothing saved'}")
            continue
        status = "already saved - re-enter to overwrite" if load_site(service) else "not saved"
        print(f"\n[{name}] {status}")
        prompt_and_save_site(service)


if __name__ == "__main__":
    main()
