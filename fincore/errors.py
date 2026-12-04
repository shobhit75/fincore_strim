class LedgerError(Exception):
    """Domain error. `code` mirrors the TypeScript LedgerError codes."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"[{self.code}] {self.message}"
