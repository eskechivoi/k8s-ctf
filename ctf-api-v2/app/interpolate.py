import re

VARIABLE = re.compile(
    r"(?P<esc>\$\$|\\\$)|\$(?:(?P<plain>[A-Za-z_]\w*)|\{(?P<name>[A-Za-z_]\w*)(?:(?P<op>:?[-+?])(?P<arg>(?:[^{}]|\{[^{}]*\})*))?\})"
)


def interpolate(text, values, missing=None):
    """Docker-style $VAR and ${VAR:-default}. Names with no value are added to `missing`."""

    def replace(m):
        if m["esc"]:
            return "$"
        name, op, arg = m["name"] or m["plain"], m["op"] or "", m["arg"] or ""
        value = values.get(name)
        present = value is not None and (value != "" or not op.startswith(":"))
        if op.endswith("+"):
            return arg if present else ""
        if present:
            return str(value)
        if op.endswith("-"):
            return interpolate(arg, values, missing)
        if missing is not None:
            missing.add(name)
        return ""

    return VARIABLE.sub(replace, text)
