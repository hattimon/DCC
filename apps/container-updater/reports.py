"""Bounded local event history, independent of future notification transports."""

from __future__ import annotations

import copy
import json
import logging
import math
import secrets
import threading
import time
from pathlib import Path

from file_storage import atomic_write
from image_identity import sha256
from updater import SELF_UPDATE_HANDOFF_SECONDS


def guidance_codes(messages):
    """Recognise known diagnostics; never infer or execute a repair command."""
    text = " ".join(str(message) for message in messages).casefold()
    codes = []
    rules = {
        'compose_file': ('plik compose', 'pliku compose', 'compose file', 'permissionerror', 'permission denied', 'odczytać konfiguracji compose'),
        'compose_dependency': ('zależno', 'dependencies', 'dependent', 'links', 'volumesfrom', 'przestrze', 'namespace', 'compose jest wyłączona'),
        'ports': ('konflikt port', 'port conflict', 'port is already', 'port is in use', 'address already in use'),
        'shared_data': ('dane współdzieli', 'współdzielon', 'shared data', 'shared volume', 'shared mount'),
        'registry_auth': ('wymaga logowania', 'requires authentication', 'unauthorized', 'denied: requested access', 'token expired'),
        'network': ('timeout', 'timed out', 'tls handshake', 'nie odpowiedział na czas', 'network is unreachable', 'connection refused'),
        'architecture': ('architektur', 'architecture', 'no matching manifest', 'platform mismatch'),
        'registry_image': ('digest', 'manifest unknown', 'nie znalazł wskazanego obrazu', 'image or tag was not found', 'lokalny obraz', 'local image'),
        'health': ('healthcheck', 'health check', 'unhealthy', 'nie uruchomił', 'startup failed', 'migration', 'migrac'),
    }
    for code, needles in rules.items():
        if any(needle in text for needle in needles):
            codes.append(code)
    return codes or ['general']


class ReportStore:
    def __init__(self, path: Path, on_event=None) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.on_event = on_event
        self.entries = []
        self.storage_error = False
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(data, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get('id'), str)
                    or type(item.get('occurred_at')) not in {int, float} or not math.isfinite(item['occurred_at'])
                    or item.get('status') not in {'success','warning','error','info','running'}
                    or not isinstance(item.get('kind'), str) or not isinstance(item.get('details'), list)
                    for item in data):
                    raise ValueError('Invalid reports')
                self.entries = self._retain_entries(data)
        except (OSError, ValueError, TypeError):
            self.storage_error = True

    def _write(self):
        if self.storage_error:
            return
        atomic_write(self.path, json.dumps(self.entries, ensure_ascii=False, indent=2))

    @staticmethod
    def _retain_entries(entries):
        # Keep the latest attempt for each failed digest after ordinary reports
        # rotate. Successful retries supersede the corresponding failed attempt.
        latest_by_digest = set()
        retain = {entries[0]['id']} if entries else set()
        for item in entries:
            if item.get('kind') != 'panel_update':
                continue
            digest = sha256(item.get('digest'))
            if item.get('status') == 'running' or (
                digest and digest not in latest_by_digest and item.get('status') == 'error'
            ):
                retain.add(item['id'])
            if digest:
                latest_by_digest.add(digest)
        return [item for index, item in enumerate(entries) if index < 200 or item['id'] in retain]

    def append(self, kind, status, *, message='', details=None, updated=0, scanned=0, required=False, notify=True, **fields):
        event = {'id': secrets.token_urlsafe(12), 'version': 1, 'occurred_at': time.time(),
                 'kind': kind, 'status': status, 'message': str(message)[:3000],
                 'details': (details or [])[:40], 'issues': len(details or []), 'updated': updated, 'scanned': scanned,
                 'delivery': {}, **fields}
        with self.lock:
            previous = self.entries
            self.entries = self._retain_entries([event, *previous])
            try:
                if required and self.storage_error:
                    raise OSError('Reports unavailable')
                self._write()
            except OSError as exc:
                self.storage_error = True
                logging.getLogger(__name__).warning('Could not persist updater reports.')
                if required:
                    self.entries = previous
                    raise RuntimeError('Nie można zapisać stanu aktualizacji panelu. Sprawdź wolumen danych.') from exc
        if notify and self.on_event:
            self.on_event(copy.deepcopy(event))
        return event['id']

    def snapshot(self, page=1, issues_only=False):
        with self.lock:
            entries = [item for item in self.entries if not issues_only or item.get('status') in {'error','warning'}]
            pages = max(1, (len(entries) + 9) // 10)
            page = min(max(1, page), pages)
            visible = copy.deepcopy(entries[(page-1)*10:page*10])
            for entry in visible:
                if entry.get('status') in {'error', 'warning'}:
                    entry['help_codes'] = ['conflicts'] if str(entry.get('kind', '')).startswith('conflict_') else guidance_codes([entry.get('message', ''), *[item.get('result', '') for item in entry.get('details', []) if isinstance(item, dict)]])
            return {'entries': visible, 'page': page,
                    'pages': pages, 'total': len(entries), 'storage_error': self.storage_error}

    def delivery(self, event_id, channel, status, message=''):
        with self.lock:
            for event in self.entries:
                if event['id'] == event_id:
                    event.setdefault('delivery', {})[channel] = {'status': status, 'message': message, 'at': time.time()}
                    try:
                        self._write()
                    except OSError:
                        self.storage_error = True
                    return not self.storage_error
        return False

    def panel_pending(self):
        with self.lock:
            return any(item.get('kind') == 'panel_update' and item.get('status') == 'running' for item in self.entries)

    def panel_attempt(self, image):
        with self.lock:
            return next((copy.deepcopy(item) for item in self.entries
                         if item.get('kind') == 'panel_update' and item.get('image') == image), None)

    def archive_panel_helper(self, diagnostic):
        """Persist the previous helper outcome before its container can be removed."""
        with self.lock:
            if self.storage_error:
                raise RuntimeError('Nie można zapisać stanu aktualizacji panelu. Sprawdź wolumen danych.')
            if any(
                item.get('kind') == 'panel_helper'
                and item.get('helper_id') == diagnostic['helper_id']
                and item.get('helper_finished_at') == diagnostic['finished_at']
                and item.get('exit_code') == diagnostic['exit_code']
                for item in self.entries
            ):
                return
            exit_code = diagnostic['exit_code']
            details = [{'name': 'dcc-updater-self-update-helper',
                        'result': f"Kod zakończenia: {exit_code}. ID: {diagnostic['helper_id']}"}]
            message = diagnostic['message'].replace(
                'Kontener pomocniczy zakończył aktualizację błędem; sprawdź jego logi w DCC.',
                'Kontener pomocniczy zakończył aktualizację błędem. Zachowano kod zakończenia i identyfikator.',
            ).replace(' Sprawdź logi pomocnika.', '')
            self.append(
                'panel_helper', 'error' if exit_code != 0 else 'info',
                message=message, details=details,
                helper_id=diagnostic['helper_id'], helper_finished_at=diagnostic['finished_at'],
                exit_code=exit_code, image=diagnostic['image'], digest=diagnostic['digest'],
                required=True, notify=False,
            )

    def panel_started(self, image, digest=None):
        with self.lock:
            if self.panel_pending():
                raise RuntimeError('Aktualizacja panelu już trwa.')
            self.append('panel_update', 'running', message='Trwa aktualizacja panelu.', image=image, digest=digest, required=True)

    def resolve_panel(self, image=None, failed_message=None, *, digest=None):
        with self.lock:
            for item in self.entries:
                if item.get('kind') != 'panel_update' or item.get('status') != 'running':
                    continue
                if digest and item.get('digest') != digest:
                    continue
                if image and item.get('image') == image:
                    item.update(status='success', message='Panel został zaktualizowany.', finished_at=time.time())
                elif failed_message:
                    item.update(status='error', message=failed_message, finished_at=time.time())
                else:
                    continue
                try:
                    self._write()
                except OSError:
                    self.storage_error = True
                if self.on_event:
                    self.on_event(copy.deepcopy(item))
                return

    def panel_check(self, result, *, now=None):
        """Reconcile the handoff even if the registry is currently unreachable."""
        failure = result.pop('helper_failure', None) or {}
        active = result.pop('helper_active', False)
        current = result.get('current_image_id')
        digest = result.get('target_digest')
        with self.lock:
            pending = next((item for item in self.entries
                            if item.get('kind') == 'panel_update' and item.get('status') == 'running'), None)
            if pending and not active:
                if current == pending.get('image') and result.get('panel_ready'):
                    self.resolve_panel(current)
                elif failure.get('image') == pending.get('image') and (
                    not failure.get('digest') or not pending.get('digest') or pending['digest'] == failure['digest']
                ):
                    if not pending.get('digest') and failure.get('digest'):
                        pending['digest'] = failure['digest']
                    self.resolve_panel(failed_message=failure.get('message'))
                elif (time.time() if now is None else now) - pending['occurred_at'] >= SELF_UPDATE_HANDOFF_SECONDS:
                    self.resolve_panel(failed_message='Panel nie potwierdził aktualizacji w terminie.')
            if failure.get('digest') and failure.get('image') != current and not self.panel_attempt(failure['image']):
                self.append('panel_update', 'error', image=failure['image'], digest=failure['digest'], message=failure['message'])

            if active or self.panel_pending():
                result.update(update_pending=True, message='Trwa aktualizacja panelu.')
            elif digest and result.get('update_available'):
                latest = next((item for item in self.entries
                               if item.get('kind') == 'panel_update' and item.get('digest') == digest), None)
                if latest and latest.get('status') == 'error':
                    result.update(retry_required=True, message=latest.get('message', ''))
        return result

    def record_job(self, job):
        kind, result = job.get('kind'), job.get('results') or {}
        if str(kind).startswith(('compose_', 'conflict_')) and job.get('status') != 'error':
            return  # The persistent engines record their own events.
        if isinstance(result, dict) and result.get('waiting'):
            return
        if job.get('status') == 'error':
            self.append(kind, 'error', message=job.get('progress', ''))
            return
        if kind == 'self_update_check':
            if isinstance(result, dict):
                if not result.get('checked') and not result.get('update_pending'):
                    message = result.get('message', '')
                    with self.lock:
                        previous = next((item for item in self.entries if item.get('kind') == kind), None)
                        if not previous or previous.get('message') != message:
                            self.append(kind, 'warning', message=message)
            return
        if isinstance(result, dict) and result.get('started'):
            if kind == 'schedule':
                self.append(kind, 'info', message='Harmonogram oczekuje na aktualizację panelu.')
            return
        outcomes = result.get('updates', []) if isinstance(result, dict) else []
        containers = result.get('containers', []) if isinstance(result, dict) else result if isinstance(result, list) else []
        failures = [{'name': item.get('name', ''), 'result': str(item.get('result', ''))[:1000], **({'text': item['text']} if item.get('text') else {})}
                    for item in outcomes if not item.get('ok')]
        issues = [{'name': item.get('name', ''), 'result': str(item.get('auto_update_reason') or item.get('message', ''))[:1000]} for item in containers
                  if not item.get('is_panel') and (item.get('check_error') or (item.get('update_available') and not item.get('supported')))]
        scan_operation = kind == 'scan' or (kind == 'auto_update' and not outcomes) or (kind == 'schedule' and isinstance(result, dict) and result.get('action') == 'scan')
        if not scan_operation:
            issues = []  # Unselected services must not turn a successful update into an alert.
        if kind == 'auto_update' and not outcomes and not containers:
            return
        if (kind == 'auto_update' and not outcomes) or (kind == 'schedule' and isinstance(result, dict) and result.get('action') == 'scan'):
            kind = 'schedule_scan' if kind == 'schedule' else 'scan'
        if kind == 'self_update' and isinstance(result, dict):
            if result.get('handoff_failed'):
                digest = result.get('target_digest')
                if self.panel_pending() and digest:
                    self.resolve_panel(failed_message=result.get('message'), digest=digest)
                    return
            elif result.get('update_pending') or result.get('retry_required') or (
                    result.get('checked') and not result.get('update_available')):
                return
        status = 'error' if failures or kind == 'self_update' or (isinstance(result, dict) and result.get('ok') is False) else 'warning' if issues else 'success'
        self.append(kind, status, message=result.get('message', '') if isinstance(result, dict) else '',
                    details=failures or issues, updated=sum(bool(item.get('ok')) for item in outcomes), scanned=len(containers))
