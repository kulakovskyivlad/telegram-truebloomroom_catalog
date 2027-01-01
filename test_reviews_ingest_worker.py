import asyncio
import io
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

# bot_catalog.py requires these variables at import time. Use only fictional
# local test values; never read .env or production secrets here.
os.environ.update({
    "TELEGRAM_BOT_TOKEN": "000000000:LOCAL_TEST_TOKEN",
    "SPREADSHEET_ID": "LOCAL_TEST_SPREADSHEET",
    "ADMIN_CHAT_IDS": "1",
    "RENDER_EXTERNAL_URL": "http://localhost",
    "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
    "CONSULTATION_ADMIN_ID": "1",
    "TELEGRAM_WEBHOOK_SECRET_TOKEN": "local-test-telegram-secret",
    "REVIEWS_SITE_API_URL": "http://localhost:3000/api/internal/reviews/telegram",
    "REVIEWS_INTERNAL_API_SECRET": "local-test-reviews-secret",
})

import bot_catalog


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_task(
    group_id="group-1",
    generation=2,
    lease_token="lease-token-1",
    chat_id=-1003668734199,
    thread_id=4,
    message_id=501,
    update_id=1001,
):
    return {
        "groupId": group_id,
        "generation": generation,
        "leaseToken": lease_token,
        "attempts": 1,
        "reviewId": None,
        "messages": [
            {
                "updateId": update_id,
                "messageId": message_id,
                "receivedAt": "2026-12-30T10:00:00.000Z",
                "payload": {
                    "update_id": update_id,
                    "message": {
                        "message_id": message_id,
                        "date": 1767000000,
                        "chat": {"id": chat_id},
                        "message_thread_id": thread_id,
                        "text": "Test review",
                    },
                },
            }
        ],
    }


def make_http_error(status, body=b'{"error":"test"}'):
    return HTTPError(
        "http://localhost/test",
        status,
        "test error",
        {},
        io.BytesIO(body),
    )


class ReviewsIngestWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_processing_sends_exact_completion(self):
        task = make_task(
            group_id="group-success",
            generation=7,
            lease_token="lease-abc",
        )
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {
                "ok": True,
                "status": "PROCESSED",
                "reviewId": "review-1",
            }

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 120,
            )

        self.assertTrue(processed)
        self.assertEqual(
            calls,
            [
                (
                    "/api/internal/reviews/telegram/tasks/complete",
                    "POST",
                    {
                        "groupId": "group-success",
                        "generation": 7,
                        "leaseToken": "lease-abc",
                        "success": True,
                    },
                )
            ],
        )

    async def test_temporary_completion_error_is_retried(self):
        task = make_task()
        responses = [
            make_http_error(503, b'{"error":"Temporary"}'),
            {"ok": True, "status": "PROCESSED", "reviewId": "review-2"},
        ]

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "REVIEWS_INGEST_RETRY_BASE_DELAY",
            0.01,
        ), patch.object(
            bot_catalog,
            "REVIEWS_INGEST_RETRY_MAX_DELAY",
            0.01,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 5,
            )

        self.assertTrue(processed)
        self.assertEqual(responses, [])

    async def test_network_error_is_retried(self):
        task = make_task()
        calls = []
        responses = [
            URLError("temporary connection failure"),
            {"ok": True, "status": "PROCESSED", "reviewId": "review-3"},
        ]

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append(payload)
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "REVIEWS_INGEST_RETRY_BASE_DELAY",
            0.01,
        ), patch.object(
            bot_catalog,
            "REVIEWS_INGEST_RETRY_MAX_DELAY",
            0.01,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 5,
            )

        self.assertTrue(processed)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

    async def test_processing_error_reported_as_unsuccessful(self):
        task = make_task(chat_id=-1000000000000)
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {"ok": True, "status": "RETRY_WAIT"}

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 120,
            )

        self.assertTrue(processed)
        self.assertEqual(len(calls), 1)
        path, method, payload = calls[0]
        self.assertEqual(
            path,
            "/api/internal/reviews/telegram/tasks/complete",
        )
        self.assertEqual(method, "POST")
        self.assertEqual(payload["groupId"], "group-1")
        self.assertEqual(payload["generation"], 2)
        self.assertEqual(payload["leaseToken"], "lease-token-1")
        self.assertIs(payload["success"], False)
        self.assertIn("another chat", payload["error"])
        self.assertLessEqual(len(payload["error"]), 2000)

    async def test_expired_local_lease_does_not_submit_completion(self):
        task = make_task()
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {"ok": True, "status": "PROCESSED"}

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() - 1,
            )

        self.assertFalse(processed)
        self.assertEqual(calls, [])

    async def test_server_lease_lost_409_is_not_retried(self):
        task = make_task()
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            raise make_http_error(409, b'{"error":"Lease lost"}')

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 120,
            )

        self.assertFalse(processed)
        self.assertEqual(len(calls), 1)

    async def test_worker_with_no_available_tasks(self):
        stop_event = asyncio.Event()
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {
                "ok": True,
                "count": 0,
                "leaseSeconds": 120,
                "tasks": [],
            }

        async def stop_after_first_poll(event, timeout):
            event.set()

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "_reviews_ingest_wait",
            side_effect=stop_after_first_poll,
        ):
            await asyncio.wait_for(
                bot_catalog.reviews_ingest_worker(stop_event),
                timeout=2,
            )

        self.assertEqual(
            calls,
            [("/api/internal/reviews/telegram/tasks", "GET", None)],
        )

    async def test_worker_skips_duplicate_group_in_one_batch(self):
        stop_event = asyncio.Event()
        task = make_task(group_id="group-duplicate")
        completion_calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            if path == "/api/internal/reviews/telegram/tasks":
                return {
                    "ok": True,
                    "count": 2,
                    "leaseSeconds": 120,
                    "tasks": [task, task],
                }

            completion_calls.append((path, method, payload))
            return {"ok": True, "status": "PROCESSED", "reviewId": "r"}

        async def stop_after_first_poll(event, timeout):
            event.set()

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "_reviews_ingest_wait",
            side_effect=stop_after_first_poll,
        ):
            await asyncio.wait_for(
                bot_catalog.reviews_ingest_worker(stop_event),
                timeout=2,
            )

        self.assertEqual(len(completion_calls), 1)
        self.assertEqual(
            completion_calls[0][2]["groupId"],
            "group-duplicate",
        )

    async def test_stop_event_prevents_confirmation(self):
        task = make_task()
        stop_event = asyncio.Event()
        stop_event.set()
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {"ok": True, "status": "PROCESSED"}

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 120,
                stop_event=stop_event,
            )

        self.assertFalse(processed)
        self.assertEqual(calls, [])

    async def test_completion_http_timeout_limited_by_task_deadline(self):
        clock = FakeClock()
        task = make_task()
        timeouts = []
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            timeouts.append(timeout)
            calls.append((path, method, payload))
            return {"ok": True, "status": "PROCESSED"}

        with patch.object(
            bot_catalog,
            "time",
            SimpleNamespace(monotonic=clock.monotonic),
        ), patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed_short = await bot_catalog._reviews_process_ingest_task(
                task,
                10.0,
            )
            processed_long = await bot_catalog._reviews_process_ingest_task(
                task,
                100.0,
            )

        self.assertTrue(processed_short)
        self.assertTrue(processed_long)
        self.assertEqual(timeouts, [10.0, 30.0])
        self.assertEqual(len(calls), 2)

    async def test_worker_uses_safety_margin_and_per_task_budgets(self):
        clock = FakeClock()
        stop_event = asyncio.Event()
        first = make_task(
            group_id="group-first",
            generation=11,
            lease_token="lease-first",
            message_id=501,
            update_id=1001,
        )
        second = make_task(
            group_id="group-second",
            generation=22,
            lease_token="lease-second",
            message_id=502,
            update_id=1002,
        )
        completion_calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            if path == "/api/internal/reviews/telegram/tasks":
                return {
                    "ok": True,
                    "count": 2,
                    "leaseSeconds": 10,
                    "tasks": [first, second],
                }

            completion_calls.append((payload, timeout))
            return {"ok": True, "status": "PROCESSED", "reviewId": "r"}

        async def fake_wait(event, timeout):
            clock.advance(timeout)
            if timeout == bot_catalog.REVIEWS_INGEST_POLL_INTERVAL:
                event.set()

        with patch.object(
            bot_catalog,
            "time",
            SimpleNamespace(monotonic=clock.monotonic),
        ), patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "_reviews_ingest_wait",
            side_effect=fake_wait,
        ):
            await asyncio.wait_for(
                bot_catalog.reviews_ingest_worker(stop_event),
                timeout=2,
            )

        self.assertEqual(len(completion_calls), 2)
        first_payload, first_timeout = completion_calls[0]
        second_payload, second_timeout = completion_calls[1]
        self.assertEqual(
            first_payload,
            {
                "groupId": "group-first",
                "generation": 11,
                "leaseToken": "lease-first",
                "success": True,
            },
        )
        self.assertEqual(
            second_payload,
            {
                "groupId": "group-second",
                "generation": 22,
                "leaseToken": "lease-second",
                "success": True,
            },
        )
        # Lease 10s - safety margin 5s = 5s total, split across 2 tasks.
        self.assertEqual(first_timeout, 2.5)
        self.assertEqual(second_timeout, 5.0)

    async def test_get_response_delay_consumes_batch_lease_budget(self):
        clock = FakeClock()
        stop_event = asyncio.Event()
        first = make_task(
            group_id="group-first",
            generation=11,
            lease_token="lease-first",
            message_id=501,
            update_id=1001,
        )
        second = make_task(
            group_id="group-second",
            generation=22,
            lease_token="lease-second",
            message_id=502,
            update_id=1002,
        )
        completion_calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            if path == "/api/internal/reviews/telegram/tasks":
                # The server starts the lease before sending the response.
                clock.advance(10.0)
                return {
                    "ok": True,
                    "count": 2,
                    "leaseSeconds": 20,
                    "tasks": [first, second],
                }

            completion_calls.append((clock.now, payload, timeout))
            return {"ok": True, "status": "PROCESSED", "reviewId": "r"}

        async def fake_wait(event, timeout):
            clock.advance(timeout)
            if timeout == bot_catalog.REVIEWS_INGEST_POLL_INTERVAL:
                event.set()

        with patch.object(
            bot_catalog,
            "time",
            SimpleNamespace(monotonic=clock.monotonic),
        ), patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "_reviews_ingest_wait",
            side_effect=fake_wait,
        ):
            await asyncio.wait_for(
                bot_catalog.reviews_ingest_worker(stop_event),
                timeout=2,
            )

        self.assertEqual(len(completion_calls), 2)
        # Lease 20s - safety margin 5s, counted from before the GET request.
        # At response time t=10 only 5s remain; 2 tasks split it into 2.5s + 5s.
        self.assertEqual(completion_calls[0][0], 10.0)
        self.assertEqual(completion_calls[0][2], 2.5)
        self.assertEqual(completion_calls[1][2], 5.0)

    async def test_first_task_retry_does_not_starve_second_task(self):
        clock = FakeClock()
        stop_event = asyncio.Event()
        first = make_task(
            group_id="slow-first",
            generation=11,
            lease_token="lease-first",
            message_id=501,
            update_id=1001,
        )
        second = make_task(
            group_id="fast-second",
            generation=22,
            lease_token="lease-second",
            message_id=502,
            update_id=1002,
        )
        completion_calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            if path == "/api/internal/reviews/telegram/tasks":
                return {
                    "ok": True,
                    "count": 2,
                    "leaseSeconds": 120,
                    "tasks": [first, second],
                }

            completion_calls.append((clock.now, payload, timeout))
            if payload["groupId"] == "slow-first":
                raise make_http_error(503, b'{"error":"Temporary"}')

            return {
                "ok": True,
                "status": "PROCESSED",
                "reviewId": "review-second",
            }

        async def fake_wait(event, timeout):
            clock.advance(timeout)
            if timeout == bot_catalog.REVIEWS_INGEST_POLL_INTERVAL:
                event.set()

        with patch.object(
            bot_catalog,
            "time",
            SimpleNamespace(monotonic=clock.monotonic),
        ), patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ), patch.object(
            bot_catalog,
            "_reviews_ingest_wait",
            side_effect=fake_wait,
        ):
            await asyncio.wait_for(
                bot_catalog.reviews_ingest_worker(stop_event),
                timeout=2,
            )

        slow_calls = [
            call
            for call in completion_calls
            if call[1]["groupId"] == "slow-first"
        ]
        second_calls = [
            call
            for call in completion_calls
            if call[1]["groupId"] == "fast-second"
        ]

        self.assertGreater(len(slow_calls), 1)
        self.assertEqual(len(second_calls), 1)
        self.assertLess(slow_calls[-1][0], 57.5)
        self.assertEqual(second_calls[0][0], 55.0)
        self.assertEqual(second_calls[0][1]["generation"], 22)
        self.assertEqual(
            second_calls[0][1]["leaseToken"],
            "lease-second",
        )
        self.assertIs(second_calls[0][1]["success"], True)
        self.assertLess(second_calls[0][0], 115.0)
        for call in slow_calls:
            self.assertEqual(call[1]["generation"], 11)
            self.assertEqual(call[1]["leaseToken"], "lease-first")

    async def test_old_thread_id_is_rejected_by_ingest_worker(self):
        self.assertEqual(bot_catalog.REVIEWS_INGEST_THREAD_ID, 4)
        task = make_task(thread_id=15)
        calls = []

        def fake_api_request(
            path,
            method="GET",
            payload=None,
            timeout=30,
        ):
            calls.append((path, method, payload))
            return {"ok": True, "status": "PROCESSED"}

        with patch.object(
            bot_catalog,
            "_reviews_api_request",
            side_effect=fake_api_request,
        ):
            processed = await bot_catalog._reviews_process_ingest_task(
                task,
                time.monotonic() + 120,
            )

        self.assertTrue(processed)
        self.assertEqual(len(calls), 1)
        payload = calls[0][2]
        self.assertIs(payload["success"], False)
        self.assertIn("another thread", payload["error"])


class ReviewsWebhookTests(unittest.TestCase):
    def setUp(self):
        self.client = bot_catalog.flask_app.test_client()
        self.headers = {
            "X-Telegram-Bot-Api-Secret-Token":
                "local-test-telegram-secret",
        }

    def make_update(self, message_fields, thread_id=4):
        message = {
            "message_id": 900001,
            "date": 1767000000,
            "chat": {"id": -1003668734199},
            "message_thread_id": thread_id,
        }
        message.update(message_fields)
        return {
            "update_id": 1900000001,
            "message": message,
        }

    def test_webhook_text_reply_with_reply_to_message_is_forwarded(self):
        payload = self.make_update({
            "text": "Отзыв клиента",
            "reply_to_message": {
                "message_id": 900000,
                "text": "Предыдущее сообщение",
            },
        })

        with patch.object(
            bot_catalog,
            "forward_review_to_site",
            return_value=(202, '{"ok":true}'),
        ) as forward:
            response = self.client.post(
                "/telegram",
                json=payload,
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"status": "review_accepted"},
        )
        forward.assert_called_once_with(payload)

    def test_webhook_forwards_supported_media_and_captions(self):
        cases = [
            {"photo": [{"file_id": "photo-1"}]},
            {"video": {"file_id": "video-1"}},
            {"caption": "Подпись к фото"},
            {"text": "Текст"},
        ]

        for fields in cases:
            with self.subTest(fields=fields), patch.object(
                bot_catalog,
                "forward_review_to_site",
                return_value=(202, '{"ok":true}'),
            ) as forward:
                payload = self.make_update(fields)
                response = self.client.post(
                    "/telegram",
                    json=payload,
                    headers=self.headers,
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.get_json(),
                    {"status": "review_accepted"},
                )
                forward.assert_called_once_with(payload)

    def test_webhook_ignores_sticker_and_unsupported_messages(self):
        cases = [
            {"sticker": {"file_id": "sticker-1"}},
            {"document": {"file_id": "document-1"}},
            {"animation": {"file_id": "animation-1"}},
            {"photo": []},
            {"video": {}},
            {"text": "   "},
        ]

        for fields in cases:
            with self.subTest(fields=fields), patch.object(
                bot_catalog,
                "forward_review_to_site",
            ) as forward, patch.object(
                bot_catalog.threading,
                "Thread",
            ) as thread:
                payload = self.make_update(fields)
                response = self.client.post(
                    "/telegram",
                    json=payload,
                    headers=self.headers,
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.get_json(),
                    {"status": "review_ignored"},
                )
                forward.assert_not_called()
                thread.assert_not_called()

    def test_webhook_does_not_treat_old_thread_as_review(self):
        payload = self.make_update({"text": "Старая тема"}, thread_id=15)

        with patch.object(
            bot_catalog,
            "forward_review_to_site",
        ) as forward, patch.object(
            bot_catalog.threading,
            "Thread",
        ):
            response = self.client.post(
                "/telegram",
                json=payload,
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "accepted"})
        forward.assert_not_called()


if __name__ == "__main__":
    unittest.main()
