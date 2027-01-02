#!/usr/bin/env python3
"""Open the home-config PR that pins a new trader image digest.

CI runs this after `publish` on each master push. It rewrites the `trader`
entry under `images:` in apps/freqtrade/kustomization.yaml (its newName and
digest) through the Forgejo API (no clone), pushes it as branch
trader-sha-<7>, opens the PR, and closes any open trader-sha-* PR of an older
build, then squash-merges it once Forgejo lets it. That merge is the deploy: Flux rolls the site, the watcher and the jobs onto the new digest.
home-config's master branch protection requires its PR checks, and Forgejo
answers the merge call 405 until they pass, so a 405 is read as "not yet" and
the merge is tried again until MERGE_TIMEOUT_S; Forgejo stays the one judge of
which checks are required (ar-5150). The PR is also handed to Forgejo
auto-merge, so checks that outlast MERGE_TIMEOUT_S still merge it (tr-659).

Push runs overlap and can finish out of order, so a build is placed by master's
history, never by being its tip: it deploys when it holds the pinned commit, and
gives way to a later commit that is already pinned or has its bump PR open (tr-764).
It runs in a checkout of the built commit with full history (fetch-depth: 0).

Env: DIGEST (sha256:...), IMAGE (the registry name it was pushed to),
GITHUB_SHA, SUBJECT (commit message),
FORGEJO_TOKEN (write:repository on home-config; no issue scope needed), DRY_RUN=1 to print only.
"""
import base64
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("FORGEJO_API", "https://git.kennethblack.me/api/v1")
REPO = "kblack0610/home-config"
FILE = "apps/freqtrade/kustomization.yaml"
BASE = "master"
PREFIX = "trader-sha-"
# Forgejo answers the merge call 405 until it has computed mergeability and
# home-config's required checks have passed on the head. It has no event a
# script can await for either, so the merge is retried at this cadence, bounded
# by MERGE_TIMEOUT_S. Past that the job stops watching and Forgejo auto-merge
# owns the merge: checks.yaml on trader-sha-* PRs measured p50 277 s, p90 416 s,
# max 1147 s (n=11, 2026-12-15..18; #2538 outlasted this window), too few runs
# for a p99 and a tail that follows runner-pool load.
MERGE_POLL_S = 5
MERGE_TIMEOUT_S = 900
# The merge call's 405 while home-config's required checks are pending or red; the only refusal auto-merge resolves.
PENDING_CHECKS = "Not all required status checks successful"
# A field of the body Forgejo sends with the merge call's 409 when the PR has merged (ErrPullRequestHasMerged);
# its other 409s (a merge conflict, a stale head) carry a message instead and never merge.
HAS_MERGED = '"HeadBranch"'
AUTO_MERGE = {"Do": "squash", "delete_branch_after_merge": True, "merge_when_checks_succeed": True}
# Forgejo's commit list can trail a merge by a moment; it is re-read at this cadence.
ON_BASE_POLL_S = 2
# Merges after ours that could push it out of the commits list read back.
BASE_COMMITS_CHECKED = 50
ON_BASE_TRIES = 3
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
TAG_RE = re.compile(r"#\s*sha-([0-9a-f]{7,40})\s*$")
# In the body of a bump PR that a newer build closed; its own job reads it and ends green.
SUPERSEDED = "Superseded by trader sha-"
IMAGE_RE = re.compile(r"[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9._-]+)+")


def bump(text, digest, tag, image, name="trader"):
    """Return text with image name's entry set to newName image and digest digest  # tag.

    Both lines change in one edit, so a registry move lands in the same home-config commit as the
    digest it pushed. An entry with no newName line gets one, above its digest line.
    """
    if not DIGEST_RE.match(digest):
        raise ValueError(f"not a digest: {digest!r}")
    if not IMAGE_RE.fullmatch(image):
        raise ValueError(f"not an image name: {image!r}")
    lines = text.split("\n")
    new_name_at, digest_at = entry(lines, name)
    line = lines[digest_at]
    indent = line[: len(line) - len(line.lstrip())]
    lines[digest_at] = f"{indent}digest: {digest}  # {tag}"
    if new_name_at is None:
        lines.insert(digest_at, f"{indent}newName: {image}")
    else:
        lines[new_name_at] = f"{indent}newName: {image}"
    return "\n".join(lines)


def entry(lines, name="trader"):
    """The indexes of image name's newName line (None without one) and digest line."""
    in_entry = False
    new_name_at = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("- name:"):
            in_entry = stripped == f"- name: {name}"
        elif in_entry and stripped.startswith("newName:"):
            new_name_at = i
        elif in_entry and stripped.startswith("digest:"):
            return new_name_at, i
    raise ValueError(f"no digest line under '- name: {name}' in {FILE}")


def pinned_commit(text):
    """The short commit in the trader digest line's "# sha-<7>" comment."""
    lines = text.split("\n")
    line = lines[entry(lines)[1]]
    found = TAG_RE.search(line)
    if not found:
        raise SystemExit(f"{FILE} pins trader with no '# sha-<7>' comment, so its age is unknown: {line.strip()!r}")
    return found[1]


def commits_on(ref):
    """Every commit ref holds, from the local checkout."""
    return subprocess.run(["git", "rev-list", ref], check=True, capture_output=True, text=True).stdout.split()


def supersedes(commit, built, master):
    """True when this build (built: the commits it holds) is commit or later, False when commit is a later one on master.

    A commit on neither is no master build, so its order is unknown: exit instead of guessing.
    """
    if any(sha.startswith(commit) for sha in built):
        return True
    if any(sha.startswith(commit) for sha in master):
        return False
    raise SystemExit(f"sha-{commit} is not a commit on trader master, so this build cannot be ordered against it")


class Unanswered(Exception):
    """Forgejo gave no answer that says what happened: a timeout, a dropped connection or a 5xx."""


def call(method, path, body=None, ok_404=False, ok_405=False, ok_409=False, ok_412=False):
    """One API call; a 404 (ok_404) returns None, a 405 (ok_405), 409 (ok_409) or 412 (ok_412) returns {"refused": <its message>, "status": <code>}.

    A timeout, a dropped connection or a 5xx raises Unanswered; any other HTTP error exits.
    """
    req = urllib.request.Request(
        API + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "token " + os.environ["FORGEJO_TOKEN"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "trader-ci",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if ok_404 and e.code == 404:
            return None
        if (ok_405 and e.code == 405) or (ok_409 and e.code == 409) or (ok_412 and e.code == 412):
            return {"refused": e.read().decode(errors="replace")[:300], "status": e.code}
        if e.code >= 500:
            raise Unanswered(f"{method} {path}: HTTP {e.code}") from e
        raise SystemExit(f"{method} {path}: HTTP {e.code} {e.read().decode(errors='replace')[:500]}")
    except (OSError, http.client.HTTPException) as e:
        raise Unanswered(f"{method} {path}: {e!r}") from e
    return json.loads(raw) if raw else {}


def main():
    digest = os.environ["DIGEST"]
    image = os.environ["IMAGE"]
    tag = "sha-" + os.environ["GITHUB_SHA"][:7]
    subject = (os.environ.get("SUBJECT", "").strip().splitlines() or [tag])[0]
    branch = PREFIX + tag.removeprefix("sha-")
    title = f"freqtrade: trader {tag} ({subject})"
    dry_run = os.environ.get("DRY_RUN") == "1"
    built, master = commits_on(os.environ["GITHUB_SHA"]), commits_on("origin/master")

    # Older bump PRs close before the file is read: one that merged after the read would leave this PR in conflict.
    if not dry_run:
        newer = close_superseded(open_pulls(), branch, tag, built, master)
        if newer:
            print(f"PR #{newer['number']} ({newer['head']['ref']}) deploys a newer build; nothing to do")
            return

    current = call("GET", f"/repos/{REPO}/contents/{FILE}?ref={BASE}")
    old = base64.b64decode(current["content"]).decode()
    pinned = pinned_commit(old)
    if not supersedes(pinned, built, master):
        print(f"{FILE} pins sha-{pinned}, a newer build than {tag}; nothing to do")
        return
    new = bump(old, digest, tag, image)
    if new == old:
        print(f"{FILE} already pins {image}@{digest}; nothing to do")
        return
    if dry_run:
        print(f"would open {branch}: {title}")
        for a, b in zip(old.split("\n"), new.split("\n")):
            if a != b:
                print(f"- {a}\n+ {b}")
        return

    if call("GET", f"/repos/{REPO}/branches/{branch}", ok_404=True) is None:
        call("PUT", f"/repos/{REPO}/contents/{FILE}", {
            "branch": BASE,
            "new_branch": branch,
            "sha": current["sha"],
            "content": base64.b64encode(new.encode()).decode(),
            "message": title,
        })

    mine = next((p for p in open_pulls() if p["head"]["ref"] == branch), None)
    if mine is None:
        mine = call("POST", f"/repos/{REPO}/pulls", {
            "base": BASE,
            "head": branch,
            "title": title,
            "body": (
                f"Pins `{image}` to `{digest}` ({tag}), built from "
                f"kblack0610/freqtrade_trading_attempt@{tag.removeprefix('sha-')}. "
                "Opened by that repo's image workflow; it merges this PR itself, which restarts the site and the watcher on the new image."
            ),
        })
    print(f"PR #{mine['number']}: {mine.get('html_url', '')}")

    # Another build's job may have opened its PR since the first look; whichever lists second sees both.
    newer = close_superseded(open_pulls(), branch, tag, built, master)
    if newer:
        close_bump(mine, newer["head"]["ref"].removeprefix(PREFIX))
        return
    merge(mine["number"])


def open_pulls():
    return call("GET", f"/repos/{REPO}/pulls?state=open&limit=50")


def merge(number):
    """Squash-merge the bump PR once Forgejo lets it, and delete its branch; exit non-zero if it did not merge.

    A 405 on the merge call (mergeability not computed yet, or a required check
    still pending or red) is retried until MERGE_TIMEOUT_S. Forgejo answers the
    merge call 200 even when nothing merged, and a PR can read merged=true with a
    merge commit that never reached BASE, so the PR is read back and its
    merge_commit_sha is looked up on BASE. A call Forgejo leaves Unanswered says
    nothing about whether the merge happened, so it too is tried again: the
    merge POST of home-config #2349 timed out at 30 s and nothing merged, which
    left trader #392 built but not deployed (2026-12-11, ar-8974).

    The first refused merge also schedules Forgejo auto-merge, which merges the
    PR when its checks pass however long they take: home-config #2538's checks
    ran 19 min, past this job's give-up (2026-12-18, tr-659). Forgejo schedules
    without looking at the checks and fires only on a later status, so the
    direct merge keeps being tried for a PR whose checks are already green. It
    is scheduled only on the pending-checks refusal, since auto-merge waits on
    checks and nothing else. At the deadline a scheduled PR, read again, exits
    0 only while it is open, mergeable and its head's checks read pending.

    A 409 on the direct merge whose body is Forgejo's ErrPullRequestHasMerged
    means auto-merge got there first, between the PR read and the POST. The PR
    is read back like a 200 and the loop goes on while it does not read merged
    yet; any other 409 (a conflict) exits at once: home-config
    #2615, #2616 and #2618 merged while their image jobs exited red on that 409
    (2026-12-19, tr-664).

    A PR that a newer build's job closed returns: that build deploys this
    commit too. Any other closed PR exits non-zero.
    """
    deadline = time.monotonic() + MERGE_TIMEOUT_S
    refused = "not tried"
    scheduled = False
    pr = {}
    while True:
        try:
            pr = call("GET", f"/repos/{REPO}/pulls/{number}")
            if pr.get("merged"):
                break
            if superseded(pr):
                return
            if pr.get("state") == "closed":
                raise SystemExit(f"PR #{number} is closed, not merged")
            if pr.get("mergeable"):
                answer = call("POST", f"/repos/{REPO}/pulls/{number}/merge",
                              {"Do": "squash", "delete_branch_after_merge": True}, ok_404=True, ok_405=True, ok_409=True)
                if answer is None:
                    refused = "answered 404: the PR closed after it was read"
                elif answer.get("status") == 409 and HAS_MERGED not in answer["refused"]:
                    raise SystemExit(f"POST /repos/{REPO}/pulls/{number}/merge: HTTP 409 {answer['refused']}")
                elif "refused" in answer and answer.get("status") != 409:
                    refused = answer["refused"]
                    if not scheduled and PENDING_CHECKS in refused:
                        scheduled = schedule_auto_merge(number)
                else:
                    pr = call("GET", f"/repos/{REPO}/pulls/{number}")
                    if pr.get("merged"):
                        break
                    refused = "answered 409 (already merged) but reads not merged" if "refused" in answer \
                        else "answered 200 but did not merge"
            else:
                refused = "Forgejo reads it not mergeable yet"
        except Unanswered as e:
            refused = f"no answer from Forgejo ({e})"
        if time.monotonic() >= deadline:
            if scheduled:
                pr, state = left_to_auto_merge(number, pr)
                if pr.get("merged"):
                    break
                if superseded(pr):
                    return
                if state == "pending":
                    print(f"PR #{number} not merged after {MERGE_TIMEOUT_S}s (last: {refused}); "
                          "Forgejo auto-merge merges it when home-config's checks pass")
                    return
                refused = f"{refused}; head checks read {state}"
            raise SystemExit(f"PR #{number} did not merge in {MERGE_TIMEOUT_S}s (state {pr.get('state')}, "
                             f"mergeable {pr.get('mergeable')}, auto-merge {'scheduled' if scheduled else 'not scheduled'}; "
                             f"last: {refused})")
        time.sleep(MERGE_POLL_S)
    sha = pr.get("merge_commit_sha") or ""
    if not on_base(sha):
        raise SystemExit(f"PR #{number} reads merged but {sha[:7] or 'no merge commit'} is not on {BASE}")
    print(f"merged #{number} as {sha[:7]}")


def schedule_auto_merge(number):
    """True once Forgejo holds an auto-merge for the PR: 201 scheduled it, 409 says one already exists."""
    answer = call("POST", f"/repos/{REPO}/pulls/{number}/merge", AUTO_MERGE, ok_404=True, ok_405=True, ok_409=True)
    if answer is None or answer.get("status") == 405:
        return False
    print(f"PR #{number}: auto-merge {'already scheduled' if answer.get('status') == 409 else 'scheduled'}")
    return True


def left_to_auto_merge(number, pr):
    """Read the PR again at the deadline: (pr, its head's combined status, or "unknown" when not open and mergeable)."""
    try:
        pr = call("GET", f"/repos/{REPO}/pulls/{number}")
        sha = (pr.get("head") or {}).get("sha")
        if pr.get("merged") or pr.get("state") != "open" or not pr.get("mergeable") or not sha:
            return pr, "unknown"
        return pr, (call("GET", f"/repos/{REPO}/commits/{sha}/status") or {}).get("state") or "unknown"
    except Unanswered:
        return pr, "unknown"


def on_base(sha):
    """True when sha is among the newest BASE_COMMITS_CHECKED commits of home-config BASE."""
    if not sha:
        return False
    # Forgejo has no event for its commit list catching up with a merge, so the
    # list is re-read at ON_BASE_POLL_S, bounded by ON_BASE_TRIES.
    for attempt in range(ON_BASE_TRIES):
        commits = call("GET", f"/repos/{REPO}/commits?sha={BASE}&limit={BASE_COMMITS_CHECKED}&stat=false&verification=false&files=false")
        if any(c.get("sha") == sha for c in commits):
            return True
        if attempt < ON_BASE_TRIES - 1:
            time.sleep(ON_BASE_POLL_S)
    return False


def superseded(pr):
    """True, with a line in the log, when a newer build's job closed the PR."""
    if pr.get("state") != "closed" or pr.get("merged") or SUPERSEDED not in (pr.get("body") or ""):
        return False
    print(f"PR #{pr.get('number')} was closed for a newer build, which deploys this commit too")
    return True


def close_superseded(open_prs, branch, tag, built, master):
    """Close every open trader-sha-* PR of an older build; return the open PR of a newer build, or None."""
    newer = None
    for p in open_prs:
        ref = p["head"]["ref"]
        if not ref.startswith(PREFIX) or ref == branch:
            continue
        if supersedes(ref.removeprefix(PREFIX), built, master):
            close_bump(p, tag.removeprefix("sha-"))
        else:
            newer = p
    return newer


def close_bump(pr, by):
    """Close a bump PR for the build of commit by, and delete its branch; one that merged meanwhile is left alone.

    The note goes in the closing PATCH, not a comment: comments need the
    write:issue scope and DEPLOY_TOKEN carries write:repository only.
    """
    number, ref = pr["number"], pr["head"]["ref"]
    body = ((pr.get("body") or "").rstrip() + f"\n\n{SUPERSEDED}{by}.").lstrip()
    if (call("PATCH", f"/repos/{REPO}/pulls/{number}", {"state": "closed", "body": body}, ok_412=True) or {}).get("refused"):
        print(f"#{number} ({ref}) merged before it could be closed")
        return
    call("DELETE", f"/repos/{REPO}/branches/{ref}", ok_404=True)
    print(f"closed #{number} ({ref}), superseded by sha-{by}")


if __name__ == "__main__":
    sys.exit(main())
