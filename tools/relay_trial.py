"""Compatibility alias for the packaged experimental helper."""

import sys
from livolod import relay_trial as _module

sys.modules[__name__] = _module
