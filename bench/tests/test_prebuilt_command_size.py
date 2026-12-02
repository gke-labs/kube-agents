"""Each local-exec command of a prebuilt stack fits in one Linux argument.

Terraform's local-exec runs `interpreter + [command]`, so the whole rendered
command is one argument of one exec, and Linux refuses an argument longer than
MAX_ARG_STRLEN (32 pages, 131,072 bytes) with "argument list too long". A stack
that embeds a script as base64 in that command pays its full size for every
copy. This renders each heredoc command of a stack's main.tf with the real
contents in place of the files and scripts it embeds and holds it under the
limit. A reference whose definition embeds content (a file, base64, a heredoc,
a join) and that the test cannot resolve fails the test by name rather than
being counted short; any other value counts as OTHER_VALUE.

Run:  cd bench && python -m pytest -q tests/test_prebuilt_command_size.py
"""

from __future__ import annotations

import base64
import re
import textwrap
from pathlib import Path

import pytest

PREBUILT = Path(__file__).resolve().parents[1] / "tf" / "prebuilt"
# Linux's limit on one argument string, its NUL included (include/uapi/linux/binfmts.h:
# PAGE_SIZE * 32).
MAX_ARG_STRLEN = 131_072
# What a value that is not an embedded file or script renders to: longer than any
# name, path or number a stack passes.
OTHER_VALUE = "x" * 64

COMMAND_RE = re.compile(r"command\s*=\s*<<-?(\w+)\n(.*?)\n\s*\1\n", re.S)
HEREDOC_LOCAL_RE = re.compile(r"^\s*([a-z_0-9]+)\s*=\s*<<-?(\w+)\n(.*?)\n\s*\2\n", re.M | re.S)
FILE_B64_RE = re.compile(
    r'^\s*([a-z_0-9]+)\s*=\s*(?:base64encode\(file|filebase64)\("\$\{path\.module\}/([^"]+)"\)\)?', re.M
)
FILESET_B64_RE = re.compile(
    r'^\s*([a-z_0-9]+)\s*=\s*\[for \w+ in sort\(fileset\(path\.module, "([^"]+)"\)\) : base64encode\(file\(', re.M
)
LOCAL_B64_RE = re.compile(r"^\s*([a-z_0-9]+)\s*=\s*base64encode\(local\.([a-z_0-9]+)\)", re.M)
JOIN_RE = re.compile(r'^\s*([a-z_0-9]+)\s*=\s*join\(" ", local\.([a-z_0-9]+)\)', re.M)
# A trigger or local that copies another local (`script_b64 = local.plant_b64`).
COPY_RE = re.compile(r"^\s*([a-z_0-9]+)\s*=\s*local\.([a-z_0-9]+)\s*$", re.M)
STRING_LITERAL_RE = re.compile(r'"([^"]*)"')
VARIABLE_DEFAULT_RE = re.compile(r'variable "([a-z_0-9]+)"\s*\{[^}]*?default\s*=\s*"([^"]*)"', re.S)
PATH_VARIABLE_RE = re.compile(r"\$\{var\.([a-z_0-9]+)\}")

INLINE_LOCAL_B64_RE = re.compile(r"\$\{base64encode\(local\.([a-z_0-9]+)\)\}")
INLINE_JOIN_RE = re.compile(r'\$\{join\(" ", local\.([a-z_0-9]+)\)\}')
REFERENCE_RE = re.compile(r"\$\{(?:local|self\.triggers)\.([a-z_0-9]+)\}")
INTERPOLATION_RE = re.compile(r"\$\{[^}]*\}")
EMBED_WORDS = ("base64", "join(", "file(", "<<")

STACKS = sorted(p.parent for p in PREBUILT.glob("*/main.tf") if re.search(r"base64encode\(|filebase64\(|\bfile\(", p.read_text(encoding="utf-8")))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _embedded_file(stack: Path, rel: str, defaults: dict[str, str]) -> bytes:
    """The file a `file("${path.module}/<rel>")` reads: a variable in the path takes its
    default, and with no default the largest file of the pattern it allows."""
    unresolved = [name for name in PATH_VARIABLE_RE.findall(rel) if name not in defaults]
    rel = PATH_VARIABLE_RE.sub(lambda m: defaults.get(m.group(1), "*"), rel)
    if not unresolved:
        return (stack / rel).read_bytes()
    candidates = sorted((p for p in stack.glob(rel) if p.suffix != ".tf"), key=lambda p: p.stat().st_size)
    assert candidates, f"{stack.name}: no file matches {rel}"
    return candidates[-1].read_bytes()


def embedded_values(stack: Path) -> tuple[dict[str, str], dict[str, str]]:
    """(name -> what `${local.<name>}` or `${self.triggers.<name>}` renders to, heredoc locals)."""
    text = (stack / "main.tf").read_text(encoding="utf-8")
    variables = stack / "variables.tf"
    defaults = dict(VARIABLE_DEFAULT_RE.findall(variables.read_text(encoding="utf-8"))) if variables.exists() else {}
    heredocs = {name: textwrap.dedent(body) + "\n" for name, _, body in HEREDOC_LOCAL_RE.findall(text)}
    values = {name: _b64(_embedded_file(stack, rel, defaults)) for name, rel in FILE_B64_RE.findall(text)}
    lists = {name: [_b64(p.read_bytes()) for p in sorted(stack.glob(pattern))] for name, pattern in FILESET_B64_RE.findall(text)}
    for name, source in LOCAL_B64_RE.findall(text):
        if source in heredocs:
            values[name] = _b64(heredocs[source].encode())
    for name, source in JOIN_RE.findall(text):
        if source in lists:
            values[name] = " ".join(lists[source])
    values.update({f"list:{name}": " ".join(items) for name, items in lists.items()})
    values.update({name: body for name, body in heredocs.items() if name not in values})
    for name, source in COPY_RE.findall(text):
        if source in values:
            values.setdefault(name, values[source])
    return values, heredocs


def definition(text: str, name: str) -> str:
    """The whole expression a `name = ...` line starts, to where its brackets close."""
    m = re.search(rf"^\s*{name}\s*=\s*", text, re.M)
    if not m:
        return ""
    depth, end = 0, m.end()
    for end in range(m.end(), len(text)):
        ch = text[end]
        depth += ch in "([{"
        depth -= ch in ")]}"
        if ch == "\n" and depth <= 0:
            break
    return text[m.end():end]


LOCAL_REFERENCE_RE = re.compile(r"\blocal\.([a-z_0-9]+)")


def embeds(text: str, name: str, seen: frozenset[str] = frozenset()) -> bool:
    """Whether the definition of `name`, or of a local it names, embeds content."""
    expression = definition(text, name)
    if any(word in expression for word in ("base64", "file(", "<<")):
        return True
    return any(
        embeds(text, other, seen | {name}) for other in LOCAL_REFERENCE_RE.findall(expression) if other not in seen | {name}
    )


def unresolved_size(text: str, name: str) -> int | None:
    """What a reference the test cannot render costs: None when its definition, or a
    local it names, embeds content (it must be resolved instead), the joined literals
    and a value for each of them for a `join` over a literal list, else OTHER_VALUE."""
    expression = definition(text, name)
    if embeds(text, name):
        return None
    if expression.startswith("join("):
        return sum(len(literal) + len(OTHER_VALUE) for literal in STRING_LITERAL_RE.findall(expression))
    return len(OTHER_VALUE)


def rendered_commands(stack: Path) -> list[str]:
    text = (stack / "main.tf").read_text(encoding="utf-8")
    values, heredocs = embedded_values(stack)
    out = []
    for _, body in COMMAND_RE.findall(text):
        body = textwrap.dedent(body)
        body = INLINE_LOCAL_B64_RE.sub(lambda m: _b64(heredocs[m.group(1)].encode()) if m.group(1) in heredocs else m.group(0), body)
        body = INLINE_JOIN_RE.sub(lambda m: values.get(f"list:{m.group(1)}", m.group(0)), body)
        body = REFERENCE_RE.sub(lambda m: values.get(m.group(1), m.group(0)), body)
        left = [m for m in INTERPOLATION_RE.findall(body) if any(word in m for word in EMBED_WORDS)]
        left += [m.group(0) for m in REFERENCE_RE.finditer(body) if unresolved_size(text, m.group(1)) is None]
        body = REFERENCE_RE.sub(lambda m: "x" * (unresolved_size(text, m.group(1)) or 0), body)
        assert not left, f"{stack.name}: an embedded value the test cannot measure: {left}"
        out.append(INTERPOLATION_RE.sub(OTHER_VALUE, body))
    return out


def test_the_stacks_that_embed_a_script_are_found():
    assert len(STACKS) >= 2, STACKS
    assert PREBUILT / "unchanged-manifest-digest" in STACKS


@pytest.mark.parametrize("stack", STACKS, ids=lambda p: p.name)
def test_every_command_fits_in_one_argument(stack):
    commands = rendered_commands(stack)
    assert commands, f"{stack.name}: no local-exec command found"
    for index, command in enumerate(commands):
        size = len(command.encode())
        assert size < MAX_ARG_STRLEN, f"{stack.name} command {index}: {size:,} bytes, over Linux's {MAX_ARG_STRLEN:,}-byte argument limit"


def test_a_join_over_a_list_of_embedded_files_the_test_cannot_render_fails_by_name(tmp_path):
    """A join with another separator, or over a list built another way, is not measured
    as its separator: the reference fails by name."""
    (tmp_path / "a.txt").write_text("x" * 100, encoding="utf-8")
    (tmp_path / "main.tf").write_text(
        """locals {
  files = [for name in ["a.txt"] : base64encode(file("${path.module}/${name}"))]
  blob  = join("\\n", local.files)
}
resource "null_resource" "r" {
  provisioner "local-exec" {
    command = <<-EOT
      printf '%s' '${local.blob}'
    EOT
  }
}
""",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="cannot measure"):
        rendered_commands(tmp_path)

