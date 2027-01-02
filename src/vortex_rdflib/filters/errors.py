"""What an expression that has no value evaluates to."""


class _Sentinel:
    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return self.name


ERROR = _Sentinel("ERROR")


UNKNOWN = _Sentinel("UNKNOWN")
