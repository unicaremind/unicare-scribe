class ApplicationError(ValueError):
    """Stable non-clinical code; transport adapters map status without leaking DB errors."""
    def __init__(self, code, status=409):
        self.code=code
        self.status=status
        super().__init__(code)
