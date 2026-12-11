"""
Per-request storage for attributes of objects shared by the whole process.

The app and the authentication service are built once per process. Under a
threaded worker, an attribute set on them by one request can be read by
another one running at the same time. `RequestScoped` keeps such an attribute
per instance and per request while `Router.dispatch` runs, and as a plain
instance attribute anywhere else (background threads, workers, tests).
"""

from contextvars import ContextVar, Token
from typing import Any, Callable, Dict, Optional, Tuple

# Keyed by (id(instance), attribute name). The instance is kept in the value so
# its id cannot be reused by another object while the request is running.
_Scope = Dict[Tuple[int, str], Tuple[object, Any]]

_scope: ContextVar[Optional[_Scope]] = ContextVar("rinzler_request_scope", default=None)


def begin_request() -> Token:
    """Opens an empty scope for the request running in the current context."""
    return _scope.set({})


def end_request(token: Token) -> None:
    """Closes the scope opened by `begin_request`."""
    _scope.reset(token)


class RequestScoped:
    """
    Data descriptor for an attribute that must not leak between requests.

    Inside a request, each instance starts from `default_factory()` and only
    sees what that request set. Outside a request it is an ordinary instance
    attribute. Writes inside a request also update the instance attribute, so
    code reading it outside a request behaves as it did before this existed.
    """

    def __init__(self, default_factory: Callable[[], Any]):
        self.default_factory = default_factory
        self.name = ""
        self.storage = ""

    def __set_name__(self, owner, name: str):
        self.name = name
        self.storage = f"_rinzler_{name}"

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self

        scope = _scope.get()
        if scope is None:
            if self.storage not in obj.__dict__:
                obj.__dict__.setdefault(self.storage, self.default_factory())
            return obj.__dict__[self.storage]

        key = (id(obj), self.name)
        if key not in scope:
            scope.setdefault(key, (obj, self.default_factory()))
        return scope[key][1]

    def __set__(self, obj, value: Any):
        obj.__dict__[self.storage] = value
        scope = _scope.get()
        if scope is not None:
            scope[(id(obj), self.name)] = (obj, value)
