"""TakeMerge — record in parts, publish as one."""

from .core import PRESETS, TakeMergeError, __version__, collect_parts, merge_parts

__all__ = ["PRESETS", "TakeMergeError", "__version__", "collect_parts", "merge_parts"]
