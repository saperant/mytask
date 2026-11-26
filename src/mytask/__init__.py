"""mytask: TaskML task lists for people and AI agents.

One task list file (Markdown dialect by convention, TaskML too), queried and
managed from the command line, served to AI agents over MCP, drawn as a Gantt
chart or dependency chart, and exported for reports.
"""

from mytask.util import MytaskError

__version__ = "0.1.0"

__all__ = ["MytaskError", "__version__"]
