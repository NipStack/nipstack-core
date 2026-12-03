"""Preparation and evaluation against the pinned JMESPath compiler and visitor."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import TYPE_CHECKING

import jmespath
from jmespath.exceptions import JMESPathError
from jmespath.functions import Functions
from jmespath.visitor import TreeInterpreter

from .._contracts import ParserError
from ._data import check_integer_token, check_json_string, check_json_values, decode_json

if TYPE_CHECKING:
    from jmespath.visitor import _TreeNode

_MAX_BODY_BYTES = 4096
_MAX_DELIMITER_DEPTH = 48
_MAX_AST_NODES = 512
_MAX_AST_DEPTH = 48
_MAX_AST_VISITS = 2_000_000
_EXPRESSION_TOKEN = re.compile(r"""[A-Za-z_][A-Za-z_0-9]*|-?[0-9]+|["'`(){}\[\]]""")


def prepare_expression(body: bytes) -> _TreeNode:
    if len(body) > _MAX_BODY_BYTES:
        raise ParserError("RESOURCE_LIMIT")
    try:
        expression = body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        return _compile_expression(expression)
    raise ParserError("INVALID_TEMPLATE")


def _compile_expression(expression: str) -> _TreeNode:
    _check_expression_tokens(expression)
    try:
        compiled = jmespath.compile(expression)
    except RecursionError:
        failure = ParserError("RESOURCE_LIMIT")
    except JMESPathError:
        failure = ParserError("INVALID_TEMPLATE")
    else:
        _check_ast(compiled.parsed)
        return deepcopy(compiled.parsed)
    raise failure


def _check_expression_tokens(expression: str) -> None:
    cursor = 0
    depth = 0
    while (match := _EXPRESSION_TOKEN.search(expression, cursor)) is not None:
        token = match[0]
        cursor = match.end()
        if token in ('"', "'", "`"):
            end = _quoted_end(expression, cursor, token)
            if token == "`":
                # Match the pinned lexer's unescaping before applying strict JSON.
                literal = expression[cursor:end].replace("\\`", "`")
                value = decode_json(literal, "INVALID_TEMPLATE")
                check_json_values((value,), "INVALID_TEMPLATE")
            cursor = end + 1
        elif token in ("(", "[", "{"):
            depth += 1
            if depth > _MAX_DELIMITER_DEPTH:
                raise ParserError("RESOURCE_LIMIT")
        elif token in (")", "]", "}"):
            if depth == 0:
                raise ParserError("INVALID_TEMPLATE")
            depth -= 1
        elif token[0] in "-0123456789":
            check_integer_token(token)


def _quoted_end(expression: str, cursor: int, quote: str) -> int:
    while cursor < len(expression):
        character = expression[cursor]
        if character == quote:
            return cursor
        cursor += 2 if character == "\\" else 1
    raise ParserError("INVALID_TEMPLATE")


def _check_ast(root: _TreeNode) -> None:
    remaining = _MAX_AST_NODES

    def visit(node: _TreeNode, depth: int, *, expref_allowed: bool = False) -> None:
        nonlocal remaining
        if remaining == 0 or depth > _MAX_AST_DEPTH:
            raise ParserError("RESOURCE_LIMIT")
        remaining -= 1
        kind = node["type"]
        if kind == "expref" and not expref_allowed:
            raise ParserError("INVALID_TEMPLATE")
        children = node["children"]
        # Slice slots are numbers or null, not child AST nodes.
        if kind == "slice":
            step: object = children[2]
            if step == 0:
                raise ParserError("INVALID_TEMPLATE")
            return
        value: object = node.get("value")
        expref_positions: set[int] = set()
        if kind == "function_expression":
            expref_positions = _expref_positions(value, len(children))
        elif kind == "literal":
            check_json_values((value,), "INVALID_TEMPLATE")
        elif kind in ("field", "key_val_pair"):
            check_json_string(value, "INVALID_TEMPLATE")
        for index, child in enumerate(children):
            visit(child, depth + 1, expref_allowed=index in expref_positions)

    visit(root, 1)


def _expref_positions(name: object, arity: int) -> set[int]:
    if not isinstance(name, str) or name == "merge":
        raise ParserError("INVALID_TEMPLATE")
    table: object = Functions.FUNCTION_TABLE
    if not isinstance(table, dict):
        raise RuntimeError("Unexpected JMESPath function table.")
    if name not in table:
        raise ParserError("INVALID_TEMPLATE")
    spec: object = table[name]
    if not isinstance(spec, dict):
        raise RuntimeError("Unexpected JMESPath function entry.")
    signature: object = spec.get("signature")
    if not isinstance(signature, tuple):
        raise RuntimeError("Unexpected JMESPath function signature.")
    result: set[int] = set()
    variadic = False
    for index, parameter in enumerate(signature):
        if not isinstance(parameter, dict):
            raise RuntimeError("Unexpected JMESPath function parameter.")
        types: object = parameter.get("types")
        if not isinstance(types, list):
            raise RuntimeError("Unexpected JMESPath parameter types.")
        if "expref" in types:
            result.add(index)
        variadic = parameter.get("variadic") is True
    if arity < len(signature) or (not variadic and arity != len(signature)):
        raise ParserError("INVALID_TEMPLATE")
    return result


class _BoundedVisitor(TreeInterpreter):
    def __init__(self) -> None:
        super().__init__()
        self._remaining = _MAX_AST_VISITS

    def visit(self, node: _TreeNode, value: object, /) -> object:
        if self._remaining == 0:
            raise ParserError("RESOURCE_LIMIT")
        self._remaining -= 1
        return super().visit(node, value)


def evaluate(tree: _TreeNode, context: dict[str, object]) -> object:
    visitor = _BoundedVisitor()
    try:
        return visitor.visit(tree, context)
    except JMESPathError:
        pass
    except (TypeError, ValueError, OverflowError) as error:
        if not _is_upstream_data_error(error):
            raise
    raise ParserError("PARSE_FAILED")


def _is_upstream_data_error(error: Exception) -> bool:
    # These pinned upstream operations can raise Python errors instead of JMESPath errors.
    trace = error.__traceback__
    in_to_string = False
    while trace is not None:
        module = trace.tb_frame.f_globals.get("__name__")
        operation = trace.tb_frame.f_code.co_name
        if module == "jmespath.functions" and operation == "_func_to_string":
            in_to_string = True
        if trace.tb_next is not None:
            trace = trace.tb_next
            continue
        if type(error) is TypeError:
            return (module == "jmespath.visitor" and operation == "visit_comparator") or (
                module == "jmespath.functions"
                and operation in ("_func_contains", "_func_min_by", "_func_max_by")
            )
        if type(error) is OverflowError:
            return module == "jmespath.functions" and operation in (
                "_func_avg",
                "_func_sum",
                "_func_ceil",
                "_func_floor",
            )
        return type(error) is ValueError and (
            (module == "jmespath.functions" and operation in ("_func_ceil", "_func_floor"))
            or (
                in_to_string
                and module == "json.encoder"
                and operation == "iterencode"
                and str(error).startswith("Exceeds the limit")
            )
        )
    return False
