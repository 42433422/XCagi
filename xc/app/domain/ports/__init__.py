"""
Domain ports — DDD 端口层，定义领域层与外部基础设施的契约接口
"""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate, ParamSpec, TypeVar, cast

_P = ParamSpec("_P")
_R = TypeVar("_R")
_C = TypeVar("_C")


def component_method(
    component: str, method: Callable[Concatenate[_C, _P], _R]
) -> Callable[Concatenate[object, _P], _R]:
    """Expose only the named operation and inherit its signature and defaults."""
    @wraps(method)
    def forward(self: object, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        target = getattr(self, component)
        return cast(_R, getattr(target, method.__name__)(*args, **kwargs))

    return forward
