"""Shop and consist commands, correlated to a save session and durable intent."""
from __future__ import annotations
import hashlib
import json
import re
import time
from pathlib import Path

from tpf2_mcp.common import dispatch_log
from tpf2_mcp.common.paths import runtime_path
from tpf2_mcp.common.protocol import request
from tpf2_mcp.mcp.vehicle_management_mcp import VEHICLE_TOOLS, VEHICLE_WRITES
from tpf2_mcp.transport.bridge import BridgeError, _atomic_json_write, _mailbox_lock
from tpf2_mcp.transport.loader_telemetry import read_train_identities
from tpf2_mcp.transport.lua_commands import LoaderLuaCommandClient
from tpf2_mcp.transport.loader_command_ipc import CAPACITY


def _validate(value, schema, path='arguments'):
    """Validate the deliberately small JSON Schema vocabulary used by these tools."""
    kind = schema.get('type')
    good = {'object': isinstance(value, dict), 'array': isinstance(value, list),
            'string': isinstance(value, str), 'integer': type(value) is int,
            'boolean': type(value) is bool}
    if kind and not good[kind]: raise ValueError(f'{path}: expected {kind}')
    if 'enum' in schema and value not in schema['enum']: raise ValueError(f'{path}: invalid choice')
    if kind == 'object':
        properties = schema.get('properties', {})
        if schema.get('additionalProperties') is False and set(value)-properties.keys():
            raise ValueError(f'{path}: unexpected fields')
        if any(k not in value for k in schema.get('required', [])): raise ValueError(f'{path}: missing required field')
        if 'oneOf' in schema and sum(all(k in value for k in s.get('required', [])) for s in schema['oneOf']) != 1:
            raise ValueError(f'{path}: choose exactly one of resource_key/existing_group_index')
        for k,v in value.items(): _validate(v, properties[k], path+'.'+k)
    elif kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', 10**9): raise ValueError(f'{path}: invalid size')
        for v in value: _validate(v, schema['items'], path+'[]')
    elif kind == 'string':
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', 10**9): raise ValueError(f'{path}: invalid length')
        if 'pattern' in schema and re.fullmatch(schema['pattern'], value) is None: raise ValueError(f'{path}: invalid format')
    elif kind == 'integer':
        if not schema.get('minimum', -10**20) <= value <= schema.get('maximum', 10**20): raise ValueError(f'{path}: out of range')


class VehicleManagementService:
    def __init__(self, *, lua=None, identities=read_train_identities, journal=None, clock=time.time):
        self.lua = lua or LoaderLuaCommandClient.for_simulation()
        self.identities = identities
        self.journal = Path(journal or runtime_path('var/vehicle-management-commands')).resolve()
        self.clock = clock

    @staticmethod
    def _hash(value): return hashlib.sha256(value.encode('utf-8')).hexdigest()

    def _path(self, session, cid):
        return self.journal/self._hash(session)/(self._hash(cid)+'.json')

    def _read(self, session, section, **params):
        result = self.lua.call('get_vehicle_management', {'section': section, **params}, expected_session=session)
        if not isinstance(result, dict) or result.get('session_id') != session:
            raise BridgeError('VEHICLE_REPLY_SESSION_CHANGED')
        if not 0 <= self.clock()-result.get('observed_at', 0) <= 5:
            raise BridgeError('VEHICLE_REPLY_STALE')
        return result

    def _target(self, args, session):
        label = args['display_name']
        vehicle_id = args.get('vehicle_id')
        if vehicle_id is None:
            matches = [t for t in self.identities() if t.display_name == label]
            if len(matches) != 1: raise BridgeError('TRAIN_NOT_FOUND_OR_AMBIGUOUS')
            vehicle_id = int(matches[0].entity_id)
        value = self._read(session, 'consist', vehicle_id=vehicle_id)
        if value.get('display_name') != label: raise BridgeError('TRAIN_IDENTITY_CHANGED')
        return value

    def call(self, name, args):
        schema = next(t['inputSchema'] for t in VEHICLE_TOOLS if t['name']==name)
        _validate(args, schema)
        write = name in VEHICLE_WRITES
        if write:
            if not args['reason'].strip(): raise ValueError('EMPTY_REASON')
            if name in ('buy_train', 'replace_train') and any('existing_group_index' in u for u in args['units']):
                raise ValueError('NEW_TRAIN_REQUIRES_SHOP_RESOURCE_KEYS')
            if name in ('edit_train_consist', 'buy_train', 'replace_train'):
                indices = [u['existing_group_index'] for u in args['units'] if 'existing_group_index' in u]
                if len(set(indices)) != len(indices): raise ValueError('DUPLICATE_EXISTING_GROUP')
            if not args.get('dry_run', True) and args.get('confirmation') != name.upper()+':'+args['command_id']:
                raise ValueError('CONFIRMATION_REQUIRED: '+name.upper()+':'+args['command_id'])
        heartbeat = self.lua.heartbeat()
        session = heartbeat['session_id']
        if not write:
            if name == 'get_rail_vehicle_catalog': return self._read(session, 'catalog', **args)
            if name == 'get_rail_depots': return self._read(session, 'depots')
            if name == 'get_train_consist': return self._target(args, session)
            path = self._path(session, args['command_id'])
            if not path.is_file(): raise BridgeError('COMMAND_NOT_ISSUED_IN_CURRENT_SESSION')
            record = json.loads(path.read_text(encoding='utf-8'))
            if not record.get('sent'): return record['result']
            # An absent Lua record after runtime reset is not permission to resend.
            result = self._read(session, 'operation', operation_id=record['operation_id'])
            return {**result, 'command_id': args['command_id']}
        cid = args['command_id']
        path = self._path(session, cid)
        intent = {k:v for k,v in args.items() if k not in ('dry_run', 'confirmation')}
        fingerprint = self._hash(json.dumps([name,session,intent], sort_keys=True, ensure_ascii=False, allow_nan=False))
        if args.get('dry_run', True): return self._prepare(name, args, heartbeat)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        with _mailbox_lock(path.parent, 30, .05):
            if path.exists():
                record = json.loads(path.read_text(encoding='utf-8'))
                if record['fingerprint'] != fingerprint: raise BridgeError('COMMAND_ID_CONFLICT')
                return {**record['result'], 'replayed': True, 'verification_is_historical': True}
            preview, payload = self._prepare(name, args, heartbeat)
            if not preview['write_enabled']: raise BridgeError('WRITE_DISABLED: enable the operation in Mod allowlist')
            operation_id = 'vehicle-'+self._hash(session+'\0'+cid)
            payload.update(operation_id=operation_id, reason=args['reason'])
            wire = request('execute_operation', {**payload, '_expected_session_id': session})
            if len(json.dumps(wire, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')) > CAPACITY:
                raise ValueError('LOADER_COMMAND_PAYLOAD_TOO_LARGE: reduce the number of units')
            result = {'status': 'OUTCOME_UNKNOWN', 'command_id': cid, 'operation_id': operation_id, 'session_id': session,
                      'note': 'Intent persisted before submission; do not retry with a different command_id.'}
            record = {'fingerprint': fingerprint, 'operation_id': operation_id, 'result': result, 'sent': True}
            _atomic_json_write(path, record)
            dispatch_log.submitted(command_id=cid, target=payload['target'], parameters=payload['parameters'], reason=args['reason'])
            try:
                receipt = self.lua.call('execute_operation', payload, expected_session=session)
                result = {**receipt, 'command_id': cid, 'session_id': session}
            except (OSError, RuntimeError) as exc:
                result['error'] = str(exc)
            record['result'] = result
            _atomic_json_write(path, record)
            return result

    def _prepare(self, name, args, heartbeat):
        session = heartbeat['session_id']
        op = VEHICLE_WRITES[name]
        target = {} if name=='buy_train' else self._target(args, session)
        params = {k:v for k,v in args.items() if k not in ('command_id', 'reason', 'confirmation', 'dry_run', 'display_name', 'vehicle_id', 'expected_consist_signature')}
        if target:
            if not target.get('owned'): raise BridgeError('TRAIN_NOT_OWNED_BY_CURRENT_PLAYER')
            if 'expected_consist_signature' in args and args['expected_consist_signature'] != target['signature']:
                raise BridgeError('CONSIST_PRECONDITION_CHANGED: read get_train_consist again')
            params.update(expected_signature=target['signature'], expected_display_name=target['display_name'], expected_line_id=target.get('line_id'))
        if name=='send_train_to_depot': params.setdefault('sell_on_arrival', False)
        plan = self._read(session, 'preview', operation_type=op, vehicle_id=target.get('vehicle_id'), parameters=params)
        ready = heartbeat.get('allow_write_operations') is True and op in heartbeat.get('allowed_operations', [])
        preview = {'status': 'PREVIEW', 'session_id': session, 'command_id': args['command_id'], 'reason': args['reason'],
                   'write_enabled': ready, 'plan': plan, 'confirmation_required': name.upper()+':'+args['command_id']}
        return preview, {'operation_type': op, 'target': {k:target[k] for k in ('vehicle_id', 'display_name') if k in target}, 'parameters': params}
