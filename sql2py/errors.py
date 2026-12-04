"""Compiler error types shared by all phases."""


class CompileError(Exception):
    """An error raised by one phase of the compiler.

    phase : 'Lexical' | 'Syntax' | 'Semantic'
    pos   : (line, col), 1-based, or None
    """

    def __init__(self, phase, message, pos=None):
        super().__init__(message)
        self.phase = phase
        self.message = message
        self.pos = pos

    def format(self, source=None):
        where = f" (line {self.pos[0]}, col {self.pos[1]})" if self.pos else ""
        out = f"{self.phase} error{where}: {self.message}"
        if source and self.pos:
            lines = source.splitlines() or [""]
            line_no = min(self.pos[0], len(lines))
            out += f"\n  {lines[line_no - 1]}\n  {' ' * (self.pos[1] - 1)}^"
        return out

    __str__ = format


class SemanticErrors(CompileError):
    """Several semantic errors collected in one pass."""

    def __init__(self, errors):
        super().__init__("Semantic", f"{len(errors)} error(s)")
        self.errors = errors

    def format(self, source=None):
        return "\n".join(e.format(source) for e in self.errors)

    __str__ = format
