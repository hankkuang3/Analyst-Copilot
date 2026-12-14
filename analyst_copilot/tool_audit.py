from functools import wraps
import inspect
from typing import Any, Callable, TypeVar

from analyst_copilot.call_logger import record_tool_call

T = TypeVar("T")


def audited_tool(name: str) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Audit tool inputs, outputs, and failures when called inside a session."""

    def decorate(function: Callable[..., T]) -> Callable[..., T]:
        signature = inspect.signature(function)

        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> T:
            bound = signature.bind_partial(*args, **kwargs)
            inputs = {
                key: value
                for key, value in bound.arguments.items()
                if key not in {"self", "cls", "database"}
            }
            return record_tool_call(name, inputs, lambda: function(*args, **kwargs))

        return wrapped

    return decorate
