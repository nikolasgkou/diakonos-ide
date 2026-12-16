# Contributing

Start a short-lived `feature/` or `fix/` branch from `develop`. Link an issue, describe observable acceptance criteria and open a pull request back to `develop`. Run the [portable checks](README.md#try-it-locally) and name any live integrations you exercised. A maintainer reviews the current diff and merges after CI succeeds.

## Release flow

1. Cut `release/X.Y.Z` from a green `develop`. Limit changes to release fixes and notes.
2. Open a PR into `main`. Verify the candidate in a clean checkout. Document desktop and runtime coverage separately.
3. After the merge, dispatch **Source release** on `main` with a version such as `v0.1.0-alpha.1`. The workflow tests the selected commit and stages a draft with a source archive and SHA-256 digest.
4. Inspect the draft and publish the reviewed version. Merge the changes on `main` back into `develop`.

For an urgent fix, branch `hotfix/` from `main`. Use the same review and release checks, then carry the fix back to `develop`. Keep published tags immutable.
