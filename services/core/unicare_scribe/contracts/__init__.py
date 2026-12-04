"""F1 contract parsing; never treats schema validity as authorization."""
from copy import deepcopy
from functools import lru_cache
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from .generated import SCHEMAS
# Legacy template-driven field contracts (v1 workflow path), kept importable
# from the package so `contracts/` does not shadow them.
from .fields import confidence, contains_system_value, validate_value

__all__ = ['ContractError', 'parse', 'confidence', 'contains_system_value', 'validate_value']


class ContractError(ValueError):
    """Stable error code without clinical content or rejected provider output."""


@lru_cache(maxsize=None)
def _validator(document: str, definition: str):
    schema = deepcopy(SCHEMAS[document])
    if definition not in schema['$defs']:
        raise ContractError('unknown_contract')
    schema['$ref'] = '#/$defs/' + definition
    return Draft202012Validator(schema, format_checker=FormatChecker())


def parse(document: str, definition: str, value):
    """Validate and defensively copy an untrusted JSON DTO. IDs do not prove identity."""
    try:
        _validator(document, definition).validate(value)
    except ValidationError:
        raise ContractError('invalid_contract') from None
    return deepcopy(value)
