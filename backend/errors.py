"""Error type shared by every /api endpoint.

Every error response has the same shape:
{"error_code": "...", "message": "<Turkish text shown to the user>"}
"""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, error_code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code, "message": self.message}
