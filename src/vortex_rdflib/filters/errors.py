"""What an expression that has no value evaluates to."""


class _Error:
    __slots__ = ()

    def __repr__(self) -> str:
        return "ERROR"


#: A type error, or any other error of an expression (§17.2).
ERROR = _Error()
