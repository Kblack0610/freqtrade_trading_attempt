"""Api.request pacing and its retry policy on a fake clock, and the shared venue budget against Postgres."""

import email.utils
import time

import pytest
import requests

from lab.core.api import Api, IDEMPOTENT, retry_after
from lab.core.budget import Budget
from lab.stages.recorder import load_config
from lab.tests.markets_fakes import Resp, Session


class Clock:
    """Sleeping advances time and is recorded; nothing really waits."""

    def __init__(self):
        self.t, self.slept = 0.0, []

    def sleep(self, s):
        self.slept.append(round(s, 6))
        self.t += s


class Shared:
    """A budget stand-in: hands out the waits given, records holds."""

    def __init__(self, *waits):
        self.waits, self.holds = list(waits), []

    def take(self):
        return self.waits.pop(0) if self.waits else 0.0

    def hold(self, secs):
        self.holds.append(secs)


def api(*answers, budget=None, **kw):
    clock = Clock()
    a = Api("v", {"base_url": "https://venue.test", "page_gap_s": 0.1, "retries": 3, **kw}, Session(*answers),
            sleep=clock.sleep, budget=budget)
    return a, clock


def test_a_429_waits_its_back_off_and_never_widens_the_gap():
    a, clock = api((200, {}), (429, {}), (429, {}), (200, {}), (200, {}))
    a.get("/a")  # the first request waits for nothing
    a.get("/b")  # paced, 429 (back off 1 s), paced, 429 (back off 2 s), paced, ok
    assert clock.slept == [0.1, 1.0, 0.1, 2.0, 0.1]
    a.get("/c")
    assert clock.slept[-1] == 0.1


def test_the_gap_stays_page_gap_s():
    a, clock = api(*[(200, {})] * 5)
    for _ in range(5):
        a.get("/x")
    assert clock.slept == [0.1] * 4


def test_retry_after_is_honoured_in_seconds_and_as_a_date():
    a, clock = api(Resp(429, {}, {"Retry-After": "7"}), (200, {}))
    a.get("/x")
    assert clock.slept == [7.0, 0.1]
    later = email.utils.formatdate(time.time() + 30, usegmt=True)
    assert 28 <= retry_after(Resp(429, {}, {"Retry-After": later})) <= 30
    assert retry_after(Resp(429, {})) is None and retry_after(Resp(429, {}, {"Retry-After": "soon"})) is None


def test_the_shared_budget_paces_every_request_and_a_429_holds_it_for_everyone():
    shared = Shared(0.0, 0.5, 0.25)
    a, clock = api((200, {}), (429, {}), (200, {}), budget=shared)
    a.get("/a")
    a.get("/b")
    # /a: no wait. /b: gap 0.1, budget 0.5, 429 holds the budget 1 s and waits it, then gap 0.1 and budget 0.25.
    assert clock.slept == [0.1, 0.5, 1.0, 0.1, 0.25]
    assert shared.holds == [1.0]


def test_retries_run_out_on_a_429():
    a, _ = api(*[(429, {})] * 4)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        a.get("/x")


def test_every_venue_has_a_shared_budget():
    venues = load_config()["venues"]
    for name, cfg in venues.items():
        assert cfg.get("budget_rps", 0) > 0, name
        assert isinstance(Api(name, cfg).budget, Budget)  # no connection until the first request


def test_the_budget_queues_every_caller_of_a_venue_at_its_rate(conn):
    """Three callers of one venue take turns 0.1 s apart; another venue is not slowed. now() is frozen in a
    transaction, so the database's clock stands still like a fake one."""
    callers = [Budget("kalshi", 10, conn) for _ in range(3)]
    other = Budget("manifold", 5, conn)
    with conn.transaction():
        waits = [b.take() for _ in range(2) for b in callers]
        assert waits == pytest.approx([0, 0.1, 0.2, 0.3, 0.4, 0.5])
        assert other.take() == 0
        callers[0].hold(5)  # a 429: nobody calls kalshi for 5 s
        assert callers[1].take() == pytest.approx(5)
        assert callers[2].take() == pytest.approx(5.1)
        assert other.take() == pytest.approx(0.2)


def test_a_turn_does_not_wait_for_the_disk(conn):
    """A commit that waits for its flush holds the venue's row that long, which caps every caller together at one
    request per flush. Only the budget's connection commits this way; the jobs' own writes still wait."""
    budget = Budget("kalshi", 10)
    budget.take()
    assert budget.conn.execute("SHOW synchronous_commit").fetchone()[0] == "off"
    assert conn.execute("SHOW synchronous_commit").fetchone()[0] == "on"
    assert conn.execute("SELECT count(*) FROM venue_budgets WHERE venue = 'kalshi'").fetchone()[0] == 1
    budget.conn.close()


def test_a_budget_refuses_no_rate():
    with pytest.raises(ValueError):
        Budget("kalshi", 0)


class Wire:
    """Answers any method from a queue of Resp, or raises an exception queued, and records each attempt as sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def request(self, method, url, params, json, headers, timeout):
        self.sent.append((method, params, headers))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def wired(*answers, budget=None, clock=None):
    clock, wire = clock or Clock(), Wire(*answers)
    a = Api("v", {"base_url": "https://venue.test", "page_gap_s": 0.1, "retries": 3}, wire, sleep=clock.sleep,
            budget=budget)
    return a, wire, clock


def test_a_signature_and_its_params_are_built_again_for_every_attempt():
    ticks = iter(range(1, 10))
    a, wire, _ = wired(Resp(429), Resp(503), Resp(200))
    a.request("GET", "/x", lambda: {"ts": next(ticks)}, headers=lambda q: {"sig": f"signed-{q['ts']}"})
    assert wire.sent == [("GET", {"ts": n}, {"sig": f"signed-{n}"}) for n in (1, 2, 3)]


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_write_is_never_sent_again_after_a_5xx(method, status):
    """A write that drew a 5xx may have been carried out: an order placed. It comes back to the caller at once."""
    a, wire, clock = wired(Resp(status), Resp(200))
    assert a.request(method, "/orders", body={"n": 1}).status_code == status
    assert len(wire.sent) == 1 and clock.slept == []


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_is_sent_again_on_a_429_after_its_retry_after(method):
    """A 429 means the provider did not act on it, so a write is retried, and the shared budget is held as long."""
    shared = Shared()
    a, wire, clock = wired(Resp(429, {}, {"Retry-After": "3"}), Resp(201), budget=shared)
    assert a.request(method, "/orders", body={"n": 1}).status_code == 201
    assert [m for m, _, _ in wire.sent] == [method, method]
    assert clock.slept == [3.0, 0.1] and shared.holds == [3.0]


@pytest.mark.parametrize("method", sorted(IDEMPOTENT))
def test_an_idempotent_method_is_sent_again_on_a_5xx(method):
    a, wire, _ = wired(Resp(503), Resp(200))
    assert a.request(method, "/orders/o1").status_code == 200 and len(wire.sent) == 2


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("err", [requests.Timeout("slow"), requests.ConnectionError("down")])
def test_a_write_that_timed_out_or_dropped_is_raised_at_once(method, err):
    """A write that timed out may have arrived, an order placed, so it is never sent again."""
    a, wire, _ = wired(err, Resp(200))
    with pytest.raises(type(err)):
        a.request(method, "/x")
    assert len(wire.sent) == 1


@pytest.mark.parametrize("method", sorted(IDEMPOTENT))
@pytest.mark.parametrize("err", [requests.Timeout("slow"), requests.ConnectionError("down")])
def test_an_idempotent_method_is_sent_again_after_a_dropped_connection(method, err):
    """A Kalshi SSLError and a Manifold connection reset each failed a recorder Job on 2026-11-13 on a GET."""
    shared = Shared()
    a, wire, clock = wired(err, Resp(200), budget=shared)
    assert a.request(method, "/x").status_code == 200 and len(wire.sent) == 2
    assert clock.slept == [1.0, 0.1] and shared.holds == []


def reader(*answers, **kw):
    clock, wire = Clock(), Wire(*answers)
    return Api("v", {"base_url": "https://venue.test", "page_gap_s": 0.1, "retries": 3}, wire, sleep=clock.sleep,
               reads=frozenset({"/balance"}), **kw), wire


@pytest.mark.parametrize("first", [Resp(503), requests.Timeout("slow"), requests.ConnectionError("down")])
def test_a_post_path_that_only_reads_is_sent_again_and_any_other_post_is_not(first):
    """Tastytrade's token exchange drew one 503 and failed the hourly broker read (2026-12-23, ar-10116)."""
    a, wire = reader(first, Resp(200))
    assert a.request("POST", "/balance").status_code == 200 and len(wire.sent) == 2
    a, wire = reader(Resp(503), Resp(200))
    assert a.request("POST", "/orders").status_code == 503 and len(wire.sent) == 1


def test_a_5xx_that_asks_for_a_long_wait_goes_back_to_the_caller_and_a_429_is_waited_out():
    """Sleeping through a maintenance window's Retry-After would run a CronJob into its deadline."""
    a, wire, clock = wired(Resp(503, {}, {"Retry-After": "900"}), Resp(200))
    assert a.request("GET", "/x").status_code == 503 and len(wire.sent) == 1 and clock.slept == []
    a, wire, clock = wired(Resp(503, {}, {"Retry-After": "60"}), Resp(200))
    assert a.request("GET", "/x").status_code == 200 and clock.slept == [60.0, 0.1]
    a, wire, clock = wired(Resp(429, {}, {"Retry-After": "90"}), Resp(200))
    assert a.request("GET", "/x").status_code == 200 and clock.slept == [90.0, 0.1]


def test_a_fault_in_a_2xx_body_is_sent_again_only_where_a_5xx_would_be():
    fault = {"fault": lambda r: r.status_code == 200}
    a, wire = reader(Resp(200), Resp(201), **fault)
    assert a.request("POST", "/balance").status_code == 201 and len(wire.sent) == 2
    a, wire = reader(Resp(200), Resp(201), **fault)
    assert a.request("POST", "/orders").status_code == 200 and len(wire.sent) == 1
    a, wire = reader(*[Resp(200)] * 4, **fault)
    assert a.request("POST", "/balance").status_code == 200 and len(wire.sent) == 4  # out of retries: the caller reads it


def test_dropped_connections_run_out_of_retries():
    a, wire, _ = wired(*[requests.ConnectionError("down")] * 4)
    with pytest.raises(requests.ConnectionError):
        a.request("GET", "/x")
    assert len(wire.sent) == 4


def test_a_4xx_is_returned_once_and_get_raises_on_it():
    a, wire, _ = wired(Resp(404), Resp(400))
    assert a.request("POST", "/x").status_code == 404
    with pytest.raises(RuntimeError, match="HTTP 400"):
        a.get("/y")
    assert len(wire.sent) == 2


def test_two_clients_on_one_provider_take_their_turns_from_one_budget():
    """Polymarket's two hosts, or the Manifold reader and its drill: one budget, so a 429 on one pauses both."""
    shared, clock = Shared(0.0, 0.5), Clock()
    a, _, _ = wired(Resp(200), Resp(429), Resp(200), budget=shared, clock=clock)
    b, _, _ = wired(Resp(200), budget=shared, clock=clock)
    a.request("GET", "/a")
    b.request("GET", "/b")  # the budget's second slot: 0.5
    a.request("GET", "/c")  # gap 0.1, budget empty, 429 holds the budget 1 s for b too, then gap 0.1
    assert clock.slept == [0.5, 0.1, 1.0, 0.1] and shared.holds == [1.0]
