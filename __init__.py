"""SparkRay for ComfyUI: every SparkRay image, video and audio model as a node."""

from .sparkray_nodes.extension import comfy_entrypoint

WEB_DIRECTORY = "./web"

__all__ = ["WEB_DIRECTORY", "comfy_entrypoint"]
