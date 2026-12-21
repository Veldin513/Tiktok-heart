"""Observe TikTok's own send/ack traffic; never send or replay IM requests.

Field numbers follow the im_proto definitions in TikTok's web IM SDK
(async/89240.83338e1c.js). Unknown formats fail closed. Tokens and raw packets
are neither persisted nor logged.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

MAX_PACKET_BYTES = 2 * 1024 * 1024


class DeliveryUnconfirmed(RuntimeError):
    pass


class DeliveryRejected(RuntimeError):
    pass


class SendNotAttempted(RuntimeError):
    pass


class ChatNotReady(SendNotAttempted):
    reason = 'chat_not_ready'


@dataclass(frozen=True)
class SendReceipt:
    server_message_id: str
    client_message_id: str
    transport: str

    def __post_init__(self):
        if not self.server_message_id.isdigit() or int(self.server_message_id) <= 0 or not self.client_message_id:
            raise ValueError('Invalid send receipt')


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError('truncated protobuf')
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError('invalid varint')


def _fields(data: bytes) -> dict[int, int | bytes]:
    if not isinstance(data, bytes) or not data or len(data) > MAX_PACKET_BYTES:
        raise ValueError('unsupported packet')
    result = {}
    offset = 0
    while offset < len(data):
        tag, offset = _varint(data, offset)
        field, wire = tag >> 3, tag & 7
        if not field:
            raise ValueError('invalid field')
        if wire == 0:
            value, offset = _varint(data, offset)
        elif wire == 2:
            length, offset = _varint(data, offset)
            if length > len(data) - offset:
                raise ValueError('truncated field')
            value = data[offset:offset + length]
            offset += length
        elif wire in (1, 5):
            length = 8 if wire == 1 else 4
            if length > len(data) - offset:
                raise ValueError('truncated field')
            offset += length
            continue
        else:
            raise ValueError('unsupported wire type')
        # The protocol contains repeated header/map fields. Only scalar/body
        # fields are read below; protobuf uses the last scalar occurrence.
        result[field] = value
    return result


def _packet(data: bytes) -> dict[int, int | bytes]:
    if isinstance(data, str):
        if len(data) > MAX_PACKET_BYTES * 4 // 3 + 4:
            raise ValueError('unsupported packet')
        data = base64.b64decode(data, validate=True)
    fields = _fields(data)
    # WebSocket Frame: service=3, method=4, payload=8. HTTP uses Request/
    # Response directly. The frame's sequence number is not an IM command.
    if isinstance(fields.get(3), int) and isinstance(fields.get(4), int) and isinstance(fields.get(8), bytes):
        encoding = fields.get(6, b'')
        if encoding not in (b'', b'identity', b'pb', b'protobuf'):
            raise ValueError('unsupported frame encoding')
        return _fields(fields[8])
    return fields


def _text(value: int | bytes | None) -> str:
    return value.decode('utf-8') if isinstance(value, bytes) else ''


def _tiktok_transport(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ('https', 'wss') and (parsed.hostname or '').endswith('.tiktok.com')


class DeliveryTracker:
    def __init__(self, page):
        self.expected_text: str | None = None
        # A browser can retry the same send over a second connection.
        # Only an explicit refusal for every observed request permits a retry.
        self._refused: dict[tuple[str, int, str], bool] = {}
        self.receipt: SendReceipt | None = None
        page.on('websocket', self._socket)
        page.on('request', self._request)
        page.on('requestfinished', self._finished)

    @property
    def rejection(self) -> str | None:
        if self.receipt is None and self._refused and all(self._refused.values()):
            return 'TikTok отклонил отправку сообщения.'
        return None

    def begin(self, text: str) -> None:
        self.expected_text = text
        self._refused.clear()
        self.receipt = None

    def end(self) -> None:
        self.expected_text = None
        self._refused.clear()

    def observe_request(self, data: bytes, transport: str) -> None:
        if self.expected_text is None:
            return
        try:
            packet = _packet(data)
            if packet.get(1) != 100 or not isinstance(packet.get(2), int):
                return
            body = _fields(_fields(packet[8])[100])
            content = _text(body.get(4))
            try:
                parsed = json.loads(content)
                content = parsed.get('text') if isinstance(parsed, dict) else None
            except ValueError:
                pass
            client_id = _text(body.get(8))
            if content == self.expected_text and client_id:
                self._refused[(transport, packet[2], client_id)] = False
        except (KeyError, TypeError, ValueError, UnicodeError):
            return

    def observe_response(self, data: bytes, transport: str) -> None:
        if not self._refused:
            return
        try:
            packet = _packet(data)
            # A transport error alone cannot tell us whether the server
            # already accepted a message before the connection failed.
            if packet.get(1) != 100 or packet.get(3, 0) != 0:
                return
            body = _fields(_fields(packet[6])[100])
            client_id = _text(body.get(4))
            key = (transport, packet.get(2), client_id)
            if key not in self._refused:
                return
            status, check = body.get(3, 0), body.get(5, 0)
            if not isinstance(status, int) or not isinstance(check, int):
                return
            if status or check:
                self._refused[key] = True
                return
            server_id = body.get(1)
            if isinstance(server_id, int) and server_id > 0:
                self.receipt = SendReceipt(str(server_id), client_id, transport.split(':', 1)[0])
        except (KeyError, TypeError, ValueError, UnicodeError):
            return

    def _socket(self, socket) -> None:
        if not _tiktok_transport(socket.url):
            return
        transport = f'websocket:{id(socket)}'
        socket.on('framesent', lambda data: self.observe_request(data, transport))
        socket.on('framereceived', lambda data: self.observe_response(data, transport))

    def _request(self, request) -> None:
        if self.expected_text is None or request.method != 'POST' or not _tiktok_transport(request.url):
            return
        with suppress(Exception):
            self.observe_request(request.post_data_buffer, f'http:{id(request)}')

    def _finished(self, request) -> None:
        transport = f'http:{id(request)}'
        if not any(key[0] == transport for key in self._refused):
            return
        try:
            response = request.response()
            if 200 <= response.status < 300:
                self.observe_response(response.body(), transport)
        except Exception:
            pass


def attach_delivery_tracker(page) -> DeliveryTracker:
    tracker = getattr(page, '_heart_delivery_tracker', None)
    if tracker is None:
        tracker = DeliveryTracker(page)
        page._heart_delivery_tracker = tracker
    return tracker


def send_guard_seconds() -> int:
    try:
        return max(30, int(os.getenv('TIKTOK_TARGET_GUARD_SECONDS', '300')))
    except ValueError:
        return 300


def guard_deadline(guard: dict, seconds: int) -> float:
    if guard['status'] == 'reviewed':
        return guard['until']
    return guard['started_at'] + seconds


def read_send_guard(path: Path) -> dict | None:
    """Оборванная запись может означать отправку без подтверждения. Повтор требует проверки чата."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return {'status': 'unconfirmed'}
    try:
        data = json.loads(raw.decode('utf-8-sig'))
        if isinstance(data, dict) and data.get('status') == 'reviewed':
            start, until = data.get('reviewed_at', data.get('started_at')), data.get('until')
            if type(start) in (float, int) and type(until) in (float, int) and 0 < start < until < 32_503_680_000:
                return {'status': data['status'], 'started_at': start, 'until': until}
        if isinstance(data, dict) and data.get('status') == 'sent':
            stamp = data.get('sent_at', data.get('started_at'))
            if not isinstance(stamp, bool) and math.isfinite(float(stamp)) and 0 < float(stamp) < 32_503_680_000:
                return {**data, 'started_at': float(stamp)}
    except (ValueError, TypeError, OverflowError, RecursionError):
        pass
    return {'status': 'unconfirmed', 'revision': hashlib.sha256(raw).hexdigest()}
