"""Request bodies the API accepts. Responses are plain dicts built in repo.py."""
from pydantic import BaseModel, ConfigDict, Field, field_validator


class DecisionRequest(BaseModel):
    """Body for POST /approve and /reject. A reason is mandatory (MVP-2)."""
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=2000)
    actor: str = Field(default="pricing.manager", min_length=1, max_length=100)
    # sha256 the UI received with the detail. If the recommendation changed since,
    # the server refuses (409) so nobody approves something they did not see.
    shown_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("reason must be at least 3 characters")
        return v
