# Licensing status — review required

**Commercial use and redistribution are not cleared by the repository as it stands.**

At the time of this audit:

- This repository is a fork of `vaibhavraj-0906/paper-trading-engine`.
- Neither the fork nor its parent repository exposes a GitHub license identifier.
- Neither repository contains a top-level `LICENSE` or `COPYING` file.
- A public repository, by itself, does not grant permission to use, modify, distribute,
  or commercialize its code.

Do not add an MIT/Apache/GPL license to this fork as if its maintainers owned all inherited
code. Changes made in this fork do not grant rights to upstream-authored files. Obtain
written permission or a suitable license grant from the upstream copyright holder and
any other relevant contributors before commercial deployment or redistribution.

A dependency-license review is also outstanding. The manual GitHub Actions workflow
`License inventory` now generates Python and frontend dependency license inventories as
artifacts; its output still requires human review. Before release, generate and review
an SBOM for both Python and frontend dependencies, including transitive packages; record
license identifiers, notices, attribution requirements, and any copyleft obligations.
No dependency is declared approved for commercial use by this note.

This file records the audit finding; it is not a license grant or legal advice.


## Automated inventory snapshot (2026-12-10)

The GitHub Actions `License inventory` workflow completed successfully. Artifact
`dependency-license-inventory` (run `48536488742`) contains the raw JSON reports.

- Frontend production dependencies reported MIT for React, React DOM, and Zustand, and
  Apache-2.0 for Lightweight Charts. The internal `tengine-web` package is marked
  `UNLICENSED`; its package manifest now states that explicitly.
- The Python inventory identified MIT, BSD, Apache, MPL-2.0, ISC, and Unlicense packages.
  It also reported `UNKNOWN` metadata for several packages, including runtime dependencies
  such as FastAPI, Pydantic, Starlette, asyncpg, Alembic, Uvicorn, websockets, and the
  `tengine` project itself.

`UNKNOWN` means the installed distribution metadata did not provide a license identifier;
it does not prove that the package is unlicensed. Each such dependency still needs its
upstream license file or authoritative package metadata reviewed and recorded. The report
includes development dependencies as well as runtime dependencies. No legal approval is
inferred from the successful inventory workflow.
