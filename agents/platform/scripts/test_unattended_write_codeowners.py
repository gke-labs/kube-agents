"""Tests for the CODEOWNERS rule of the unattended write permit (vcs_broker)."""

import inspect
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import credential_proxy
import providers
import vcs_broker
from workspace_paths import WorkspaceError

LOGIN = "kube-agents"
OTHER_OWNERS = "* @platform-admins @octo-org/reviewers docs@example.com\n"
ADAPTERS = {cls.name: cls for cls in providers.AVAILABLE}

# Characters outside printable ASCII, spelled by number so that this file holds none.
BYTE_ORDER_MARK = chr(0xFEFF)
KELVIN_SIGN = chr(0x212A)
NO_BREAK_SPACE = chr(0xA0)
NEXT_LINE = chr(0x85)
LINE_SEPARATOR = chr(0x2028)
PARAGRAPH_SEPARATOR = chr(0x2029)
E_ACUTE = chr(0xE9)
LONE_SURROGATE = chr(0xD800)

# The sizes of the two long inputs: one line of this many characters, and a
# file of this many bytes, the size limit that one forge documents.
LONG_LINE_CHARACTERS = 1_000_000
LARGE_FILE_BYTES = 3 * 1024 * 1024


def forge(kind, paths=None):
    """An object of that kind's adapter class with no ``__init__`` run. ``paths`` puts other paths on the object."""
    made = ADAPTERS[kind].__new__(ADAPTERS[kind])
    if paths is not None:
        made.codeowners_paths = paths
    return made


class Files:
    """A reader over a map of path to text, which records each path that it is asked for."""

    def __init__(self, files=None, fails=None):
        self.files = dict(files or {})
        self.fails = dict(fails or {})
        self.read = []

    def __call__(self, path):
        self.read.append(path)
        if path in self.fails:
            raise self.fails[path]
        return self.files.get(path)


class UnattendedWriteCodeownersRefusalTest(unittest.TestCase):
    """The CODEOWNERS half of row 13 of docs/designs/unattended-write-permit.md.

    ``unattended_write_codeowners_refusal`` reads the paths that the forge's
    adapter names, the login and the files that a reader gives it. No gate
    calls it yet.
    """

    refusal = staticmethod(vcs_broker.unattended_write_codeowners_refusal)
    paths = {name: cls.codeowners_paths for name, cls in ADAPTERS.items()}
    kind = vcs_broker.UNATTENDED_WRITE_CODEOWNERS_KIND_REFUSAL
    login = vcs_broker.UNATTENDED_WRITE_CODEOWNERS_LOGIN_REFUSAL
    unread = vcs_broker.UNATTENDED_WRITE_CODEOWNERS_UNREAD_REFUSAL
    character = vcs_broker.UNATTENDED_WRITE_CODEOWNERS_CHARACTER_REFUSAL
    named = vcs_broker.UNATTENDED_WRITE_CODEOWNERS_NAMED_REFUSAL

    def answer(self, text, kind="github", login=LOGIN):
        """The rule's answer for one file with ``text`` at the first path of the kind, and that path."""
        path = self.paths[kind][0]
        return self.refusal(forge(kind), login, Files({path: text})), path

    def test_each_adapter_kind_names_its_documented_paths(self):
        self.assertEqual(
            {
                "github": (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"),
                "gitlab": ("CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS"),
                "gitea": ("CODEOWNERS", "docs/CODEOWNERS", ".gitea/CODEOWNERS"),
                "bitbucket": (".bitbucket/CODEOWNERS",),
                "bitbucket-datacenter": (".bitbucket/CODEOWNERS",),
                "azure-devops": ("CODEOWNERS", ".azuredevops/CODEOWNERS"),
            },
            self.paths,
        )
        self.assertEqual(len(providers.AVAILABLE), len(self.paths))
        for cls in providers.AVAILABLE:
            with self.subTest(kind=cls.name):
                self.assertIsInstance(cls.codeowners_paths, tuple)
                self.assertTrue(cls.codeowners_paths)
                self.assertTrue(all(isinstance(path, str) and path for path in cls.codeowners_paths))
        # An adapter that the image gets later has the base class's empty
        # answer until it names its paths, and the rule refuses its
        # repositories until then.
        self.assertEqual((), providers.Forge.codeowners_paths)

    def test_the_five_reasons_differ_and_three_name_the_path(self):
        templates = (self.unread, self.character, self.named)
        texts = [self.kind, self.login, *(template.format(path="p") for template in templates)]
        self.assertEqual(5, len(set(texts)))
        for template in templates:
            self.assertIn("docs/CODEOWNERS", template.format(path="docs/CODEOWNERS"))

    def test_no_file_at_each_path_passes_and_each_path_is_read(self):
        for kind, paths in self.paths.items():
            with self.subTest(kind=kind):
                files = Files()
                self.assertIsNone(self.refusal(forge(kind), LOGIN, files))
                self.assertEqual(list(paths), files.read)

    def test_a_file_at_one_path_alone_that_names_the_login_refuses(self):
        # No file is at each other path: a repository can have its file at
        # the last path of the kind alone.
        for kind, paths in self.paths.items():
            for path in paths:
                with self.subTest(kind=kind, path=path):
                    files = Files({path: f"# owners\n*.yaml @platform-admins @{LOGIN}\n"})
                    self.assertEqual(self.named.format(path=path), self.refusal(forge(kind), LOGIN, files))

    def test_a_later_path_counts_where_an_earlier_file_names_other_owners(self):
        # A forge uses the first file that it finds. The file at a later path
        # is the one in use as soon as the earlier file is removed.
        for kind, paths in self.paths.items():
            for index, path in enumerate(paths[1:], start=1):
                with self.subTest(kind=kind, path=path):
                    files = Files({earlier: OTHER_OWNERS for earlier in paths[:index]})
                    files.files[path] = f"* @{LOGIN}\n"
                    self.assertEqual(self.named.format(path=path), self.refusal(forge(kind), LOGIN, files))

    def test_each_form_of_the_login_in_a_line_names_it(self):
        lines = {
            "the name with an @": f"* @{LOGIN}",
            "the name with the marking of an app": f"* @{LOGIN}[bot]",
            "another letter case": "* @Kube-Agents",
            "capitals, with the marking": "* @KUBE-AGENTS[BOT]",
            "behind other owners": f"*.go @octo-org/reviewers docs@example.com @{LOGIN}",
            "before other owners": f"*.go @{LOGIN} @platform-admins",
            "split by tabs": f"*.go\t@{LOGIN}\t@platform-admins",
            "a carriage return at the end of the line": f"* @{LOGIN}\r",
            "an indented line": f"   docs/ @{LOGIN}",
            "the default owners of a section": f"[Documentation] @{LOGIN}",
            "a suffix behind a colon": f"* @{LOGIN}:random(1)",
            "a comma behind the name": f"* @{LOGIN}, @platform-admins",
            "behind a longer name that holds the login": f"* @{LOGIN}-admin @my-{LOGIN} @{LOGIN}",
            # One forge takes an owner with no @ in front.
            "the name with no @": f".* {LOGIN}",
            "the name alone in the line": LOGIN,
            "the name as the first word": f"{LOGIN} @platform-admins",
            # One forge takes a backslash out and keeps the character behind it.
            "a backslash inside the name": ".* @kube\\-agents",
            "a backslash in front of each letter": ".* @" + "".join("\\" + letter for letter in LOGIN),
            "a backslash in front of the @": f".* \\@{LOGIN}",
            # A backslash is no character of a name where the line is read as it stands.
            "a backslash and a letter behind the name": f"* @{LOGIN}\\x",
            "a backslash and a longer name behind the name": f"* @{LOGIN}\\-admin",
            # Behind an @, a dot or a slash that ends the name is no part of
            # it: a forge that finds a mention by a pattern ends the name there.
            "a dot behind the name, at the end of the line": f"* @{LOGIN}.",
            "a dot behind the name, and then another owner": f"* @{LOGIN}. @platform-admins",
            "a slash behind the name, at the end of the line": f"* @{LOGIN}/",
            "a slash behind the name, and then another owner": f"* @{LOGIN}/ @platform-admins",
            "a dot and a slash behind the name": f"* @{LOGIN}./x",
            "two dots behind the name": f"* @{LOGIN}..x",
            "a backslash inside the name and a dot behind it": "* @kube\\-agents.",
            "two @ in front": f"* @@{LOGIN}",
            "the name in quotes": f'* @"{LOGIN}"',
            # The rule refuses more here, and never less.
            "the local part of an email": f"* {LOGIN}@corp.example",
            "the domain of an email": f"* ops@{LOGIN}",
            "behind a comment mark later in the line": f"* @platform-admins # was @{LOGIN}",
            "a line with a blank in front of its comment mark": f" # @{LOGIN}",
            "a line with a tab in front of its comment mark": f"\t# {LOGIN}",
            # A carriage return alone ends no line for the rule.
            "a comment mark behind a carriage return in a line": f"*\r#x @{LOGIN}",
            "a comment line with a rule behind a carriage return": f"# the owners\r* @{LOGIN}",
            "a comment line with the name behind a carriage return": f"#x\r@{LOGIN}\r",
        }
        for label, line in lines.items():
            for kind in sorted(self.paths):
                with self.subTest(line=label, kind=kind):
                    answer, path = self.answer(f"# the owners\n{OTHER_OWNERS}{line}\n", kind)
                    self.assertEqual(self.named.format(path=path), answer)
                    # The same line as the last line, with no line feed behind it.
                    answer, path = self.answer(line, kind)
                    self.assertEqual(self.named.format(path=path), answer)

    def test_each_spelling_of_the_login_of_the_credential_is_compared(self):
        for login in (LOGIN, f"{LOGIN}[bot]", "Kube-Agents", "KUBE-AGENTS[bot]", "Kube-Agents[bot]", f"  {LOGIN}\n"):
            for owner in (f"@{LOGIN}", f"@{LOGIN}[bot]", "@Kube-Agents", LOGIN):
                with self.subTest(login=login, owner=owner):
                    answer, path = self.answer(f"* {owner}\n", "gitea", login)
                    self.assertEqual(self.named.format(path=path), answer)

    def test_a_file_that_does_not_name_the_login_passes(self):
        texts = {
            "an empty file": "",
            "line feeds only": "\n\n\n",
            "other owners": OTHER_OWNERS,
            "a comment line": f"# @{LOGIN} was an owner\n{OTHER_OWNERS}",
            "a comment line with no blank": f"#{LOGIN}\n",
            "a comment line as the last line, with no line feed": f"{OTHER_OWNERS}# {LOGIN}",
            "a comment line with a carriage return at its end": f"# @{LOGIN}\r\n{OTHER_OWNERS}",
            "a comment line behind a byte order mark": f"{BYTE_ORDER_MARK}# @{LOGIN}\n{OTHER_OWNERS}",
            "a comment line with letters outside ASCII": f"# propri{E_ACUTE}taire @{LOGIN}\n{OTHER_OWNERS}",
            "a team under the login's name": f"* @{LOGIN}/platform\n",
            "a team with the login's name": f"* @octo-org/{LOGIN}\n",
            "a team of a teams file": f"* @teams/{LOGIN}\n",
            "a reviewer group": f"* @reviewer-group/{LOGIN}\n",
            "the domain of an email with more behind it": f"* ops@{LOGIN}.example\n",
            "the login inside a longer name, at its start": f"* @{LOGIN}-admin\n",
            "the login inside a longer name, at its end": f"* @my-{LOGIN}\n",
            "the login with a digit behind it": f"* @{LOGIN}2\n",
            "the login with a letter in front of it": f"* @x{LOGIN}\n",
            "the login with a dot and more behind it": f"* @{LOGIN}.dev\n",
            "the login with a dot and more in front of it": f"* x.{LOGIN}\n",
            "the login with a line under it and more": f"* @{LOGIN}_x\n",
            "the login as a folder of a path": f"{LOGIN}/ @platform-admins\n",
            "the login as a file pattern of a path": f"{LOGIN}.* @platform-admins\n",
            "the login with a dot and a line behind it": f"* @{LOGIN}.-x\n",
            "a part of the login": "* @kube @agents\n",
        }
        for label, text in texts.items():
            for kind in sorted(self.paths):
                with self.subTest(text=label, kind=kind):
                    files = Files({self.paths[kind][0]: text})
                    self.assertIsNone(self.refusal(forge(kind), LOGIN, files))
                    self.assertEqual(list(self.paths[kind]), files.read)

    def test_a_line_with_a_character_outside_printable_ascii_refuses(self):
        # A forge can fold a letter outside ASCII onto an ASCII letter, and
        # can end a line or a blank at another character than the rule does.
        # The rule cannot say what such a line names, so it refuses.
        lines = {
            "a letter that lowers to an ASCII letter in the name": f".* @{KELVIN_SIGN}ube-agents",
            "a letter outside ASCII in a path": f"docs/caf{E_ACUTE}/ @platform-admins",
            "a no-break space in front of a comment mark": f"{NO_BREAK_SPACE}#y @{LOGIN}",
            "a unit separator in front of a comment mark": f"\x1f#y @{LOGIN}",
            "a vertical tab in the line": f"* \x0b#x @{LOGIN}",
            "a form feed in the line": f"docs/x\x0c#y @{LOGIN}",
            "a file separator in the line": f"docs/x\x1c#y @{LOGIN}",
            "a group separator in the line": f"docs/x\x1d#y @{LOGIN}",
            "a record separator in the line": f"docs/x\x1e#y @{LOGIN}",
            "a next line character in the line": f"docs/x{NEXT_LINE}#y @{LOGIN}",
            "a line separator in the line": f"docs/x{LINE_SEPARATOR}#y @{LOGIN}",
            "a paragraph separator in the line": f"docs/x{PARAGRAPH_SEPARATOR}#y @{LOGIN}",
            "a NUL character": "* @platform\x00admins",
            "a delete character": "* @platform\x7fadmins",
            "a lone surrogate": f"* @platform{LONE_SURROGATE}admins",
            "a byte order mark that is not at the start of the text": f"{BYTE_ORDER_MARK}# x",
            # A line break character in a comment line: the part behind it can
            # be a line of its own for a forge, so the line is read.
            "a comment line with a form feed": f"# the owners\x0c* @{LOGIN}",
            "a comment line with a line separator": f"# the owners{LINE_SEPARATOR}* @{LOGIN}",
            "a comment line with a next line character": f"# the owners{NEXT_LINE}* @{LOGIN}",
        }
        for label, line in lines.items():
            with self.subTest(line=label):
                answer, path = self.answer(f"{OTHER_OWNERS}{line}\n")
                self.assertEqual(self.character.format(path=path), answer)

    def test_a_byte_order_mark_at_the_start_of_the_text_is_taken_off(self):
        answer, path = self.answer(f"{BYTE_ORDER_MARK}* @{LOGIN}\n")
        self.assertEqual(self.named.format(path=path), answer)
        answer, path = self.answer(f"{BYTE_ORDER_MARK}{LOGIN}\n")
        self.assertEqual(self.named.format(path=path), answer)
        answer, _ = self.answer(f"{BYTE_ORDER_MARK}# @{LOGIN}\n{OTHER_OWNERS}")
        self.assertIsNone(answer)
        # Only one, and only at the start.
        answer, path = self.answer(f"{BYTE_ORDER_MARK}{BYTE_ORDER_MARK}# @{LOGIN}\n")
        self.assertEqual(self.character.format(path=path), answer)
        answer, path = self.answer(f"{OTHER_OWNERS}{BYTE_ORDER_MARK}# @{LOGIN}\n")
        self.assertEqual(self.character.format(path=path), answer)

    def test_a_long_line_and_a_large_file_get_their_answer(self):
        # The rule runs no pattern on the text of a file: its time grows with
        # the size of the text and not with its square. These inputs made the
        # first form of the rule run for minutes. No clock limit is here; the
        # test runner's own limit is the backstop.
        brackets = "[" * LONG_LINE_CHARACTERS
        for label, text in (
            ("one line of brackets", brackets),
            ("a name with a long line of brackets behind it", f"* @{brackets}"),
            ("the login with a long line of brackets behind it", f"* @other{brackets}\n"),
        ):
            with self.subTest(text=label):
                answer, _ = self.answer(text)
                self.assertIsNone(answer)
        answer, path = self.answer(f"* @{LOGIN}{brackets}\n")
        self.assertEqual(self.named.format(path=path), answer)
        word = "@a[ "
        words = word * (LARGE_FILE_BYTES // len(word))
        self.assertEqual(LARGE_FILE_BYTES, len(words))
        for label, text in (("one line", words), ("a line for each word", words.replace(" ", "\n"))):
            with self.subTest(text=label):
                answer, _ = self.answer(text)
                self.assertIsNone(answer)
                answer, path = self.answer(text, login="a")
                self.assertEqual(self.named.format(path=path), answer)
        # A login of one letter that the file holds only inside longer names.
        answer, _ = self.answer("aa" * (LARGE_FILE_BYTES // 2), login="a")
        self.assertIsNone(answer)

    def test_a_read_that_fails_refuses(self):
        failures = {
            "no pinned base branch": WorkspaceError("no base branch is pinned for the repository", status=409, code="NO_PINNED_BASE"),
            "a clone that failed": subprocess.CalledProcessError(128, ["git", "fetch"]),
            "a file over the size limit": ValueError("larger than the limit"),
            "a file that is not text": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            "a file system error": OSError("read failed"),
            "any other error": RuntimeError("not read"),
        }
        for kind, paths in self.paths.items():
            for index, path in enumerate(paths):
                for label, failure in failures.items():
                    with self.subTest(kind=kind, path=path, failure=label):
                        # No file at each earlier path, and a clean file at each later one.
                        files = Files({later: OTHER_OWNERS for later in paths[index + 1 :]}, {path: failure})
                        self.assertEqual(self.unread.format(path=path), self.refusal(forge(kind), LOGIN, files))

    def test_a_failed_read_and_a_file_that_names_the_login_both_refuse(self):
        first, second = self.paths["github"][:2]
        failure = OSError("read failed")
        names = f"* @{LOGIN}\n"
        self.assertEqual(
            self.unread.format(path=first),
            self.refusal(forge("github"), LOGIN, Files({second: names}, {first: failure})),
        )
        self.assertEqual(
            self.named.format(path=first),
            self.refusal(forge("github"), LOGIN, Files({first: names}, {second: failure})),
        )

    def test_an_answer_of_the_reader_that_is_no_text_refuses(self):
        path = self.paths["bitbucket-datacenter"][0]
        for answer in (b"* @platform-admins\n", 0, False, ["* @platform-admins"], ("* @platform-admins", "", "abc123"), object()):
            with self.subTest(answer=repr(answer)):
                files = Files({path: answer})
                self.assertEqual(self.unread.format(path=path), self.refusal(forge("bitbucket-datacenter"), LOGIN, files))

    def test_a_login_that_the_rule_cannot_compare_refuses(self):
        logins = {
            "an empty login": "",
            "white space": "  \n",
            "no login": None,
            "a number": 7,
            "bytes": b"kube-agents",
            "the account id of Bitbucket Cloud": "{6f2c1d1e-0b7a-4e52-9d3c-2a1b3c4d5e6f}",
            "a marking and no name": "[bot]",
            "a name with a space": "kube agents",
            "an email": "kube-agents@example.com",
            "a name with an @ in front": f"@{LOGIN}",
            "a name with a backslash": "kube\\-agents",
            "a name outside ASCII": f"{KELVIN_SIGN}ube-agents",
        }
        for kind, paths in self.paths.items():
            for label, login in logins.items():
                with self.subTest(kind=kind, login=label):
                    # Each file names other owners: only the login refuses.
                    files = Files({path: OTHER_OWNERS for path in paths})
                    self.assertEqual(self.login, self.refusal(forge(kind), login, files))
                    self.assertEqual([], files.read)

    def test_an_adapter_with_no_paths_refuses(self):
        answers = {
            "the base class's empty answer": (),
            "a list of paths, not a tuple": [".github/CODEOWNERS"],
            "one path as a text": ".github/CODEOWNERS",
            "a path that is no text": (".github/CODEOWNERS", None),
            "a path that is bytes": (b".github/CODEOWNERS",),
            "an empty path": ("CODEOWNERS", ""),
            "an answer that is a stand-in": mock.Mock(),
            "an answer that is a number": 7,
        }
        # The rule reads the paths of the adapter class, so the answer is on
        # the class for the time of the call. The answer is also on the
        # object, which the rule does not read.
        for label, paths in answers.items():
            for kind in sorted(ADAPTERS):
                with self.subTest(paths=label, kind=kind):
                    files = Files()
                    with mock.patch.object(ADAPTERS[kind], "codeowners_paths", paths):
                        self.assertEqual(self.kind, self.refusal(forge(kind, paths), LOGIN, files))
                    self.assertEqual([], files.read)

    def test_what_is_no_adapter_object_refuses(self):
        # The class of the forge must be exactly an adapter of the image, as
        # the forge rule of the permit asks. The class test comes first: the
        # rule reads no paths of an object here or of its class, also where
        # the read raises.
        paths = self.paths["github"]
        subclasses = [type(f"Local{cls.__name__}", (cls,), {}) for cls in providers.AVAILABLE]

        class PathsThatRaise:
            @property
            def codeowners_paths(self):
                raise RuntimeError("the paths of an object that is no adapter object were read")

        class KindWithPathsThatRaise(type):
            @property
            def codeowners_paths(cls):
                raise RuntimeError("the paths of a class that is no adapter class were read")

        class ClassPathsThatRaise(metaclass=KindWithPathsThatRaise):
            pass

        not_known = {
            "an object whose paths raise when they are read": PathsThatRaise(),
            "an object of a class whose paths raise when they are read": ClassPathsThatRaise(),
            "a bare object with paths": types.SimpleNamespace(codeowners_paths=paths),
            "an object with a name and paths": types.SimpleNamespace(name="github", codeowners_paths=paths),
            "a stand-in": mock.Mock(codeowners_paths=paths),
            "an object of the base class": providers.Forge.__new__(providers.Forge),
            "an adapter class, not an object of it": providers.AVAILABLE[0],
            "no forge": None,
            "the name alone": "github",
            **{f"an object of a subclass of {sub.__name__}": sub.__new__(sub) for sub in subclasses},
            # A stand-in that gives an adapter class as its __class__.
            **{f"a stand-in for {cls.__name__}": mock.Mock(spec=cls, codeowners_paths=paths) for cls in providers.AVAILABLE},
        }
        for label, value in not_known.items():
            with self.subTest(forge=label):
                files = Files({path: f"* @{LOGIN}\n" for path in paths})
                self.assertEqual(self.kind, self.refusal(value, LOGIN, files))
                self.assertEqual([], files.read)

    def test_the_class_of_the_forge_is_compared_by_identity(self):
        # The class of the forge is compared by identity with each adapter
        # class: a class that is none of them is refused, whatever it has in
        # common with one. The class of each object here has the adapter's
        # paths, so only the class test refuses.
        for adapter in providers.AVAILABLE:
            with self.subTest(kind=adapter.name):
                metaclass = type(
                    "Kind",
                    (type,),
                    {"__eq__": lambda cls, other: True, "__hash__": lambda cls, adapter=adapter: hash(adapter)},
                )
                other = metaclass(
                    adapter.__name__,
                    (),
                    {
                        "name": adapter.name,
                        "codeowners_paths": adapter.codeowners_paths,
                        "__module__": adapter.__module__,
                        "__qualname__": adapter.__qualname__,
                    },
                )
                self.assertIsNot(other, adapter)
                self.assertIn(other, providers.AVAILABLE)
                self.assertIn(other, frozenset(providers.AVAILABLE))
                self.assertEqual(
                    (adapter.__module__, adapter.__qualname__), (other.__module__, other.__qualname__)
                )
                self.assertEqual(adapter.codeowners_paths, other().codeowners_paths)
                files = Files({path: f"* @{LOGIN}\n" for path in adapter.codeowners_paths})
                self.assertEqual(self.kind, self.refusal(other(), LOGIN, files))
                self.assertEqual([], files.read)
                # An object of the base class of the adapters, with the
                # adapter's paths on that class for the time of the call: its
                # class is none of the adapters.
                base = providers.Forge.__new__(providers.Forge)
                self.assertTrue(issubclass(adapter, type(base)))
                files = Files({path: f"* @{LOGIN}\n" for path in adapter.codeowners_paths})
                with mock.patch.object(providers.Forge, "codeowners_paths", adapter.codeowners_paths):
                    self.assertEqual(self.kind, self.refusal(base, LOGIN, files))
                self.assertEqual([], files.read)
                # The control: an object of the adapter class itself is read.
                files = Files()
                self.assertIsNone(self.refusal(forge(adapter.name), LOGIN, files))
                self.assertEqual(list(adapter.codeowners_paths), files.read)

    def test_the_paths_are_read_from_the_adapter_class(self):
        # An object of an adapter class that has other paths on it. The rule
        # reads each path of the class, and no other path.
        other_paths = ("other/CODEOWNERS",)
        for adapter in providers.AVAILABLE:
            own = adapter.codeowners_paths
            made = forge(adapter.name, other_paths)
            self.assertIs(adapter, type(made))
            self.assertEqual(other_paths, made.codeowners_paths)
            self.assertTrue(set(own).isdisjoint(other_paths))
            for path in own:
                with self.subTest(kind=adapter.name, path=path):
                    files = Files({path: f"* @{LOGIN}\n"})
                    self.assertEqual(self.named.format(path=path), self.refusal(made, LOGIN, files))
                    self.assertNotIn(other_paths[0], files.read)
            with self.subTest(kind=adapter.name, files="none"):
                files = Files()
                self.assertIsNone(self.refusal(made, LOGIN, files))
                self.assertEqual(list(own), files.read)
            # The other direction: the class has no paths for the time of the
            # call, and the object has the adapter's paths.
            with self.subTest(kind=adapter.name, paths="on the object alone"):
                files = Files({path: f"* @{LOGIN}\n" for path in own})
                with mock.patch.object(adapter, "codeowners_paths", ()):
                    self.assertEqual(self.kind, self.refusal(forge(adapter.name, own), LOGIN, files))
                self.assertEqual([], files.read)
            # A value on the object that the rule does not take as paths.
            # The rule reads the paths of the class: with no file there, the
            # object passes.
            for label, value in {"an empty tuple": (), "a list": list(own), "a number": 7}.items():
                with self.subTest(kind=adapter.name, value_on_the_object=label):
                    files = Files()
                    self.assertIsNone(self.refusal(forge(adapter.name, value), LOGIN, files))
                    self.assertEqual(list(own), files.read)

    def test_a_stub_of_the_registry_refuses(self):
        # The registry gives a stub for a host that it has a name for and no
        # credential. The stub has the name of the kind and the base class's
        # empty paths.
        for name in sorted(ADAPTERS):
            with self.subTest(name=name):
                stub = providers.StubForge(name, (f"{name}.example",), "pull request", ["a credential"])
                self.assertEqual((), stub.codeowners_paths)
                files = Files()
                self.assertEqual(self.kind, self.refusal(stub, LOGIN, files))
                self.assertEqual([], files.read)
                # With the adapter's paths on the class of the stub, its class
                # still refuses.
                with mock.patch.object(providers.StubForge, "codeowners_paths", ADAPTERS[name].codeowners_paths):
                    self.assertEqual(self.kind, self.refusal(stub, LOGIN, files))
                self.assertEqual([], files.read)

    def test_nothing_calls_the_rule_yet(self):
        # A count of the call text in these two modules: a comment with that
        # text counts too. The change that makes the gate read the permit adds
        # the first call. It removes this test, and it changes the words "no
        # route calls the rule yet" of the conformance row and of its README
        # cell, and the last paragraph of the function's docstring.
        call = "unattended_write_codeowners_refusal("
        self.assertEqual(1, inspect.getsource(vcs_broker).count(call))
        self.assertEqual(0, inspect.getsource(credential_proxy).count(call))


if __name__ == "__main__":
    unittest.main()
