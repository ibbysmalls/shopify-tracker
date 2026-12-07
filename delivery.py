"""Durable outbox. Telegram has no idempotency key: ambiguous sends may repeat.

Only public catalogue event data is queued; rendered private fit context is never
persisted. GitHub Contents compare-and-swap writes the journal. A small lease
file is refreshed while a run is alive and released on exit, including after a
failed checkpoint.
"""
import base64
import copy
import fcntl
import gzip
import hashlib
import io
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
import price_history


JOURNAL_PATH = 'delivery.json'
LEASE_PATH = 'delivery-lease.json'
# Stored bytes stay well under the Contents API's comfortable range. The cap
# sheds oldest redundant detail; it never drops pending, ambiguous, or
# suppressed events, product identity, or event sequences.
JOURNAL_BUDGET = 512 * 1024
LIVE_REVISION_WINDOW = 200
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
MAX_SEQUENCE_SCAN = 1000


class JournalError(RuntimeError):
    pass


class LeaseHeld(Exception):
    """Another live tracker holds the lease. Callers exit cleanly."""


class Deferred(RuntimeError):
    """Request was not attempted (or an explicit response deferred it)."""


class Rejected(Deferred):
    """Telegram explicitly rejected this send; safe to retry later."""


class RateLimited(Deferred):
    def __init__(self, seconds):
        self.seconds = max(1, int(seconds))
        super().__init__('Telegram rate limited; delivery deferred')


def _gzip(payload):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb', mtime=0, compresslevel=6) as handle:
        handle.write(payload)
    return buf.getvalue()


def _canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'))


def encode_journal(snapshot):
    logical = _canonical(snapshot)
    return _gzip(logical.encode()), logical


def decode_stored(raw):
    if raw[:2] == b'\x1f\x8b':
        raw = gzip.decompress(raw)
    return json.loads(raw)


def _empty_shell(entry):
    return (isinstance(entry, dict) and not entry.get('contexts') and not entry.get('active')
            and set(entry) <= {'active', 'contexts'})


def _gzip_size(snapshot):
    return len(encode_journal(snapshot)[0])


def _compact_advertised(snapshot):
    for products in (snapshot.get('observations') or {}).values():
        if not isinstance(products, dict):
            continue
        for cursor in products.values():
            prices = cursor.get('prices') if isinstance(cursor, dict) else None
            meta = prices.get(price_history.META) if isinstance(prices, dict) else None
            if not isinstance(meta, dict):
                continue
            variants = meta.get('variants') or {}
            if not isinstance(variants, dict):
                continue
            empty = sorted(vid for vid, entry in variants.items() if _empty_shell(entry))
            if not empty:
                continue
            meta['variants'] = {vid: entry for vid, entry in variants.items() if vid not in set(empty)}
            meta['seen_variants'] = sorted(set(meta.get('seen_variants') or []) | set(empty))


def _sequence(cursor):
    if not isinstance(cursor, dict):
        return 0
    seq = cursor.get('next_sequence') or 0
    if isinstance(seq, bool):
        return 0
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return 0
    if seq < 0:
        return 0
    return min(seq, MAX_SEQUENCE_SCAN)


def _drop_covered_sent_events(snapshot):
    """Sent receipts already implied by next_sequence cannot be re-queued."""
    covered = set()
    for domain, products in (snapshot.get('observations') or {}).items():
        if not isinstance(products, dict):
            continue
        for pid, cursor in products.items():
            for sequence in range(_sequence(cursor)):
                covered.add(event_key(domain, pid, sequence))
    events = snapshot.get('events') or {}
    for key in list(events):
        event = events[key]
        if not isinstance(event, dict):
            continue
        if (key in covered and event.get('status') == 'sent' and not event.get('payload')
                and not event.get('suppressed')):
            del events[key]


def _protected_products(snapshot):
    protected = set()
    for event in (snapshot.get('events') or {}).values():
        if not isinstance(event, dict):
            continue
        if event.get('status') == 'sent' and not event.get('suppressed'):
            continue
        payload = event.get('payload') or {}
        product = payload.get('product') or {}
        if payload.get('domain') and product.get('id') is not None:
            protected.add((payload['domain'], str(product['id'])))
    return protected


def _reduced_cursor(cursor):
    prices = cursor.get('prices') if isinstance(cursor.get('prices'), dict) else {}
    meta = prices.get(price_history.META) if isinstance(prices.get(price_history.META), dict) else {}
    variants = meta.get('variants') if isinstance(meta.get('variants'), dict) else {}
    real = {vid: entry for vid, entry in variants.items() if not _empty_shell(entry)}
    seen_variants = sorted(set(meta.get('seen_variants') or []) | {
        vid for vid, entry in variants.items() if _empty_shell(entry)})
    reduced = {'seen': True, '_revision': cursor.get('_revision', 0)}
    if 'next_sequence' in cursor:
        reduced['next_sequence'] = cursor['next_sequence']
    if real or seen_variants or meta:
        kept = {key: value for key, value in meta.items() if key != 'variants'}
        kept['variants'] = real
        if seen_variants:
            kept['seen_variants'] = seen_variants
        reduced['prices'] = {price_history.META: kept}
    return reduced


def _reduce_stale_observations(snapshot, live_window):
    protected = _protected_products(snapshot)
    for domain, products in (snapshot.get('observations') or {}).items():
        if not isinstance(products, dict) or not products:
            continue
        revisions = [c.get('_revision', 0) for c in products.values() if isinstance(c, dict)]
        newest = max(revisions) if revisions else 0
        for pid, cursor in list(products.items()):
            if not isinstance(cursor, dict) or (domain, str(pid)) in protected:
                continue
            revision = cursor.get('_revision', 0)
            try:
                revision = int(revision)
            except (TypeError, ValueError):
                revision = 0
            if live_window >= 0 and revision >= newest - live_window:
                continue
            products[pid] = _reduced_cursor(cursor)


def _shed_oldest_variant_lists(snapshot, budget):
    """Drop compact variant indexes from the oldest observations until the cap fits.

    Product identity and next_sequence stay, so a returning catalogue row is not
    announced as new and does not reuse an event key. Real price contexts stay.
    """
    ranked = []
    for domain, products in (snapshot.get('observations') or {}).items():
        if not isinstance(products, dict):
            continue
        for pid, cursor in products.items():
            if not isinstance(cursor, dict):
                continue
            meta = (cursor.get('prices') or {}).get(price_history.META) or {}
            if isinstance(meta, dict) and meta.get('seen_variants'):
                revision = cursor.get('_revision', 0)
                try:
                    revision = int(revision)
                except (TypeError, ValueError):
                    revision = 0
                ranked.append((revision, domain, pid))
    ranked.sort(key=lambda item: (item[0], str(item[1]), str(item[2])))
    index = 0
    while ranked and _gzip_size(snapshot) > budget and index < len(ranked):
        step = max(1, len(ranked) // 8)
        for _, domain, pid in ranked[index:index + step]:
            cursor = snapshot['observations'][domain][pid]
            prices = cursor.get('prices') or {}
            meta = prices.get(price_history.META) or {}
            if isinstance(meta, dict):
                meta.pop('seen_variants', None)
                variants = meta.get('variants') or {}
                real = {vid: entry for vid, entry in variants.items() if not _empty_shell(entry)}
                if real:
                    meta['variants'] = real
                else:
                    cursor.pop('prices', None)
            cursor['seen'] = True
        index += step


def prepare_journal(data, budget=JOURNAL_BUDGET, live_window=LIVE_REVISION_WINDOW):
    snapshot = copy.deepcopy(data)
    if not isinstance(snapshot, dict):
        snapshot = {}
    snapshot.pop('lease', None)
    snapshot['version'] = 1
    if not isinstance(snapshot.get('events'), dict):
        snapshot['events'] = {}
    if not isinstance(snapshot.get('observations'), dict):
        snapshot['observations'] = {}
    _compact_advertised(snapshot)
    _drop_covered_sent_events(snapshot)
    _reduce_stale_observations(snapshot, live_window)
    if _gzip_size(snapshot) > budget:
        _shed_oldest_variant_lists(snapshot, budget)
    return snapshot


def expand_journal(data):
    """Restore empty advertised-variant shells compacted on write."""
    restored = copy.deepcopy(data) if isinstance(data, dict) else {'version': 1, 'events': {}}
    restored.setdefault('version', 1)
    restored.setdefault('events', {})
    for products in (restored.get('observations') or {}).values():
        if not isinstance(products, dict):
            continue
        for cursor in products.values():
            if not isinstance(cursor, dict):
                continue
            prices = cursor.get('prices')
            meta = prices.get(price_history.META) if isinstance(prices, dict) else None
            if not isinstance(meta, dict):
                continue
            ids = meta.pop('seen_variants', None) or []
            variants = meta.setdefault('variants', {})
            for vid in ids:
                variants.setdefault(str(vid), {'active': None, 'contexts': {}})
    return restored


class LocalBackend:
    def __init__(self, path):
        self.path = path
        self.lock = open(path + '.lock', 'a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise JournalError('Another tracker holds the delivery journal') from None

    def read(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {'version': 1, 'events': {}}

    def write(self, data):
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        directory = os.open(os.path.dirname(self.path) or '.', os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def close(self):
        self.lock.close()


class GitHubBackend:
    def __init__(self, repository, branch, token, source_sha):
        self.root = 'https://api.github.com/repos/' + repository
        self.branch, self.token, self.sha = branch, token, None
        self.timeout = 60
        self.attempts = 3
        self._logged_checkpoint = False
        # Journal and lease commits share one branch. Hold this across a
        # contents write so the two updates cannot race into a 409.
        self.mutate_lock = threading.Lock()
        # Create only the dedicated journal branch; never overwrite an existing ref.
        try:
            self.request('/git/refs/heads/' + branch)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise JournalError('Cannot read delivery journal branch (HTTP %s)' % e.code) from None
            try:
                self.request('/git/refs', 'POST', {'ref': 'refs/heads/' + branch, 'sha': source_sha})
            except urllib.error.HTTPError as e:
                if e.code != 422:  # a concurrent initializer may have won
                    raise JournalError('Cannot initialize delivery journal branch (HTTP %s)' % e.code) from None
                self.request('/git/refs/heads/' + branch)

    def request(self, path, method='GET', data=None, timeout=None):
        if timeout is None:
            timeout = getattr(self, 'timeout', 60)
        req = urllib.request.Request(self.root + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Authorization': 'Bearer ' + self.token,
                     'Accept': 'application/vnd.github+json',
                     'Content-Type': 'application/json', 'User-Agent': 'shopify-tracker'})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    def _call(self, path, method='GET', data=None, timeout=None):
        attempts = getattr(self, 'attempts', 3)
        for attempt in range(attempts):
            if attempt:
                time.sleep(attempt)
            try:
                return self.request(path, method, data, timeout)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    print('Delivery journal HTTP %s %s %s' % (e.code, method, path.split('?')[0]),
                          flush=True)
                if e.code not in RETRYABLE_HTTP or attempt + 1 == attempts:
                    raise
            except TimeoutError:
                print('Delivery journal timed out %s %s' % (method, path.split('?')[0]), flush=True)
                if attempt + 1 == attempts:
                    raise
            except urllib.error.URLError:
                print('Delivery journal request failed %s %s' % (method, path.split('?')[0]), flush=True)
                if attempt + 1 == attempts:
                    raise

    def _payload_bytes(self, response):
        content = response.get('content')
        sha = response.get('sha')
        if not content and sha:
            blob = self.request('/git/blobs/' + sha)
            content = blob.get('content')
            sha = blob.get('sha', sha)
        if not content:
            return b'', sha
        return base64.b64decode(content), sha

    def _read_raw(self):
        path = '/contents/' + JOURNAL_PATH + '?ref=' + self.branch
        try:
            response = self.request(path)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                self.sha = None
                return None
            print('Delivery journal HTTP %s GET /contents/%s' % (e.code, JOURNAL_PATH), flush=True)
            raise
        raw, sha = self._payload_bytes(response)
        self.sha = sha
        return raw or None

    def read(self):
        path = '/contents/' + JOURNAL_PATH + '?ref=' + self.branch
        try:
            response = self._call(path)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise JournalError('Cannot read delivery journal (HTTP %s)' % e.code) from None
            self.sha = None
            return {'version': 1, 'events': {}}
        except TimeoutError:
            raise JournalError('Cannot read delivery journal (timeout)') from None
        except urllib.error.URLError:
            raise JournalError('Cannot read delivery journal (network)') from None
        raw, sha = self._payload_bytes(response)
        self.sha = sha
        if not raw:
            return {'version': 1, 'events': {}}
        try:
            stored = decode_stored(raw)
        except (ValueError, OSError, json.JSONDecodeError):
            raise JournalError('Invalid delivery journal; refusing to reset it') from None
        if not isinstance(stored, dict):
            raise JournalError('Invalid delivery journal; refusing to reset it')
        return expand_journal(stored)

    def _remote_matches(self, logical):
        try:
            raw = self._read_raw()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            print('Delivery journal reread failed', flush=True)
            return False
        if not raw:
            return False
        try:
            stored = decode_stored(raw)
        except (ValueError, OSError, json.JSONDecodeError):
            return False
        return _canonical(stored) == logical

    def write(self, data):
        lock = getattr(self, 'mutate_lock', None)
        if lock:
            lock.acquire()
        try:
            self._write_journal(data)
        finally:
            if lock:
                lock.release()

    def _write_journal(self, data):
        snapshot = prepare_journal(data)
        raw, logical = encode_journal(snapshot)
        path = '/contents/' + JOURNAL_PATH
        attempts = getattr(self, 'attempts', 3)
        for attempt in range(attempts):
            if attempt:
                time.sleep(attempt)
            body = {'message': 'Checkpoint delivery journal', 'branch': self.branch,
                    'content': base64.b64encode(raw).decode()}
            if self.sha:
                body['sha'] = self.sha
            try:
                result = self.request(path, 'PUT', body)
                self.sha = result['content']['sha']
                if not getattr(self, '_logged_checkpoint', False):
                    self._logged_checkpoint = True
                    print('Delivery journal checkpoint: %s bytes' % len(raw), flush=True)
                return
            except urllib.error.HTTPError as e:
                print('Delivery journal checkpoint HTTP %s' % e.code, flush=True)
                if e.code == 409 and attempt + 1 < attempts:
                    if self._remote_matches(logical):
                        print('Delivery journal checkpoint already stored', flush=True)
                        return
                    continue  # reread adopted the current sha; retry the CAS
                if e.code in RETRYABLE_HTTP and attempt + 1 < attempts:
                    continue
                raise JournalError('Delivery journal checkpoint failed (HTTP %s); stopping sends' % e.code) from None
            except TimeoutError:
                print('Delivery journal checkpoint timed out', flush=True)
                if self._remote_matches(logical):
                    print('Delivery journal checkpoint landed after timeout', flush=True)
                    return
                if attempt + 1 < attempts:
                    continue
                raise JournalError('Delivery journal checkpoint failed (timeout); stopping sends') from None
            except urllib.error.URLError:
                print('Delivery journal checkpoint request failed', flush=True)
                if self._remote_matches(logical):
                    print('Delivery journal checkpoint landed after timeout', flush=True)
                    return
                if attempt + 1 < attempts:
                    continue
                raise JournalError('Delivery journal checkpoint failed (network); stopping sends') from None

    def close(self):
        pass


class GitHubLeaseStore:
    def __init__(self, backend):
        self.backend = backend

    @property
    def mutate_lock(self):
        return self.backend.mutate_lock

    def read(self):
        path = '/contents/' + LEASE_PATH + '?ref=' + self.backend.branch
        try:
            response = self.backend._call(path, timeout=20)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, None
            raise
        raw, sha = self.backend._payload_bytes(response)
        if not raw:
            return None, sha
        return json.loads(raw.decode()), sha

    def write(self, data, sha):
        body = {'message': 'Update delivery lease', 'branch': self.backend.branch,
                'content': base64.b64encode(_canonical(data).encode()).decode()}
        if sha:
            body['sha'] = sha
        result = self.backend.request('/contents/' + LEASE_PATH, 'PUT', body, timeout=20)
        return result['content']['sha']


class JournalLease:
    """Short-lived lease in its own file so a failed journal write cannot pin it."""

    def __init__(self, store, owner, ttl=180, stale_after=120):
        self.store, self.owner = store, owner
        self.ttl, self.stale_after = ttl, stale_after
        self.lost = False
        self._releasing = False
        self._stop = None
        self._thread = None
        self._lock = threading.Lock()

    def _body(self, now):
        return {'owner': self.owner, 'until': now + self.ttl, 'heartbeat': now,
                'run_id': os.environ.get('GITHUB_RUN_ID') or ''}

    def _held_by_other(self, doc, now):
        if not isinstance(doc, dict) or doc.get('owner') in (None, self.owner):
            return False
        if doc.get('until', 0) <= now:
            return False
        heartbeat = doc.get('heartbeat') or 0
        return bool(heartbeat) and now - heartbeat < self.stale_after

    def _write(self, sha, now, allow_retry):
        try:
            self.store.write(self._body(now), sha)
            return True
        except urllib.error.HTTPError as e:
            print('Delivery journal lease HTTP %s' % e.code, flush=True)
            if e.code in (409, 422) and allow_retry:
                doc, sha = self.store.read()
                if self._held_by_other(doc, time.time()):
                    return False
                return self._write(sha, time.time(), False)
            raise JournalError('Cannot acquire delivery lease (HTTP %s)' % e.code) from None
        except TimeoutError:
            raise JournalError('Cannot acquire delivery lease (timeout)') from None
        except urllib.error.URLError:
            raise JournalError('Cannot acquire delivery lease (network)') from None

    def acquire(self):
        try:
            doc, sha = self.store.read()
        except urllib.error.HTTPError as e:
            raise JournalError('Cannot read delivery lease (HTTP %s)' % e.code) from None
        except TimeoutError:
            raise JournalError('Cannot read delivery lease (timeout)') from None
        except urllib.error.URLError:
            raise JournalError('Cannot read delivery lease (network)') from None
        now = time.time()
        if self._held_by_other(doc, now):
            return False
        if isinstance(doc, dict) and doc.get('owner') not in (None, self.owner) and doc.get('until', 0) > now:
            print('Reclaiming stale delivery journal lease', flush=True)
        return self._write(sha, now, True)

    def refresh(self):
        # Owner lock first, then the branch lock, matching release().
        with self._lock:
            if self._releasing or self.lost:
                return False
            branch_lock = getattr(self.store, 'mutate_lock', None)
            if branch_lock:
                branch_lock.acquire()
            try:
                return self._refresh()
            finally:
                if branch_lock:
                    branch_lock.release()

    def _refresh(self):
        """Renew our lease. A 409 here is a branch race, not another holder.

        Journal checkpoints commit to the same branch. GitHub answers 409 when
        the ref moved between the lease read and its PUT. Retry the compare
        and swap. Give up the run only when a different owner still has a
        fresh heartbeat.
        """
        for attempt in range(3):
            try:
                doc, sha = self.store.read()
                now = time.time()
                if self._releasing:
                    return False
                if self._held_by_other(doc, now):
                    self.lost = True
                    print('Delivery journal lease lost to another tracker', flush=True)
                    return False
                self.store.write(self._body(now), sha)
                return True
            except urllib.error.HTTPError as e:
                if e.code in (409, 422) and attempt + 1 < 3:
                    print('Delivery journal lease refresh conflict; retrying', flush=True)
                    continue
                print('Delivery journal lease HTTP %s' % e.code, flush=True)
                if e.code in (409, 422):
                    try:
                        doc, _sha = self.store.read()
                    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                        return False
                    if self._held_by_other(doc, time.time()):
                        self.lost = True
                        print('Delivery journal lease lost to another tracker', flush=True)
                return False
            except (TimeoutError, urllib.error.URLError):
                print('Delivery journal lease refresh failed', flush=True)
                return False
        return False

    def start(self, interval=45):
        if self._thread:
            return
        self._stop = threading.Event()

        def beat():
            while not self._stop.wait(interval):
                self.refresh()

        self._thread = threading.Thread(target=beat, name='delivery-lease', daemon=True)
        self._thread.start()

    def stop(self):
        if self._stop:
            self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def release(self):
        with self._lock:
            self._releasing = True
        self.stop()
        with self._lock:
            branch_lock = getattr(self.store, 'mutate_lock', None)
            if branch_lock:
                branch_lock.acquire()
            try:
                doc, sha = self.store.read()
                if not isinstance(doc, dict) or doc.get('owner') != self.owner:
                    return
                self.store.write({'owner': self.owner, 'until': 0, 'heartbeat': 0, 'run_id': ''}, sha)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                print('Delivery journal lease release failed: %s' % type(e).__name__, flush=True)
            finally:
                if branch_lock:
                    branch_lock.release()


class Outbox:
    def __init__(self, backend, seconds=240, lease=None):
        self.backend = backend
        self.lease = lease
        self.started_at = time.monotonic()
        self.deadline = self.started_at + seconds
        self.owner = uuid.uuid4().hex
        self.data = backend.read()
        if self.data.get('version') != 1 or not isinstance(self.data.get('events'), dict):
            raise JournalError('Invalid delivery journal; refusing to reset it')
        embedded = self.data.get('lease') or {}
        if lease is not None:
            # The lease file is authoritative. An embedded lease is the previous
            # format, left behind when a checkpoint failed; this run already
            # holds the lease file (or the previous Actions job has exited).
            if embedded:
                print('Clearing embedded delivery lease', flush=True)
                self.data.pop('lease', None)
                self.checkpoint()
        else:
            if embedded.get('until', 0) > time.time():
                backend.close()
                raise JournalError('Another tracker holds the delivery journal lease')
            self.data['lease'] = {'owner': self.owner, 'until': time.time() + 900}
            self.checkpoint()
        self.sent = 0

    def checkpoint(self):
        if getattr(self, 'failed', False):
            raise JournalError('Delivery journal is unavailable; stopping writes')
        if self.lease and self.lease.lost:
            self.failed = True
            raise JournalError('Delivery journal lease lost; stopping sends')
        try:
            self.backend.write(self.data)
        except Exception:
            self.failed = True
            raise

    def close(self):
        try:
            if not getattr(self, 'failed', False):
                self.data.pop('lease', None)
                self.checkpoint()
        finally:
            if self.lease:
                self.lease.release()
            self.backend.close()

    def queue(self, event_id, payload):
        self.queue_many([(event_id, payload)])

    def queue_many(self, events, domain=None, observations=None):
        changed = False
        for event_id, payload in events:
            if event_id not in self.data['events']:
                self.data['events'][event_id] = {'status': 'pending', 'payload': copy.deepcopy(payload)}
                changed = True
        if observations:
            saved = self.data.setdefault('observations', {}).setdefault(domain, {})
            for pid, observation in observations.items():
                observation = copy.deepcopy(observation)
                old_cursor = saved.get(pid, {})
                if ('_revision' in old_cursor and
                        observation.get('_revision', -1) <= old_cursor['_revision']):
                    continue
                old_prices = saved.get(pid, {}).get('prices', {})
                new_prices = observation.get('prices', {})
                if (price_history.META in old_prices and
                        old_prices[price_history.META]['revision'] >
                        new_prices.get(price_history.META, {}).get('revision', -1)):
                    # A stale migration/observation must not undo a newer send
                    # checkpoint. Keep the authoritative durable price cursor.
                    continue
                if saved.get(pid) != observation:
                    saved[pid] = copy.deepcopy(observation)
                    changed = True
        if changed:
            # The event, next sequence and stock/price observation commit together.
            self.checkpoint()  # whole store is durable before advancing observations

    def deliver(self, event_id, send, confirmed=None):
        event = self.data['events'][event_id]
        now = time.time()
        if event['status'] == 'sent' or event.get('suppressed'):
            return False
        if time.monotonic() + 25 >= self.deadline:
            raise Deferred('Delivery budget exhausted')
        if max(self.data.get('retry_at', 0), event.get('retry_at', 0)) > now:
            raise Deferred('Delivery deferred until retry time')
        if event['status'] == 'sending':
            print('Delivery recovery: retrying an ambiguous event; a duplicate is possible')
        event['status'] = 'sending'
        event['retry_at'] = now + 900
        self.checkpoint()  # cancellation after this is an ambiguous send, never a confirmed success
        try:
            result = send()
        except RateLimited as e:
            event['status'] = 'pending'
            event['retry_at'] = time.time() + e.seconds
            self.data['retry_at'] = time.time() + e.seconds
            self.checkpoint()
            raise
        except Rejected:
            event['status'] = 'pending'
            event['retry_at'] = time.time() + 60
            self.checkpoint()
            raise
        except JournalError:
            raise
        except Deferred:
            # The caller's budget/cooldown preflight made no HTTP request.
            event['status'] = 'pending'
            event.pop('retry_at', None)
            self.checkpoint()
            raise
        except Exception:
            # Includes transport timeout after Telegram may have accepted it.
            # Retain payload and retry after 15 minutes; do not log URLs/tokens.
            event['status'] = 'sending'
            self.checkpoint()
            raise Deferred('Telegram outcome uncertain; retry deferred for 15 minutes') from None
        if confirmed:
            confirmed()
        event.clear()
        event.update(status='sent', message_id=result, sent_at=int(time.time()))
        self.checkpoint()  # every confirmed send survives failure of the main history commit
        self.sent += 1
        print('Delivery confirmed: ' + event_id)
        return True


def event_key(domain, pid, sequence):
    return hashlib.sha256(json.dumps([domain, str(pid), sequence]).encode()).hexdigest()[:32]


def open_outbox(base):
    branch = os.environ.get('TRACKER_JOURNAL_BRANCH')
    if os.environ.get('GITHUB_ACTIONS') == 'true' and not branch:
        raise JournalError('Actions delivery requires a durable remote journal')
    if not branch:
        return Outbox(LocalBackend(os.path.join(base, 'delivery.json')))
    backend = GitHubBackend(os.environ['GITHUB_REPOSITORY'], branch,
                            os.environ['GITHUB_TOKEN'], os.environ['GITHUB_SHA'])
    lease = JournalLease(GitHubLeaseStore(backend), uuid.uuid4().hex)
    try:
        if not lease.acquire():
            raise LeaseHeld('Another tracker holds the delivery journal lease')
        lease.start()
        return Outbox(backend, lease=lease)
    except Exception:
        lease.release()
        backend.close()
        raise
