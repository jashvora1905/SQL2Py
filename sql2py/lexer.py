"""Phase 1 - Lexical analysis: SQL text -> list of tokens (uses `re`)."""
import re
from dataclasses import dataclass

from .errors import CompileError

# Reserved words. Words such as KEY, COLUMN, TO, VALUES, TABLE ... stay ordinary identifiers
# (the parser recognises them by context), so they can still be used as column names.
KEYWORDS = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "ASC", "DESC", "LIMIT", "OFFSET",
    "AND", "OR", "NOT", "IN", "BETWEEN", "LIKE", "IS", "NULL", "TRUE", "FALSE", "AS", "DISTINCT",
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "ON", "USING",
    "UNION", "INTERSECT", "EXCEPT", "ALL", "CASE", "WHEN", "THEN", "ELSE", "END", "WITH",
}

# Order matters: longer operators before shorter ones.
TOKEN_SPEC = [
    ("SKIP",    r"[ \t\r\n]+|--[^\n]*|/\*[\s\S]*?\*/"),
    ("BADCOMMENT", r"/\*"),      # a comment that never closes
    ("FLOAT",   r"\d+\.\d+"),
    ("INT",     r"\d+"),
    ("STRING",  r"'(?:[^']|'')*'"),
    ("QIDENT",  r'"[^"]+"|`[^`]+`'),
    ("IDENT",   r"[A-Za-z_][A-Za-z_0-9]*"),
    ("OP",      r"<=|>=|<>|!=|\|\||=|<|>|\+|-|\*|/|%"),
    ("LPAREN",  r"\("),
    ("RPAREN",  r"\)"),
    ("COMMA",   r","),
    ("SEMI",    r";"),
    ("DOT",     r"\."),
    ("BADSTR",  r"'"),          # an opening quote that never closes
]
MASTER = re.compile("|".join(f"(?P<{n}>{p})" for n, p in TOKEN_SPEC))


@dataclass
class Token:
    kind: str       # KEYWORD IDENT INT FLOAT STRING OP LPAREN RPAREN COMMA SEMI DOT EOF
    value: object   # keyword -> upper-case str, INT -> int, STRING -> unquoted str ...
    line: int
    col: int
    offset: int = 0
    end: int = 0
    quoted: bool = False

    @property
    def pos(self):
        return (self.line, self.col)

    def __str__(self):
        return f"{self.kind:<8} {self.value!r:<14} @ {self.line}:{self.col}"


def tokenize(source):
    tokens, pos, line, line_start = [], 0, 1, 0
    while pos < len(source):
        m = MASTER.match(source, pos)
        col = pos - line_start + 1
        if not m:
            raise CompileError("Lexical", f"Unexpected character {source[pos]!r}", (line, col))
        kind, text = m.lastgroup, m.group()
        if kind == "BADSTR":
            raise CompileError("Lexical", "Unterminated string literal", (line, col))
        if kind == "BADCOMMENT":
            raise CompileError("Lexical", "Unterminated comment", (line, col))
        if kind != "SKIP":
            a = dict(line=line, col=col, offset=pos, end=m.end())
            if kind == "IDENT" and text.upper() in KEYWORDS:
                tokens.append(Token("KEYWORD", text.upper(), **a))
            elif kind == "IDENT":
                tokens.append(Token("IDENT", text, **a))
            elif kind == "QIDENT":
                tokens.append(Token("IDENT", text[1:-1], quoted=True, **a))
            elif kind == "INT":
                tokens.append(Token("INT", int(text), **a))
            elif kind == "FLOAT":
                tokens.append(Token("FLOAT", float(text), **a))
            elif kind == "STRING":
                tokens.append(Token("STRING", text[1:-1].replace("''", "'"), **a))
            else:
                tokens.append(Token(kind, "<>" if text == "<>" else text, **a))
        newlines = text.count("\n")
        if newlines:
            line += newlines
            line_start = pos + text.rfind("\n") + 1
        pos = m.end()
    tokens.append(Token("EOF", "<end of query>", line, pos - line_start + 1, pos, pos))
    return tokens
