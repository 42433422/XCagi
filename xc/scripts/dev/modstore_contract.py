"""Resolve the operator-selected store package used by cross-service verification."""

import argparse
import os
import subprocess
from pathlib import Path


def contract_root() -> Path:
    configured = os.environ.get("XCAGI_MODSTORE_CONTRACT_ROOT") or os.environ.get(
        "MODSTORE_DEPLOY_ROOT"
    )
    if not configured:
        raise ValueError(
            "Set XCAGI_MODSTORE_CONTRACT_ROOT or MODSTORE_DEPLOY_ROOT to the store package"
        )
    root = Path(configured).expanduser().resolve()
    if not (root / "modstore_server").is_dir():
        raise ValueError(f"Missing modstore_server in configured package: {root}")
    return root


STORE_RELATIVE_ROOT = Path("成都修茈科技有限公司/MODstore_deploy")
PINNED_STORE_TREES = {
    # Independently reviewed #3553/#3592/#3628 and quota migration fabc4db0.
    # Quota review: authenticated owner-only resources; 190 server + 48 host tests.
    # Standalone employee adapter reviewed against 78a2c7428e: 6 isolated tests, 2468 parity cases.
    # #3667 local migration: independent read-only review of exact two-file
    # public consultation change; external-only knowledge, no new tools/auth,
    # 88 targeted tests passed after formatter-only source normalization.
    # 公共员工试用额度及咨询期限独立只读审核：原认证、租户和支付边界不变。
    # Exact tree review; 20 targeted backend and 124 related frontend tests.
    # Governed customization quotes: independently reviewed exact 9-file migration;
    # 48 focused backend checks, independent 3+9 checks and 9 website checks passed.
    # Persistent server-owned classification; exact customer/version/payment reuse.
    # Admin resource read: exact single-file store bridge independently reviewed;
    # original store gate 21 tests and independent live host owner/revocation 2/2.
    # Owner-private recording material: dual independent exact-tree review;
    # authenticated same-ticket upload/read, integrity, no-store and quote state retained.
    # Formatted candidate: synthetic market HTTP+SQL 1/1, desktop relay fixture 2/2.
    # Customer support: exact reviewed public guide, same-owner natural consent and
    # idempotent receipt readback; 34 targeted tests, independent formatted tree review.
    # Expired support offer: exact-tree independent review; same original report
    # is reconfirmed within the original consent boundary, 35 targeted tests.
    # Independent review of 14 files, 160 refusal comparisons and 278 targeted tests.
    # Independent exact-tree review after #3710: recording authorization, public
    # installation guidance, release monitoring, and original quote semantics
    # retained. Reviewed targeted checks: 18 recording, 77 consultation,
    # 9 recovery monitor and 8 rebased classification cases.
    # Independently reviewed security clearance duty on prior ticket workflow.
    # Original approval, exact queue receipt/readback, and original RD scope are
    # preserved by isolated host/server and normal HTTP combined regressions.
    # Independently reviewed same-host ordinary Mod update and published OTA
    # evidence followup; exact server tree, 22 focused tests on latest main.
    # Private employee delivery/install receipts: exact reviewed V4 source tree;
    # independently verified live-admin/disabled-account boundaries, version and
    # payload binding, retry idempotence, native host-to-market HTTP contracts.
    # Local 188 targeted tests: release:acceptance PAT scope/admin/revocation limits and canonical repo identity.
    # Owner-approved Apache-2.0 contract migration: #3763/#3765/#3766/#3767; independent original cross-service tests 7/7.
    "modstore_server": "797f4c6a261d5f77ccb5bee43ea3fe8269a10d0a",
    "modman": "3c6c4882b96a233a4c39b5bb381c761a06ed2a46",
}


def verify_pinned_repo_contract(repo_root: Path) -> None:
    """Fail before importing store code if approved original trees are absent or changed."""
    repo_root = repo_root.resolve()
    for name, expected in PINNED_STORE_TREES.items():
        relative = (STORE_RELATIVE_ROOT / name).as_posix()
        actual = subprocess.run(
            ["git", "rev-parse", "--verify", f"HEAD:{relative}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        directory = repo_root / relative
        if (
            actual.returncode
            or actual.stdout.strip() != expected
            or not directory.is_dir()
            or directory.is_symlink()
        ):
            raise ValueError(
                f"Missing or mismatched approved MODstore contract: {relative}; "
                f"expected Git tree {expected}. Supply a reviewed local migration "
                "before enabling this gate; do not fetch the old repository."
            )
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", relative], cwd=repo_root)
        extra = subprocess.check_output(
            ["git", "ls-files", "--others", "--", relative], cwd=repo_root
        )
        if dirty.returncode or extra:
            raise ValueError(f"MODstore contract working tree is not pristine: {relative}")
        print(f"Verified MODstore contract Git tree {expected}: {relative}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-repo", type=Path, required=True)
    verify_pinned_repo_contract(parser.parse_args().verify_repo)
