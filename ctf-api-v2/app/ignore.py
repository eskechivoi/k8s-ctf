""".dockerignore, read as Docker reads it."""
import os
import posixpath
import re

from .archive import read_text


def pattern(text):
    """A path pattern of Docker («*» stays in its folder, «**» does not) as a regular expression, also for what is inside."""
    out, i = "", 0
    while i < len(text):
        if text.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif text.startswith("**", i):
            out, i = out + ".*", i + 2
        else:
            out, i = out + {"*": "[^/]*", "?": "[^/]"}.get(text[i], re.escape(text[i])), i + 1
    return re.compile(out + r"(?P<inside>/.*)?\Z", re.S)


def ignored(context, dockerfile=None):
    """A function that says whether a path of the context never reaches the build."""
    own = f"{dockerfile}.dockerignore" if dockerfile else ""
    rules = []
    for line in read_text(own if own and os.path.isfile(own) else os.path.join(context, ".dockerignore")).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keep = line.startswith("!")
            rules.append((keep, pattern(posixpath.normpath(line.lstrip("!").strip().lstrip("/")))))

    def check(path):
        # The last line that matches decides.
        return not next((keep for keep, rule in reversed(rules) if rule.match(path)), True)

    return check
