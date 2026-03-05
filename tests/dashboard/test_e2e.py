"""End-to-end browser tests for the Foreman Dashboard.

Uses Playwright to launch a real browser against the dashboard server
with mock session data. Covers the key UI features:

- Page loads and shows session cards
- Stats bar reflects session counts
- Filters work (user, status, search)
- Full-page session detail view opens and shows timeline
- Navigation back to dashboard works (back link, Escape key)

Run with:
    uv run pytest tests/dashboard/test_e2e.py -v

Requires: playwright (pip install playwright)
These tests are skipped automatically if playwright is not installed.
"""

from __future__ import annotations

import shutil
import threading
from datetime import UTC, datetime
from http.server import HTTPServer

import pytest

from foreman.dashboard.server import DashboardHandler
from tests.dashboard.mock_sessions import create_mock_logs

# Skip the entire module if playwright is not installed
pw_api = pytest.importorskip("playwright.sync_api")

# Use system chromium if playwright's bundled one isn't installed
CHROMIUM_PATH = shutil.which("chromium") or shutil.which("chromium-browser")

# Fixed time so mock data is discoverable
FIXED_NOW = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)

# Mobile viewport dimensions (iPhone-sized)
MOBILE_WIDTH = 375
MOBILE_HEIGHT = 812


@pytest.fixture(scope="module")
def dashboard_url(tmp_path_factory, _patch_datetime):
    """Start a dashboard server with mock data, yield its URL."""
    logs_dir = create_mock_logs(tmp_path_factory.mktemp("logs"), now=FIXED_NOW)

    original_logs = getattr(DashboardHandler, "logs_dir", None)
    original_token = getattr(DashboardHandler, "auth_token", None)

    DashboardHandler.logs_dir = logs_dir
    DashboardHandler.auth_token = None

    server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    if original_logs is not None:
        DashboardHandler.logs_dir = original_logs
    DashboardHandler.auth_token = original_token


@pytest.fixture(scope="module")
def _patch_datetime():
    """Monkeypatch datetime in log_parser at module scope."""
    import foreman.dashboard.log_parser as lp

    original = lp.datetime

    class FakeDT:
        @staticmethod
        def now(tz=None):
            return FIXED_NOW

        fromisoformat = staticmethod(datetime.fromisoformat)

    lp.datetime = FakeDT
    yield
    lp.datetime = original


@pytest.fixture(scope="module")
def _browser():
    """Launch a Playwright browser once for the module."""
    with pw_api.sync_playwright() as p:
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-gpu"],
        }
        if CHROMIUM_PATH:
            launch_kwargs["executable_path"] = CHROMIUM_PATH
        browser = p.chromium.launch(**launch_kwargs)
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def browser_context(_browser):
    """Desktop viewport context (1280x900)."""
    context = _browser.new_context(viewport={"width": 1280, "height": 900})
    yield context
    context.close()


@pytest.fixture(scope="module")
def mobile_context(_browser):
    """Mobile viewport context (375x812 — iPhone-sized)."""
    context = _browser.new_context(
        viewport={"width": MOBILE_WIDTH, "height": MOBILE_HEIGHT}
    )
    yield context
    context.close()


@pytest.fixture()
def page(browser_context):
    """Create a fresh page for each test."""
    pg = browser_context.new_page()
    yield pg
    pg.close()


@pytest.fixture()
def mobile_page(mobile_context):
    """Create a fresh mobile-sized page for each test."""
    pg = mobile_context.new_page()
    yield pg
    pg.close()


def _wait_for_api(page, dashboard_url):
    """Navigate to the dashboard and wait for API data to render."""
    page.goto(dashboard_url)
    page.wait_for_function(
        "document.getElementById('stat-active').textContent !== '-'",
        timeout=10_000,
    )


class TestDashboardLoads:
    def test_page_title(self, page, dashboard_url):
        page.goto(dashboard_url)
        assert "Foreman Dashboard" in page.title()

    def test_header_visible(self, page, dashboard_url):
        page.goto(dashboard_url)
        header = page.locator("h1")
        assert header.is_visible()
        assert "Foreman Dashboard" in header.text_content()


class TestSessionCards:
    def test_waiting_card_rendered(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)
        cards = page.locator(".waiting-card")
        assert cards.count() >= 1

    def test_active_card_rendered(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)
        cards = page.locator(".session-card")
        # We have active + completed cards
        assert cards.count() >= 1

    def test_waiting_card_shows_agent_message(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)
        card = page.locator(".waiting-card").first
        text = card.text_content()
        # The waiting session's agent message mentions "200 status"
        assert "200 status" in text or "update the test" in text


class TestStatsBar:
    def test_stats_update(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        active = page.locator("#stat-active").text_content()
        waiting = page.locator("#stat-waiting").text_content()
        completed = page.locator("#stat-completed").text_content()

        # We have 1 active, 1 waiting, 3 completed (completed+error+mr)
        assert int(active) == 1
        assert int(waiting) == 1
        assert int(completed) == 3


class TestFilters:
    def test_filter_by_status(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Filter to "Active" only — wait for the API response
        with page.expect_response("**/api/sessions*"):
            page.select_option("#filter-status", "active")

        # Waiting cards should be gone
        assert page.locator(".waiting-card").count() == 0
        assert page.locator(".session-card.completed").count() == 0
        cards = page.locator(".session-card:not(.completed)")
        assert cards.count() >= 1

    def test_filter_by_user(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Wait for user dropdown to populate
        page.wait_for_function(
            "document.getElementById('filter-user').options.length > 1",
            timeout=10_000,
        )

        with page.expect_response("**/api/sessions*"):
            page.select_option("#filter-user", "alice")

        # Only alice's session should be visible (1 active card)
        total_visible = (
            page.locator(".session-card").count()
            + page.locator(".waiting-card").count()
        )
        assert total_visible == 1

    def test_search_filter(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Search for "refactor" (charlie's session) — client-side filter
        page.fill("#filter-search", "refactor")
        # Search is client-side, so just wait for DOM update
        page.wait_for_function(
            "document.querySelectorAll('.session-card').length <= 2",
            timeout=5000,
        )

        # The refactor session should be present
        content = page.locator("#dashboard-content").text_content()
        assert "refactor" in content.lower()


class TestDetailPage:
    def test_open_detail_via_click(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Click the first session card
        page.locator(".session-card").first.click()

        # Detail page should be visible
        detail = page.locator("#detail-page")
        detail.wait_for(state="visible", timeout=5000)
        assert detail.is_visible()

        # URL should have changed to /session/<name>
        assert "/session/" in page.url

    def test_detail_shows_timeline(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Click a session card
        page.locator(".session-card").first.click()
        page.locator("#detail-page").wait_for(state="visible", timeout=5000)

        # Wait for timeline to load
        page.wait_for_selector(".timeline", timeout=10_000)
        entries = page.locator(".tl-entry")
        assert entries.count() >= 1

    def test_detail_via_url(self, page, dashboard_url):
        """Opening via /session/<name> URL should show the detail page."""
        page.goto(f"{dashboard_url}/session/green-web-a2")

        # Detail page should be visible
        detail = page.locator("#detail-page")
        detail.wait_for(state="visible", timeout=10_000)

        # Wait for title to update from default "Session" placeholder
        page.wait_for_function(
            "document.getElementById('detail-title').textContent !== 'Session'",
            timeout=10_000,
        )
        title = page.locator("#detail-title").text_content()
        assert "green-web-a2" in title

    def test_close_detail_via_back_link(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Open detail
        page.locator(".session-card").first.click()
        detail = page.locator("#detail-page")
        detail.wait_for(state="visible", timeout=5000)

        # Close via back link
        page.locator("#detail-back").click()
        page.wait_for_function(
            "document.getElementById('detail-page').style.display === 'none'",
            timeout=5000,
        )
        assert not detail.is_visible()
        # Dashboard should be visible again
        assert page.locator("#dashboard-content").is_visible()

    def test_close_detail_via_escape(self, page, dashboard_url):
        _wait_for_api(page, dashboard_url)

        # Open detail
        page.locator(".session-card").first.click()
        detail = page.locator("#detail-page")
        detail.wait_for(state="visible", timeout=5000)

        # Close via Escape key
        page.keyboard.press("Escape")
        page.wait_for_function(
            "document.getElementById('detail-page').style.display === 'none'",
            timeout=5000,
        )
        assert not detail.is_visible()
        # Dashboard should be visible again
        assert page.locator("#dashboard-content").is_visible()


class TestMobileLayout:
    """Verify the dashboard responds correctly at mobile viewport (375px)."""

    def test_no_horizontal_overflow(self, mobile_page, dashboard_url):
        """Body should not be wider than the viewport — no sideways scroll."""
        _wait_for_api(mobile_page, dashboard_url)
        overflow = mobile_page.evaluate(
            "document.documentElement.scrollWidth"
            " > document.documentElement.clientWidth"
        )
        assert not overflow, "Page has horizontal overflow on mobile"

    def test_header_visible_and_stacked(self, mobile_page, dashboard_url):
        """Header and stats should be visible and wrapped, not cut off."""
        _wait_for_api(mobile_page, dashboard_url)
        header = mobile_page.locator("h1")
        assert header.is_visible()
        stats = mobile_page.locator("#stats-bar")
        assert stats.is_visible()
        # Stats bar should not overflow the viewport
        stats_box = stats.bounding_box()
        assert stats_box is not None
        assert stats_box["x"] + stats_box["width"] <= MOBILE_WIDTH + 1  # 1px tolerance

    def test_session_cards_fit_viewport(self, mobile_page, dashboard_url):
        """Session cards should not exceed the viewport width."""
        _wait_for_api(mobile_page, dashboard_url)
        cards = mobile_page.locator(".session-card")
        assert cards.count() >= 1
        for i in range(cards.count()):
            box = cards.nth(i).bounding_box()
            assert box is not None
            assert box["x"] >= 0, f"Card {i} overflows left"
            assert box["x"] + box["width"] <= MOBILE_WIDTH + 1, (
                f"Card {i} overflows right"
            )

    def test_filters_wrap_on_mobile(self, mobile_page, dashboard_url):
        """Filter controls should wrap and remain usable, not overflow."""
        _wait_for_api(mobile_page, dashboard_url)
        filters = mobile_page.locator(".filters")
        box = filters.bounding_box()
        assert box is not None
        assert box["x"] + box["width"] <= MOBILE_WIDTH + 1, (
            "Filters overflow the viewport"
        )
        # Search input should be visible
        search = mobile_page.locator("#filter-search")
        assert search.is_visible()

    def test_detail_page_no_overflow(self, mobile_page, dashboard_url):
        """Detail page should also fit the mobile viewport."""
        _wait_for_api(mobile_page, dashboard_url)
        mobile_page.locator(".session-card").first.click()
        mobile_page.locator("#detail-page").wait_for(state="visible", timeout=5000)
        mobile_page.wait_for_selector(".timeline", timeout=10_000)
        overflow = mobile_page.evaluate(
            "document.documentElement.scrollWidth"
            " > document.documentElement.clientWidth"
        )
        assert not overflow, "Detail page has horizontal overflow on mobile"

    def test_session_name_readable(self, mobile_page, dashboard_url):
        """Session name text should not be clipped to zero width."""
        _wait_for_api(mobile_page, dashboard_url)
        names = mobile_page.locator(".session-name")
        assert names.count() >= 1
        for i in range(names.count()):
            box = names.nth(i).bounding_box()
            assert box is not None
            assert box["width"] > 50, f"Session name {i} is too narrow to read"
