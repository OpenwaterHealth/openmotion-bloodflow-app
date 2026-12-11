# Contributing to openmotion-bloodflow-app

Thank you for contributing to the **openmotion-bloodflow-app** project maintained by OpenwaterHealth.

This document outlines the development workflow, branching strategy, communication expectations, and pull request process.

---

# 📌 Project Workflow Overview

* **Base branch for development:** `next`
* **Issues:** Use GitHub Issues for all task tracking and communication
* **Pull Requests target:** `next` (not `main`)

All work must be traceable to an existing GitHub Issue.

## How a change flows

```
GitHub Issue
  → feature/<issue-number>-short-description   (branched from the latest next)
  → Pull Request into next                     (reviewed, then merged)
  → next → main in a release PR                (maintainers, at release time)
  → version tag on main
```

* `next` is the integration branch: every change lands there first, through a pull request. Never open a pull request against `main`. It only receives `next` when a release is cut, or a `release/X.Y.Z` branch when a patch release ships (see [Patch Releases](#patch-releases)).
* Branch from the latest `next`: one issue per branch, named `feature/<issue-number>-short-description`.
* Pre-release builds for testing (`X.Y.Z-dev.N`, `X.Y.Z-rc.N`) are tagged from `next`. A full release (`X.Y.Z`) is tagged on `main` after `next` has been merged into it. See [From Merge to Release](#from-merge-to-release).
* Pull requests are merged with a merge commit, not squashed, so your commits land on `next` exactly as you wrote them. Keep them small, focused and well described.
* Every commit must be signed off (`git commit -s`); see [Sign Off Every Commit](#sign-off-every-commit).

## From Merge to Release

After your pull request merges into `next`, it reaches users through three kinds of release. Each one is a version tag that CI builds and publishes. For what each kind means to someone installing it, see [Release types](README.md#release-types) in the README.

| Release | Tag | Cut from | SDK it is built with | Code-signed |
|---|---|---|---|---|
| Development build | `X.Y.Z-dev.N` | `next` | The `openmotion-sdk` `next` branch | No |
| Release candidate | `X.Y.Z-rc.N` | `next` | The PyPI release pinned in `sdk-version.txt` | Yes, for now |
| Full release | `X.Y.Z` | `main`, after `next` is merged into it | The PyPI release pinned in `sdk-version.txt` | Yes |

* **Development builds** are tagged from `next` whenever there are merged changes to test, so your change normally ships in the next one.
* A **release candidate** is tagged once everything planned for the version has merged. It is meant to become the full release if testing finds no problems. Fixes for problems found in testing go into `next` through normal pull requests and ship in the next candidate (`rc.N+1`).
* The **full release** is tagged on `main` after `next` has been merged into it.

**If your change depends on an SDK change:** a development build picks up SDK changes as soon as they merge into the SDK's `next` branch. A release candidate gets them only after they are in an SDK release on PyPI and `sdk-version.txt` has been updated to that release. CI fails a release candidate or full release build whose installed SDK differs from `sdk-version.txt`. Link the SDK issue or pull request from your issue so the maintainers know to update the pin before the release candidate.

Your issue stays open through this: it is verified in a development build or release candidate that contains the change, and the maintainers close it then (see [Pull Request Process](#-pull-request-process)).

## Patch Releases

Sometimes a fix has to ship before the version on `next` is ready, for example an issue a manufacturing partner finds in the current production release. That fix ships as a **patch release**, `X.Y.Z+1`, built from the last production release plus the fix and nothing else. Work in progress on `next` never rides along.

```
X.Y.Z tag (on main)
  → release/X.Y.Z+1                            (cut from the X.Y.Z tag)
  → Pull Request into release/X.Y.Z+1          (the fix, one issue per PR)
  → X.Y.Z+1-rc.N tags on release/X.Y.Z+1       (QA verifies here)
  → release/X.Y.Z+1 → main in a release PR     (merge commit)
  → X.Y.Z+1 tag on main
  → main → next in a merge-back PR             (carries the fix forward)
```

* **Start from the tag, not from `next`.** A maintainer creates `release/X.Y.Z+1` from the last production tag (`git switch -c release/1.5.5 1.5.4`). `main` normally sits exactly on that tag.
* **Fix the oldest branch first.** The fix gets an issue with milestone `X.Y.Z+1`, and its pull request targets `release/X.Y.Z+1`, not `next` (`Refs #N`, signed off, as usual). If the fix already exists on `next`, cherry-pick it with `git cherry-pick -x` onto the release branch instead of rewriting it.
* **Release candidates come from the release branch.** Tag `X.Y.Z+1-rc.N` on `release/X.Y.Z+1`. CI builds a tag from any branch, signs it, and installs the SDK pinned in `sdk-version.txt`, the same as any rc.
* **SDK fixes follow the same pattern.** If the patch needs an SDK change, the SDK ships its own patch release from its last release tag. Then `sdk-version.txt` is bumped on the app's release branch.
* **Ship from `main`.** Merge `release/X.Y.Z+1` into `main` with a merge commit, then tag `X.Y.Z+1` on `main`.
* **Merge back, don't cherry-pick forward.** Open a pull request from `main` into `next` and merge it with a merge commit. Resolve any conflicts in that PR. The fix then exists as one commit on every branch, and `git tag --contains` tells the truth. Long-lived branches that rebase onto `next` pick it up from their next rebase.
* Delete `release/X.Y.Z+1` once the merge-back has landed. The tag is the record.

---

# 🚀 Getting Started

## 1. Get the Code

**With write access** to `OpenwaterHealth/openmotion-bloodflow-app` (Openwater team members): clone the repository directly and push your feature branches to it. No fork is needed.

```bash
git clone https://github.com/OpenwaterHealth/openmotion-bloodflow-app.git
cd openmotion-bloodflow-app
```

**Without write access** (outside contributors): fork the repository to your GitHub account, clone your fork, and add the main repository as `upstream`:

```bash
git clone https://github.com/<your-username>/openmotion-bloodflow-app.git
cd openmotion-bloodflow-app
git remote add upstream https://github.com/OpenwaterHealth/openmotion-bloodflow-app.git
git fetch upstream
```

The commands below are written for a direct clone, where `origin` is the main repository. From a fork, pull `next` from `upstream` instead, and push your feature branch to your fork (`origin`).

---

# 🌿 Branching Strategy

## Always Branch from `next`

Before starting work, update `next` and branch from it:

```bash
git checkout next
git pull origin next        # from a fork: git pull upstream next
git checkout -b feature/<issue-number>-short-description
```

## Feature Branch Naming Convention

Each branch must reference a GitHub Issue.

```
feature/<issue-number>-short-description
```

Example:

```bash
git checkout -b feature/123-add-export-validation
```

Rules:

* Use kebab-case
* Keep description concise
* One issue per branch

---

# 💬 Communication Guidelines

All communication must happen in the related GitHub Issue.

Use the issue thread for:

* Requirement clarification
* Scope changes
* Design discussions
* API changes
* Blockers
* Screenshots/logs
* Acceptance confirmation

Avoid undocumented side-channel decisions (Slack/email). If discussions occur elsewhere, summarize outcomes in the issue.

---

# 🛠 Development Guidelines

* Keep commits small and focused.
* Avoid unrelated refactoring.
* Follow existing project architecture and conventions.
* Do not introduce major architectural changes without prior issue discussion.

## Commit Message Format

```
feat: add validation for export format (#123)
fix: correct acquisition null check (#145)
refactor: simplify session manager logic (#132)
```

Prefix suggestions:

* `feat`
* `fix`
* `refactor`
* `docs`
* `test`
* `chore`

## Sign Off Every Commit

This repository enforces the [Developer Certificate of Origin](https://developercertificate.org/): every commit needs a `Signed-off-by:` line, and a pull request with an unsigned commit fails the DCO check. Commit with `-s`:

```bash
git commit -s -m "fix: correct acquisition null check (#145)"
```

To sign off commits you have already made on your branch:

```bash
git rebase --signoff next
git push --force-with-lease origin feature/<branch-name>
```

---

# 🔄 Keeping Your Branch Updated

Before opening a PR:

```bash
git checkout next
git pull origin next        # from a fork: git pull upstream next
git checkout feature/<branch-name>
git merge next
```

Resolve conflicts locally before submitting your PR.

---

# 🔁 Pull Request Process

1. Push your branch (to the main repository from a direct clone, or to your fork):

```bash
git push origin feature/<branch-name>
```

2. Open a Pull Request:

   * **Base branch:** `next`
   * **Target repository:** OpenwaterHealth/openmotion-bloodflow-app (from a fork, choose it as the base repository)

3. PR Title Format: the same `<type>: <summary> (#<issue>)` form as a commit message (see [Commit Message Format](#commit-message-format)):

```
feat: add export validation (#123)
```

4. PR Description Must Include:

   * Link to the issue
   * Summary of changes
   * Testing performed
   * Screenshots (if UI-related)

Reference the issue with `Refs`:

```
Refs #123
```

Don't use `Closes` or `Fixes`. An issue stays open after its pull request merges, until the change has been verified in a pre-release build, and the maintainers close it then.

---

# ✅ Definition of Done

A task is complete when:

* Code builds and runs
* No new warnings introduced
* Related issue updated with implementation notes
* PR opened against `next`
* PR review approved
* CI checks pass (if applicable)

---

# 🚨 Handling Blockers

If blocked:

1. Comment in the issue with:

   * Description of blocker
   * Logs/screenshots
   * Steps to reproduce
2. Tag the relevant maintainer.
3. Pause work until clarification.

---

# 🔐 Scope & Requirement Changes

If requirements change:

* Document changes in the issue.
* Wait for confirmation before implementation.
* Update acceptance criteria in the issue if needed.

---

# 📎 Code Quality Expectations

* Write clear, maintainable code.
* Prefer explicit logic over clever shortcuts.
* Keep features modular and reviewable.
* Ensure changes are traceable to an issue.

---

# 🙌 Thank You

We appreciate your contribution and adherence to the workflow.
Clear communication, clean branches, and disciplined PRs keep the project stable and scalable.
