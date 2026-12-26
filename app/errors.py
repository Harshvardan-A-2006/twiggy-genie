class TwiggyError(Exception):
    """An expected refusal. REST turns it into a 4xx, MCP into a tool error, with the same code."""

    def __init__(self, code: str, message: str, status: int = 400, **details):
        super().__init__(message)
        self.code, self.message, self.status, self.details = code, message, status, details

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"
