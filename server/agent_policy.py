"""
Operator-owned agent action catalog: parser, validator, tier/tenant merge.

The catalog (`server/agent_policy.json`, overridable via `LEAF_AGENT_POLICY_FILE`,
read at request time) IS the guardrail for the conversational agent: nothing
outside it can pass the gate (server/agent_gate.py), and only at the policy tier
the operator set (auto / confirm-once / always-confirm).

Validation is STRICT — the opposite of entitlements.py's silent-fallback,
because a typo here could weaken a security policy rather than a plan:

  * unknown action / override / top-level fields -> PolicyError (typo of a
    security field must never load);
  * security booleans (`enabled`, `tenant_tightenable`) refuse truthiness
    coercion — `bool("false")` is True, so quoted scalars raise instead of
    silently granting authority;
  * a MISSING file falls back to the hardcoded defaults below (fail-safe:
    the policy never silently disappears), but a PRESENT-and-invalid file
    raises loudly — the gate fails CLOSED on a PolicyError.

Two override layers, applied in order by `effective_action()`:

  * `tier_overrides` (in the global file, operator-owned) may retune a tier's
    policy in either direction — EXCEPT for actions with `tenant_tightenable:
    false` (e.g. register_tool), which are not skippable at ANY tier;
  * per-tenant overlays (`agent_tenants.json` beside the policy file) can only
    TIGHTEN: policy may only move up the auto -> confirm-once -> always-confirm
    ordering, `enabled` can only go false. Loosening raises PolicyError.
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from entitlements import CAPABILITIES, MISSING, SecurityFlagError, security_flag

SERVER_DIR = Path(__file__).resolve().parent

_DEFAULT_FILE = SERVER_DIR / "agent_policy.json"

# Confirmation-strictness ordering: an overlay may only move a policy UP.
POLICY_ORDER: Dict[str, int] = {"auto": 0, "confirm-once": 1, "always-confirm": 2}

_VALID_POLICIES = frozenset(POLICY_ORDER)
_VALID_CATEGORIES = frozenset({"low", "medium", "high"})
_VALID_DISPATCH_KINDS = frozenset({"app_api", "harness", "none"})
_VALID_RUNGS = frozenset(range(0, 8))

_ACTION_REQUIRED_FIELDS = frozenset({
    "description", "rung", "required_capability", "policy", "dispatch",
    "rate_limit_category",
})
_ACTION_KNOWN_FIELDS = _ACTION_REQUIRED_FIELDS | frozenset({
    "args_schema", "timeout_s", "audit_extra", "enabled", "tenant_tightenable",
    "cost_class", "approval_ttl_s", "studio_direct",
})
_TOP_LEVEL_KNOWN = frozenset({"version", "actions", "rate_limits", "approval_ttl_s",
                              "tier_overrides"})
_OVERRIDE_KNOWN_FIELDS = frozenset({"policy", "enabled"})


class PolicyError(ValueError):
    """Raised when the agent policy file is malformed or violates schema."""


def _using_postgres() -> bool:
    mode = os.environ.get("LEAF_AGENT_STORE", "legacy").strip().lower()
    if mode not in {"legacy", "postgres"}:
        raise RuntimeError("LEAF_AGENT_STORE must be 'legacy' or 'postgres'")
    return mode == "postgres"


def _pg_store():
    import agent_pg_store
    return agent_pg_store


def security_bool(value: Any, *, field: str, default: bool = False) -> bool:
    """`entitlements.security_flag` in this module's error currency.

    ONE implementation of "parse a security flag" lives in entitlements (the
    lower module); this wrapper only re-raises as PolicyError, which every
    caller here — and the gate's fail-closed handler — already keys on.
    `MISSING` (absent field) takes the default; an explicit null raises, so
    `{"agent_disabled": null}` can never read as a tenant that is NOT killed.
    """
    try:
        return security_flag(value, field=field, default=default)
    except SecurityFlagError as exc:
        raise PolicyError(str(exc)) from exc


def security_int(value: Any, *, field: str) -> int:
    """Parse an integer that gates authority, refusing bool and string coercion.

    In Python `bool` SUBCLASSES `int`: isinstance(True, int) is True, True == 1,
    and int(True) is 1. So `"low_per_hour": true` silently loaded as a budget of
    ONE, and `"version": true` passed a `!= 1` check. int("5") would likewise
    accept a quoted number. Both are the operator writing something that is not
    an integer, and a budget or version is not a place to guess. (`rung` already
    excluded bool explicitly — this generalises that idiom to every such field.)
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(
            f"{field}: must be an integer; got {value!r}"
            + (" (booleans are not integers here)" if isinstance(value, bool) else "")
        )
    return value


@dataclasses.dataclass(frozen=True)
class AgentAction:
    name: str
    description: str
    rung: int
    required_capability: str
    policy: str
    dispatch: Dict[str, Any]
    args_schema: Optional[Dict[str, Any]] = None
    rate_limit_category: str = "high"
    timeout_s: int = 600
    audit_extra: Tuple[str, ...] = ()
    enabled: bool = True
    tenant_tightenable: bool = True
    cost_class: Optional[str] = None
    approval_ttl_s: Optional[int] = None
    studio_direct: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class AgentPolicy:
    version: int
    actions: Dict[str, AgentAction]
    rate_limits: Dict[str, int]          # category -> per-hour budget
    approval_ttl_s: int
    tier_overrides: Dict[str, Dict[str, Dict[str, Any]]]  # tier -> action -> fields


# --------------------------------------------------------------------------- #
# hardcoded fail-safe defaults — MUST mirror server/agent_policy.json verbatim
# (validated by test_agent_policy.py) so a deleted file never weakens the gate.
# --------------------------------------------------------------------------- #
_RUN_TOOL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {"tool": {"type": "string"}, "params": {"type": "object"},
                   "dwg": {"type": "string"},
                   "catalog_digest": {"type": "string"},
                   "drawing_version": {"type": "integer"},
                   "expected_drawing_head": {"type": "integer"},
                   "catalog_commit": {"type": "string"},
                   "effective_catalog_digest": {"type": "string"},
                   "tool_manifest_sha256": {"type": "string"},
                   "confirmation_id": {"type": "string"},
                   # CAD X1: the harness's project pins on a project-bound turn.
                   "project_execution_context": {
                       "type": "object",
                       "properties": {
                           "schema": {"type": "string",
                                      "const": "leaf.project-execution-context.v1"},
                           "organization_id": {"type": "string"},
                           "project_id": {"type": "string"},
                           "drawing_id": {"type": "string"},
                           "input_version_id": {"type": "string"},
                           "intake_sha256": {"type": "string",
                                             "pattern": "^[0-9a-f]{64}$"}},
                       "required": ["schema", "organization_id", "project_id",
                                    "drawing_id", "input_version_id", "intake_sha256"],
                       "additionalProperties": False},
                   "input_version_id": {"type": "string"},
                   "intake_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"}},
    "required": ["tool"],
    "additionalProperties": False,
}

_SOLVE_TOOL_SCHEMA: Dict[str, Any] = {
    **_RUN_TOOL_SCHEMA,
    "properties": {**_RUN_TOOL_SCHEMA["properties"],
        "tool": {"type": "string", "const": "solar-solve-proposal"},
        "solve_context": {"type": "object", "properties": {
            "frame_ref": {"type": "string", "minLength": 1},
            "expected_rev": {"type": "integer", "minimum": 0},
            "phase": {"type": "string", "enum": ["initial", "background"]}},
            "required": ["frame_ref", "expected_rev", "phase"], "additionalProperties": False}},
    "required": ["tool", "params", "dwg", "catalog_digest", "catalog_commit",
                 "effective_catalog_digest", "tool_manifest_sha256", "solve_context"],
}

_HARDCODED_DEFAULTS: Dict[str, Any] = {
    "version": 1,
    "approval_ttl_s": 300,
    "rate_limits": {"low_per_hour": 120, "medium_per_hour": 60, "high_per_hour": 10},
    "actions": {
        "import_project_original": {
            'description': 'Import a project JSON original into an Ops dataset using verified material lineage.',
            'rung': 3,
            'required_capability': 'converse',
            'policy': 'always-confirm',
            'enabled': True,
            'tenant_tightenable': True,
            'dispatch': {'kind': 'app_api', 'routes': ['POST /internal/integrations/original-import']},
            'rate_limit_category': 'medium',
            'timeout_s': 10,
            'audit_extra': ['material_id', 'sha256', 'dataset_id', 'dataset_version', 'field_count', 'record_pointer'],
            'args_schema': {
                'type': 'object',
                'properties': {
                    'material_id': {'type': 'string', 'format': 'uuid'},
                    'sha256': {'type': 'string', 'pattern': '^[a-f0-9]{64}(?![\\s\\S])'},
                    'dataset_id': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                    'dataset_version': {'type': 'integer', 'minimum': 1, 'maximum': 9007199254740991},
                    'field_count': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                    'record_pointer': {'type': 'string', 'maxLength': 1024},
                    'confirmation_id': {'type': 'string', 'pattern': '^[a-f0-9]{16}(?![\\s\\S])'},
                },
                'required': ['material_id', 'sha256', 'dataset_id', 'dataset_version', 'field_count', 'record_pointer'],
                'additionalProperties': False,
            },
        },
        "save_integration_element": {'description': 'Create or replace a native table, line chart or inert action form in the current '
                        'project using revision checks.',
         'rung': 3,
         'required_capability': 'converse',
         'policy': 'auto',
         'enabled': True,
         'tenant_tightenable': True,
         'dispatch': {'kind': 'app_api', 'routes': ['POST /internal/integrations/elements']},
         'rate_limit_category': 'medium',
         'timeout_s': 10,
         'audit_extra': ['expectedRevision'],
         'args_schema': {'$defs': {'DatasetElementV1': {'anyOf': [{'type': 'object',
                                                                   'properties': {'schema_version': {'type': 'number',
                                                                                                     'const': 1},
                                                                                  'id': {'type': 'string',
                                                                                         'minLength': 1,
                                                                                         'maxLength': 128,
                                                                                         'pattern': '^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])'},
                                                                                  'title': {'type': 'string',
                                                                                            'minLength': 1,
                                                                                            'maxLength': 120},
                                                                                  'dataset_ref': {'$ref': '#/$defs/IntegrationRefV1'},
                                                                                  'query': {'$ref': '#/$defs/DatasetQueryV1'},
                                                                                  'kind': {'type': 'string',
                                                                                           'const': 'dataset.table'},
                                                                                  'props': {'type': 'object',
                                                                                            'properties': {'columns': {'minItems': 1,
                                                                                                                       'maxItems': 100,
                                                                                                                       'type': 'array',
                                                                                                                       'items': {'type': 'string',
                                                                                                                                 'minLength': 1,
                                                                                                                                 'maxLength': 128,
                                                                                                                                 'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'}},
                                                                                                           'row_grouping': {'type': 'object',
                                                                                                            'properties': {'kind': {'type': 'string', 'const': 'provider_pairs'},
                                                                                                                           'pair_key_field': {'type': 'string',
                                                                                                                                              'minLength': 1,
                                                                                                                                              'maxLength': 128,
                                                                                                                                              'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                                           'provider_field': {'type': 'string',
                                                                                                                                              'minLength': 1,
                                                                                                                                              'maxLength': 128,
                                                                                                                                              'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                                           'providers': {'type': 'array',
                                                                                                                                         'prefixItems': [{'type': 'string',
                                                                                                                                                          'minLength': 1,
                                                                                                                                                          'maxLength': 120},
                                                                                                                                                         {'type': 'string',
                                                                                                                                                          'minLength': 1,
                                                                                                                                                          'maxLength': 120}]}},
                                                                                                            'required': ['kind', 'pair_key_field', 'provider_field', 'providers'],
                                                                                                            'additionalProperties': False},
                                                                                                           'row_limit': {'type': 'integer',
                                                                                                                         'minimum': 1,
                                                                                                                         'maximum': 1000}},
                                                                                            'required': ['columns',
                                                                                                         'row_limit'],
                                                                                            'additionalProperties': False}},
                                                                   'required': ['schema_version',
                                                                                'id',
                                                                                'title',
                                                                                'dataset_ref',
                                                                                'query',
                                                                                'kind',
                                                                                'props'],
                                                                   'additionalProperties': False},
                                                                  {'type': 'object',
                                                                   'properties': {'schema_version': {'type': 'number',
                                                                                                     'const': 1},
                                                                                  'id': {'type': 'string',
                                                                                         'minLength': 1,
                                                                                         'maxLength': 128,
                                                                                         'pattern': '^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])'},
                                                                                  'title': {'type': 'string',
                                                                                            'minLength': 1,
                                                                                            'maxLength': 120},
                                                                                  'dataset_ref': {'$ref': '#/$defs/IntegrationRefV1'},
                                                                                  'query': {'$ref': '#/$defs/DatasetQueryV1'},
                                                                                  'kind': {'type': 'string',
                                                                                           'const': 'dataset.line'},
                                                                                  'props': {'type': 'object',
                                                                                            'properties': {'x_field': {'type': 'string',
                                                                                                                       'minLength': 1,
                                                                                                                       'maxLength': 128,
                                                                                                                       'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                           'y_field': {'type': 'string',
                                                                                                                       'minLength': 1,
                                                                                                                       'maxLength': 128,
                                                                                                                       'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'}},
                                                                                            'required': ['x_field',
                                                                                                         'y_field'],
                                                                                            'additionalProperties': False}},
                                                                   'required': ['schema_version',
                                                                                'id',
                                                                                'title',
                                                                                'dataset_ref',
                                                                                'query',
                                                                                'kind',
                                                                                'props'],
                                                                   'additionalProperties': False}]},
                                   'DatasetQueryV1': {'type': 'object',
                                                      'properties': {'fields': {'minItems': 1,
                                                                                'maxItems': 100,
                                                                                'type': 'array',
                                                                                'items': {'type': 'string',
                                                                                          'minLength': 1,
                                                                                          'maxLength': 128,
                                                                                          'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'}},
                                                                     'limit': {'type': 'integer',
                                                                               'minimum': 1,
                                                                               'maximum': 1000},
                                                                     'cursor': {'type': 'string',
                                                                                'maxLength': 2048},
                                                                     'filters': {'maxItems': 20,
                                                                                 'type': 'array',
                                                                                 'items': {'anyOf': [{'type': 'object',
                                                                                                      'properties': {'field': {'type': 'string',
                                                                                                                               'minLength': 1,
                                                                                                                               'maxLength': 128,
                                                                                                                               'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                                     'op': {'type': 'string',
                                                                                                                            'enum': ['eq',
                                                                                                                                     'neq',
                                                                                                                                     'gt',
                                                                                                                                     'gte',
                                                                                                                                     'lt',
                                                                                                                                     'lte']},
                                                                                                                     'value': {'anyOf': [{'type': 'string'},
                                                                                                                                         {'type': 'number'},
                                                                                                                                         {'type': 'boolean'},
                                                                                                                                         {'type': 'null'}]}},
                                                                                                      'required': ['field',
                                                                                                                   'op',
                                                                                                                   'value'],
                                                                                                      'additionalProperties': False},
                                                                                                     {'type': 'object',
                                                                                                      'properties': {'field': {'type': 'string',
                                                                                                                               'minLength': 1,
                                                                                                                               'maxLength': 128,
                                                                                                                               'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                                     'op': {'type': 'string',
                                                                                                                            'const': 'is_null'}},
                                                                                                      'required': ['field',
                                                                                                                   'op'],
                                                                                                      'additionalProperties': False}]}},
                                                                     'sort': {'maxItems': 4,
                                                                              'type': 'array',
                                                                              'items': {'type': 'object',
                                                                                        'properties': {'field': {'type': 'string',
                                                                                                                 'minLength': 1,
                                                                                                                 'maxLength': 128,
                                                                                                                 'pattern': '^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                                       'direction': {'type': 'string',
                                                                                                                     'enum': ['asc',
                                                                                                                              'desc']}},
                                                                                        'required': ['field',
                                                                                                     'direction'],
                                                                                        'additionalProperties': False}}},
                                                      'required': ['fields', 'limit'],
                                                      'additionalProperties': False},
                                   'IntegrationActionElementV1': {'description': 'Inert action '
                                                                                 'presentation bound to '
                                                                                 'exact immutable '
                                                                                 'connector and operation '
                                                                                 'versions. The host '
                                                                                 'resolves the current '
                                                                                 'grant revision when '
                                                                                 'submitting; this control '
                                                                                 'grants no authority.',
                                                                  'type': 'object',
                                                                  'properties': {'schema_version': {'type': 'number',
                                                                                                    'const': 1},
                                                                                 'id': {'type': 'string',
                                                                                        'minLength': 1,
                                                                                        'maxLength': 128,
                                                                                        'pattern': '^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])'},
                                                                                 'title': {'type': 'string',
                                                                                           'minLength': 1,
                                                                                           'maxLength': 120},
                                                                                 'kind': {'type': 'string',
                                                                                          'const': 'integration.action'},
                                                                                 'connection_id': {'type': 'string',
                                                                                                   'minLength': 1,
                                                                                                   'maxLength': 128,
                                                                                                   'pattern': '^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])'},
                                                                                 'connector_ref': {'$ref': '#/$defs/IntegrationRefV1'},
                                                                                 'operation_ref': {'$ref': '#/$defs/IntegrationRefV1'},
                                                                                 'form': {'$ref': '#/$defs/IntegrationActionFormV1'}},
                                                                  'required': ['schema_version',
                                                                               'id',
                                                                               'title',
                                                                               'kind',
                                                                               'connection_id',
                                                                               'connector_ref',
                                                                               'operation_ref',
                                                                               'form'],
                                                                  'additionalProperties': False},
                                   'IntegrationActionFieldV1': {'anyOf': [{'type': 'object',
                                                                           'properties': {'id': {'type': 'string',
                                                                                                 'minLength': 1,
                                                                                                 'maxLength': 128,
                                                                                                 'pattern': '^(?!(?:__proto__|prototype|constructor)(?![\\s\\S]))[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                          'label': {'type': 'string',
                                                                                                    'minLength': 1,
                                                                                                    'maxLength': 120},
                                                                                          'required': {'type': 'boolean'},
                                                                                          'nullable': {'type': 'boolean'},
                                                                                          'description': {'type': 'string',
                                                                                                          'minLength': 1,
                                                                                                          'maxLength': 500},
                                                                                          'kind': {'type': 'string',
                                                                                                   'const': 'text'},
                                                                                          'min_length': {'type': 'integer',
                                                                                                         'minimum': 0,
                                                                                                         'maximum': 4096},
                                                                                          'max_length': {'type': 'integer',
                                                                                                         'minimum': 0,
                                                                                                         'maximum': 4096}},
                                                                           'required': ['id',
                                                                                        'label',
                                                                                        'required',
                                                                                        'nullable',
                                                                                        'kind'],
                                                                           'additionalProperties': False},
                                                                          {'type': 'object',
                                                                           'properties': {'id': {'type': 'string',
                                                                                                 'minLength': 1,
                                                                                                 'maxLength': 128,
                                                                                                 'pattern': '^(?!(?:__proto__|prototype|constructor)(?![\\s\\S]))[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                          'label': {'type': 'string',
                                                                                                    'minLength': 1,
                                                                                                    'maxLength': 120},
                                                                                          'required': {'type': 'boolean'},
                                                                                          'nullable': {'type': 'boolean'},
                                                                                          'description': {'type': 'string',
                                                                                                          'minLength': 1,
                                                                                                          'maxLength': 500},
                                                                                          'kind': {'type': 'string',
                                                                                                   'const': 'number'},
                                                                                          'minimum': {'type': 'number'},
                                                                                          'maximum': {'type': 'number'},
                                                                                          'integer': {'type': 'boolean'}},
                                                                           'required': ['id',
                                                                                        'label',
                                                                                        'required',
                                                                                        'nullable',
                                                                                        'kind',
                                                                                        'integer'],
                                                                           'additionalProperties': False},
                                                                          {'type': 'object',
                                                                           'properties': {'id': {'type': 'string',
                                                                                                 'minLength': 1,
                                                                                                 'maxLength': 128,
                                                                                                 'pattern': '^(?!(?:__proto__|prototype|constructor)(?![\\s\\S]))[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                          'label': {'type': 'string',
                                                                                                    'minLength': 1,
                                                                                                    'maxLength': 120},
                                                                                          'required': {'type': 'boolean'},
                                                                                          'nullable': {'type': 'boolean'},
                                                                                          'description': {'type': 'string',
                                                                                                          'minLength': 1,
                                                                                                          'maxLength': 500},
                                                                                          'kind': {'type': 'string',
                                                                                                   'const': 'boolean'}},
                                                                           'required': ['id',
                                                                                        'label',
                                                                                        'required',
                                                                                        'nullable',
                                                                                        'kind'],
                                                                           'additionalProperties': False},
                                                                          {'type': 'object',
                                                                           'properties': {'id': {'type': 'string',
                                                                                                 'minLength': 1,
                                                                                                 'maxLength': 128,
                                                                                                 'pattern': '^(?!(?:__proto__|prototype|constructor)(?![\\s\\S]))[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])'},
                                                                                          'label': {'type': 'string',
                                                                                                    'minLength': 1,
                                                                                                    'maxLength': 120},
                                                                                          'required': {'type': 'boolean'},
                                                                                          'nullable': {'type': 'boolean'},
                                                                                          'description': {'type': 'string',
                                                                                                          'minLength': 1,
                                                                                                          'maxLength': 500},
                                                                                          'kind': {'type': 'string',
                                                                                                   'const': 'choice'},
                                                                                          'choices': {'minItems': 1,
                                                                                                      'maxItems': 100,
                                                                                                      'type': 'array',
                                                                                                      'items': {'type': 'object',
                                                                                                                'properties': {'label': {'type': 'string',
                                                                                                                                         'minLength': 1,
                                                                                                                                         'maxLength': 120},
                                                                                                                               'value': {'type': 'string',
                                                                                                                                         'minLength': 1,
                                                                                                                                         'maxLength': 4096}},
                                                                                                                'required': ['label',
                                                                                                                             'value'],
                                                                                                                'additionalProperties': False}}},
                                                                           'required': ['id',
                                                                                        'label',
                                                                                        'required',
                                                                                        'nullable',
                                                                                        'kind',
                                                                                        'choices'],
                                                                           'additionalProperties': False}]},
                                   'IntegrationActionFormV1': {'description': 'Presentation and '
                                                                              'client-validation hints, '
                                                                              'not business semantics or '
                                                                              'authority. The installed '
                                                                              'host adapter validates '
                                                                              'arguments again. Null, '
                                                                              'absent, false, zero and '
                                                                              'empty text remain distinct.',
                                                               'type': 'object',
                                                               'properties': {'fields': {'minItems': 0,
                                                                                         'maxItems': 100,
                                                                                         'type': 'array',
                                                                                         'items': {'$ref': '#/$defs/IntegrationActionFieldV1'}},
                                                                              'submit_label': {'type': 'string',
                                                                                               'minLength': 1,
                                                                                               'maxLength': 120},
                                                                              'description': {'type': 'string',
                                                                                              'minLength': 1,
                                                                                              'maxLength': 1000}},
                                                               'required': ['fields', 'submit_label'],
                                                               'additionalProperties': False},
                                   'IntegrationElementV1': {'anyOf': [{'$ref': '#/$defs/DatasetElementV1'},
                                                                      {'$ref': '#/$defs/IntegrationActionElementV1'}]},
                                   'IntegrationRefV1': {'type': 'object',
                                                        'properties': {'id': {'type': 'string',
                                                                              'minLength': 1,
                                                                              'maxLength': 128,
                                                                              'pattern': '^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])'},
                                                                       'version': {'type': 'integer',
                                                                                   'exclusiveMinimum': 0,
                                                                                   'maximum': 9007199254740991},
                                                                       'digest': {'type': 'string',
                                                                                  'pattern': '^[a-f0-9]{64}(?![\\s\\S])'}},
                                                        'required': ['id', 'version', 'digest'],
                                                        'additionalProperties': False}},
                         'type': 'object',
                         'properties': {'recipe': {'$ref': '#/$defs/IntegrationElementV1'},
                                        'expectedRevision': {'type': 'integer',
                                                             'minimum': 1,
                                                             'maximum': 9007199254740991},
                                        'confirmation_id': {'type': 'string',
                                                            'pattern': '^[0-9a-f]{16}(?![\\s\\S])'}},
                         'required': ['recipe'],
                         'additionalProperties': False}},
        "read_integration_data": {
            "description": "Discover project datasets and native action forms or query an existing materialization.",
            "rung": 1,
            "required_capability": "converse",
            "policy": "auto",
            "enabled": True,
            "tenant_tightenable": True,
            "dispatch": {
                "kind": "app_api",
                "routes": [
                    "POST /internal/integrations/datasets",
                    "POST /internal/integrations/action-catalog",
                    "POST /internal/integrations/query"
                ]
            },
            "rate_limit_category": "low",
            "timeout_s": 10,
            "audit_extra": [
                "operation"
            ],
            "args_schema": {
                "$defs": {
                    "IntegrationRefV1": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 128,
                                "pattern": "^[a-z0-9]+(?:[-_][a-z0-9]+)*(?![\\s\\S])"
                            },
                            "version": {
                                "type": "integer",
                                "exclusiveMinimum": 0,
                                "maximum": 9007199254740991
                            },
                            "digest": {
                                "type": "string",
                                "pattern": "^[a-f0-9]{64}(?![\\s\\S])"
                            }
                        },
                        "required": [
                            "id",
                            "version",
                            "digest"
                        ],
                        "additionalProperties": False
                    },
                    "DatasetQueryV1": {
                        "type": "object",
                        "properties": {
                            "fields": {
                                "minItems": 1,
                                "maxItems": 100,
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 128,
                                    "pattern": "^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])"
                                }
                            },
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 1000
                            },
                            "cursor": {
                                "type": "string",
                                "maxLength": 2048
                            },
                            "filters": {
                                "maxItems": 20,
                                "type": "array",
                                "items": {
                                    "anyOf": [
                                        {
                                            "type": "object",
                                            "properties": {
                                                "field": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                    "maxLength": 128,
                                                    "pattern": "^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])"
                                                },
                                                "op": {
                                                    "type": "string",
                                                    "enum": [
                                                        "eq",
                                                        "neq",
                                                        "gt",
                                                        "gte",
                                                        "lt",
                                                        "lte"
                                                    ]
                                                },
                                                "value": {
                                                    "anyOf": [
                                                        {
                                                            "type": "string"
                                                        },
                                                        {
                                                            "type": "number"
                                                        },
                                                        {
                                                            "type": "boolean"
                                                        },
                                                        {
                                                            "type": "null"
                                                        }
                                                    ]
                                                }
                                            },
                                            "required": [
                                                "field",
                                                "op",
                                                "value"
                                            ],
                                            "additionalProperties": False
                                        },
                                        {
                                            "type": "object",
                                            "properties": {
                                                "field": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                    "maxLength": 128,
                                                    "pattern": "^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])"
                                                },
                                                "op": {
                                                    "type": "string",
                                                    "const": "is_null"
                                                }
                                            },
                                            "required": [
                                                "field",
                                                "op"
                                            ],
                                            "additionalProperties": False
                                        }
                                    ]
                                }
                            },
                            "sort": {
                                "maxItems": 4,
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "field": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 128,
                                            "pattern": "^[A-Za-z_][A-Za-z0-9_]*(?![\\s\\S])"
                                        },
                                        "direction": {
                                            "type": "string",
                                            "enum": [
                                                "asc",
                                                "desc"
                                            ]
                                        }
                                    },
                                    "required": [
                                        "field",
                                        "direction"
                                    ],
                                    "additionalProperties": False
                                }
                            }
                        },
                        "required": [
                            "fields",
                            "limit"
                        ],
                        "additionalProperties": False
                    }
                },
                "oneOf": [
                    {
                        "type": "object",
                        "properties": {
                            "operation": {
                                "const": "action_catalog"
                            },
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 50
                            },
                            "after": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1024,
                                "pattern": "^[A-Za-z0-9_-]+(?![\\s\\S])"
                            },
                            "confirmation_id": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{16}(?![\\s\\S])"
                            }
                        },
                        "required": [
                            "operation",
                            "limit"
                        ],
                        "additionalProperties": False
                    },
                    {
                        "type": "object",
                        "properties": {
                            "operation": {
                                "const": "datasets"
                            },
                            "limit": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 50
                            },
                            "after": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1024,
                                "pattern": "^[A-Za-z0-9_-]+(?![\\s\\S])"
                            },
                            "confirmation_id": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{16}(?![\\s\\S])"
                            }
                        },
                        "required": [
                            "operation",
                            "limit"
                        ],
                        "additionalProperties": False
                    },
                    {
                        "type": "object",
                        "properties": {
                            "operation": {
                                "const": "query"
                            },
                            "dataset_ref": {
                                "$ref": "#/$defs/IntegrationRefV1"
                            },
                            "query": {
                                "$ref": "#/$defs/DatasetQueryV1"
                            },
                            "confirmation_id": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{16}(?![\\s\\S])"
                            }
                        },
                        "required": [
                            "operation",
                            "dataset_ref",
                            "query"
                        ],
                        "additionalProperties": False
                    }
                ]
            }
        },
        "request_confirmation": {
            "description": "UI-only consent chip: ask the user to approve something before proceeding (R0; wire contract section 5). Dispatches nowhere — the gate mints the confirmation_id and the harness renders the card, then ends the turn. always-confirm is what MAKES the id: the app's pending store is the only authority allowed to mint one (section 6), so a self-issued harness id could never be redeemed.",
            "rung": 0, "required_capability": "converse", "policy": "always-confirm",
            "tenant_tightenable": False,
            "dispatch": {"kind": "app_api", "routes": []},
            "args_schema": {"type": "object",
                            "properties": {"kind": {"type": "string"},
                                           "payload": {"type": "object"},
                                           "confirmation_id": {"type": "string"}},
                            "required": ["kind"], "additionalProperties": False},
            "rate_limit_category": "low", "timeout_s": 30, "audit_extra": ["kind"],
        },
        "read_platform_state": {
            "description": "Read platform state: catalog, usage, jobs, versions, own audit (R1). Also the consult surface for the R7 READ side (change list, source file, source tree) - read-only GETs whose routes re-run the full admin admission chain server-side, so this auto policy widens reachability, never authority.",
            "rung": 1, "required_capability": "converse", "policy": "auto",
            "dispatch": {"kind": "app_api",
                         "routes": ["GET /api/capabilities", "GET /api/usage", "GET /api/jobs",
                                    "GET /api/drawings/*", "GET /api/agent/audit",
                                    "GET /api/platform/customize", "GET /api/platform/source",
                                    "GET /api/platform/source/tree",
                                    "POST /api/campaigns/conversation/status"]},
            "args_schema": {"type": "object", "properties": {"what": {"type": "string"}},
                            "additionalProperties": False},
            "rate_limit_category": "low", "timeout_s": 30, "audit_extra": ["what"],
        },
        "run_read_tool": {
            "description": "Dispatch a registered drawing.read tool via POST /api/run (R2).",
            "rung": 2, "required_capability": "run_read", "policy": "auto",
            "studio_direct": "auto",
            "dispatch": {"kind": "app_api", "routes": ["POST /api/run"]},
            "args_schema": _RUN_TOOL_SCHEMA,
            "rate_limit_category": "medium", "timeout_s": 60, "audit_extra": ["tool", "dwg"],
        },
        "run_write_tool": {
            "description": "Dispatch a registered drawing.write tool via POST /api/run (R3; creates vN+1, undoable). Every execution requires a fresh approval, waived only for studio_direct sessions on their own frozen project drawing.",
            "rung": 3, "required_capability": "run_write", "policy": "always-confirm",
            "studio_direct": "auto",
            "tenant_tightenable": False,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/run"]},
            "args_schema": _RUN_TOOL_SCHEMA,
            "rate_limit_category": "medium", "timeout_s": 120,
            "audit_extra": ["tool", "dwg"], "cost_class": "write",
        },
        "run_drawing_edit_tool": {
            "description": "Dispatch a registered drawing.write tool on the user's own standalone drawing via POST /api/run (R3; creates vN+1, undoable from version history). Runs without an approval card; project drawings, solves, live APS runs, authoring, publishing and platform edits keep their own approval actions.",
            "rung": 3, "required_capability": "run_write", "policy": "auto",
            "studio_direct": "auto",
            "tenant_tightenable": True,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/run"]},
            "args_schema": _RUN_TOOL_SCHEMA,
            "rate_limit_category": "medium", "timeout_s": 120,
            "audit_extra": ["tool", "dwg"], "cost_class": "write",
        },
        "run_solve_tool": {
            "description": "Request a Leaf cloud Solar proposal for the selected project. Every solve requires a fresh approval; it does not change the drawing.",
            "rung": 4, "required_capability": "solve", "policy": "always-confirm",
            "tenant_tightenable": False,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/run"]},
            "args_schema": _SOLVE_TOOL_SCHEMA,
            "rate_limit_category": "high", "timeout_s": 600,
            "audit_extra": ["tool", "dwg"], "cost_class": "leaf_cloud_solve",
        },
        "submit_live_solve": {
            "description": "Dispatch a live APS run (real USD; R4). Broker USD-cap preflight still fires underneath.",
            "rung": 4, "required_capability": "run_write", "policy": "confirm-once",
            "dispatch": {"kind": "app_api", "routes": ["POST /api/run"]},
            "args_schema": _RUN_TOOL_SCHEMA,
            "rate_limit_category": "high", "timeout_s": 600,
            "audit_extra": ["tool", "dwg"], "cost_class": "aps_usd",
        },
        "undo_drawing_version": {
            "description": "Undo: repoint the drawing head to a prior version (R3 safety valve — never harder than the write). DISABLED in Phase-1: no spine tool dispatches it and the wire contract §0 back-edge allowlist carries only GET /api/drawings/*, so POST /api/drawings/{dwg}/undo is unreachable from the harness and would 401. The user-facing undo is unaffected (the UI calls that route directly with a tenant token). Enabling this needs a contract revision adding the route to §0 plus a spine mapping — Phase-2.",
            "rung": 3, "required_capability": "run_write", "policy": "auto",
            "enabled": False,
            "dispatch": {"kind": "app_api", "routes": []},
            "args_schema": {"type": "object",
                            "properties": {"dwg": {"type": "string"},
                                           "to_version": {"type": "integer"}},
                            "additionalProperties": False},
            "rate_limit_category": "medium", "timeout_s": 30,
            "audit_extra": ["dwg", "to_version"],
        },
        "propose_build_plan": {
            "description": "Ask the user to approve an exact tool build plan.",
            "rung": 5, "required_capability": "build", "policy": "always-confirm",
            "approval_ttl_s": 1800,
            "dispatch": {"kind": "none", "routes": []},
            "args_schema": {"type": "object", "properties": {"plan": {"type": "object"}},
                            "required": ["plan"], "additionalProperties": False},
            "rate_limit_category": "high",
        },
        "author_tool": {
            "description": "Author a new tool, or revise one explicitly named authored tool, in the design-time sandbox (R5; nothing registered until R6). Progress shows live on the build card. Do not state build, compile or publish status, and do not promise to check later.",
            "rung": 5, "required_capability": "build", "policy": "always-confirm",
            "studio_direct": "auto",
            "dispatch": {"kind": "harness", "routes": ["POST /author"]},
            "args_schema": {"type": "object",
                            "properties": {"description": {"type": "string"},
                                           "mode": {"type": "string", "enum": ["build", "one_off"]},
                                           "target_tool_name": {"type": "string"},
                                           # Optional authoring target (#3553); absent = studio.
                                           "target": {"type": "string", "enum": ["studio", "branch", "archicad", "revit"]},
                                           "plan_confirmation_id": {"type": "string"},
                                           "retry_of_change_set_id": {"type": "string", "format": "uuid"},
                                           "confirmation_id": {"type": "string"}},
                            "required": ["description"], "additionalProperties": False},
            "rate_limit_category": "high", "timeout_s": 600, "audit_extra": [],
        },
        "request_publication": {
            "description": "Request or resume publication of one durable staged change. The request carries only change_set_id; the app loads all receipt fields and applies the current account publication policy before publication.",
            "rung": 6, "required_capability": "deploy", "policy": "auto",
            "tenant_tightenable": False,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/author/publication-requests"]},
            "args_schema": {"type": "object",
                            "properties": {"change_set_id": {"type": "string"}},
                            "required": ["change_set_id"], "additionalProperties": False},
            "rate_limit_category": "high", "timeout_s": 120,
            "audit_extra": ["change_set_id"],
        },
        "register_tool": {
            "description": "Register/deploy an authored tool into the runnable catalog (R6; highest-leverage injection target).",
            "rung": 6, "required_capability": "deploy", "policy": "always-confirm",
            "tenant_tightenable": False,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/author/register"]},
            "args_schema": {"type": "object",
                            "properties": {
                                "change_set_id": {"type": "string"},
                                "staged_commit": {"type": "string"},
                                "catalog_digest": {"type": "string"},
                                "platform_release": {"type": "string"},
                                "workspace_contract_digest": {"type": "string"},
                                "confirmation_id": {"type": "string"},
                                "idempotency_key": {"type": "string"},
                            },
                            "required": ["change_set_id", "staged_commit", "catalog_digest",
                                         "platform_release", "workspace_contract_digest",
                                         "idempotency_key"],
                            "additionalProperties": False},
            "rate_limit_category": "high", "timeout_s": 120,
            "audit_extra": ["change_set_id", "catalog_digest"],
        },
        "customize_platform": {
            "description": "Platform self-edit (R7, W14 admin lane): propose a BRANCH-ONLY change to the platform repo itself, then land it into the standing branch->PR->review->merge->staging-canary->prod pipeline. Reachable only by the operator-granted `admin` tier (the sole platform_customize grant), only when LEAF_CUSTOMIZATION_R7_MODE=internal lists the tenant, and every invocation takes a fresh approval. Fundamental paths (auth, billing, agent spine) additionally require the out-of-band co-sign secret before landing (docs/ADMIN-SELF-EDIT-LANE.md).",
            "rung": 7, "required_capability": "platform_customize",
            "policy": "always-confirm", "tenant_tightenable": False,
            "studio_direct": "deny",
            "dispatch": {"kind": "app_api",
                         "routes": ["POST /api/platform/customize",
                                    "GET /api/platform/customize/*",
                                    "POST /api/platform/customize/*/land"]},
            "args_schema": {"type": "object",
                            "properties": {
                                "op": {"type": "string",
                                       "enum": ["propose", "land"]},
                                "title": {"type": "string"},
                                "edits": {"type": "array",
                                          "items": {"type": "object",
                                                    "properties": {
                                                        "path": {"type": "string"},
                                                        "content": {"type": "string"},
                                                        "delete": {"type": "boolean"},
                                                    },
                                                    "required": ["path"],
                                                    "additionalProperties": False}},
                                "change_id": {"type": "string"},
                                "commit_sha": {"type": "string"},
                                "confirmation_id": {"type": "string"},
                            },
                            "required": ["op"],
                            "additionalProperties": False},
            "rate_limit_category": "high", "timeout_s": 600,
            "audit_extra": ["title", "change_id"],
        },
        "inspect_project_photo": {
            "description": "Read catalog metadata and JPEG previews for the authenticated active project turn. No edits, saves or publication.",
            "rung": 0, "required_capability": "converse",
            "policy": "auto", "tenant_tightenable": True,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/sessions/{session_id}/materials/inspect"]},
            "args_schema": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "op": {"enum": ["catalog", "preview"]},
                    "cursor": {"type": "string", "pattern": "^(?!00000000-0000-0000-0000-000000000000$)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"},
                    "material_id": {"type": "string", "pattern": "^(?!00000000-0000-0000-0000-000000000000$)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"},
                    "expected_revision": {"type": "integer", "minimum": 0, "maximum": 2147483647},
                    "expected_digest": {"anyOf": [{"type": "null"}, {"type": "string", "pattern": "^[0-9a-f]{64}$"}]},
                    "expected_preview_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                },
                "required": ["op"],
                "allOf": [
                    {"if": {"properties": {"op": {"const": "catalog"}}},
                     "then": {"not": {"anyOf": [{"required": ["material_id"]}, {"required": ["expected_preview_sha256"]}]}},
                     "else": {"required": ["material_id", "expected_preview_sha256", "expected_revision", "expected_digest"],
                              "not": {"required": ["cursor"]}}},
                    {"if": {"required": ["cursor"]}, "then": {"required": ["expected_revision", "expected_digest"]}},
                    {"if": {"anyOf": [{"required": ["expected_revision"]}, {"required": ["expected_digest"]}]},
                     "then": {"required": ["expected_revision", "expected_digest"],
                              "if": {"properties": {"expected_revision": {"const": 0}}},
                              "then": {"properties": {"expected_digest": {"type": "null"}}},
                              "else": {"properties": {"expected_digest": {"type": "string"}}}}},
                ],
            },
            "rate_limit_category": "low", "timeout_s": 45, "audit_extra": [],
        },
        "propose_project_page": {
            "description": "Propose saved portfolio text for private review in the active project conversation. Does not save or publish.",
            "rung": 2, "required_capability": "converse",
            "policy": "auto", "tenant_tightenable": True,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/sessions/{session_id}/page/proposals"]},
            "args_schema": {
                "type": "object",
                "properties": {
                    "instruction": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "expected_revision": {"type": "integer", "minimum": 1, "maximum": 9007199254740991},
                    "expected_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                },
                "required": ["instruction", "expected_revision", "expected_digest"],
                "additionalProperties": False,
            },
            "rate_limit_category": "medium", "timeout_s": 60, "audit_extra": [],
        },
        "propose_project_photo_assignments": {
            "description": "Propose photo assignments for private review in the active project conversation. Does not save or publish; source, role and text validation remain with the producer.",
            "rung": 2, "required_capability": "converse",
            "policy": "auto", "tenant_tightenable": True,
            "dispatch": {"kind": "app_api", "routes": ["POST /api/sessions/{session_id}/page/photo-assignment-proposals"]},
            "args_schema": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "expected_revision": {"type": "integer", "minimum": 1, "maximum": 2147483647},
                    "expected_digest": {"type": "string", "pattern": "^[0-9a-f]{64}(?![\\s\\S])"},
                    "operations": {
                        "type": "array", "minItems": 1, "maxItems": 200,
                        "items": {
                            "type": "object", "additionalProperties": False,
                            "properties": {
                                "op": {"const": "assign"},
                                "material_id": {"type": "string", "pattern": "^(?!00000000-0000-0000-0000-000000000000(?![\\s\\S]))[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![\\s\\S])"},
                                "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}(?![\\s\\S])"},
                                "preview_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}(?![\\s\\S])"},
                                "gallery_slug": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,47}(?![\\s\\S])"},
                                "title": {"type": "string", "minLength": 0, "maxLength": 200},
                                "alt": {"type": "string", "minLength": 1, "maxLength": 400},
                            },
                            "required": ["op", "material_id", "sha256", "preview_sha256", "gallery_slug", "title", "alt"],
                        },
                    },
                },
                "required": ["expected_revision", "expected_digest", "operations"],
            },
            "rate_limit_category": "medium", "timeout_s": 60, "audit_extra": [],
        },
        "propose_overlay": {
            "description": "T1 runtime overlay: open a PENDING colour/copy preview for THIS session (server/overlay_propose.py). Writes one session-scoped row, changes nothing another user can see, and expires by lease. Deliberately `auto`: the proposal is the cheap half, and the irreversible half is the operator tap that applies it to the tenant, which carries its own CAS witness and audit row. Requiring a confirmation here would buy nothing and cost the immediacy the tier exists for.",
            "rung": 2, "required_capability": "converse",
            "policy": "auto", "tenant_tightenable": True,
            "dispatch": {"kind": "app_api",
                         "routes": ["POST /api/overlay/proposals"]},
            "args_schema": {"type": "object",
                            "properties": {
                                "tokens": {"type": "object",
                                           "description": "token id -> requested value, e.g. {\"color.canvas.bg\": \"#ffffff\"}. Validated against the closed registry; unknown ids are refused.",
                                           "additionalProperties": {"type": "string"}},
                                "request_text": {"type": "string",
                                                 "description": "the user's own words, echoed on the operator card"},
                            },
                            "required": ["tokens"],
                            "additionalProperties": False},
            "rate_limit_category": "medium", "timeout_s": 20,
            "audit_extra": ["request_text"],
        },
        "finish_project": {
            "description": "Record a bounded release goal for THIS conversation's authenticated project through the completion engine, and drive its existing bounded engine operations. Args are declarative only (title, prompt, delivery_profile, intended_user, workflow, artifact_refs); the model can never supply org, project, grants, commands, source revision, authoritative checks, evidence, or completion flags, and the project is derived from the authenticated session, never from the request. Grants no new spending/provider/publication scope beyond the existing bounded release engine.",
            "rung": 2, "required_capability": "converse", "policy": "auto",
            "tenant_tightenable": True,
            "dispatch": {"kind": "app_api",
                         "routes": ["POST /api/campaigns/conversation/finish"]},
            "args_schema": {"type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "prompt": {"type": "string"},
                                "delivery_profile": {"type": "string"},
                                "intended_user": {"type": "string"},
                                "workflow": {"type": "string"},
                                "artifact_refs": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["title", "prompt", "delivery_profile", "intended_user",
                                         "workflow", "artifact_refs"],
                            "additionalProperties": False},
            "rate_limit_category": "medium", "timeout_s": 30,
            "audit_extra": ["delivery_profile"],
        },
    },
    "tier_overrides": {},
}


# --------------------------------------------------------------------------- #
# file resolution (env-overridable, read at call time like entitlements.py)
# --------------------------------------------------------------------------- #
def policy_file() -> Path:
    return Path(os.environ.get("LEAF_AGENT_POLICY_FILE") or _DEFAULT_FILE)


def tenants_file() -> Path:
    """Per-tenant agent state (agent_disabled flag + tighten-only overlay), a
    small JSON beside the policy file (env-overridable for tests)."""
    override = os.environ.get("LEAF_AGENT_TENANTS_FILE")
    return Path(override) if override else policy_file().with_name("agent_tenants.json")


# --------------------------------------------------------------------------- #
# load + validate
# --------------------------------------------------------------------------- #
def load_policy(path: Optional[Path] = None) -> AgentPolicy:
    """Parse + validate the catalog. A MISSING file -> hardcoded defaults
    (fail-safe); a present-but-invalid file -> PolicyError (the gate fails
    CLOSED on it — never a silent fallback that could mask a weakened edit)."""
    target = path or policy_file()
    if not target.exists():
        return _parse(_HARDCODED_DEFAULTS)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"agent policy file unreadable/invalid JSON at {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PolicyError(f"agent policy top level must be a mapping ({target})")
    return _parse(raw)


def _parse(raw: Dict[str, Any]) -> AgentPolicy:
    unknown_top = {k for k in raw if not k.startswith("_")} - _TOP_LEVEL_KNOWN
    if unknown_top:
        raise PolicyError(f"unknown top-level fields {sorted(unknown_top)} — possible typo of a security field")

    # security_int first: `True == 1`, so a bare `!= 1` check accepted
    # `"version": true` as version 1.
    version = security_int(raw.get("version"), field="version")
    if version != 1:
        raise PolicyError(f"unsupported agent policy version: {version!r} (expected 1)")

    actions_raw = raw.get("actions", MISSING)
    if not isinstance(actions_raw, dict) or not actions_raw:
        raise PolicyError("`actions` must be a non-empty mapping of action_name -> record")

    actions: Dict[str, AgentAction] = {}
    for name, record in actions_raw.items():
        actions[name] = _parse_action(name, record)

    # Membership: an ABSENT block means "no budgets configured" (the gate denies
    # every category on a 0 budget), but a PRESENT null/list is corruption and
    # must not be read as either answer.
    rate_limits_raw = raw["rate_limits"] if "rate_limits" in raw else {}
    if not isinstance(rate_limits_raw, dict):
        raise PolicyError(f"`rate_limits` must be a mapping; got {rate_limits_raw!r}")
    rate_limits: Dict[str, int] = {}
    for k, v in rate_limits_raw.items():
        if not k.endswith("_per_hour"):
            raise PolicyError(f"rate_limits.{k}: keys must end with _per_hour")
        category = k[: -len("_per_hour")]
        if category not in _VALID_CATEGORIES:
            raise PolicyError(f"rate_limits.{k}: unknown category {category!r}")
        limit = security_int(v, field=f"rate_limits.{k}")
        if limit <= 0:
            raise PolicyError(f"rate_limits.{k}: must be a positive integer; got {limit}")
        rate_limits[category] = limit

    ttl = security_int(raw.get("approval_ttl_s", 300), field="approval_ttl_s")
    if ttl <= 0:
        raise PolicyError(f"approval_ttl_s: must be a positive integer; got {ttl}")

    # Membership, not `or {}`: an ACTIVE tier_overrides block corrupted to null /
    # 0 / "" collapsed to {} and silently restored every base action — including
    # the looser one an override was tightening. Absent means "no retunes"; any
    # present non-mapping refuses to load.
    tier_overrides = _parse_tier_overrides(
        raw["tier_overrides"] if "tier_overrides" in raw else {}, actions)

    # Keep the legacy catalog visible during a disabled rollout. Validate the
    # full file above so a configuration error cannot hide until rollout day.
    from customization_flags import RolloutMode, mode
    if mode("LEAF_STUDIO_PLAN_MODE") is RolloutMode.OFF:
        actions.pop("propose_build_plan", None)

    return AgentPolicy(version=1, actions=actions, rate_limits=rate_limits,
                       approval_ttl_s=ttl, tier_overrides=tier_overrides)


def _parse_action(name: str, record: Any) -> AgentAction:
    if not isinstance(record, dict):
        raise PolicyError(f"actions.{name}: must be a mapping")
    unknown = set(record.keys()) - _ACTION_KNOWN_FIELDS
    if unknown:
        raise PolicyError(f"actions.{name}: unknown fields {sorted(unknown)} — possible typo of a security field")
    missing = _ACTION_REQUIRED_FIELDS - set(record.keys())
    if missing:
        raise PolicyError(f"actions.{name}: missing required fields {sorted(missing)}")

    policy = record["policy"]
    if policy not in _VALID_POLICIES:
        raise PolicyError(f"actions.{name}.policy: must be one of {sorted(_VALID_POLICIES)}; got {policy!r}")

    rung = record["rung"]
    if not isinstance(rung, int) or isinstance(rung, bool) or rung not in _VALID_RUNGS:
        raise PolicyError(f"actions.{name}.rung: must be an integer 0..7; got {rung!r}")

    cap = record["required_capability"]
    if cap not in CAPABILITIES:
        raise PolicyError(
            f"actions.{name}.required_capability: {cap!r} not a known capability {CAPABILITIES}")

    dispatch = record["dispatch"]
    if not isinstance(dispatch, dict):
        raise PolicyError(f"actions.{name}.dispatch: must be a mapping")
    if dispatch.get("kind") not in _VALID_DISPATCH_KINDS:
        raise PolicyError(
            f"actions.{name}.dispatch.kind: must be one of {sorted(_VALID_DISPATCH_KINDS)}; "
            f"got {dispatch.get('kind')!r}")
    routes = dispatch.get("routes")
    if not isinstance(routes, list) or any(not isinstance(r, str) for r in routes):
        raise PolicyError(f"actions.{name}.dispatch.routes: must be a list of strings")
    if dispatch["kind"] == "none" and routes:
        raise PolicyError(f"actions.{name}.dispatch.routes: none dispatch requires empty routes")

    rlc = record["rate_limit_category"]
    if rlc not in _VALID_CATEGORIES:
        raise PolicyError(
            f"actions.{name}.rate_limit_category: must be one of {sorted(_VALID_CATEGORIES)}; got {rlc!r}")

    # Absent = "project nothing"; a present null is corruption, and this list is
    # what the audit trail records about the call — silently emptying it loses
    # the evidence for that action.
    audit_extra_raw = record["audit_extra"] if "audit_extra" in record else []
    if not isinstance(audit_extra_raw, list) or any(not isinstance(k, str) for k in audit_extra_raw):
        raise PolicyError(
            f"actions.{name}.audit_extra: must be a list of strings; got {audit_extra_raw!r}")

    # args_schema must itself be a valid JSON Schema — a malformed schema would
    # otherwise only fail inside the gate at request time (elevate discipline).
    # An ABSENT schema legitimately means "no arg validation for this action";
    # a PRESENT null said the same thing while looking like a written rule, so
    # a corrupted schema silently unvalidated every arg the model sent.
    args_schema: Optional[Dict[str, Any]] = None
    if "args_schema" in record:
        args_schema = record["args_schema"]
        if not isinstance(args_schema, dict):
            raise PolicyError(
                f"actions.{name}.args_schema: must be a mapping (JSON Schema object); "
                f"got {type(args_schema).__name__}")
        try:
            from jsonschema import Draft7Validator
            Draft7Validator.check_schema(args_schema)
        except ImportError:
            pass  # jsonschema not installed — best-effort skip
        except Exception as exc:
            raise PolicyError(f"actions.{name}.args_schema: not a valid JSON Schema: {exc}") from exc

    timeout_s = security_int(record.get("timeout_s", 600), field=f"actions.{name}.timeout_s")
    if timeout_s <= 0:
        raise PolicyError(f"actions.{name}.timeout_s: must be a positive integer; got {timeout_s}")

    approval_ttl_s = None
    if "approval_ttl_s" in record:
        approval_ttl_s = security_int(record["approval_ttl_s"], field=f"actions.{name}.approval_ttl_s")
        if not 60 <= approval_ttl_s <= 3600:
            raise PolicyError(f"actions.{name}.approval_ttl_s: must be in 60..3600")

    cost_class = record.get("cost_class")
    if cost_class is not None and not isinstance(cost_class, str):
        raise PolicyError(f"actions.{name}.cost_class: must be a string or absent")

    studio_direct = record.get("studio_direct")
    if studio_direct is not None and not isinstance(studio_direct, str):
        raise PolicyError(f"actions.{name}.studio_direct: must be a string or absent")

    return AgentAction(
        name=name,
        description=str(record["description"]),
        rung=rung,
        required_capability=cap,
        policy=policy,
        dispatch={"kind": dispatch["kind"], "routes": list(routes)},
        args_schema=args_schema,
        rate_limit_category=rlc,
        timeout_s=timeout_s,
        audit_extra=tuple(audit_extra_raw),
        enabled=security_bool(record.get("enabled", MISSING),
                              field=f"actions.{name}.enabled", default=True),
        tenant_tightenable=security_bool(
            record.get("tenant_tightenable", MISSING),
            field=f"actions.{name}.tenant_tightenable", default=True),
        cost_class=cost_class,
        approval_ttl_s=approval_ttl_s,
        studio_direct=studio_direct,
    )


def _parse_tier_overrides(raw: Any, actions: Dict[str, AgentAction],
                          ) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Validate the operator's per-tier retune block. Overrides may move a
    tier's policy in either direction (this is how an `agent_write_autopilot`
    tier gets run_write_tool -> auto) EXCEPT on actions the catalog marks
    `tenant_tightenable: false` — those are not skippable at ANY tier, so any
    loosening (or per-tier re-enable of a disabled action) refuses to load."""
    if not isinstance(raw, dict):
        raise PolicyError("`tier_overrides` must be a mapping of tier -> {action -> fields}")
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for tier, per_action in raw.items():
        if not isinstance(per_action, dict):
            raise PolicyError(f"tier_overrides.{tier}: must be a mapping of action -> fields")
        tier_out: Dict[str, Dict[str, Any]] = {}
        for action_name, fields in per_action.items():
            base = actions.get(action_name)
            if base is None:
                raise PolicyError(
                    f"tier_overrides.{tier}.{action_name}: not a catalog action")
            if not isinstance(fields, dict):
                raise PolicyError(f"tier_overrides.{tier}.{action_name}: must be a mapping")
            unknown = set(fields.keys()) - _OVERRIDE_KNOWN_FIELDS
            if unknown:
                raise PolicyError(
                    f"tier_overrides.{tier}.{action_name}: unknown fields {sorted(unknown)}")
            entry: Dict[str, Any] = {}
            if "policy" in fields:
                new_policy = fields["policy"]
                if new_policy not in _VALID_POLICIES:
                    raise PolicyError(
                        f"tier_overrides.{tier}.{action_name}.policy: must be one of "
                        f"{sorted(_VALID_POLICIES)}; got {new_policy!r}")
                if (not base.tenant_tightenable
                        and POLICY_ORDER[new_policy] < POLICY_ORDER[base.policy]):
                    raise PolicyError(
                        f"tier_overrides.{tier}.{action_name}: cannot loosen policy of a "
                        f"tenant_tightenable:false action ({base.policy} -> {new_policy})")
                entry["policy"] = new_policy
            if "enabled" in fields:
                enabled = security_bool(fields["enabled"],
                                        field=f"tier_overrides.{tier}.{action_name}.enabled")
                if enabled and not base.enabled:
                    raise PolicyError(
                        f"tier_overrides.{tier}.{action_name}: cannot re-enable a globally "
                        f"disabled action per tier")
                entry["enabled"] = enabled
            tier_out[action_name] = entry
        out[tier] = tier_out
    return out


# --------------------------------------------------------------------------- #
# tier + tenant merge
# --------------------------------------------------------------------------- #
def apply_tier_overrides(pol: AgentPolicy, action: AgentAction, tier: Optional[str]) -> AgentAction:
    """The action as retuned for a tier (validated at load — apply verbatim)."""
    if not tier:
        return action
    fields = (pol.tier_overrides.get(tier) or {}).get(action.name)
    if not fields:
        return action
    updates = dict(fields)
    # A retuned policy voids a studio_direct auto-allow, but never a deny
    # (clearing "deny" would loosen the action for Studio sessions).
    if ("policy" in fields and fields["policy"] != action.policy
            and action.studio_direct != "deny"):
        updates["studio_direct"] = None
    return dataclasses.replace(action, **updates)


def apply_tenant_overlay(action: AgentAction, overlay: Optional[Dict[str, Any]]) -> AgentAction:
    """Merge a per-tenant overlay entry — TIGHTEN-ONLY. Policy may only move up
    the auto -> confirm-once -> always-confirm ordering; `enabled` may only go
    false. Any loosening attempt raises PolicyError (the gate fails closed)."""
    if overlay is None:
        return action
    if not isinstance(overlay, dict):
        raise PolicyError("tenant overlay: must be a mapping")
    # Membership BEFORE truthiness, and the type check before the empty check:
    # `if not entry` short-circuited on every falsy value, so a present null / 0
    # / "" / [] skipped the isinstance guard below and silently returned the
    # UNTIGHTENED base action — an operator's tightening quietly discarded.
    if action.name not in overlay:
        return action
    entry = overlay[action.name]
    if not isinstance(entry, dict):
        raise PolicyError(
            f"tenant overlay for {action.name}: must be a mapping; got "
            f"{type(entry).__name__} — dropping it would LOOSEN the tenant")
    if not entry:
        return action  # an EMPTY mapping legitimately means "no changes"
    unknown = set(entry.keys()) - _OVERRIDE_KNOWN_FIELDS
    if unknown:
        raise PolicyError(f"tenant overlay for {action.name}: unknown fields {sorted(unknown)}")
    updates: Dict[str, Any] = {}
    if "policy" in entry:
        new_policy = entry["policy"]
        if new_policy not in _VALID_POLICIES:
            raise PolicyError(
                f"tenant overlay for {action.name}.policy: must be one of "
                f"{sorted(_VALID_POLICIES)}; got {new_policy!r}")
        if POLICY_ORDER[new_policy] < POLICY_ORDER[action.policy]:
            raise PolicyError(
                f"tenant overlay for {action.name}: overlays can only TIGHTEN "
                f"({action.policy} -> {new_policy} is a loosening)")
        updates["policy"] = new_policy
        if action.studio_direct != "deny":
            updates["studio_direct"] = None
    if "enabled" in entry:
        enabled = security_bool(entry["enabled"], field=f"tenant overlay {action.name}.enabled")
        if enabled and not action.enabled:
            raise PolicyError(
                f"tenant overlay for {action.name}: overlays can only TIGHTEN "
                f"(cannot re-enable a disabled action)")
        updates["enabled"] = enabled
    return dataclasses.replace(action, **updates) if updates else action


def effective_action(pol: AgentPolicy, action_name: str, *, tier: Optional[str] = None,
                     tenant_overlay: Optional[Dict[str, Any]] = None) -> Optional[AgentAction]:
    """Catalog lookup + tier retune + tenant tighten-only merge. None when the
    action is not in the catalog. Raises PolicyError on a loosening overlay."""
    base = pol.actions.get(action_name)
    if base is None:
        return None
    return apply_tenant_overlay(apply_tier_overrides(pol, base, tier), tenant_overlay)


# --------------------------------------------------------------------------- #
# per-tenant agent state (agent_disabled flag + overlay) — small JSON beside
# the policy file; written only by the ops surface.
# --------------------------------------------------------------------------- #
def load_tenant_state(
    tenant_id: str, *, pg_store: Optional[Any] = None,
) -> Dict[str, Any]:
    """{agent_disabled: bool, overlay: {action -> fields}} for a tenant.

    A MISSING file -> permissive-empty state (this layer was never configured;
    the GLOBAL policy still applies in full). A file that EXISTS but is
    unreadable/malformed -> PolicyError, so the gate fails CLOSED: the same rule
    the unparseable kill flag below already follows, because every value this
    file carries is a TIGHTENING (kill flag, tighten-only overlay) and an I/O
    error must never silently lift one."""
    if _using_postgres():
        state = (pg_store or _pg_store()).tenant_state(str(tenant_id))
        disabled = security_bool(
            state.get("agent_disabled", MISSING),
            field=f"agent_tenants.{tenant_id}.agent_disabled",
        )
        overlay = state.get("overlay")
        if not isinstance(overlay, dict):
            raise PolicyError(f"agent_tenants.{tenant_id}.overlay must be a mapping")
        return {
            "agent_disabled": disabled,
            "overlay": overlay,
            "revision": security_int(
                state.get("revision"), field=f"agent_tenants.{tenant_id}.revision"),
        }
    path = tenants_file()
    if not path.exists():
        return {"agent_disabled": False, "overlay": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"agent tenants file unreadable/invalid JSON at {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PolicyError(f"agent tenants top level must be a mapping ({path})")
    key = str(tenant_id)
    if key not in raw:
        return {"agent_disabled": False, "overlay": {}}
    entry = raw[key]
    if not isinstance(entry, dict):
        raise PolicyError(
            f"agent_tenants.{tenant_id}: must be a mapping ({path}); got "
            f"{type(entry).__name__} — a malformed entry must not silently drop "
            f"this tenant's kill flag and overlay")
    try:
        # MISSING (field omitted) legitimately means "not killed"; an explicit
        # null is unparseable and lands in the fail-CLOSED branch below.
        disabled = security_bool(entry.get("agent_disabled", MISSING),
                                 field=f"agent_tenants.{tenant_id}.agent_disabled")
    except PolicyError:
        disabled = True  # an unparseable KILL flag fails CLOSED, never open
    overlay: Dict[str, Any] = {}
    if "overlay" in entry:
        overlay = entry["overlay"]
        if not isinstance(overlay, dict):
            raise PolicyError(
                f"agent_tenants.{tenant_id}.overlay: must be a mapping ({path}); got "
                f"{type(overlay).__name__} — dropping it would LOOSEN the tenant")
    return {"agent_disabled": disabled, "overlay": overlay}


def set_tenant_agent_disabled(
    tenant_id: str, disabled: bool, *, expected_revision: Optional[int] = None,
    audit_event: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist the per-tenant agent kill flag (ops surface). Returns the entry."""
    parsed = security_bool(disabled, field="agent_disabled")
    if _using_postgres():
        if not parsed and expected_revision is None:
            raise PolicyError(
                "enabling an agent tenant requires its current revision")
        entry = _pg_store().set_tenant_state(
            str(tenant_id), disabled=parsed, expected_revision=expected_revision,
            audit_event=audit_event)
        if entry is None:
            raise PolicyError("stale agent tenant state revision")
        return entry
    path = tenants_file()
    raw: Dict[str, Any]
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = {}  # genuinely absent is the ONLY case a fresh mapping is safe:
        # rebuilding from {} over an existing-but-unreadable file would erase
        # every OTHER tenant's kill flag as a side effect of this one write.
    except OSError as exc:
        raise PolicyError(f"agent tenants file unreadable at {path}: {exc}") from exc
    else:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PolicyError(f"agent tenants file invalid JSON at {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise PolicyError(f"agent tenants top level must be a mapping ({path})")
    # Membership, not .get(): a PRESENT `null` is corrupt state, not an absent
    # tenant, and .get() conflates them — rewriting it permissive would repair
    # corruption into an allow rather than refusing the write.
    key = str(tenant_id)
    if key not in raw:
        entry: Dict[str, Any] = {}
    else:
        entry = raw[key]
        if not isinstance(entry, dict):
            raise PolicyError(
                f"agent_tenants.{tenant_id}: must be a mapping ({path}); got "
                f"{type(entry).__name__} — refusing to overwrite corrupt state")
    # Not bool(): this WRITES the kill flag, and bool("") would persist a
    # not-killed tenant from a caller that meant nothing of the sort.
    entry["agent_disabled"] = parsed
    raw[str(tenant_id)] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return entry


def set_tenant_overlay(
    tenant_id: str, overlay: Dict[str, Any], *,
    expected_revision: Optional[int] = None,
    audit_event: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist a validated tighten-only overlay in PostgreSQL mode."""
    if not _using_postgres():
        raise PolicyError("tenant overlay writes require PostgreSQL authority")
    if expected_revision is None:
        raise PolicyError(
            "replacing an agent tenant overlay requires its current revision")
    if not isinstance(overlay, dict):
        raise PolicyError("tenant overlay must be a mapping")
    policy = load_policy()
    for action_name, action_overlay in overlay.items():
        action = policy.actions.get(str(action_name))
        if action is None:
            raise PolicyError(f"tenant overlay names unknown action {action_name!r}")
        apply_tenant_overlay(action, {str(action_name): action_overlay})
    entry = _pg_store().set_tenant_state(
        str(tenant_id), overlay=overlay, expected_revision=expected_revision,
        audit_event=audit_event)
    if entry is None:
        raise PolicyError("stale agent tenant state revision")
    return entry
