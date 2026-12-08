"""Daily presale seat-map tracker: Avengers: Doomsday vs Dune: Part Three.

    from presale_tracker import Settings, run
    run(Settings())                       # discover (when due) + snapshot + report
"""
__version__ = "0.1.0"

from .config import Settings, trial_settings  # noqa: E402
from .pipeline import build_report, discover, plan, run, snapshot  # noqa: E402

__all__ = ["Settings", "trial_settings", "run", "discover", "snapshot", "plan", "build_report"]
