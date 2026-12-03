"""Lexical JSON formatting only; never modify decoded answer or citation values."""


def escape_string_controls(raw: str):
    """Escape unescaped LF/CR/Tab inside strings, preserving every other character.

    An odd backslash already escapes the next character, even when invalid. Do
    not guess that character's meaning. Offsets refer to the original Unicode
    string. This pass does not claim that its result is valid JSON.
    """
    inside = escaped = False
    parts, positions = [], []
    counts = dict(LF=0, CR=0, TAB=0)
    controls = {'\n': ('LF', '\\n'), '\r': ('CR', '\\r'), '\t': ('TAB', '\\t')}
    for index, char in enumerate(raw):
        if not inside:
            parts.append(char)
            if char == '"':
                inside = True
        elif escaped:
            parts.append(char)
            escaped = False
        elif char == '\\':
            parts.append(char)
            escaped = True
        elif char == '"':
            parts.append(char)
            inside = False
        elif char in controls:
            kind, replacement = controls[char]
            parts.append(replacement)
            counts[kind] += 1
            positions.append(dict(type=kind, offset=index))
        else:
            parts.append(char)
    return ''.join(parts), counts, positions
