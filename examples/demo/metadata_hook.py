"""Optional hook example. Prints metadata only; never approves or sends."""

import json
import sys

event = json.load(sys.stdin)
print(json.dumps({key: event[key] for key in ("sequence", "kind", "entity_id", "status", "timestamp")}))
