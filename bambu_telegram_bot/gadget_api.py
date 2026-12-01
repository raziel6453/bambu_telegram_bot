"""Direct Gadget inspections. Contexts and credentials never appear in log output."""
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit

import requests

log = logging.getLogger('bambu.gadget_api')
CREATE_URL = 'https://gadget-pv1-oeapi.octoeverywhere.com/api/gadget/v1/createcontext'
MAX_IMAGE = 6 * 1024 * 1024
ACCOUNT_ERRORS = {
    'OE_FREE_USAGE_LIMIT_REACHED': 'quota',
    'OE_INVALID_API_KEY': 'key', 'OE_API_KEY_DISABLED': 'key',
    'OE_API_KEY_BLOCKED_PAYMENT_FAILED': 'key', 'OE_API_KEY_IP_RESTRICTED': 'key',
}
CONTEXT_ERRORS = {'OE_CONTEXT_NOT_FOUND', 'OE_CONTEXT_EXPIRED', 'OE_CONTEXT_CANCELLED'}
MESSAGES = {
    'printer': ('Printer state unavailable; Gadget is not inspecting.', 'מצב המדפסת אינו עדכני; Gadget אינו בודק.'),
    'camera': ('Camera image unavailable; Gadget is not inspecting.', 'תמונת המצלמה אינה זמינה; Gadget אינו בודק.'),
    'image': ('Camera must supply a JPEG image up to 6 MiB; Gadget is not inspecting.', 'נדרשת תמונת JPEG עד 6 MiB; Gadget אינו בודק.'),
    'connection': ('Gadget API unavailable; inspections will retry.', 'Gadget API אינו זמין; הבדיקה תנסה שוב.'),
    'response': ('Invalid Gadget API response; inspection could not be verified.', 'תשובת Gadget API אינה תקינה; לא ניתן לאמת את הבדיקה.'),
    'quota': ('Free Gadget allowance exhausted. Inspections stopped. After renewal, use /gadgetretry.', 'מכסת Gadget החינמית נגמרה. הבדיקות נעצרו. אחרי חידוש המכסה שלח /gadgetretry.'),
    'key': ('Gadget account/key unavailable. Check its settings, then use /gadgetretry.', 'מפתח או חשבון Gadget אינם זמינים. בדוק את ההגדרות ואז שלח /gadgetretry.'),
    'context': ('Gadget session unavailable for this print. Check the account; use /gadgetretry after resolving it.', 'בדיקת Gadget אינה זמינה להדפסה הזו. בדוק את החשבון ושלח /gadgetretry אחרי הטיפול.'),
    'rate': ('Gadget requested a longer wait between inspections.', 'Gadget ביקש להמתין יותר בין בדיקות.'),
    'storage': ('Gadget state could not be saved; inspect the printer manually.', 'לא ניתן לשמור את מצב Gadget; בדוק את המדפסת ידנית.'),
}


def valid_process_url(url, context_id):
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and (parsed.hostname or '').endswith('.octoeverywhere.com')
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443)
                and not parsed.query and not parsed.fragment
                and parsed.path == f'/api/gadget/v1/process/{context_id}')
    except ValueError:
        return False


class GadgetAPI:
    def __init__(self, path, key, snapshot, camera, detection, notify, *, interval=20,
                 language='he', clock=time.time, http=None):
        self.path, self.key = Path(path), key
        self.snapshot, self.camera, self.detection, self.notify = snapshot, camera, detection, notify
        self.interval = max(20, int(interval))
        self.language, self.clock = language, clock
        self.http = http or requests.Session()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.status = 'waiting'
        self.last_result = None
        self.next_health_notice = 0
        fingerprint = hashlib.sha256(key.encode()).hexdigest()
        saved = json.loads(self.path.read_text()) if self.path.exists() else {}
        if not isinstance(saved, dict):
            raise ValueError('Invalid Gadget API state')
        self.state = saved if saved.get('key_hash') == fingerprint else {'key_hash': fingerprint}
        self.state.setdefault('context', None)
        self.state.setdefault('blocked', None)
        self.state.setdefault('due', 0)
        context = self.state['context']
        if context and (not valid_process_url(context['url'], context['id'])
                        or not valid_process_url(context['fallback'], context['id'])):
            raise ValueError('Invalid saved Gadget API endpoints')

    def _save(self):
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as output:
            json.dump(self.state, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.path)

    def _problem(self, code):
        self.status = code
        if self.clock() >= self.next_health_notice:
            self.notify('⚠️ ' + MESSAGES[code][self.language == 'he'])
            self.next_health_notice = self.clock() + 600

    def retry(self):
        # Explicit user action after fixing account/camera/quota, never auto-bypass limits.
        with self.lock:
            if self.state['blocked'] == 'context':
                self.state['context'] = None
            self.state['blocked'] = None
            self.state['due'] = self.clock() + self.interval
            self.next_health_notice = 0
            self._save()

    def _same_running_job(self, job):
        current = self.snapshot()
        return bool(not self.stop.is_set() and current.get('fresh')
                    and current.get('job') == job and current.get('state') == 'RUNNING')

    def _response(self, response, *, processing=False):
        try:
            data = response.json()
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if response.status_code == 200:
            return data
        error = data.get('ErrorType')
        if not isinstance(error, str):
            error = None
        if error in ACCOUNT_ERRORS:
            code = ACCOUNT_ERRORS[error]
            self.state['blocked'] = code
        elif error in CONTEXT_ERRORS:
            code = 'context'
            self.state['blocked'] = code
        elif error == 'OE_IMAGE_DECODE_FAILED':
            code = 'image'
        elif response.status_code in (401, 403):
            code = 'key'
            self.state['blocked'] = code
        elif response.status_code == 429:
            code = 'rate'
            try:
                delay = float(response.headers.get('Retry-After', 0))
                if math.isfinite(delay) and delay > 0:
                    self.state['due'] = max(self.state['due'], self.clock() + delay)
            except (ValueError, TypeError):
                pass
        else:
            code = 'connection'
            # Only transport/server failures without a structured API error switch region.
            if processing and response.status_code >= 500 and not error:
                self.state['context']['url'] = self.state['context']['fallback']
        self._save()
        self._problem(code)
        return None

    def tick(self):
        with self.lock:
            if self.stop.is_set():
                return
            current = self.snapshot()
            job = current.get('job')
            if self.state['blocked']:
                # Context failure affects one job; account/quota errors affect every job.
                context = self.state['context']
                if (self.state['blocked'] == 'context' and context and current.get('fresh')
                        and job and context['job'] != job):
                    self.state['blocked'] = None
                    self.state['context'] = None
                    self._save()
                else:
                    self._problem(self.state['blocked'])
                    return
            if not current.get('fresh') or not job:
                self.status = 'offline'
                if job and current.get('state') == 'RUNNING':
                    self._problem('printer')
                return
            if current.get('state') != 'RUNNING':
                self.status = 'paused' if current.get('state') == 'PAUSE' else 'idle'
                return
            if self.clock() < self.state['due']:
                return
            self.state['due'] = self.clock() + self.interval
            self._save()  # A restart cannot cause an immediate upload/retry burst.
            image, error = self.camera()
            if not image:
                self._problem('camera')
                return
            if not isinstance(image, bytes) or len(image) > MAX_IMAGE or not image.startswith(b'\xff\xd8\xff'):
                self._problem('image')
                return
            if not self._same_running_job(job):
                return
            context = self.state['context']
            if not context or context['job'] != job:
                try:
                    response = self.http.post(CREATE_URL, headers={'X-API-Key': self.key}, json={},
                                              timeout=(5, 20), allow_redirects=False)
                except requests.RequestException:
                    self._problem('connection')
                    return
                data = self._response(response)
                if data is None:
                    return
                context_id = data.get('ContextId')
                if (not isinstance(context_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', context_id)
                        or not valid_process_url(data.get('ProcessRequestUrl'), context_id)
                        or not valid_process_url(data.get('FallbackProcessRequestUrl'), context_id)):
                    self._problem('response')
                    return
                context = {'job': job, 'id': context_id, 'url': data['ProcessRequestUrl'],
                           'fallback': data['FallbackProcessRequestUrl'], 'active_alert': False, 'episode': 0}
                self.state['context'] = context
                self._save()
            if not self._same_running_job(job):
                return
            try:
                response = self.http.post(context['url'], files={'image': ('print.jpg', image, 'image/jpeg')},
                                          timeout=(5, 20), allow_redirects=False)
            except requests.RequestException:
                context['url'] = context['fallback']
                self.state['due'] = self.clock() + self.interval
                self._save()
                self._problem('connection')
                return
            self.state['due'] = self.clock() + self.interval
            data = self._response(response, processing=True)
            if data is None:
                return
            intervals = data.get('NextProcessIntervalSec')
            minimum = intervals.get('Minimum') if isinstance(intervals, dict) else None
            if (type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum <= 0
                    or type(data.get('WarningSuggested')) is not bool
                    or type(data.get('PauseSuggested')) is not bool):
                self._save()
                self._problem('response')
                return
            self.state['due'] = self.clock() + max(self.interval, minimum)
            self._save()
            if not self._same_running_job(job):
                return  # Never apply a delayed answer to the next print.
            alert = data['WarningSuggested'] or data['PauseSuggested']
            if alert and not context['active_alert']:
                episode = context['episode'] + 1
                if not self.detection(job, current.get('filename', ''), episode):
                    if self._same_running_job(job):
                        self._problem('storage')
                    return
                context['episode'] = episode
            context['active_alert'] = alert
            self._save()
            self.last_result = {'job': job, 'time': self.clock(), 'alert': alert,
                                'quality': data.get('PrintQuality')}
            self.status = 'alert' if alert else 'checked'

    def status_text(self):
        # /status must stay responsive while camera/cloud requests are in flight.
        if not self.lock.acquire(blocking=False):
            return ('🤖 Gadget API: בדיקה מתבצעת; ממתין לתוצאה עדכנית.' if self.language == 'he'
                    else '🤖 Gadget API: inspection in progress; waiting for a current result.')
        try:
            return self._status_text()
        finally:
            self.lock.release()

    def _status_text(self):
        with self.lock:
            he = self.language == 'he'
            code = self.state['blocked'] or self.status
            if code in MESSAGES:
                return '🤖 Gadget API: ' + MESSAGES[code][he]
            current = self.snapshot()
            if not current.get('fresh'):
                return '🤖 Gadget API: מצב המדפסת אינו עדכני; אין בדיקות.' if he else '🤖 Gadget API: printer state unavailable; not inspecting.'
            if current.get('state') != 'RUNNING':
                return '🤖 Gadget API: ממתין להדפסה פעילה.' if he else '🤖 Gadget API: waiting for a running print.'
            if not self.last_result or self.last_result['job'] != current.get('job'):
                return '🤖 Gadget API: ממתין לבדיקה הראשונה.' if he else '🤖 Gadget API: waiting for the first inspection.'
            age = max(0, int(self.clock() - self.last_result['time']))
            result = ('חשד לכשל' if he else 'possible failure') if self.last_result['alert'] else ('לא זוהה חשד בבדיקה האחרונה' if he else 'no issue detected in last inspection')
            return (f'🤖 Gadget API: {result} (לפני {age} שניות; מרווח {self.interval} שניות).'
                    if he else f'🤖 Gadget API: {result} ({age}s ago; {self.interval}s interval).')

    def start(self):
        def run():
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception as error:
                    log.warning('Gadget inspection failed (%s)', type(error).__name__)
                    self.state['due'] = self.clock() + self.interval
                    try:
                        self._problem('storage' if isinstance(error, OSError) else 'connection')
                    except Exception:
                        pass
                self.stop.wait(1)
        self.worker = threading.Thread(target=run, daemon=True, name='gadget-api')
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=2)
