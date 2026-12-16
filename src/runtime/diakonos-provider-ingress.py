#!/usr/bin/env python3
"""Authenticate fixed-project provider events before durable inbox receipt.

This is a private local input core, not an HTTP listener. The caller must pass
the exact unmodified request body, provider headers, configured credentials and
fixed repository/project bindings. GitHub is checked using X-Hub-Signature-256
and X-GitHub-Delivery. The repository binding is read from the signed body.
The delivery and event headers are outside the body signature. A transport
must protect captured deliveries from replay under new ids with TLS and
request limits; consumers must only infer meaning from authenticated content.
Bodies above the 1 MiB inbox limit are refused and the transport should report
those refusals to the operator.

YouTrack uses its endpoint token. It does not document a unique delivery
header, so receipt binds project id, event, timestamp and issue id together
with the exact body's SHA-256. Missing identity components are refused.
Identical bodies are indistinguishable from retries and deduplicate. Distinct
bodies with identical metadata are retained independently.

Receipt only calls EventInbox.accept(). Payload content never selects an issue,
assignment, queue operation or agent start. Any later dispatch still requires
the separate explicit assignment and approval path.

Provider references:
https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
https://www.jetbrains.com/help/youtrack/server/webhook-triggers.html
"""
import hashlib
import hmac
import json
import re

MAX_BODY = 1024 * 1024
YOU_TRACK_TOKEN_HEADER = 'x-youtrack-token'


class ProviderAuthenticationError(ValueError):
    """Provider authentication was absent or did not match."""


class ProviderBindingError(ValueError):
    """Authenticated event did not match its fixed local provider binding."""


class ProviderPayloadError(ValueError):
    """Authenticated input was malformed or lacked required identity fields."""


def _headers(values):
    if not hasattr(values, 'items'):
        raise ProviderPayloadError('Provider headers must be a mapping')
    result = {}
    for key, value in values.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ProviderPayloadError('Provider header names and values must be text')
        normalized = key.strip().lower()
        if not normalized or normalized in result:
            raise ProviderPayloadError('Provider headers contain an invalid duplicate name')
        result[normalized] = value.strip()
    return result


def _required_header(headers, name):
    value = headers.get(name.lower())
    if not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise ProviderPayloadError(f'Missing or invalid {name} header')
    return value


def _body_bytes(body):
    if not isinstance(body, bytes) or not body or len(body) > MAX_BODY:
        raise ProviderPayloadError(f'Raw provider body must contain 1 to {MAX_BODY} bytes')
    return body


def verify_github_signature(raw_body, signature_header, secret):
    """Verify GitHub's exact-body SHA-256 HMAC without decoding or rewriting it."""
    raw_body = _body_bytes(raw_body)
    if not isinstance(secret, (bytes, bytearray)) or not secret:
        raise ProviderPayloadError('A configured GitHub webhook secret is required')
    if not isinstance(signature_header, str) or not re.fullmatch(
            r'sha256=[0-9a-f]{64}', signature_header):
        raise ProviderAuthenticationError('Invalid X-Hub-Signature-256 header')
    expected = 'sha256=' + hmac.new(bytes(secret), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header):
        raise ProviderAuthenticationError('GitHub webhook signature did not match')


def _json_object(raw_body):
    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate JSON key')
            value[key] = item
        return value

    def reject_constant(_value):
        raise ValueError('nonstandard JSON constant')

    try:
        text = raw_body.decode('utf-8')
        payload = json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProviderPayloadError('Authenticated provider body must be a JSON object') from None
    if not isinstance(payload, dict):
        raise ProviderPayloadError('Authenticated provider body must be a JSON object')
    return payload


def _github_repository(payload):
    repository = payload.get('repository')
    if not isinstance(repository, dict) or not isinstance(repository.get('full_name'), str):
        raise ProviderPayloadError('GitHub event has no canonical repository identity')
    return repository['full_name']


def _youtrack_delivery_identity(payload, trusted_project, raw_body):
    project = payload.get('project')
    if not isinstance(project, dict):
        raise ProviderPayloadError('YouTrack event has no project identity')
    project_short_name = project.get('shortName')
    project_id = project.get('id')
    event = payload.get('event')
    timestamp = payload.get('timestamp')
    issue_id = payload.get('id')
    if not isinstance(project_short_name, str) or project_short_name.upper() != trusted_project:
        raise ProviderBindingError('YouTrack event does not match the fixed trusted project')
    if not all(isinstance(value, str) and value and len(value) <= 256
               for value in (project_id, event, timestamp, issue_id)):
        raise ProviderPayloadError('YouTrack delivery identity is ambiguous; project id, event, timestamp and issue id are required')
    if any(ord(char) < 32 or ord(char) == 127 for value in (project_id, event, timestamp, issue_id)
           for char in value):
        raise ProviderPayloadError('YouTrack delivery identity contains invalid characters')
    identity = json.dumps([project_id, event, timestamp, issue_id, hashlib.sha256(raw_body).hexdigest()],
                          ensure_ascii=True,
                          separators=(',', ':')).encode('utf-8')
    return 'yt-v2-' + hashlib.sha256(identity).hexdigest()


class ProviderIngress:
    """Authenticate provider input and persist it in an existing EventInbox."""

    def __init__(self, inbox, *, github_secret, github_repository,
                 youtrack_token, youtrack_project, youtrack_project_id,
                 youtrack_token_header=YOU_TRACK_TOKEN_HEADER):
        if (github_secret is None or not isinstance(github_secret, (bytes, bytearray)) or
                len(github_secret) < 32):
            raise ValueError('A GitHub webhook secret of at least 32 bytes is required')
        if not isinstance(youtrack_token, str) or len(youtrack_token) < 32:
            raise ValueError('A YouTrack endpoint token of at least 32 characters is required')
        if (not isinstance(youtrack_project_id, str) or not youtrack_project_id.strip() or
                len(youtrack_project_id) > 256 or
                any(ord(char) < 32 or ord(char) == 127 for char in youtrack_project_id)):
            raise ValueError('A fixed YouTrack project id is required')
        if not isinstance(youtrack_token_header, str) or not re.fullmatch(
                r'[A-Za-z0-9-]{1,80}', youtrack_token_header):
            raise ValueError('Invalid YouTrack token header name')
        canonical_github = inbox._identity('github', github_repository, 'config')[1]
        canonical_youtrack = inbox._identity('youtrack', youtrack_project, 'config')[1]
        self.inbox = inbox
        self.github_secret = bytes(github_secret)
        self.github_repository = canonical_github
        self.youtrack_token = youtrack_token.encode('utf-8')
        self.youtrack_project = canonical_youtrack
        self.youtrack_project_id = youtrack_project_id
        self.youtrack_token_header = youtrack_token_header.lower()

    def accept_github(self, raw_body, headers, *, admission_budget=None):
        raw_body = _body_bytes(raw_body)
        headers = _headers(headers)
        try:
            signature = _required_header(headers, 'X-Hub-Signature-256')
        except ProviderPayloadError as error:
            raise ProviderAuthenticationError('GitHub signature header is missing or invalid') from error
        verify_github_signature(raw_body, signature, self.github_secret)
        delivery_id = _required_header(headers, 'X-GitHub-Delivery')
        payload = _json_object(raw_body)
        project = self.inbox._identity('github', _github_repository(payload), delivery_id)[1]
        if project != self.github_repository:
            raise ProviderBindingError('GitHub event does not match the fixed trusted repository')
        return self.inbox.accept('github', project, delivery_id, raw_body,
                                 admission_budget=admission_budget)

    def accept_youtrack(self, raw_body, headers, *, admission_budget=None):
        raw_body = _body_bytes(raw_body)
        headers = _headers(headers)
        try:
            presented = _required_header(headers, self.youtrack_token_header)
        except ProviderPayloadError as error:
            raise ProviderAuthenticationError('YouTrack endpoint token header is missing or invalid') from error
        if not hmac.compare_digest(self.youtrack_token, presented.encode('utf-8')):
            raise ProviderAuthenticationError('YouTrack endpoint token did not match')
        payload = _json_object(raw_body)
        project = payload.get('project')
        if not isinstance(project, dict) or project.get('id') != self.youtrack_project_id:
            raise ProviderBindingError('YouTrack event does not match the fixed trusted project')
        delivery_id = _youtrack_delivery_identity(payload, self.youtrack_project, raw_body)
        return self.inbox.accept('youtrack', self.youtrack_project, delivery_id, raw_body,
                                 admission_budget=admission_budget)
