"""Business rules as versioned config (DP-1: policy decides). Edit the JSON, not code."""
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

POLICY_DIR = Path(__file__).parent


@lru_cache
def load_policy(name: str) -> dict[str, Any]:
    return json.loads((POLICY_DIR / f"{name}.json").read_text(encoding="utf-8"))
