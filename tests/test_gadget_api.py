"""Direct API tests with fake HTTP, camera and clock. No printer/cloud calls."""
import ast
import importlib.util
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import requests

APP = Path(__file__).resolve().parents[1] / 'bambu_telegram_bot'
def load(name):
    spec = importlib.util.spec_from_file_location(name, APP / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result
api = load('gadget_api')
guard_module = load('gadget_guard')
PRIMARY = 'https://gadget-region.octoeverywhere.com/api/gadget/v1/process/abc'
FALLBACK = 'https://gadget-pv1-oeapi.octoeverywhere.com/api/gadget/v1/process/abc'
JPEG = b'\xff\xd8\xffcamera-image\xff\xd9'


def response(status=200, data=None, headers=None):
    return SimpleNamespace(status_code=status, json=lambda: data, headers=headers or {})


def creation(**changes):
    return response(data={'ContextId': 'abc', 'ProcessRequestUrl': PRIMARY,
                          'FallbackProcessRequestUrl': FALLBACK, **changes})


def result(**changes):
    return response(data={'NextProcessIntervalSec': {'Minimum': 5, 'Recommended': 20},
                          'WarningSuggested': False, 'PauseSuggested': False,
                          'PrintQuality': 9, **changes})


class APITest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.json'
        self.now = 10000
        self.current = {'job': 'print-one', 'filename': 'Model', 'started': 10000,
                        'state': 'RUNNING', 'fresh': True}
        self.camera = Mock(return_value=(JPEG, None))
        self.detection = Mock(return_value=True)
        self.notify = Mock()
        self.http = Mock()
        self.http.post.side_effect = [creation(), result()]
        self.monitor = self.make_monitor()

    def make_monitor(self):
        return api.GadgetAPI(self.path, 'private-key', lambda: dict(self.current), self.camera,
                             self.detection, self.notify, http=self.http, clock=lambda: self.now)

    def tick(self, seconds=0):
        self.now += seconds
        self.monitor.tick()

    def test_single_context_and_exact_20_second_schedule_no_faster_hint(self):
        self.http.post.side_effect = [creation(), result(FasterInspectionSuggested=True), result()]
        self.tick()
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(19)
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(1)
        self.assertEqual(self.http.post.call_count, 3)
        calls = self.http.post.call_args_list
        self.assertEqual(calls[0].args[0], api.CREATE_URL)
        self.assertEqual(calls[0].kwargs['headers'], {'X-API-Key': 'private-key'})
        self.assertNotIn('headers', calls[1].kwargs)
        self.assertEqual(calls[1].kwargs['files']['image'][1], JPEG)
        self.assertFalse(calls[1].kwargs['allow_redirects'])
        self.assertNotIn('private-key', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_restarts_reuse_context_and_next_due(self):
        self.tick()
        self.monitor = self.make_monitor()
        self.http.post.side_effect = [result()]
        self.tick(19)
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(1)
        self.assertEqual(self.http.post.call_args.args[0], PRIMARY)

    def test_explicit_40_second_setting_is_preserved(self):
        self.monitor = api.GadgetAPI(self.path, 'private-key', lambda: dict(self.current), self.camera,
                                    self.detection, self.notify, http=self.http,
                                    clock=lambda: self.now, interval=40)
        self.http.post.side_effect = [creation(), result(), result()]
        self.tick()
        self.tick(20)
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(20)
        self.assertEqual(self.http.post.call_count, 3)

    def test_service_minimum_and_retry_after_are_respected(self):
        self.http.post.side_effect = [creation(), result(NextProcessIntervalSec={'Minimum': 90}),
                                     response(429, {'ErrorType': 'OE_CONTEXT_RATE_LIMITED'}, {'Retry-After': '120'}), result()]
        self.tick()
        self.tick(89)
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(1)
        self.tick(119)
        self.assertEqual(self.http.post.call_count, 3)
        self.tick(1)
        self.assertEqual(self.http.post.call_count, 4)

    def test_pause_idle_and_stale_printer_do_not_upload(self):
        for state in ('PAUSE', 'FINISH', 'PREPARE', 'IDLE'):
            self.current['state'] = state
            self.tick(40)
        self.current.update(state='RUNNING', fresh=False)
        self.tick(40)
        self.http.post.assert_not_called()
        self.camera.assert_not_called()
        self.assertIn('אינו בודק', self.notify.call_args.args[0])

    def test_missing_or_invalid_camera_sends_notice_but_no_api_calls(self):
        for image in (None, b'<html>error</html>', JPEG * (api.MAX_IMAGE // len(JPEG) + 1)):
            self.camera.return_value = image, 'sensitive error'
            self.tick(40)
        self.http.post.assert_not_called()
        self.detection.assert_not_called()
        self.notify.assert_called_once()
        self.assertNotIn('sensitive', self.notify.call_args.args[0])
        self.camera.return_value = JPEG, None
        self.tick(40)
        self.assertEqual(self.monitor.status, 'checked')

    def test_new_job_gets_new_context_and_delayed_result_cannot_pause_it(self):
        def process(*args, **kwargs):
            self.current['job'] = 'print-two'
            return result(WarningSuggested=True)
        self.http.post.side_effect = lambda url, **kw: creation() if url == api.CREATE_URL else process()
        self.tick()
        self.detection.assert_not_called()
        self.http.post.side_effect = [creation(), result()]
        self.tick(40)
        self.assertEqual(self.http.post.call_args_list[-2].args[0], api.CREATE_URL)
        self.assertEqual(self.monitor.state['context']['job'], 'print-two')

    def test_job_changes_during_camera_fetch_prevent_upload(self):
        def camera():
            self.current['job'] = 'other'
            return JPEG, None
        self.monitor.camera = camera
        self.tick()
        self.http.post.assert_not_called()

    def test_warning_or_pause_opens_one_episode_until_flags_clear(self):
        self.http.post.side_effect = [creation(), result(WarningSuggested=True),
                                     result(WarningSuggested=True, PauseSuggested=True),
                                     result(), result(PauseSuggested=True)]
        for _ in range(4):
            self.tick(40)
        self.assertEqual(self.detection.call_count, 2)
        self.assertEqual([c.args[2] for c in self.detection.call_args_list], [1, 2])
        self.assertEqual(self.detection.call_args.args[0], 'print-one')
        self.monitor = self.make_monitor()
        self.http.post.side_effect = [result(PauseSuggested=True)]
        self.tick(40)
        self.assertEqual(self.detection.call_count, 2)

    def test_low_quality_score_alone_does_not_pause(self):
        self.http.post.side_effect = [creation(), result(PrintQuality=1, Score=99)]
        self.tick()
        self.detection.assert_not_called()

    def test_quota_stop_survives_restart_and_new_jobs_until_explicit_retry(self):
        self.http.post.side_effect = [creation(), response(429, {'ErrorType': 'OE_FREE_USAGE_LIMIT_REACHED'}, {'Retry-After': '5'})]
        self.tick()
        self.assertEqual(self.monitor.state['blocked'], 'quota')
        self.monitor = self.make_monitor()
        self.current['job'] = 'other-job'
        self.tick(86400)
        self.assertEqual(self.http.post.call_count, 2)
        self.assertIn('/gadgetretry', self.monitor.status_text())
        self.monitor.retry()
        self.http.post.side_effect = [creation(), result()]
        self.tick(40)
        self.assertEqual(self.http.post.call_count, 4)

    def test_key_and_ip_errors_stop_without_switching_urls(self):
        self.http.post.side_effect = [creation(), response(403, {'ErrorType': 'OE_API_KEY_IP_RESTRICTED'})]
        self.tick()
        self.tick(500)
        self.assertEqual(self.http.post.call_count, 2)
        self.assertEqual(self.monitor.state['context']['url'], PRIMARY)
        self.assertEqual(self.monitor.state['blocked'], 'key')

    def test_context_error_does_not_auto_replace_until_next_job(self):
        self.http.post.side_effect = [creation(), response(410, {'ErrorType': 'OE_CONTEXT_EXPIRED'})]
        self.tick()
        self.tick(100)
        self.assertEqual(self.http.post.call_count, 2)
        self.current['job'] = 'next-print'
        self.http.post.side_effect = [creation(), result()]
        self.tick(40)
        self.assertEqual(self.http.post.call_count, 4)

    def test_network_error_uses_fallback_on_next_scheduled_attempt_only(self):
        self.http.post.side_effect = [creation(), requests.Timeout('secret-context-url'), result()]
        self.tick()
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(19)
        self.assertEqual(self.http.post.call_count, 2)
        self.tick(1)
        self.assertEqual(self.http.post.call_args.args[0], FALLBACK)
        self.assertNotIn('secret', self.notify.call_args.args[0])

    def test_reject_untrusted_process_url_before_uploading_image(self):
        for url in ('http://gadget-region.octoeverywhere.com/api/gadget/v1/process/abc',
                    'https://attacker.example/api/gadget/v1/process/abc',
                    'https://gadget-region.octoeverywhere.com.attacker.example/api/gadget/v1/process/abc',
                    'https://user:pass@gadget-region.octoeverywhere.com/api/gadget/v1/process/abc'):
            with self.subTest(url=url):
                self.http.post.side_effect = [creation(ProcessRequestUrl=url)]
                before = self.http.post.call_count
                self.tick(40)
                self.assertEqual(self.http.post.call_count, before + 1)
                self.assertEqual(self.monitor.status, 'response')
        self.detection.assert_not_called()

    def test_bad_response_flags_do_not_trigger_controls(self):
        self.http.post.side_effect = [creation(), result(WarningSuggested='true'),
                                     result(NextProcessIntervalSec={'Minimum': float('nan')})]
        self.tick()
        self.tick(40)
        self.detection.assert_not_called()
        self.assertEqual(self.monitor.status, 'response')

    def test_storage_failure_does_not_claim_monitoring_started(self):
        self.monitor._save = Mock(side_effect=OSError('full'))
        with self.assertRaises(OSError):
            self.tick()
        self.camera.assert_not_called()
        self.http.post.assert_not_called()

    def test_detection_persistence_failure_retries_same_episode(self):
        self.http.post.side_effect = [creation(), result(WarningSuggested=True), result(WarningSuggested=True)]
        self.detection.side_effect = [False, True]
        self.tick()
        self.tick(40)
        self.assertEqual([c.args[2] for c in self.detection.call_args_list], [1, 1])

    def test_stop_prevents_further_uploads(self):
        self.monitor.close()
        self.tick()
        self.http.post.assert_not_called()

    def test_status_does_not_wait_for_camera_or_cloud_request(self):
        entered, release = threading.Event(), threading.Event()
        def request_in_flight():
            with self.monitor.lock:
                entered.set()
                release.wait(2)
        worker = threading.Thread(target=request_in_flight)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertIn('בדיקה מתבצעת', self.monitor.status_text())
        finally:
            release.set()
            worker.join(2)

    def test_guard_integration_without_start_webhook_and_ack_does_not_resume(self):
        pause, notify = Mock(return_value=True), Mock()
        guard = guard_module.GadgetGuard(Path(self.directory.name) / 'guard.json',
                                        lambda: dict(self.current), pause, notify, clock=lambda: self.now)
        self.monitor.detection = guard.receive_detection
        self.http.post.side_effect = [creation(), result(PauseSuggested=True), result(PauseSuggested=True)]
        self.tick()
        guard.tick()
        pause.assert_called_once_with('print-one')
        self.assertEqual(notify.call_args.args[0]['status'], 'requested')
        key = next(iter(guard.incidents))
        guard.acknowledge(key)
        self.tick(40)
        guard.tick()
        pause.assert_called_once()
        self.assertEqual(len(guard.incidents), 1)

    def test_guard_discards_delayed_job_and_keeps_direct_incident_across_restart(self):
        pause = Mock(return_value=True)
        path = Path(self.directory.name) / 'guard.json'
        guard = guard_module.GadgetGuard(path, lambda: dict(self.current), pause, Mock(), clock=lambda: self.now)
        self.assertFalse(guard.receive_detection('old-job', 'Model', 1))
        self.assertTrue(guard.receive_detection('print-one', 'Model', 1))
        guard = guard_module.GadgetGuard(path, lambda: dict(self.current), pause, Mock(), clock=lambda: self.now)
        guard.tick()
        pause.assert_called_once_with('print-one')
        self.current['job'] = 'new-print'
        self.now += 60
        guard.tick()
        pause.assert_called_once()


class WiringTest(unittest.TestCase):
    def setUp(self):
        self.env = {'options': {'gadget_api_enabled': True}, '_gadget_api': Mock(),
                    '_gadget_guard': Mock(), '_octo_notifications': Mock(), 'LANGUAGE': 'he',
                    'bot': Mock(), 'TELEGRAM_CHAT_ID': '123'}
        names = {'_route_gadget_webhook', '_gadget_status_text', 'cmd_gadget_retry', 'chat_ok'}
        nodes = []
        source = APP / 'bambu_monitor.py'
        for node in ast.parse(source.read_text()).body:
            if isinstance(node, ast.FunctionDef) and node.name in names:
                node.decorator_list = []
                nodes.append(node)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), self.env)

    def test_api_mode_ignores_duplicate_gadget_webhooks(self):
        self.assertEqual(self.env['_route_gadget_webhook']({'EventType': 7}), 200)
        self.env['_gadget_guard'].receive.assert_not_called()
        self.env['options']['gadget_api_enabled'] = False
        self.env['_route_gadget_webhook']({'EventType': 7})
        self.env['_gadget_guard'].receive.assert_called_once()

    def test_status_uses_direct_monitor_and_missing_key_is_visible(self):
        self.env['_gadget_status_text']()
        self.env['_gadget_api'].status_text.assert_called_once()
        self.env['_octo_notifications'].gadget_status.assert_not_called()
        self.env['_gadget_api'] = None
        self.assertIn('gadget_api_key', self.env['_gadget_status_text']())

    def test_only_authorized_chat_can_retry(self):
        for chat_id in ('999', '123'):
            self.env['cmd_gadget_retry'](SimpleNamespace(chat=SimpleNamespace(id=chat_id)))
            if chat_id == '999':
                self.env['_gadget_api'].retry.assert_not_called()
        self.env['_gadget_api'].retry.assert_called_once()
