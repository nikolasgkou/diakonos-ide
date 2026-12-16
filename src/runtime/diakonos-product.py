#!/usr/bin/env python3
"""Fixture-testable YouTrack planning and host-loopback write broker.

This module never starts YouTrack and pins REST calls to the existing loopback
service. Fixture mode is fully offline; native live writes are explicitly scoped.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request


class BrokerError(ValueError):
    pass


MARKER = '<!-- diakonos-backlog:v1 -->'
OP_MARKER = 'diakonos-operation:'
DEFAULT_TYPE_MAP = {'field': 'Type', 'values': {'epic': 'Epic', 'milestone': 'Task', 'issue': 'Task'}}
WRITER_FIELD = 'Γράφει'
REVIEWER_FIELD = 'Reviewer'
AGENTS = {'claude': 'Claude', 'codex': 'Codex'}
TURN_MARKER = 'diakonos-turns:'


class LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise BrokerError('Unexpected redirect from loopback YouTrack')


def parent_issue(value):
    if isinstance(value, dict) and value.get('idReadable'):
        return value
    parents = value.get('issues', []) if isinstance(value, dict) else []
    return parents[0] if len(parents) == 1 else None


class YouTrack:
    """Minimal REST adapter pinned to the host-local pilot instance."""
    base = 'http://127.0.0.1:18181/api'

    def __init__(self, project, credential):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*',project):
            raise BrokerError('Expected a YouTrack project short name')
        self.project = project
        self.credential = Path(credential)
        if self.credential.is_symlink() or self.credential.stat().st_mode & 0o077:
            raise BrokerError('YouTrack credential must be a private, regular file')
        if not self.credential.is_file():
            raise BrokerError('YouTrack credential must be a regular file')
        self.token = self.credential.read_text().strip()
        if not self.token:
            raise BrokerError('YouTrack credential is empty')
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalOnly())

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
            headers={'Accept': 'application/json', 'Authorization': 'Bearer ' + self.token,
                     'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=10) as response:
                raw = response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BrokerError('Loopback YouTrack request failed') from exc
        return json.loads(raw) if raw else None

    def issue(self, issue_id):
        fields = urllib.parse.quote('id,idReadable,summary,description,updated,project(id,shortName),parent(issues(id,idReadable,summary)),customFields(id,name,value(name,isResolved))', safe=',()')
        issue = self.request('GET', '/issues/' + urllib.parse.quote(issue_id, safe='') + '?fields=' + fields)
        if not isinstance(issue, dict) or not {'id', 'idReadable', 'updated'} <= issue.keys():
            raise BrokerError('YouTrack issue payload is malformed')
        if (issue.get('project') or {}).get('shortName') != self.project:
            raise BrokerError('Issue is not in the requested YouTrack project')
        description = issue.get('description') or ''
        custom = {field.get('name'): field.get('value') for field in issue.get('customFields', [])}
        state = custom.get('State')
        return {'id': issue['idReadable'], 'internal_id': issue['id'], 'version': issue['updated'],
                'description': description, 'customFields': issue.get('customFields', []),
                'type': custom.get('Type', {}).get('name') if isinstance(custom.get('Type'), dict) else None,
                'lifecycle': state.get('name') if isinstance(state, dict) else None,
                'resolved': state.get('isResolved') is True if isinstance(state, dict) else False,
                'parent': parent_issue(issue.get('parent'))}

    def list_issues(self):
        query = urllib.parse.quote('project: ' + self.project, safe='')
        fields = urllib.parse.quote('id,idReadable,summary,description,updated,project(shortName),parent(issues(id,idReadable,summary)),customFields(name,value(name))', safe=',()')
        result = []
        offset = 0
        while True:
            page = self.request('GET', '/issues?query=' + query + '&fields=' + fields + '&$top=100&$skip=' + str(offset)) or []
            if any(issue.get('project',{}).get('shortName') != self.project for issue in page):
                raise BrokerError('Issue search returned a different YouTrack project')
            result.extend(page)
            if len(page) < 100:
                return result
            offset += len(page)

    def write(self, issue, description):
        self.request('POST', '/issues/' + urllib.parse.quote(issue['internal_id'], safe=''), {'description': description})

    def update_issue(self, issue, fields):
        self.request('POST', '/issues/' + urllib.parse.quote(issue['internal_id'], safe=''), fields)

    def set_resolved(self, issue):
        """Set the project's unique resolved state and verify it by reading the issue back."""
        if issue.get('resolved'):
            return {'issue': issue['id'], 'status': 'already-applied'}
        projects = self.request('GET', '/admin/projects?query=' + urllib.parse.quote(self.project, safe='') +
            '&fields=id,shortName&$top=100') or []
        matches = [project for project in projects if project.get('shortName') == self.project]
        if len(matches) != 1:
            raise BrokerError('Could not resolve exactly one requested YouTrack project')
        fields = urllib.parse.quote('id,$type,field(name),bundle(values(id,name,isResolved))', safe=',()$')
        custom = self.request('GET', '/admin/projects/' + urllib.parse.quote(matches[0]['id'], safe='') +
            '/customFields?fields=' + fields + '&$top=100') or []
        state_fields = [item for item in custom if item.get('field', {}).get('name') == 'State']
        if len(state_fields) != 1:
            raise BrokerError('Project has no unique State issue field')
        state_field = state_fields[0]
        values = (state_field.get('bundle') or {}).get('values', [])
        resolved = [value for value in values if value.get('isResolved') is True and value.get('id')]
        fixed = [value for value in resolved if value.get('name') == 'Fixed']
        selected = fixed[0] if len(fixed) == 1 else resolved[0] if len(resolved) == 1 else None
        if selected is None:
            raise BrokerError('Project does not have one unambiguous resolved State value')
        custom_type = state_field.get('$type', '').replace('ProjectCustomField', 'IssueCustomField')
        if custom_type != 'StateIssueCustomField':
            raise BrokerError('Project State field is not a native state field')
        self.update_issue(issue, {'customFields': [{'id': state_field['id'], '$type': custom_type,
            'value': {'id': selected['id'], '$type': 'StateBundleElement'}}]})
        updated = self.issue(issue['id'])
        if not updated.get('resolved'):
            raise BrokerError('YouTrack did not confirm the resolved State update')
        return {'issue': updated['id'], 'status': 'applied'}

    def project_details(self, type_map=DEFAULT_TYPE_MAP, requested_type=None, *, planning=False):
        if (not isinstance(type_map, dict) or not isinstance(type_map.get('field'), str) or
                not type_map['field'].strip() or not isinstance(type_map.get('values'), dict) or
                set(type_map['values']) != {'epic', 'milestone', 'issue'} or
                any(not isinstance(value, str) or not value.strip() for value in type_map['values'].values())):
            raise BrokerError('Type map must contain a field and text values for epic, milestone, and issue')
        projects = self.request('GET', '/admin/projects?query=' + urllib.parse.quote(self.project, safe='') +
            '&fields=id,shortName&$top=100') or []
        matches = [p for p in projects if p.get('shortName') == self.project]
        if len(matches) != 1:
            raise BrokerError('Could not resolve exactly one requested YouTrack project')
        project = matches[0]
        fields = urllib.parse.quote('id,$type,field(name),bundle(values(name,id))', safe=',()$')
        custom = self.request('GET', '/admin/projects/' + urllib.parse.quote(project['id'], safe='') +
            '/customFields?fields=' + fields + '&$top=100') or []
        # Project readers can see the project and parent but may receive no schema fields.
        # Issue creation still requires the writer to validate the effective field before POST.
        if planning and not custom:
            return project, None
        named = [field for field in custom if field.get('field', {}).get('name') == type_map['field']]
        if len(named) != 1:
            raise BrokerError(f'Project has no unique {type_map["field"]} issue type field')
        configured = named[0]
        choices = {value.get('name') for value in (configured.get('bundle') or {}).get('values', [])}
        mappings = {requested_type: type_map['values'][requested_type]} if requested_type else type_map['values']
        for kind, value in mappings.items():
            if value not in choices:
                raise BrokerError(f'Project {self.project} does not support configured {kind} type {value}')
        return project, configured

    def create_issue(self, changes, plan_id, type_map=DEFAULT_TYPE_MAP, expected_parent_version=None):
        marker = OP_MARKER + plan_id
        existing = [i for i in self.list_issues() if marker in (i.get('description') or '')]
        if existing:
            if len(existing) != 1:
                raise BrokerError('Multiple YouTrack issues carry the same operation marker; refusing to guess')
            created = self.issue(existing[0]['idReadable'])
            if changes.get('parent'):
                self.link(changes['parent'], created['id'], 'Subtask', 'OUTWARD')
            return created
        project, field = self.project_details(type_map, changes['type'])
        kind = changes['type']
        type_name = type_map['values'][kind]
        description = changes.get('description', '').rstrip()
        metadata = f'Diakonos kind: {kind}\n{marker}'
        description = (description + '\n\n' if description else '') + metadata
        custom_type = field.get('$type', 'SingleEnumProjectCustomField').replace('ProjectCustomField', 'IssueCustomField')
        if custom_type == 'EnumIssueCustomField':
            custom_type = 'SingleEnumIssueCustomField'
        body = {'project': {'id': project['id']}, 'summary': changes['summary'], 'description': description,
                'customFields': [{'id': field['id'], 'name': type_map['field'], '$type': custom_type,
                                  'value': {'name': type_name, '$type': 'EnumBundleElement'}}]}
        if changes.get('parent'):
            parent = self.issue(changes['parent'])
            if expected_parent_version is not None and parent['version'] != expected_parent_version:
                raise BrokerError(f'Stale parent plan: expected version {expected_parent_version}, current version {parent["version"]}')
        created = self.request('POST', '/issues?fields=id,idReadable,summary,description,updated,project(id,shortName)', body)
        if not created or not created.get('id'):
            # A response without the created entity is uncertain. The retry
            # path locates the marker above and never makes a second issue.
            raise BrokerError('YouTrack create response omitted the issue ID; retry with the same plan')
        if changes.get('parent'):
            self.link(changes['parent'], created['idReadable'], 'Subtask', 'OUTWARD')
        return self.issue(created['idReadable'])

    def links(self, issue):
        fields = urllib.parse.quote('id,direction,linkType(name),issues(id,idReadable)', safe=',()')
        return self.request('GET', '/issues/' + urllib.parse.quote(issue['internal_id'], safe='') + '/links?fields=' + fields) or []

    def link(self, source_id, target_id, link_type, direction='OUTWARD'):
        source = self.issue(source_id)
        target = self.issue(target_id)
        for link in self.links(source):
            if (link.get('linkType', {}).get('name') == link_type and link.get('direction') == direction and
                    any(i.get('id') == target['internal_id'] for i in link.get('issues', []))):
                return
        link = next((entry for entry in self.links(source)
                     if entry.get('linkType', {}).get('name') == link_type and entry.get('direction') == direction), None)
        if link is None:
            raise BrokerError(f'YouTrack project has no {direction.lower()} {link_type} link')
        endpoint = '/issues/' + urllib.parse.quote(source['internal_id'], safe='') + '/links/' + \
            urllib.parse.quote(link['id'], safe='') + '/issues'
        self.request('POST', endpoint, {'id': target['internal_id']})

    def comments(self, issue):
        fields = urllib.parse.quote('id,text', safe=',')
        result = []
        offset = 0
        while True:
            page = self.request('GET', '/issues/' + urllib.parse.quote(issue['internal_id'], safe='') +
                '/comments?fields=' + fields + '&$top=100&$skip=' + str(offset)) or []
            result.extend(page)
            if len(page) < 100:
                return result
            offset += len(page)

    def project_fields(self, names):
        """The project's enum fields with these names, or an empty dict when the project has none of them."""
        projects = self.request('GET', '/admin/projects?query=' + urllib.parse.quote(self.project, safe='') +
            '&fields=id,shortName&$top=100') or []
        matches = [project for project in projects if project.get('shortName') == self.project]
        if len(matches) != 1:
            raise BrokerError('Could not resolve exactly one requested YouTrack project')
        fields = urllib.parse.quote('id,$type,field(name),bundle(values(id,name))', safe=',()$')
        custom = self.request('GET', '/admin/projects/' + urllib.parse.quote(matches[0]['id'], safe='') +
            '/customFields?fields=' + fields + '&$top=100') or []
        return {item['field']['name']: item for item in custom if item.get('field', {}).get('name') in names}

    def set_enum_fields(self, issue, values):
        """Set single-value enum fields by name; every named field must exist on the project."""
        current = {field.get('name'): (field.get('value') or {}).get('name') if isinstance(field.get('value'), dict)
                   else None for field in issue.get('customFields', [])}
        changes = {name: value for name, value in values.items() if current.get(name) != value}
        if not changes:
            return False
        configured = self.project_fields(set(changes))
        body = []
        for name, value in changes.items():
            field = configured.get(name)
            if field is None:
                raise BrokerError(f'Project {self.project} has no {name} field')
            choices = {choice.get('name'): choice.get('id') for choice in (field.get('bundle') or {}).get('values', [])}
            if value not in choices:
                raise BrokerError(f'Field {name} has no value {value}')
            body.append({'id': field['id'], '$type': 'SingleEnumIssueCustomField',
                         'value': {'id': choices[value], '$type': 'EnumBundleElement'}})
        self.update_issue(issue, {'customFields': body})
        return True

    def upsert_comment(self, issue, marker, text):
        """Keep one comment carrying this marker line, created once and edited in place afterwards."""
        body = marker + '\n' + text
        owned = [comment for comment in self.comments(issue)
                 if marker in (comment.get('text') or '').splitlines()]
        if len(owned) > 1:
            raise BrokerError('Several comments carry the same Diakonos marker; refusing to guess')
        base = '/issues/' + urllib.parse.quote(issue['internal_id'], safe='') + '/comments'
        if not owned:
            self.request('POST', base + '?fields=id,text', {'text': body})
            return 'created'
        if owned[0].get('text') == body:
            return 'unchanged'
        self.request('POST', base + '/' + urllib.parse.quote(owned[0]['id'], safe='') + '?fields=id,text', {'text': body})
        return 'updated'

    def add_comment_once(self, issue_id, marker, text):
        issue = self.issue(issue_id)
        if any(marker in (comment.get('text') or '') for comment in self.comments(issue)):
            return {'issue': issue['id'], 'status': 'already-applied'}
        self.request('POST', '/issues/' + urllib.parse.quote(issue['internal_id'], safe='') +
            '/comments?fields=id,text', {'text': marker + '\n' + text})
        return {'issue': issue['id'], 'status': 'applied'}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@contextlib.contextmanager
def project_lock(project):
    """Serialize host writes narrowly by tracker project."""
    directory = Path.home() / '.cache/Diakonos/product'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    path = directory / (hashlib.sha256(project.encode()).hexdigest()[:20] + '.lock')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise BrokerError('Project write lock must be a private regular file')
        with os.fdopen(fd, 'r+') as lock:
            fd = -1
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
    finally:
        if fd >= 0:
            os.close(fd)


def read_fixture(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data.get('issues'), dict) or not isinstance(data.get('journal', []), list):
        raise BrokerError('Fixture must contain an issues object and journal array')
    data.setdefault('journal', [])
    for key, issue in data['issues'].items():
        if not isinstance(issue, dict) or not isinstance(issue.get('version'), int) or not isinstance(issue.get('backlog'), list):
            raise BrokerError(f'Invalid issue fixture: {key}')
    return data


def write_fixture(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def plan(fixture, issue_id, operation, changes, expected_version=None, client=None):
    if operation == 'merge-writeback':
        raise BrokerError('merge-writeback is internal to the dispatch queue and not a CLI operation')
    if client:
        if operation not in ('create', 'update', 'consolidate'):
            raise BrokerError('Live broker supports native create, update, and consolidate operations')
        type_map = changes.get('_type_map', DEFAULT_TYPE_MAP) if isinstance(changes, dict) else DEFAULT_TYPE_MAP
        versions = validate_native(operation, issue_id, changes, client, type_map)
        version = versions.pop(issue_id, None) if issue_id else None
        if expected_version is not None and expected_version != version:
            raise BrokerError('Requested version is stale')
        body = {'issue': issue_id, 'expected_version': version,
                'operation': operation, 'changes': changes,
                'involved_versions': versions}
        return {**body, 'plan_id': digest(body), 'authorization': classify(operation, changes),
                'backend': 'youtrack'}
    data = read_fixture(fixture)
    if issue_id not in data['issues']:
        raise BrokerError(f'Unknown fixture issue: {issue_id}')
    issue = data['issues'][issue_id]
    if expected_version is None:
        expected_version = issue['version']
    if expected_version != issue['version']:
        raise BrokerError('Requested version is stale')
    validate_operation(operation, changes, issue['backlog'])
    body = {'issue': issue_id, 'expected_version': expected_version,
            'operation': operation, 'changes': changes}
    return {**body, 'plan_id': digest(body), 'authorization': classify(operation, changes), 'backend': 'fixture'}


def classify(operation, changes):
    # Routine changes add ordinary issues or preserve existing records through
    # links/comments. Creating epics and milestones changes higher-level scope.
    if operation == 'consolidate':
        return 'routine'
    if operation == 'update':
        return 'material'
    if operation == 'create' and isinstance(changes, dict) and changes.get('type') == 'issue':
        return 'routine'
    if operation == 'append' and isinstance(changes, dict) and set(changes) == {'item'}:
        return 'routine'
    return 'material'


def validate_native(operation, issue_id, changes, client, type_map=DEFAULT_TYPE_MAP):
    if not isinstance(changes, dict):
        raise BrokerError(f'{operation} changes must be a JSON object')
    versions = {}
    if operation == 'create':
        if issue_id not in (None, 'new'):
            raise BrokerError('Use `plan create` without an issue ID for native issue creation')
        if changes.get('type') not in ('epic', 'milestone', 'issue') or not isinstance(changes.get('summary'), str) or not changes['summary'].strip():
            raise BrokerError('create requires type epic|milestone|issue and non-empty summary')
        if set(changes) - {'type', 'summary', 'description', 'parent', '_type_map'}:
            raise BrokerError('create accepts only type, summary, description, and parent')
        if not isinstance(changes.get('description', ''), str):
            raise BrokerError('create description must be text')
        if 'parent' in changes and (not isinstance(changes['parent'], str) or not changes['parent']):
            raise BrokerError('create parent must be an issue ID')
        client.project_details(type_map, changes['type'], planning=True)
        if changes.get('parent'):
            parent = client.issue(changes['parent'])
            versions[parent['id']] = parent['version']
    elif operation == 'consolidate':
        if not issue_id:
            raise BrokerError('consolidate requires the canonical target issue ID')
        target = client.issue(issue_id)
        versions[target['id']] = target['version']
        sources = changes.get('sources')
        if (not isinstance(sources, list) or not sources or
                any(not isinstance(source, str) or not source for source in sources) or
                len(set(sources)) != len(sources) or issue_id in sources):
            raise BrokerError('consolidate requires distinct source issue IDs other than the target')
        if set(changes) != {'sources'}:
            raise BrokerError('consolidate accepts only sources')
        for source_id in sources:
            source = client.issue(source_id)
            versions[source['id']] = source['version']
    elif operation == 'update':
        if not issue_id:
            raise BrokerError('update requires an issue ID')
        if not set(changes) or set(changes) - {'summary', 'description'}:
            raise BrokerError('update accepts summary and/or description only')
        if 'summary' in changes and (not isinstance(changes['summary'], str) or not changes['summary'].strip()):
            raise BrokerError('update summary must be non-empty text')
        if 'description' in changes and not isinstance(changes['description'], str):
            raise BrokerError('update description must be text')
        target = client.issue(issue_id)
        versions[target['id']] = target['version']
    return versions


def validate_commit(value, field):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40,64}', value):
        raise BrokerError(f'{field} must be a full lowercase Git object ID')


def validate_operation(operation, changes, backlog):
    ids = {x.get('id') for x in backlog}
    if operation == 'append':
        item = changes.get('item') if isinstance(changes, dict) else None
        if not isinstance(item, dict) or not item.get('id') or not isinstance(item.get('title'), str) or not item['title'].strip():
            raise BrokerError('append requires an item with id and non-empty title')
        if item['id'] in ids:
            raise BrokerError(f'Backlog item already exists: {item["id"]}')
    elif operation == 'update':
        if not isinstance(changes, dict) or changes.get('id') not in ids or not isinstance(changes.get('fields'), dict) or not changes['fields']:
            raise BrokerError('update requires an existing id and non-empty fields')
        if set(changes['fields']) & {'id', 'history'}:
            raise BrokerError('Item id and history are immutable')
    elif operation == 'consolidate':
        if not isinstance(changes, dict) or changes.get('target') not in ids or not isinstance(changes.get('sources'), list) or not changes['sources']:
            raise BrokerError('consolidate requires an existing target and source ids')
        if changes['target'] in changes['sources'] or any(i not in ids for i in changes['sources']):
            raise BrokerError('Consolidation ids must exist and target cannot be a source')
    else:
        raise BrokerError(f'Unsupported operation: {operation}')


def apply(fixture, plan_doc, authorization=None, confirm_plan=None, client=None):
    # Older or forged plans cannot request internal queue writeback.
    if plan_doc.get('operation') == 'merge-writeback':
        raise BrokerError('merge-writeback is internal to the dispatch queue and not a CLI operation')
    if client:
        return apply_live(plan_doc, authorization, confirm_plan, client)
    if plan_doc.get('backend') != 'fixture':
        raise BrokerError('Fixture apply requires a plan created by the fixture backend')
    data = read_fixture(fixture)
    body = {k: plan_doc[k] for k in ('issue', 'expected_version', 'operation', 'changes')}
    plan_id = digest(body)
    if plan_doc.get('plan_id') != plan_id:
        raise BrokerError('Plan digest does not match its contents')
    if plan_id in {entry.get('plan_id') for entry in data['journal']}:
        return next(entry['result'] for entry in data['journal'] if entry.get('plan_id') == plan_id)
    if plan_doc.get('authorization') != classify(body['operation'], body['changes']):
        raise BrokerError('Plan authorization class does not match the operation')
    required = plan_doc['authorization']
    if authorization != required:
        raise BrokerError(f'Operation requires {required} authorization')
    if required == 'material' and confirm_plan != plan_id:
        raise BrokerError(f'Material authorization requires --confirm-plan {plan_id}')
    issue = data['issues'].get(body['issue'])
    if issue is None:
        raise BrokerError(f'Unknown fixture issue: {body["issue"]}')
    if issue['version'] != body['expected_version']:
        raise BrokerError(f'Stale plan: expected version {body["expected_version"]}, current version {issue["version"]}')
    validate_operation(body['operation'], body['changes'], issue['backlog'])
    mutate(issue, body['operation'], body['changes'])
    issue['version'] += 1
    result = {'issue': body['issue'], 'version': issue['version'], 'plan_id': plan_id, 'status': 'applied'}
    data['journal'].append({'plan_id': plan_id, 'authorization': required, 'result': result})
    write_fixture(fixture, data)
    return result


def render_backlog(description, backlog):
    prefix = description.split(MARKER, 1)[0].rstrip()
    block = MARKER + '\n' + json.dumps(backlog, indent=2, ensure_ascii=False) + '\n<!-- /diakonos-backlog -->'
    return (prefix + '\n\n' if prefix else '') + block


def apply_live(plan_doc, authorization, confirm_plan, client):
    with project_lock(client.project):
        return _apply_live_locked(plan_doc, authorization, confirm_plan, client)


def _apply_live_locked(plan_doc, authorization, confirm_plan, client):
    body = {k: plan_doc[k] for k in ('issue', 'expected_version', 'operation', 'changes')}
    if 'involved_versions' in plan_doc:
        body['involved_versions'] = plan_doc['involved_versions']
    plan_id = digest(body)
    if plan_doc.get('plan_id') != plan_id:
        raise BrokerError('Plan digest does not match its contents')
    if plan_doc.get('backend') != 'youtrack':
        raise BrokerError('Live apply requires a plan created by the YouTrack backend')
    if plan_doc.get('authorization') != classify(body['operation'], body['changes']):
        raise BrokerError('Plan authorization class does not match the operation')
    required = plan_doc['authorization']
    if authorization != required:
        raise BrokerError(f'Operation requires {required} authorization')
    if required == 'material' and confirm_plan != plan_id:
        raise BrokerError(f'Material authorization requires --confirm-plan {plan_id}')
    operation = body['operation']
    changes = dict(body['changes'])
    type_map = changes.pop('_type_map', DEFAULT_TYPE_MAP)
    if operation == 'update':
        issue = client.issue(body['issue'])
        marker = OP_MARKER + plan_id
        if marker in issue['description']:
            return {'issue': body['issue'], 'plan_id': plan_id, 'status': 'already-applied'}
        verify_versions(client, body)
        base = changes.get('description', issue['description'])
        new_description = preserve_coordinator_markers(base, issue['description'], marker)
        fields = {'description': new_description}
        if 'summary' in changes:
            fields['summary'] = changes['summary']
        client.update_issue(issue, fields)
        return {'issue': body['issue'], 'plan_id': plan_id, 'status': 'applied'}
    if operation == 'create':
        marker = OP_MARKER + plan_id
        exists = any(marker in (i.get('description') or '') for i in client.list_issues())
        if not exists:
            verify_versions(client, body)
        parent_version = body.get('involved_versions', {}).get(changes.get('parent'))
        created = client.create_issue(changes, plan_id, type_map, parent_version)
        return {'issue': created['id'], 'plan_id': plan_id,
                'status': 'already-applied' if exists else 'applied'}
    if operation == 'consolidate':
        target_id = body['issue']
        marker = OP_MARKER + plan_id
        target = client.issue(target_id)
        already_started = any(marker in (c.get('text') or '') for c in client.comments(target))
        if not already_started:
            verify_versions(client, body)
            source_ids = changes['sources']
            client.add_comment_once(target_id, marker,
                'Consolidated records retained as native issues and linked by YouTrack duplicate relations: ' + ', '.join(source_ids))
        for source_id in changes['sources']:
            client.link(source_id, target_id, 'Duplicate', 'OUTWARD')
        return {'issue': target_id, 'sources': changes['sources'], 'plan_id': plan_id,
                'status': 'already-applied' if already_started else 'applied'}
    raise BrokerError(f'Unsupported live operation: {operation}')


def verify_versions(client, body):
    versions = dict(body.get('involved_versions', {}))
    if body.get('issue') and body.get('expected_version') is not None:
        versions[body['issue']] = body['expected_version']
    for issue_id, expected in versions.items():
        current = client.issue(issue_id)
        if current['version'] != expected:
            raise BrokerError(f'Stale plan for {issue_id}: expected version {expected}, current version {current["version"]}')


def preserve_coordinator_markers(new_description, old_description, operation_marker):
    def is_metadata(line):
        return line.startswith('Diakonos kind:') or OP_MARKER in line
    content = [line for line in new_description.splitlines() if not is_metadata(line)]
    metadata = []
    for line in old_description.splitlines():
        if is_metadata(line) and line not in metadata:
            metadata.append(line)
    if operation_marker not in metadata:
        metadata.append(operation_marker)
    while content and not content[-1].strip():
        content.pop()
    return '\n'.join(content + ([''] if content and metadata else []) + metadata)


def turn_text(writer, turn):
    """The one issue comment that says who writes now and where the work stands."""
    reviewer = 'codex' if writer == 'claude' else 'claude'
    lines = [f'{WRITER_FIELD}: {AGENTS[writer]}. {REVIEWER_FIELD}: {AGENTS[reviewer]}.']
    if turn:
        lines.append(f'Turn {turn["turn"]} by {AGENTS[turn["role"]]} at commit {turn["sha"][:12]}: '
                     + ' '.join(str(turn['note']).split()))
    return '\n'.join(lines)


def publish_turn(client, issue_id, scope, writer, turn):
    """Mirror the issue writer, reviewer and latest turn note into YouTrack; never into the description."""
    if writer not in AGENTS or (turn is not None and (turn.get('role') not in AGENTS or
                                                      not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', turn.get('sha', '')))):
        raise BrokerError('Malformed issue turn')
    with project_lock(client.project):
        issue = client.issue(issue_id)
        reviewer = 'codex' if writer == 'claude' else 'claude'
        wanted = {WRITER_FIELD: AGENTS[writer], REVIEWER_FIELD: AGENTS[reviewer]}
        marker = TURN_MARKER + str(scope)
        text = marker + '\n' + turn_text(writer, turn)
        fields = client.set_enum_fields(issue, wanted)
        comment = client.upsert_comment(issue, marker, turn_text(writer, turn))
        # Success is recorded only for what YouTrack shows afterwards.
        after = client.issue(issue_id)
        shown = {field.get('name'): (field.get('value') or {}).get('name') if isinstance(field.get('value'), dict)
                 else None for field in after.get('customFields', [])}
        owned = [item.get('text') for item in client.comments(after) if marker in (item.get('text') or '').splitlines()]
        if any(shown.get(name) != value for name, value in wanted.items()) or owned != [text]:
            raise BrokerError('YouTrack did not confirm the issue writer, reviewer and turn comment')
        return {'issue': issue['id'], 'fields': 'updated' if fields else 'unchanged', 'comment': comment}


def initial_writer(issue):
    """Who writes first, from the issue's writer field: None when the project has no such field."""
    for field in issue.get('customFields', []):
        if field.get('name') == WRITER_FIELD:
            value = field.get('value')
            name = value.get('name') if isinstance(value, dict) else None
            writer = {label: role for role, label in AGENTS.items()}.get(name)
            if writer is None:
                raise BrokerError(f'Choose who writes this issue in the {WRITER_FIELD} field first')
            return writer
    return None


def writeback(client, issue_id, reviewed_sha, merge_sha):
    """Idempotently record a trusted scheduler's merge as a native issue comment."""
    with project_lock(client.project):
        return _writeback_locked(client, issue_id, reviewed_sha, merge_sha)


def _writeback_locked(client, issue_id, reviewed_sha, merge_sha):
    validate_commit(reviewed_sha, 'reviewed_sha')
    validate_commit(merge_sha, 'merge_sha')
    issue = client.issue(issue_id)
    parent = issue['parent']
    parent_id = parent.get('idReadable') if parent else None
    if parent_id:
        client.issue(parent_id)  # Same project boundary before any comment.
    marker = writeback_marker(issue_id, reviewed_sha, merge_sha)
    result = client.add_comment_once(issue_id, marker,
        f'Merged reviewed commit {reviewed_sha} as {merge_sha}.')
    if parent_id:
        client.add_comment_once(parent_id, marker,
            f'{issue_id} merged reviewed commit {reviewed_sha} as {merge_sha}.')
    return {**result, 'reviewed_sha': reviewed_sha, 'merge_sha': merge_sha}


def writeback_marker(issue_id, reviewed_sha, merge_sha):
    operation_id = digest({'kind': 'merge-writeback', 'issue': issue_id,
                           'reviewed_sha': reviewed_sha, 'merge_sha': merge_sha})
    return OP_MARKER + operation_id


def can_close_automatically(issue):
    lines = (issue.get('description') or '').splitlines()
    kinds = [line for line in lines if line.startswith('Diakonos kind:')]
    return kinds == ['Diakonos kind: issue'] and any(
        re.fullmatch(r'diakonos-operation:[0-9a-f]{64}', line) for line in lines)


def close_verified_issue(client, issue_id, reviewed_sha, merge_sha, *, verify_only=False):
    """Close only a broker-created native issue with its exact merge writeback recorded."""
    validate_commit(reviewed_sha, 'reviewed_sha')
    validate_commit(merge_sha, 'merge_sha')
    with project_lock(client.project):
        issue = client.issue(issue_id)
        if not can_close_automatically(issue):
            raise BrokerError('Automatic closure is limited to broker-created native issues')
        marker = writeback_marker(issue_id, reviewed_sha, merge_sha)
        if not any(marker in (comment.get('text') or '').splitlines() for comment in client.comments(issue)):
            raise BrokerError('Verified merge writeback is not recorded on the issue')
        if verify_only:
            return {'issue': issue['id'], 'status': 'already-applied' if issue.get('resolved') else 'unresolved'}
        return client.set_resolved(issue)


def mutate(issue, operation, changes):
    backlog = issue['backlog']
    if operation == 'append':
        item = dict(changes['item'])
        item.setdefault('history', [])
        backlog.append(item)
    elif operation == 'update':
        item = next(x for x in backlog if x['id'] == changes['id'])
        previous = {k: item.get(k) for k in changes['fields']}
        item.setdefault('history', []).append({'action': 'update', 'previous': previous, 'fields': changes['fields']})
        item.update(changes['fields'])
    elif operation == 'consolidate':
        target = next(x for x in backlog if x['id'] == changes['target'])
        sources = [next(x for x in backlog if x['id'] == i) for i in changes['sources']]
        target.setdefault('history', []).append({'action': 'consolidate', 'sources': changes['sources']})
        for source in sources:
            target.setdefault('history', []).append({'action': 'history-import', 'source': source['id'], 'entries': source.get('history', [])})
            target['history'].append({'action': 'consolidated-item', 'source': source['id'], 'title': source.get('title'), 'description': source.get('description')})
        issue['backlog'] = [x for x in backlog if x['id'] not in changes['sources']]


def status(fixture, client=None, issue_id=None):
    if client:
        if issue_id:
            issue = client.issue(issue_id)
            return {'issues': {issue_id: status_record(issue)}, 'journal': []}
        return {'issues': {item['idReadable']: status_record(item) for item in client.list_issues()}, 'journal': []}
    data = read_fixture(fixture)
    return {'issues': {key: {'version': value['version'], 'backlog': value['backlog']} for key, value in data['issues'].items()},
            'journal': data['journal']}


def status_record(issue):
    custom = {field.get('name'): field.get('value') for field in issue.get('customFields', [])}
    return {'version': issue.get('updated'), 'summary': issue.get('summary'),
            'kind': next((line.split(':', 1)[1].strip() for line in (issue.get('description') or '').splitlines()
                          if line.startswith('Diakonos kind:')), None),
            'type': custom.get('Type', {}).get('name') if isinstance(custom.get('Type'), dict) else None,
            'priority': custom.get('Priority', {}).get('name') if isinstance(custom.get('Priority'), dict) else None,
            'lifecycle': custom.get('State', {}).get('name') if isinstance(custom.get('State'), dict) else None,
            'parent': parent_issue(issue.get('parent'))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    backend = parser.add_mutually_exclusive_group(required=True)
    backend.add_argument('--fixture', type=Path, help='Local JSON fixture/state; no network is used')
    backend.add_argument('--credential', type=Path, help='Private token file for the existing loopback YouTrack instance')
    parser.add_argument('--project', required=True, help='YouTrack project short name (also required in fixture mode)')
    parser.add_argument('--type-map', type=Path, help='JSON map: {"field":"Type","values":{"epic":"Epic","milestone":"Task","issue":"Task"}}')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('parts', nargs='+', help='create CHANGES.json, or ISSUE OPERATION CHANGES.json')
    p.add_argument('--version', type=int)
    a = sub.add_parser('apply')
    a.add_argument('plan', type=Path)
    a.add_argument('--authorize', choices=('routine', 'material'), required=True)
    a.add_argument('--confirm-plan', help='Must equal the plan_id for material changes')
    s = sub.add_parser('status')
    s.add_argument('issue', nargs='?')
    args = parser.parse_args(argv)
    try:
        client = YouTrack(args.project, args.credential) if args.credential else None
        if args.command == 'plan':
            if len(args.parts) == 2 and args.parts[0] == 'create':
                issue_id, operation, changes_path = None, 'create', Path(args.parts[1])
            elif len(args.parts) == 3:
                issue_id, operation, changes_path = args.parts[0], args.parts[1], Path(args.parts[2])
            else:
                parser.error('plan syntax: plan create CHANGES.json | plan ISSUE OPERATION CHANGES.json')
            changes = json.loads(changes_path.read_text())
            if args.type_map:
                changes['_type_map'] = json.loads(args.type_map.read_text())
            result = plan(args.fixture, issue_id, operation, changes, args.version, client)
        elif args.command == 'apply':
            result = apply(args.fixture, json.loads(args.plan.read_text()), args.authorize, args.confirm_plan, client)
        else:
            result = status(args.fixture, client, args.issue)
    except (BrokerError, OSError, json.JSONDecodeError) as exc:
        parser.exit(2, f'error: {exc}\n')
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
