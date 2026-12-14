"""Tests for native notification polling in the macOS daemon."""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

httpx = pytest.importorskip("httpx")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from seraph_daemon import ack_notification, fail_notification, fetch_next_notification, poll_loop
from tests.polls import run_polls


class TestNotificationPolling:
    @pytest.mark.asyncio
    async def test_fetch_next_notification_returns_none_on_error(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        result = await fetch_next_notification(mock_client, "http://localhost:8004", "test-daemon")

        assert result is None

    @pytest.mark.asyncio
    async def test_fetch_next_notification_parses_payload(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "notification": {
                "id": "notif-1",
                "title": "Seraph alert",
                "body": "Hello",
            }
        }
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=response)

        result = await fetch_next_notification(mock_client, "http://localhost:8004", "test-daemon")

        assert result == {
            "id": "notif-1",
            "title": "Seraph alert",
            "body": "Hello",
        }

    @pytest.mark.asyncio
    async def test_fetch_next_notification_attaches_paired_headers(self):
        client = AsyncMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"notification": None}
        client.get.return_value = response
        headers = {"X-Seraph-Node-Pairing": "fixture-pairing", "X-Seraph-Node-Device": "fixture-device"}
        await fetch_next_notification(client, "http://localhost:8004", "test-daemon", edge_headers=headers)
        client.get.assert_awaited_once_with(
            "http://localhost:8004/api/observer/notifications/next",
            params={"worker_id": "test-daemon"},
            headers={**headers, "X-Seraph-Daemon-Id": "test-daemon"},
        )

    @pytest.mark.asyncio
    async def test_ack_notification_returns_true_on_success(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"acked": True}
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=response)

        acked = await ack_notification(
            mock_client,
            "http://localhost:8004",
            "notif-1",
            fencing_token=7,
            worker_id="test-daemon",
        )

        assert acked is True

    @pytest.mark.asyncio
    async def test_fail_notification_sends_reason_and_fence(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"failed": True}
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=response)

        failed = await fail_notification(
            mock_client,
            "http://localhost:8004",
            "notif-1",
            reason="display unavailable",
            fencing_token=7,
            worker_id="test-daemon",
        )

        assert failed is True
        mock_client.post.assert_awaited_once_with(
            "http://localhost:8004/api/observer/notifications/notif-1/fail",
            json={"reason": "display unavailable", "worker_id": "test-daemon", "fencing_token": 7},
            headers={"X-Seraph-Daemon-Id": "test-daemon"},
        )

    @pytest.mark.asyncio
    async def test_notification_receipts_send_paired_edge_headers(self):
        """#1258: when paired, each receipt carries the paired credential
        headers alongside the daemon identity, never an Origin or cookie."""
        from seraph_daemon import mark_display_attempted

        edge = {"Authorization": "Bearer synthetic-edge-credential", "X-Seraph-Node-Device": "mac-local-1"}
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"acked": True, "failed": True, "display_attempted": True}
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=response)

        assert await mark_display_attempted(
            mock_client, "http://localhost:8004", "notif-1", 7, "test-daemon", edge_headers=edge,
        ) is True
        assert await ack_notification(
            mock_client, "http://localhost:8004", "notif-1", 7, "test-daemon", edge_headers=edge,
        ) is True
        assert await fail_notification(
            mock_client, "http://localhost:8004", "notif-1", fencing_token=7, worker_id="test-daemon",
            edge_headers=edge,
        ) is True
        expected = {**edge, "X-Seraph-Daemon-Id": "test-daemon"}
        for call in mock_client.post.await_args_list:
            assert call.kwargs["headers"] == expected
        assert edge == {"Authorization": "Bearer synthetic-edge-credential", "X-Seraph-Node-Device": "mac-local-1"}

    @pytest.mark.asyncio
    async def test_poll_loop_displays_and_acks_notification(self):
        notification_payload = {
            "id": "notif-1",
            "title": "Seraph alert",
            "body": "Native path online",
            "fencing_token": 1,
        }
        context_posts: list[dict] = []
        ack_posts: list[str] = []
        notifications = [notification_payload, None, None]

        async def mock_get(url, **kwargs):
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {
                "notification": notifications.pop(0) if notifications else None,
            }
            return response

        async def mock_post(url, **kwargs):
            if "/notifications/" in url:
                ack_posts.append(url)
                response = MagicMock()
                response.status_code = 200
                response.json.return_value = (
                    {"display_attempted": True}
                    if url.endswith("/display-attempted")
                    else {"acked": True}
                )
                return response
            context_posts.append(kwargs.get("json", {}))
            return MagicMock(status_code=200)

        mock_client = AsyncMock()
        mock_client.get = mock_get
        mock_client.post = mock_post
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("seraph_daemon.get_frontmost_app_name", return_value="VS Code"), \
                patch("seraph_daemon.get_window_title", return_value="main.py"), \
                patch("seraph_daemon.get_idle_seconds", return_value=0.0), \
                patch("seraph_daemon.show_notification", return_value=True) as mock_show, \
                patch("httpx.AsyncClient", return_value=mock_client):
            await run_polls(
                poll_loop("http://localhost:8004", interval=0.05, idle_timeout=300, verbose=False),
                polls=4,
            )

        mock_show.assert_called_once_with("Seraph alert", "Native path online")
        assert len(ack_posts) == 2
        assert len(context_posts) >= 1

    @pytest.mark.asyncio
    async def test_poll_loop_does_not_redisplay_notification_when_ack_fails(self):
        notification_payload = {
            "id": "notif-1",
            "title": "Seraph alert",
            "body": "Native path online",
            "fencing_token": 1,
        }
        notifications = [notification_payload, notification_payload, notification_payload, None]
        ack_posts: list[str] = []

        async def mock_get(url, **kwargs):
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {
                "notification": notifications.pop(0) if notifications else None,
            }
            return response

        async def mock_post(url, **kwargs):
            if "/notifications/" in url:
                ack_posts.append(url)
                response = MagicMock()
                if url.endswith("/display-attempted"):
                    response.status_code = 200
                    response.json.return_value = {"display_attempted": True}
                else:
                    response.status_code = 503
                    response.json.return_value = {"acked": False}
                return response
            return MagicMock(status_code=200)

        mock_client = AsyncMock()
        mock_client.get = mock_get
        mock_client.post = mock_post
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("seraph_daemon.get_frontmost_app_name", return_value="VS Code"), \
                patch("seraph_daemon.get_window_title", return_value="main.py"), \
                patch("seraph_daemon.get_idle_seconds", return_value=0.0), \
                patch("seraph_daemon.show_notification", return_value=True) as mock_show, \
                patch("httpx.AsyncClient", return_value=mock_client):
            await run_polls(
                poll_loop("http://localhost:8004", interval=0.05, idle_timeout=300, verbose=False),
                polls=4,
            )

        mock_show.assert_called_once_with("Seraph alert", "Native path online")
        assert len(ack_posts) >= 2
