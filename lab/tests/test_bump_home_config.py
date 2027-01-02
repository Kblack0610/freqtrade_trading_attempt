import base64
import http.client
import importlib.util
import io
import pathlib
import urllib.error

import pytest

_spec = importlib.util.spec_from_file_location(
    "bump_home_config", pathlib.Path(__file__).resolve().parents[2] / "ci" / "bump_home_config.py")
bump_home_config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_home_config)
bump = bump_home_config.bump

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
KUSTOMIZATION = f"""resources:
  - deployment.yaml

images:
  - name: other
    newName: ghcr.io/x/other
    digest: {OLD}
  # The lab image.
  - name: trader
    newName: ghcr.io/kblack0610/trader
    digest: {OLD}  # sha-1111111
  - name: after
    digest: {OLD}
"""


IMAGE = "git.kblab.me/kblack0610/trader"


def test_bump_sets_only_the_trader_image_and_digest():
    out = bump(KUSTOMIZATION, NEW, "sha-2222222", IMAGE)
    lines = out.split("\n")
    assert f"    newName: {IMAGE}" in lines
    assert f"    digest: {NEW}  # sha-2222222" in lines
    assert out.count(OLD) == 2
    assert "newName: ghcr.io/x/other" in out
    back = out.replace(f"{NEW}  # sha-2222222", f"{OLD}  # sha-1111111").replace(IMAGE, "ghcr.io/kblack0610/trader")
    assert back == KUSTOMIZATION


def test_bump_adds_a_missing_new_name_above_the_digest():
    text = KUSTOMIZATION.replace("    newName: ghcr.io/kblack0610/trader\n", "")
    out = bump(text, NEW, "sha-2222222", IMAGE)
    lines = out.split("\n")
    at = lines.index(f"    digest: {NEW}  # sha-2222222")
    assert lines[at - 1] == f"    newName: {IMAGE}"
    assert lines[at - 2] == "  - name: trader"


def test_bump_is_a_no_op_when_already_pinned():
    once = bump(KUSTOMIZATION, NEW, "sha-2222222", IMAGE)
    assert bump(once, NEW, "sha-2222222", IMAGE) == once


def test_bump_refuses_a_bad_digest_image_or_a_missing_entry():
    with pytest.raises(ValueError):
        bump(KUSTOMIZATION, "latest", "sha-2222222", IMAGE)
    with pytest.raises(ValueError):
        bump(KUSTOMIZATION, NEW, "sha-2222222", "")
    with pytest.raises(ValueError):
        bump(KUSTOMIZATION, NEW, "sha-2222222", IMAGE + "\n")
    with pytest.raises(ValueError):
        bump(KUSTOMIZATION, NEW, "sha-2222222", IMAGE + ":latest")
    with pytest.raises(ValueError):
        bump(KUSTOMIZATION.replace("name: trader\n", "name: trader-x\n"), NEW, "sha-2222222", IMAGE)


# Master, oldest first: the pinned build, this build, and one that merged while this one was building.
PINNED, MINE, LATER = ("1111111" + "0" * 33, "2222222" + "0" * 33, "3333333" + "0" * 33)
MASTER = [LATER, MINE, PINNED]
HOME = "/repos/kblack0610/home-config"


def bump_pr(number, commit, body="Pins it."):
    return {"number": number, "head": {"ref": f"trader-sha-{commit[:7]}"}, "body": body}


def run_main(monkeypatch, pinned, open_prs=(), opens_meanwhile=(), sha=MINE, text=KUSTOMIZATION):
    """Run main for the build of sha: (the calls that changed something, the PR numbers it went on to merge).

    home-config pins pinned and has open_prs open; opens_meanwhile open while this job opens its own.
    """
    writes, merged, pulls = [], [], list(open_prs)

    def fake(method, path, body=None, **ok):
        if method != "GET":
            writes.append((method, path, body))
        if path.startswith(f"{HOME}/contents/") and method == "GET":
            content = text.replace("sha-1111111", f"sha-{pinned[:7]}")
            return {"sha": "blob", "content": base64.b64encode(content.encode()).decode()}
        if path.startswith(f"{HOME}/branches/"):
            return None
        if path.startswith(f"{HOME}/pulls?"):
            return list(pulls)
        if method == "POST":
            pulls.extend([bump_pr(700, sha), *opens_meanwhile])
            return bump_pr(700, sha)
        return {}

    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config, "merge", merged.append)
    monkeypatch.setattr(bump_home_config, "commits_on",
                        lambda ref: MASTER if ref == "origin/master" else MASTER[MASTER.index(ref):])
    for key, value in {"DIGEST": NEW, "IMAGE": IMAGE, "GITHUB_SHA": sha, "SUBJECT": "feat: x"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DRY_RUN", raising=False)
    bump_home_config.main()
    return writes, merged


def closed(writes):
    return [path.rsplit("/", 1)[1] for method, path, _ in writes if method == "PATCH"]


def test_a_build_newer_than_the_pin_bumps_though_master_moved_on(monkeypatch):
    writes, merged = run_main(monkeypatch, pinned=PINNED)
    assert [m for m, _, _ in writes] == ["PUT", "POST"]
    assert f"digest: {NEW}  # sha-2222222" in base64.b64decode(writes[0][2]["content"]).decode()
    assert merged == [700]


def test_a_build_older_than_the_pin_does_not_bump(monkeypatch):
    assert run_main(monkeypatch, pinned=LATER) == ([], [])


def test_a_build_older_than_an_open_bump_leaves_it_the_deploy(monkeypatch):
    assert run_main(monkeypatch, pinned=PINNED, open_prs=[bump_pr(645, LATER)]) == ([], [])


def test_a_newer_build_closes_the_older_open_bump_before_it_opens_its_own(monkeypatch):
    writes, merged = run_main(monkeypatch, pinned=PINNED, open_prs=[bump_pr(644, MINE)], sha=LATER)
    assert [(m, p) for m, p, _ in writes][:2] == [("PATCH", f"{HOME}/pulls/644"),
                                                  ("DELETE", f"{HOME}/branches/trader-sha-2222222")]
    assert merged == [700]


def test_a_build_withdraws_its_bump_when_a_newer_one_opened_meanwhile(monkeypatch):
    writes, merged = run_main(monkeypatch, pinned=PINNED, opens_meanwhile=[bump_pr(701, LATER)])
    assert closed(writes) == ["700"]
    assert merged == []


def test_a_pin_that_names_no_master_commit_fails_instead_of_guessing(monkeypatch):
    with pytest.raises(SystemExit, match="cannot be ordered"):
        run_main(monkeypatch, pinned="9" * 40)
    with pytest.raises(SystemExit, match="age is unknown"):
        run_main(monkeypatch, pinned=PINNED, text=KUSTOMIZATION.replace("  # sha-1111111", ""))


def test_master_push_runs_are_not_cancelled_by_the_next_merge():
    # Forgejo cancels an older push run unless the workflow says otherwise, and queues runs that share a group.
    text = (pathlib.Path(__file__).resolve().parents[2] / ".forgejo" / "workflows" / "image.yml").read_text()
    assert text.count("concurrency:\n") == 1
    assert "\nconcurrency:\n  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n\n" in text


def test_superseded_prs_close_with_a_note_and_no_issue_comment(monkeypatch):
    calls = []
    monkeypatch.setattr(bump_home_config, "call", lambda method, path, body=None, **ok: calls.append((method, path, body)))
    open_prs = [bump_pr(644, PINNED), bump_pr(645, MINE), {"number": 9, "head": {"ref": "someone-else"}, "body": None}]
    assert bump_home_config.close_superseded(open_prs, "trader-sha-2222222", "sha-2222222", [MINE, PINNED], MASTER) is None
    assert calls == [("PATCH", f"{HOME}/pulls/644",
                      {"state": "closed", "body": "Pins it.\n\nSuperseded by trader sha-2222222."}),
                     ("DELETE", f"{HOME}/branches/trader-sha-1111111", None)]


def test_a_superseded_pr_that_merged_first_is_left_alone(monkeypatch):
    calls = []

    def fake(method, path, body=None, **ok):
        calls.append(method)
        assert ok == {"ok_412": True}
        return {"refused": "already merged", "status": 412}
    monkeypatch.setattr(bump_home_config, "call", fake)
    bump_home_config.close_bump(bump_pr(644, PINNED), "2222222")
    assert calls == ["PATCH"]


PULL = "/repos/kblack0610/home-config/pulls/645"
SQUASH = {"Do": "squash", "delete_branch_after_merge": True}


AUTO = bump_home_config.AUTO_MERGE
PENDING = "not allowed to merge [reason: Not all required status checks successful]"
CONFLICT = '{"message":"merge conflict","url":"https://git.kennethblack.me/api/swagger"}'
HAS_MERGED = '{"ID":3462,"IssueID":3463,"HeadRepoID":15,"BaseRepoID":15,"HeadBranch":"trader-sha-b153c4f","BaseBranch":"master"}'


def forgejo(merge_answers, mergeable=True, schedule=201, checks="pending"):
    """A fake call: each squash POST takes the next of merge_answers ("ok" merges, an exception raises, else a 405 message).

    The auto-merge POST answers schedule (201 scheduled, 409 already scheduled, 405 refused);
    the head's combined status reads checks.
    """
    answers, log, state = iter(merge_answers), [], {"merged": False}
    def fake(method, path, body=None, ok_404=False, ok_405=False, ok_409=False):
        if path.endswith("/status"):
            log.append((method, path, body))
            return {"state": checks}
        if "/commits" in path:
            return [{"sha": "abcdef0123"}]
        log.append((method, path, body))
        if method == "POST" and body == AUTO:
            assert ok_405 and ok_409
            return {} if schedule == 201 else {"refused": "x", "status": schedule}
        if method == "POST":
            answer = next(answers)
            assert ok_405 and ok_409
            if isinstance(answer, Exception):
                raise answer
            if answer == HAS_MERGED:
                # Forgejo's ErrPullRequestHasMerged: auto-merge merged the PR before this POST.
                state["merged"] = True
                return {"refused": answer, "status": 409}
            if answer == CONFLICT:
                return {"refused": answer, "status": 409}
            if answer != "ok":
                return {"refused": answer}
            state["merged"] = True
            return {}
        return {"merged": state["merged"], "mergeable": mergeable, "merge_commit_sha": "abcdef0123",
                "state": "closed" if state["merged"] else "open", "head": {"sha": "head0123"}}
    fake.state = state
    return fake, log


def test_merge_squashes_and_checks_it_merged(monkeypatch):
    fake, log = forgejo(["ok"])
    monkeypatch.setattr(bump_home_config, "call", fake)
    bump_home_config.merge(645)
    assert log == [("GET", PULL, None), ("POST", PULL + "/merge", SQUASH), ("GET", PULL, None)]


def test_merge_retries_while_required_checks_are_pending(monkeypatch):
    # The 405 of 2026-11-25 (#1505, #1519): Forgejo read the PR mergeable while home-config's checks were pending.
    fake, log = forgejo([PENDING] * 2 + ["ok"])
    sleeps = []
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", sleeps.append)
    bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH, AUTO, SQUASH, SQUASH]
    assert sleeps == [bump_home_config.MERGE_POLL_S] * 2


def test_merge_hands_checks_that_outlast_the_deadline_to_auto_merge(monkeypatch, capsys):
    # home-config #2538 (2026-12-18): checks.yaml ran 19 min, the job gave up at 15 and nothing merged the PR.
    clock = iter([0, 1, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, log = forgejo([PENDING] * 2)
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH, AUTO, SQUASH]
    assert "auto-merge merges it" in capsys.readouterr().out


def test_merge_reads_a_409_after_auto_merge_as_merged(monkeypatch, capsys):
    # home-config #2615, #2616, #2618 (2026-12-19): auto-merge merged the PR, the next squash POST got 409, the job exited red.
    fake, log = forgejo([PENDING, HAS_MERGED])
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH, AUTO, SQUASH]
    assert log[-1] == ("GET", PULL, None)
    assert "merged #645 as abcdef0" in capsys.readouterr().out


def test_merge_retries_a_409_whose_pr_does_not_read_merged_yet(monkeypatch):
    # The PR read back after the 409 can trail the merge; the loop reads it again instead of failing.
    fake, log = forgejo([PENDING, HAS_MERGED])
    reads = iter([False, False, False, True])
    plain = fake
    def lagging(method, path, body=None, **kw):
        answer = plain(method, path, body, **kw)
        if method == "GET" and path == PULL:
            answer = {**answer, "merged": next(reads), "state": "open"}
        return answer
    monkeypatch.setattr(bump_home_config, "call", lagging)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH, AUTO, SQUASH]


def test_merge_fails_at_once_on_a_409_that_is_not_already_merged(monkeypatch):
    # A conflict never merges; it is not retried for MERGE_TIMEOUT_S.
    fake, log = forgejo([CONFLICT])
    monkeypatch.setattr(bump_home_config, "call", fake)
    with pytest.raises(SystemExit, match="HTTP 409 .*merge conflict"):
        bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH]


def test_merge_counts_an_existing_auto_merge_as_scheduled(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, _ = forgejo([PENDING], schedule=409)
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    bump_home_config.merge(645)


def test_merge_retries_the_schedule_while_forgejo_refuses_it(monkeypatch):
    clock = iter([0, 1, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, log = forgejo([PENDING] * 2, schedule=405)
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="auto-merge not scheduled"):
        bump_home_config.merge(645)
    assert [b for m, _, b in log if m == "POST"] == [SQUASH, AUTO, SQUASH, AUTO]


def test_merge_fails_at_the_deadline_when_the_checks_are_red(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, log = forgejo([PENDING], checks="failure")
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="auto-merge scheduled; last: .*head checks read failure"):
        bump_home_config.merge(645)
    assert ("GET", "/repos/kblack0610/home-config/commits/head0123/status", None) in log


def test_merge_fails_at_the_deadline_when_the_head_has_no_status(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, _ = forgejo([PENDING], checks="")
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="head checks read unknown"):
        bump_home_config.merge(645)


def test_merge_checks_a_pr_auto_merge_merged_at_the_deadline_is_on_master(monkeypatch, capsys):
    fake, _ = forgejo([PENDING])
    def clock(ticks=iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])):
        tick = next(ticks)
        if tick:
            fake.state["merged"] = True
        return tick
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "monotonic", clock)
    bump_home_config.merge(645)
    assert "merged #645 as abcdef0" in capsys.readouterr().out


def test_merge_tries_again_after_a_call_times_out(monkeypatch):
    # home-config #2349 (2026-12-11): the merge POST timed out at 30 s, nothing merged, and the job died.
    fake, log = forgejo([bump_home_config.Unanswered("timed out"),
                         bump_home_config.Unanswered("HTTP 504"), "ok"])
    sleeps = []
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", sleeps.append)
    bump_home_config.merge(645)
    assert [m for m, _, _ in log].count("POST") == 3
    assert sleeps == [bump_home_config.MERGE_POLL_S] * 2


def test_merge_gives_up_at_the_deadline_when_forgejo_never_answers(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    def silent(*a, **k):
        raise bump_home_config.Unanswered("timed out")
    monkeypatch.setattr(bump_home_config, "call", silent)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="did not merge in .*no answer from Forgejo"):
        bump_home_config.merge(645)


@pytest.mark.parametrize("error, unanswered", [
    (TimeoutError("The read operation timed out"), True),
    (http.client.RemoteDisconnected("Remote end closed connection without response"), True),
    (http.client.IncompleteRead(b""), True),
    (urllib.error.URLError(ConnectionResetError("reset")), True),
    (urllib.error.HTTPError("u", 504, "Gateway Timeout", {}, io.BytesIO(b"")), True),
    (urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b"no")), False),
])
def test_call_names_a_call_forgejo_left_unanswered(monkeypatch, error, unanswered):
    def urlopen(*a, **k):
        raise error
    monkeypatch.setenv("FORGEJO_TOKEN", "t")
    monkeypatch.setattr(bump_home_config.urllib.request, "urlopen", urlopen)
    with pytest.raises(bump_home_config.Unanswered if unanswered else SystemExit):
        bump_home_config.call("POST", "/x")


def test_merge_gives_up_at_the_deadline_with_the_last_refusal(monkeypatch):
    clock = iter([0, 1, bump_home_config.MERGE_TIMEOUT_S + 1])
    # A refusal other than pending checks (an approval rule, say) is not one auto-merge resolves, so none is scheduled.
    fake, log = forgejo(["not allowed to merge [reason: Does not have enough approvals]"] * 2)
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="did not merge in .*not scheduled; last: .*enough approvals"):
        bump_home_config.merge(645)
    assert AUTO not in [b for _, _, b in log]


def test_merge_waits_without_posting_while_not_mergeable(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    fake, log = forgejo([], mergeable=False)
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="not mergeable yet"):
        bump_home_config.merge(645)
    assert [m for m, _, _ in log] == ["GET"]


def test_merge_counts_a_200_that_did_not_merge_as_a_refusal(monkeypatch):
    clock = iter([0, bump_home_config.MERGE_TIMEOUT_S + 1])
    monkeypatch.setattr(bump_home_config, "call", lambda *a, **k: {"merged": False, "mergeable": True, "state": "open"})
    monkeypatch.setattr(bump_home_config.time, "monotonic", lambda: next(clock))
    with pytest.raises(SystemExit, match="answered 200 but did not merge"):
        bump_home_config.merge(645)


def test_merge_fails_at_once_on_a_closed_pr(monkeypatch):
    monkeypatch.setattr(bump_home_config, "call", lambda *a, **k: {"mergeable": False, "state": "closed"})
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: pytest.fail("slept"))
    with pytest.raises(SystemExit, match="closed"):
        bump_home_config.merge(645)


def test_merge_ends_green_when_a_newer_build_closed_the_pr(monkeypatch):
    # The close lands between the read and the merge POST, which Forgejo then answers 404.
    reads = iter([{"mergeable": True, "state": "open"},
                  {"state": "closed", "body": "Pins it.\n\nSuperseded by trader sha-3333333."}])
    monkeypatch.setattr(bump_home_config, "call", lambda method, *a, **k: next(reads) if method == "GET" else None)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    bump_home_config.merge(645)
    assert next(reads, None) is None


def test_merge_skips_the_post_when_already_merged(monkeypatch):
    calls = []
    def fake(method, path, body=None, ok_404=False):
        if "/commits" in path:
            return [{"sha": "abcdef0123"}]
        calls.append(method)
        return {"merged": True, "merge_commit_sha": "abcdef0123", "state": "closed"}
    monkeypatch.setattr(bump_home_config, "call", fake)
    bump_home_config.merge(645)
    assert calls == ["GET"]


def test_merge_fails_when_the_merge_commit_is_not_on_master(monkeypatch):
    def fake(method, path, body=None, ok_404=False):
        if "/commits" in path:
            return [{"sha": "1111111111"}]
        return {"merged": True, "merge_commit_sha": "abcdef0123", "state": "closed"}
    monkeypatch.setattr(bump_home_config, "call", fake)
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match="not on master"):
        bump_home_config.merge(645)


def test_merge_fails_when_a_merged_pr_has_no_merge_commit(monkeypatch):
    monkeypatch.setattr(bump_home_config, "call", lambda *a, **k: {"merged": True, "state": "closed"})
    with pytest.raises(SystemExit, match="no merge commit"):
        bump_home_config.merge(645)


def test_on_base_waits_for_the_commit_list_to_catch_up(monkeypatch):
    answers = iter([[{"sha": "1"}], [{"sha": "abc"}]])
    monkeypatch.setattr(bump_home_config, "call", lambda *a, **k: next(answers))
    monkeypatch.setattr(bump_home_config.time, "sleep", lambda s: None)
    assert bump_home_config.on_base("abc")
