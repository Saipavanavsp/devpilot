"""Parsing Python source of a target repository."""

import ast
import warnings


def parse_python(text: str) -> ast.Module:
    """Like ast.parse, without printing warnings about someone else's code.

    Raises SyntaxError or ValueError if the text isn't valid Python.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(text)
