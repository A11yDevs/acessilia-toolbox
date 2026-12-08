"""Stable logger names for the capability execution path.

The executor was split into focused modules, but deployments may filter or
alert on ``acessilia_toolbox.core.executor``. Keep that name in one place so a
new module or a rename cannot silently change the observable logger.
"""

from __future__ import annotations

import logging

EXECUTOR_LOGGER = logging.getLogger("acessilia_toolbox.core.executor")
