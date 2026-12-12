"""Just enough of ComfyUI's V3 node API to import ``sparkray_nodes.nodes`` without ComfyUI or torch.

It records what the nodes declare; it does not reproduce ComfyUI's behaviour. Installed only
when the real modules are absent.
"""

from __future__ import annotations

import sys
import types
from typing import Any


class _Declared:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs


class _Socket:
    Input = _Declared
    Output = _Declared


class _NodeOutput:
    def __init__(self, *values: Any) -> None:
        self.values = values


class ComfyNode:
    hidden = None

    @classmethod
    def GET_SCHEMA(cls) -> Any:  # noqa: N802 - ComfyUI's name
        return cls.define_schema()


class ExecutionBlocker:
    def __init__(self, message: Any) -> None:
        self.message = message


def _module(name: str, **attributes: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    return module


def install() -> None:
    try:
        import comfy_api.latest  # noqa: F401
    except ImportError:
        io = types.SimpleNamespace(
            Custom=lambda name: type(name, (_Socket,), {}),
            Image=_Socket,
            Video=_Socket,
            Audio=_Socket,
            Mask=_Socket,
            Int=_Socket,
            Float=_Socket,
            String=_Socket,
            Boolean=_Socket,
            Combo=_Socket,
            Autogrow=types.SimpleNamespace(Input=_Declared, TemplatePrefix=_Declared),
            ControlAfterGenerate=types.SimpleNamespace(fixed="fixed", randomize="randomize"),
            NumberDisplay=types.SimpleNamespace(slider="slider"),
            Hidden=types.SimpleNamespace(unique_id="unique_id"),
            Schema=_Declared,
            NodeOutput=_NodeOutput,
            ComfyNode=ComfyNode,
        )
        children = {
            ("comfy_api", "latest"): {"io": io, "ComfyExtension": object},
            ("comfy", "model_management"): {"throw_exception_if_processing_interrupted": lambda: None},
            ("comfy_execution", "graph_utils"): {"ExecutionBlocker": ExecutionBlocker},
        }
        for (parent, child), attributes in children.items():
            package = sys.modules.setdefault(parent, _module(parent))
            module = _module(f"{parent}.{child}", **attributes)
            setattr(package, child, module)
            sys.modules[f"{parent}.{child}"] = module
    try:
        import torch  # noqa: F401
    except ImportError:
        # media.py converts tensors; the tests only run nodes whose outputs are text.
        sys.modules.setdefault("sparkray_nodes.media", _module("sparkray_nodes.media"))
