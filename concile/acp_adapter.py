"""TEMPORARY compatibility path: `concile.acp_adapter` is `concile.providers.acp.adapter` (plan v1.1 task 3F).

The ACP client and adapter moved to `concile/providers/acp/`. Until `concile/agy_adapter.py` (task 3G) and the
remaining importers switch to the new path, this module aliases itself to the new module, so imports *and*
test patches (`concile.acp_adapter.subprocess`, `...find_acp_command`) reach the one implementation. Remove it
once nothing imports `concile.acp_adapter` any more (`grep -rn "concile.acp_adapter\\|import acp_adapter"`).
"""

import sys

from concile.providers.acp import adapter as _adapter

sys.modules[__name__] = _adapter
