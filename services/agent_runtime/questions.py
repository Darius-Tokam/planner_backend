"""Typed human input. Validation checks structure, never guesses French intent."""
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .store import InvalidAnswer


class Option(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=120)


class QuestionField(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=64)
    type: Literal['text', 'time', 'time_range', 'date', 'datetime', 'number', 'radio', 'select', 'checkbox']
    label: str = Field(min_length=1, max_length=160)
    required: bool = True
    options: list[Option] = Field(default_factory=list, max_length=12,
        description="radio/select : 2 à 4 valeurs distinctes. checkbox : 2 à 12. Sinon omettre.")
    allow_other: bool = False

    @model_validator(mode='after')
    def check_options(self):
        if self.type in ('radio', 'select', 'checkbox'):
            if len(self.options) < 2 or len({o.value for o in self.options}) != len(self.options):
                raise ValueError('Au moins deux options distinctes sont nécessaires.')
            if self.type != 'checkbox' and len(self.options) > 4:
                raise ValueError('Au plus quatre choix; pose une question de tri.')
        elif self.options or self.allow_other:
            raise ValueError('Les options appartiennent aux champs à choix.')
        return self


class Choice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=120)


class Question(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['choice', 'text', 'form']
    target_tool: str | None = Field(None, max_length=100, description=(
        "Outil auquel les champs du formulaire sont destinés. Utilise ses noms de paramètres comme id. "
        "time_range fournit start_time et end_time. Omettre pour un choix général ou une préférence sans action."))
    question: str = Field(min_length=1, max_length=400)
    scope: Literal['all', 'calendar', 'tasks', 'goals', 'alerts', 'preferences'] = Field(
        default='all', description="Domaine qui dépend de cette réponse. all si la demande est indivisible ou ambiguë.")
    decision_ids: list[str] = Field(default_factory=list, max_length=40,
        description="Après conflit, operation_id des seuls conflits traités par cette question.")
    options: list[Choice] = Field(default_factory=list, max_length=4)
    fields: list[QuestionField] = Field(default_factory=list, max_length=6)

    @model_validator(mode='after')
    def check_kind(self):
        if self.kind == 'choice':
            if len(self.options) < 2 or self.fields or len({o.id for o in self.options}) != len(self.options):
                raise ValueError('Deux à quatre choix distincts, sans champs.')
        elif self.options:
            raise ValueError('Options globales réservées au type choice.')
        elif self.kind == 'text' and self.fields:
            raise ValueError('Utilise form pour plusieurs champs.')
        elif self.kind == 'form' and (not self.fields or len({f.id for f in self.fields}) != len(self.fields)):
            raise ValueError('Un à six champs avec des identifiants distincts.')
        if self.target_tool is not None:
            if self.kind != 'form':
                raise ValueError('target_tool sert uniquement aux formulaires.')
            validate_bindings(self)
        elif any(not input_field(field.id) for field in self.fields):
            # Scope limits which actions must wait, it does not bind an answer to an action.
            raise ValueError('Utilise un identifiant de champ public. Les confirmations passent par le serveur.')
        return self


def parameter_names(field_id, kind):
    return ('start_time', 'end_time') if kind == 'time_range' else (field_id,)


def input_field(name):
    # IDs must come from a scoped lookup. Approval is a separate server interaction.
    return not name.startswith('_') and not name.endswith(('_id', '_ids')) and name not in {
        'id', 'confirm', 'approved', 'depends_on', 'apply', 'box', 'decision_ids', 'time_source'}


def answer_form(args):
    """Only server-derived bounds go to the renderer, never arbitrary HTML attributes."""
    name = args.get('target_tool')
    if not name:
        return args
    from .catalog import TOOL_MAP
    properties = TOOL_MAP[name].Parametres.model_json_schema()['properties']
    fields = []
    for field in args['fields']:
        spec = properties.get(field['id'], {})
        variants = spec.get('anyOf', [spec])
        bounds = {key: item[key] for item in variants for key in ('minimum', 'maximum', 'maxLength')
                  if key in item and type(item[key]) in (int, float)}
        fields.append({**field, **bounds})
    return {**args, 'fields': fields}


def validate_bindings(question):
    from . import policy
    from .catalog import TOOL_MAP, EXCLUDED
    name = question.target_tool
    if name not in TOOL_MAP or name in EXCLUDED or name == 'ask_question_custom':
        raise ValueError('Outil cible indisponible. Consulte le catalogue.')
    if question.scope not in ('all', policy.TOOL_SCOPE.get(name, question.scope)):
        raise ValueError('Le domaine du formulaire ne correspond pas à l’outil.')
    model = TOOL_MAP[name].Parametres
    properties = model.model_json_schema()['properties']
    requested = {key for f in question.fields for key in parameter_names(f.id, f.type)}
    for group in getattr(TOOL_MAP[name], 'EXCLUSIVE_INPUTS', ()):
        if len(requested.intersection(group)) > 1:
            raise ValueError('Demande un seul paramètre parmi ' + ', '.join(group) + '. Déduis le reste.')
    seen = set()
    for field in question.fields:
        for key in parameter_names(field.id, field.type):
            if not input_field(key) or key not in model.model_fields or key in seen:
                allowed = ', '.join(k for k in properties if input_field(k))
                raise ValueError('Champ absent, réservé ou répété. Paramètres utilisables : ' + allowed)
            seen.add(key)
            spec = properties[key]
            types = {s.get('type') for s in spec.get('anyOf', [spec])}
            required_types = {'number': {'number', 'integer'}, 'checkbox': {'array'}}.get(field.type, {'string'})
            if not types.intersection(required_types):
                raise ValueError('Type de saisie incompatible avec ' + key)
            if field.options:
                validator = TypeAdapter(model.model_fields[key].rebuild_annotation())
                for option in field.options:
                    try:
                        validator.validate_python([option.value] if field.type == 'checkbox' else option.value)
                    except ValidationError:
                        raise ValueError('Option incompatible avec ' + key) from None


def bound_arguments(question, answer):
    """Project a validated answer, never execute it or infer consent from it."""
    target = question.get('target_tool')
    if not target or 'fields' not in answer:
        return {}
    from .catalog import TOOL_MAP
    model = TOOL_MAP[target].Parametres
    values = {}
    for field in question['fields']:
        item = answer['fields'].get(field['id'])
        if item in (None, '', []):
            continue
        if isinstance(item, dict) and 'other' in item:
            # A free alternative needs interpretation, not an invented enum value.
            continue
        keys = parameter_names(field['id'], field['type'])
        items = (item['start'], item['end']) if field['type'] == 'time_range' else (item,)
        for key, value in zip(keys, items):
            adapter = TypeAdapter(model.model_fields[key].rebuild_annotation())
            try:
                values[key] = adapter.dump_python(adapter.validate_python(value), mode='json')
            except ValidationError:
                raise InvalidAnswer(f"Vérifie le champ {field['label']}.") from None
    return {'target_tool': target, 'arguments': values}


def validate_form_answer(question, value):
    if set(value) != {'fields'} or not isinstance(value['fields'], dict):
        raise InvalidAnswer('Réponds aux champs du formulaire.')
    fields = {f['id']: f for f in question['fields']}
    if set(value['fields']) - fields.keys():
        raise InvalidAnswer('Champ inconnu.')
    for key, field in fields.items():
        item = value['fields'].get(key)
        if item in (None, '', []):
            if field.get('required', True):
                raise InvalidAnswer(f"Le champ {field['label']} est requis.")
            continue
        kind = field['type']
        try:
            if kind in ('radio', 'select', 'checkbox'):
                choices = {o['value'] for o in field['options']}
                if isinstance(item, dict):
                    if not (field.get('allow_other') and set(item) == {'other'}):
                        raise ValueError()
                    if not (isinstance(item['other'], str) and 0 < len(item['other'].strip()) <= 1000):
                        raise ValueError()
                elif kind == 'checkbox':
                    if not (isinstance(item, list) and len(item) == len(set(item)) and set(item) <= choices):
                        raise ValueError()
                else:
                    if not (isinstance(item, str) and item in choices):
                        raise ValueError()
            elif kind == 'time_range':
                if not (isinstance(item, dict) and set(item) == {'start', 'end'}):
                    raise ValueError()
                if time.fromisoformat(item['start']) == time.fromisoformat(item['end']):
                    raise ValueError()
            elif kind == 'number':
                if not (type(item) in (int, float) and abs(item) < 1e12):
                    raise ValueError()
            else:
                if not (isinstance(item, str) and 0 < len(item.strip()) <= 4000):
                    raise ValueError()
                if kind == 'time':
                    time.fromisoformat(item)
                elif kind == 'date':
                    date.fromisoformat(item)
                elif kind == 'datetime':
                    from services.agent.tools.commun import has_explicit_time
                    if not has_explicit_time(item):
                        raise ValueError
                    datetime.fromisoformat(item)
        except (ValueError, TypeError, KeyError):
            raise InvalidAnswer(f"Vérifie le champ {field['label']}.") from None
    bound_arguments(question, value)
