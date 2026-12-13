import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.api import resource_alerts as alerts
from app.services.resource_sources import tcp_latency


class AlertTests(unittest.IsolatedAsyncioTestCase):
    def test_ping_threshold_tracks_paths_independently_without_counting_timeouts(self):
        cfg = {"cpu": 90, "ram": 80, "minutes": 1, "ping_limit_ms": 180}
        prior = {}
        for now, worker_ms in [(100, 200), (120, None), (140, 230), (160, 235)]:
            row = dict(time=now, kind="panel", worker_name="worker-1",
                       ping_ms=210, worker_ping_ms=worker_ms)
            events = alerts.evaluate(row, cfg, prior)
            prior = row
            if now < 160:
                self.assertFalse(events)
        self.assertEqual([event[0] for event in events], ["ping_ms"])
        self.assertIn("آسترا", events[0][2])
        prior["metrics"]["ping_ms"]["sent"] = True
        for now in (180, 200):
            row = dict(time=now, kind="panel", worker_name="worker-1",
                       ping_ms=210, worker_ping_ms=240)
            events = alerts.evaluate(row, cfg, prior)
            prior = row
        self.assertEqual([event[0] for event in events], ["worker_ping_ms"])
        self.assertIn("worker-1", events[0][2])

    async def test_tcp_ping_distinguishes_connection_and_refusal(self):
        async def close_connection(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(close_connection, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            row = await tcp_latency("127.0.0.1", port)
            self.assertGreaterEqual(row["ping_ms"], 0)
            self.assertEqual(row["ping_port"], port)
        row = await tcp_latency("127.0.0.1", port)
        self.assertIsNone(row["ping_ms"])
        self.assertIn("ping_error", row)

    def setUp(self):
        self.cfg = dict(cpu=90, ram=80, minutes=1, revision=1)
        self.previous = {}

    def sample(self, now, cpu=94, ram=60):
        current = {"time": now}
        if cpu is not None:
            current.update(cpu=cpu, ram=ram)
        events = alerts.evaluate(current, self.cfg, self.previous)
        self.previous = current
        return events

    def test_spike_and_missing_data_break_streak(self):
        self.assertFalse(self.sample(100))
        self.assertFalse(self.sample(130, 50))
        self.assertFalse(self.sample(160))
        self.assertFalse(self.sample(190, None))
        self.assertFalse(self.sample(220))
        self.assertFalse(self.sample(310))

    def test_bot_keyboard_authorization(self):
        message = {"text": alerts.REPORT_BUTTON, "chat": {"type": "private", "id": 123},
                   "from": {"id": 123}}
        self.assertEqual(alerts.bot_command({"message": message}, "123"), "report")
        self.assertIsNone(alerts.bot_command({"message": message}, "456"))
        message["chat"]["type"] = "group"
        self.assertIsNone(alerts.bot_command({"message": message}, "123"))

    async def test_periodic_report_runs_on_schedule_and_retries_only_failed_category(self):
        state = {}
        cfg = {"report_interval_minutes": 1, "report_started_at": 100,
               "kinds": ["cluster", "panel"], "enabled": False}
        collect_and_send = AsyncMock(side_effect=[True, TimeoutError(), True, True, True])
        async def write(key, saved):
            state.update(saved)
        with patch.object(alerts, "read", AsyncMock(return_value=state)), \
                patch.object(alerts, "write", write), \
                patch.object(alerts, "send_periodic_category", collect_and_send), \
                patch.object(alerts, "time") as clock:
            for now in (100, 159, 160, 165, 190, 195, 220):
                clock.time.return_value = now
                await alerts.periodic_cycle(cfg, now)
                if now == 159:
                    collect_and_send.assert_not_awaited()
            self.assertEqual([call.args[1] for call in collect_and_send.await_args_list],
                             ["cluster", "panel", "panel", "cluster", "panel"])

    async def test_twenty_panels_use_one_message(self):
        events = [(dict(key=f"panel-{i}", name=f"Panel {i}", host="example.test",
                        cpu=30, ram=20, time=100, ping_ms=37.5), []) for i in range(20)]
        cfg = {"token": alerts.cipher().encrypt(b"test").decode(), "chat_id": "123"}
        with patch.object(alerts.tg, "_tg_api", AsyncMock()) as api:
            self.assertTrue(await alerts.deliver(cfg, "panel", events, instant=True))
            api.assert_awaited_once()
            self.assertEqual(api.await_args.args[1], "sendMessage")
            data = api.await_args.kwargs["data"]
            self.assertIn("Panel 19", data["text"])
            self.assertIn("37.5 ms", data["text"])
            self.assertEqual(data["reply_markup"]["keyboard"][0][0]["text"], alerts.REPORT_BUTTON)

    async def test_retry_samples_only_one_item_without_telegram(self):
        response = dict(key="panel-35", kind="panel", time=120, error="timeout")
        with patch.object(alerts, "collect", AsyncMock(return_value=[response])) as collect, \
                patch.object(alerts, "send", AsyncMock()) as send:
            row = await alerts.sample_resource("panel", 35)
            self.assertEqual(row["error"], "timeout")
            collect.assert_awaited_once_with("panel", item_id=35)
            send.assert_not_awaited()
            collect.return_value = []
            with self.assertRaises(alerts.HTTPException) as missing:
                await alerts.sample_resource("worker", 500)
            self.assertEqual(missing.exception.status_code, 404)

    def test_deadline_and_separate_reports(self):
        self.sample(100)
        self.sample(130)
        self.assertEqual(alerts.next_check([self.previous], self.cfg, 150, 153), 7)
        self.assertFalse(self.sample(159))
        self.assertEqual(self.sample(160)[0][:2], ("cpu", True))

    async def test_instant_does_not_change_alarm_state(self):
        row = dict(key="worker-2", kind="worker", name="example", host="host",
                   time=100, cpu=90, ram=20)
        body = alerts.Settings(kinds=["worker"], chat_id="123456", token="123456:" + "x"*35)
        with patch.object(alerts, "collect", AsyncMock(return_value=[row])) as probe, \
                patch.object(alerts, "send", AsyncMock()) as send, \
                patch.object(alerts, "write", AsyncMock()) as write:
            result = await alerts.report("worker", body)
            self.assertTrue(result["sent"])
            probe.assert_awaited_once_with("worker")
            write.assert_not_awaited()
            message = send.await_args.args[1]
            self.assertIn("ورکر", message)
            self.assertNotIn("worker-2", message)
            self.assertEqual(message.count("CPU"), 1)
            with self.assertRaises(alerts.HTTPException):
                await alerts.report("panel", body)

    def test_independent_thresholds_and_recovery(self):
        self.sample(100)
        self.sample(130, ram=80)
        self.assertEqual(self.sample(160, ram=81)[0][:2], ("cpu", True))
        self.previous["metrics"]["cpu"]["sent"] = True
        self.assertEqual(self.sample(190, ram=82)[0][:2], ("ram", True))
        self.assertFalse(self.sample(220, cpu=40))
        self.assertEqual(self.sample(250, cpu=40)[0][:2], ("cpu", False))

    async def test_failed_delivery_retries_and_success_is_not_repeated(self):
        state = {}
        async def read(key):
            return self.cfg if key == alerts.CONFIG else state
        async def write(key, value):
            state.update(value)
        async def collect(kind):
            return [dict(key="panel-1", kind="panel", name="test", host="example",
                         time=now, cpu=97, ram=88, used=7, total=8)]
        send = AsyncMock(side_effect=[TimeoutError(), None])
        with patch.multiple(alerts, read=read, write=write, collect=collect, send=send):
            for now in (100, 130, 160, 190, 220):
                await alerts.cycle(self.cfg, "panel")
                self.assertEqual(state["delivery_error"], now == 160)
        self.assertEqual(send.await_count, 2)
        self.assertTrue(all(m["sent"] for m in state["rows"][0]["metrics"].values()))
