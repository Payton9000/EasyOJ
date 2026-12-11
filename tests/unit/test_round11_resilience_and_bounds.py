"""Round 11 Hypothesis property tests and HTTP edge-case tests for rate limiting & pagination."""
from datetime import datetime, timedelta
import time

from hypothesis import given, settings, strategies as st

from app.utils.pagination import parse_pagination
from app.utils.rate_limit import BoundedWindowLimiter, LoginRateLimiter


@given(
    keys=st.lists(st.text(min_size=1, max_size=24).filter(lambda s: s.strip() != ""), min_size=1, max_size=250),
    max_entries=st.integers(min_value=1, max_value=32),
    max_events=st.integers(min_value=1, max_value=5),
)
@settings(max_examples=40, deadline=None)
def test_prop_56_bounded_window_limiter_strict_cardinality_and_quota(keys, max_entries, max_events):
    limiter = BoundedWindowLimiter(max_events=max_events, window_seconds=60, max_entries=max_entries)
    base = datetime(2026, 12, 10, 12, 0, 0)
    for idx, key in enumerate(keys):
        limiter.allow(key, now=base + timedelta(milliseconds=idx))
        assert len(limiter._states) <= max_entries
        for state in limiter._states.values():
            assert 0 <= state.events <= max_events


@given(
    keys=st.lists(st.text(min_size=1, max_size=24).filter(lambda s: s.strip() != ""), min_size=1, max_size=200),
    max_entries=st.integers(min_value=1, max_value=32),
)
@settings(max_examples=30, deadline=None)
def test_prop_56b_login_rate_limiter_strict_cardinality(keys, max_entries):
    limiter = LoginRateLimiter(max_failures=3, lockout_seconds=60, window_seconds=300, max_entries=max_entries)
    base = datetime(2026, 12, 10, 12, 0, 0)
    for idx, key in enumerate(keys):
        limiter.record_failure(key, now=base + timedelta(milliseconds=idx))
        assert len(limiter._states) <= max_entries


def test_rate_limiter_o1_amortized_under_high_cardinality_flood():
    limiter = BoundedWindowLimiter(max_events=30, window_seconds=60, max_entries=2000)
    base = datetime(2026, 12, 10, 12, 0, 0)
    t0 = time.perf_counter()
    for i in range(15000):
        limiter.allow(f"attacker-ip-{i}", now=base + timedelta(milliseconds=i))
    elapsed = time.perf_counter() - t0
    assert len(limiter._states) <= 2000
    assert elapsed < 1.5, f"High-cardinality flood took {elapsed:.2f}s (expected O(1) < 1.5s)"


@given(
    raw_page=st.one_of(st.integers(), st.text(max_size=16), st.booleans(), st.none()),
    raw_per=st.one_of(st.integers(), st.text(max_size=16), st.booleans(), st.none()),
    max_page=st.integers(min_value=1, max_value=10000),
    max_per=st.integers(min_value=1, max_value=200),
)
@settings(max_examples=60, deadline=None)
def test_prop_57_pagination_clamping_never_crashes(raw_page, raw_per, max_page, max_per):
    page, per_page = parse_pagination(
        {"page": raw_page, "per_page": raw_per},
        default_per_page=20,
        max_per_page=max_per,
        max_page=max_page,
    )
    assert 1 <= page <= max_page
    assert 1 <= per_page <= max_per


def test_http_pagination_and_filter_edge_cases(client):
    for url in (
        "/api/problems?page=0&per_page=-5",
        "/api/problems?page=-999&per_page=999999",
        "/api/problems?page=999999999&per_page=abc",
        "/api/problems?page=abc&q=%25_%3Cscript%3Ealert(1)%3C/script%3E",
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        data = resp.get_json()["data"]
        assert 1 <= data["page"] <= 10000
        assert 1 <= data["per_page"] <= 100

    for web_url in (
        "/problems?page=-1&q=<script>alert(1)</script>",
        "/submissions?page=0&status=<script>alert(1)</script>",
    ):
        resp = client.get(web_url)
        assert resp.status_code in (200, 302)
        assert "<script>alert(1)</script>" not in resp.get_data(as_text=True)
