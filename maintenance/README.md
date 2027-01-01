# MSAL dependency maintenance

[`maintenance-update.yml`](../.github/workflows/maintenance-update.yml) runs every Monday and on demand. It raises
outdated MSAL minimums in the samples' `requirements.txt` files, fixes any resulting source breaks and opens one pull
request. It never merges. It skips when everything is current or an open PR already touches the same files.

| Stage | What happens | Credentials |
| --- | --- | --- |
| Plan | Finds stable PyPI releases with a matching GitHub release that support every Python in [`config.json`](config.json). A Copilot planner proposes the change; code checks it against those releases and against production advisories. A new advisory allows one earlier upgrade. | Job token, Copilot |
| Probe | Tests the dependency-only change on the oldest and newest Python and records real failures and SDK source. | None |
| Repair, retry | Only if the probe failed: a planner diagnoses, and a separate implementer returns exact edits to production files in the affected samples. One retry. | Job token, Copilot |
| Validate | [`sample-ci.yml`](../.github/workflows/sample-ci.yml) rebuilds the candidate on every supported Python, runs install, compile and offline tests at the new minimum and at the latest version, and blocks advisories that the base does not already install. | None |
| Publish | Rebuilds the candidate, checks it is the exact tree that passed everywhere, rechecks releases and open PRs, then opens the PR. | GitHub App |

Agents can only read files and return JSON. They cannot run commands, edit tests or tooling, or see publisher
credentials. Pull requests run the same Sample CI.

## Supported Python versions

The `matrix` in `config.json` drives both CI and release eligibility. Releases that drop a listed Python are not used
as the minimum, and the PR says so. Users on newer Pythons still get the newest MSAL from pip, and CI tests that too.
To accept those releases, remove the old Python from `matrix` in a reviewed change.

## Repository setup

1. Install the publisher GitHub App on this repository with contents and pull-requests write access.
2. Create the `maintenance-publisher` environment, restricted to the default branch, with secret
   `MAINTENANCE_APP_PRIVATE_KEY` and variable `MAINTENANCE_APP_CLIENT_ID`. The expected App is
   `id4s-sample-maintenance-automation`; the test fork names its own in `FORK_MAINTENANCE_APP_SLUG`.
3. Allow GitHub Actions to use Copilot (`copilot-requests: write`).

Only the two repository IDs in the workflow can run it. Dispatch it from another branch for a dry run that validates
but does not publish.

## When a run is blocked

The failing step prints `BLOCKED:` with the reason, for example an unsupported manifest format, missing release or
advisory data, or a failure the agents could not repair. Fix the cause and dispatch again. Live Microsoft Entra
sign-in is not tested; the offline tests run real MSAL with HTTP intercepted.
