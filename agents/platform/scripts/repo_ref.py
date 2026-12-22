#!/usr/bin/env python3
"""repo_ref.py — one repository identity, parsed once and passed.

What this replaces
------------------
`owner/repo` used to be asserted in a handful of Python modules, each with its
own regex and its own way of saying no: some raised, some returned `None`, some
returned `False`. No module could see what another was asserting, so the shapes
drifted — `credential_proxy.is_valid_repository` accepted `acme/..` that every
other copy rejected, and `audit_report` matched the bare regex directly rather
than the validator wrapping it. `docs/designs/version-control-support.md` has the
census, under "Repository identity".

A `RepoRef` carries a host and an opaque path of arbitrary depth. The
two-segment rule is not an invariant of this module: it is a property of
GitHub, checked by the callers that need it (`github_slug` and friends below).
That split is what that section asks for, and it is
why a GitLab `group/subgroup/project` parses here and is refused only where a
GitHub slug is actually required.

Why it imports nothing but the standard library
-----------------------------------------------
`credential_proxy.py` is a caller and runs in the sidecar — the container that
holds the credentials, under a different UID from the agent. A validator on
that boundary must not pull in `gitops_workspace`, which shells `kubectl`.
Standard library only, and no module-level I/O.

On the host
-----------
A host is read only where the syntax states one: a scheme (`https://host/path`)
or an scp-style remote (`[user@]host:path`). A schemeless slash-path has no
host, because inferring one would read `my.org/repo` as a host and a
single-segment path — and `my.org` is a legal owner in the bare form the
operator writes through verbatim. The one exception is `KNOWN_HOSTS`: a
schemeless value whose first segment is a spelling of a forge this harness
knows does name that host, which is what keeps `github.com/owner/repo` working,
and what makes `gitlab.com/group/project` a gitlab.com project rather than a
GitHub owner called `gitlab.com`.

That exception is recorded rather than hidden. A ref carries `host_inferred`,
and the lift is the only thing that sets it, because the shorthand is right for
one kind of caller and wrong for another. A repository *registration* is a
value a person configured, and `github.com/o/r` is exactly the shorthand they
type. A *git remote* is a value git produced, and git produces no such thing:
`git remote add origin github.com/acme/toolkit` is accepted, but as a relative
local path, not a GitHub URL. A caller reading a remote therefore wants
`host_stated`, and `github_token_refresh.github_repo_from_remote` is the one
that does — otherwise a directory path in a `.git/config` the sandbox controls
would mint an installation token for whatever org it named.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Upper bound on the whole input, applied before parsing — so it bounds a URL
#: or an scp remote, not only the `owner/name` that comes out. Untrusted input
#: reaches `credential_proxy.is_valid_repository`, and a bound keeps the segment
#: scan linear in something small. 256 is the value that validator already
#: enforced, kept rather than raised: a GitHub clone URL runs to about forty
#: characters and the same URL carrying a fine-grained token to about a hundred
#: and forty, so nothing legitimate is near it.
MAX_REPO_LENGTH = 256

#: One path segment. This character class is the one every validator this
#: module replaces already agreed on; it is matched with `fullmatch` against a
#: single group rather than as adjacent `+` groups around a separator, so it
#: cannot be forced into polynomial backtracking.
SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]+")

#: scp-like remote syntax — `[user@]host:path` — which is not a URL, so the
#: host has to be split off before it can be compared to anything.
SCP_REMOTE_RE = re.compile(r"^(?:[^/@]+@)?(?P<host>[^/:]+):(?P<path>.+)$")

SCHEME_SEPARATOR = "://"
PATH_SEPARATOR = "/"
GIT_SUFFIX = ".git"

#: Segments that are a filesystem instruction rather than a name. The character
#: class permits "." and "-", so it matches ".." as happily as a real name.
#: `.git` addresses a clone's own git directory, and is no repository name.
TRAVERSAL_SEGMENTS = frozenset({".", "..", ".git"})

#: A leading dash makes `gh -R <slug>` parse the slug as a flag.
FLAG_PREFIX = "-"

#: Every spelling of GitHub that can appear in a remote this install produces.
#: `ssh.github.com` is GitHub's SSH-over-443 endpoint, which shows up in a clone
#: URL. A GitHub Enterprise Server host is not a spelling of github.com, so it
#: is absent: it is the install's declared GitHub host, which the broker's
#: registry and `gitops_workspace.github_host` know and this module does not.
GITHUB_HOSTS = frozenset({"github.com", "www.github.com", "ssh.github.com"})

#: The one spelling that appears in a repository *registration*, as opposed to a
#: git remote. `gitops_workspace` accepts only this one, and widening it would
#: change which entries an existing install's state ConfigMap resolves.
GITHUB_CANONICAL_HOST = "github.com"

#: A GitHub project is exactly `owner/name`. This is the per-provider rule §3 of
#: the design moves out of the shared parser, not a property of a repository.
GITHUB_PATH_DEPTH = 2

#: The default host of the GitLab provider. A self-managed instance's host is
#: the install's to declare and is not known here.
GITLAB_CANONICAL_HOST = "gitlab.com"

#: The one host of the Bitbucket Cloud provider. A Bitbucket Data Center host is
#: the install's to declare and is not known here.
BITBUCKET_CANONICAL_HOST = "bitbucket.org"

#: The default host of the Azure DevOps provider. A self-hosted Azure DevOps
#: Server host is the install's to declare and is not known here.
AZURE_DEVOPS_CANONICAL_HOST = "dev.azure.com"

#: Path segment Azure DevOps inserts into clone and web URLs:
#: `<org>/<project>/_git/<repo>` or `<org>/_git/<project>` (default repo).
AZURE_DEVOPS_GIT_SEGMENT = "_git"
AZURE_DEVOPS_GIT_PATH_DEPTH = 4
AZURE_DEVOPS_GIT_SEGMENT_INDEX = 2
AZURE_DEVOPS_DEFAULT_REPO_GIT_DEPTH = 3
AZURE_DEVOPS_DEFAULT_REPO_GIT_INDEX = 1

#: Hosts a schemeless value may name in its first segment — see "On the host".
#: Spelled out rather than aliased to `GITHUB_HOSTS`: this set is the shorthand
#: an operator types, not the set of remotes git can produce, and the two grow
#: for different reasons. Aliasing them would silently extend the schemeless
#: shortcut to every spelling added for a clone URL's sake.
#:
#: One entry per forge the harness serves, each its default host. A
#: self-managed host is not here: it is lifted by the broker's registry, which
#: knows the hosts this install configured, and `repo_ref.go` lifts it from the
#: forge it was declared on.
KNOWN_HOSTS = frozenset(
    {
        GITHUB_CANONICAL_HOST,
        GITLAB_CANONICAL_HOST,
        BITBUCKET_CANONICAL_HOST,
        AZURE_DEVOPS_CANONICAL_HOST,
    }
)

#: Hosted domains of non-Azure-DevOps forges, where `/_git/` is a literal path
#: segment (for example a GitLab subgroup named `_git`) rather than Azure DevOps
#: URL syntax.
NON_AZURE_DEVOPS_HOSTED_DOMAINS = GITHUB_HOSTS | frozenset(
    {
        GITLAB_CANONICAL_HOST,
        "www." + GITLAB_CANONICAL_HOST,
        BITBUCKET_CANONICAL_HOST,
        "www." + BITBUCKET_CANONICAL_HOST,
    }
)

#: Matches `forge.RepoUnparseable`, whose reason codes are operator-facing.
REASON_UNPARSEABLE = "GIT_REPO_UNPARSEABLE"


class RepoRefError(ValueError):
    """A value that does not name a repository, with a machine-readable reason.

    A `ValueError` rather than a `forge.ForgeError` because the sidecar imports
    this module and must not import `forge`. `forge` re-raises it as a
    `RepoUnparseable` so the reason code reaching an operator is unchanged.
    """

    def __init__(self, value: object, reason: str = REASON_UNPARSEABLE):
        super().__init__(f"{reason}: {value!r}")
        self.reason = reason
        self.value = value


@dataclass(frozen=True)
class RepoRef:
    """A parsed repository: a host, possibly empty, and a path of any depth."""

    host: str
    path: str
    #: Whether `host` is what the value's syntax said, or what the `KNOWN_HOSTS`
    #: lift supplied for a value that stated none. Both are `host` — the
    #: distinction exists because it is not always the same question. A
    #: *registration* is a value someone configured, where `github.com/o/r` is
    #: the shorthand the lift is for; a *git remote* is a value git produced,
    #: and git produces no such thing, so a caller reading one wants the host
    #: the syntax stated and nothing else. Defaulted so the only construction
    #: that sets it is the lift itself.
    host_inferred: bool = False

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.path.split(PATH_SEPARATOR))

    @property
    def is_github(self) -> bool:
        return self.host in GITHUB_HOSTS

    @property
    def host_stated(self) -> bool:
        """A host the value's own syntax named — a scheme or an scp remote."""
        return bool(self.host) and not self.host_inferred

    def __str__(self) -> str:
        return f"{self.host}{PATH_SEPARATOR}{self.path}" if self.host else self.path


def _safe_segment(segment: str) -> bool:
    """One path segment that is a name rather than an instruction."""
    return (
        SEGMENT_RE.fullmatch(segment) is not None
        and segment not in TRAVERSAL_SEGMENTS
        and not segment.startswith(FLAG_PREFIX)
    )


def is_safe_segment(segment: str) -> bool:
    """`_safe_segment`, for a caller that checks a segment it did not parse.

    A forge that narrows itself to path prefixes checks them with this, so a
    prefix it accepts is one `parse` could produce, and a prefix `parse` could
    never produce is refused where it is configured rather than matching
    nothing at request time.
    """
    return _safe_segment(segment)


def _trim(path: str) -> str:
    """Drop surrounding slashes and one trailing `.git`, in either order.

    The suffix is dropped only from a name: a `.git` that is a whole segment
    stays for `_safe_segment` to refuse, as the Go counterpart does.
    """
    path = path.strip(PATH_SEPARATOR)
    name = path[: -len(GIT_SUFFIX)] if path.endswith(GIT_SUFFIX) else path
    if name != path and name and not name.endswith(PATH_SEPARATOR):
        path = name
    return path.strip(PATH_SEPARATOR)


def _normalize_azure_devops_git_path(host: str, segments: list[str]) -> str:
    """Collapse Azure DevOps `/_git/` URL paths to canonical `<org>/<project>/<repo>`.

    Only runs when `host` is non-empty and not one of the other forges' hosted
    domains, so schemeless self-hosted paths (`ado.example.com/org/_git/proj`)
    reach the forge adapter intact and GitLab/Bitbucket `_git` subgroups are not
    rewritten.
    """
    if not host or host in NON_AZURE_DEVOPS_HOSTED_DOMAINS:
        return PATH_SEPARATOR.join(segments)
    if (
        len(segments) == AZURE_DEVOPS_GIT_PATH_DEPTH
        and segments[AZURE_DEVOPS_GIT_SEGMENT_INDEX] == AZURE_DEVOPS_GIT_SEGMENT
    ):
        return PATH_SEPARATOR.join(
            (segments[0], segments[1], segments[AZURE_DEVOPS_GIT_PATH_DEPTH - 1])
        )
    if (
        len(segments) == AZURE_DEVOPS_DEFAULT_REPO_GIT_DEPTH
        and segments[AZURE_DEVOPS_DEFAULT_REPO_GIT_INDEX] == AZURE_DEVOPS_GIT_SEGMENT
    ):
        project = segments[AZURE_DEVOPS_DEFAULT_REPO_GIT_DEPTH - 1]
        return PATH_SEPARATOR.join((segments[0], project, project))
    return PATH_SEPARATOR.join(segments)


def parse(value: object) -> RepoRef:
    """A `RepoRef` from a URL, an scp-style remote, or a bare path.

    Raises `RepoRefError` for anything else, including a path segment that is
    unsafe to hand to a CLI or use as a directory name. Depth is not checked
    here — a three-segment GitLab path is a valid `RepoRef`.
    """
    if not isinstance(value, str):
        raise RepoRefError(value)
    text = value.strip()
    if not text or len(text) > MAX_REPO_LENGTH:
        raise RepoRefError(value)

    if SCHEME_SEPARATOR in text:
        # The host from a real parse, never a substring search: both
        # `https://evil.example/github.com/o/r` and
        # `https://github.com.evil.example/o/r` contain "github.com".
        #
        # `urlsplit` raises a bare `ValueError` on a malformed bracket host --
        # `https://[::1/x`, `http://[abc]:x/a/b`, `https://a]b/c/d`. Converting
        # it here is what makes `try_parse`'s `None` contract true: every
        # caller of this module catches `RepoRefError` and nothing else, so an
        # escaping `ValueError` is a traceback out of a sweep that should have
        # skipped one entry.
        try:
            split = urlsplit(text)
            host, path = (split.hostname or ""), split.path
        except ValueError as error:
            raise RepoRefError(value) from error
        # A URL that names no host is refused here rather than falling through
        # to the shorthand lift below. `file:///github.com/o/r` splits to an
        # empty host and a path whose first segment is a known host, so the
        # lift would read it as a GitHub remote; `file:///gitlab.com/g/p` would
        # instead yield a hostless ref, which `providers.registry.resolve`
        # hands to the install's default forge -- the silent fallback this
        # module exists to remove. The lift is for a bare `github.com/o/r`, and
        # only the branch below produces one.
        if not host:
            raise RepoRefError(value)
    else:
        scp = SCP_REMOTE_RE.match(text)
        host, path = (scp.group("host"), scp.group("path")) if scp else ("", text)

    path = _trim(path)
    inferred = False
    if not host and PATH_SEPARATOR in path:
        first, _, rest = path.partition(PATH_SEPARATOR)
        # Trimmed again, so `github.com//o/r` reads as `https://github.com//o/r`
        # does rather than keeping an empty first segment. repo_ref.go agrees.
        rest = rest.strip(PATH_SEPARATOR)
        if first.lower() in KNOWN_HOSTS and rest:
            host, path, inferred = first, rest, True

    if not path:
        raise RepoRefError(value)
    segments = path.split(PATH_SEPARATOR)
    if not all(_safe_segment(s) for s in segments):
        raise RepoRefError(value)
    host_lower = host.lower()
    path = _normalize_azure_devops_git_path(host_lower, segments)
    return RepoRef(host=host_lower, path=path, host_inferred=inferred)


def try_parse(value: object) -> RepoRef | None:
    """`parse`, for the callers whose contract is `None` rather than an error."""
    try:
        return parse(value)
    except RepoRefError:
        return None


def github_slug(
    value: object,
    *,
    hosts: frozenset[str] = GITHUB_HOSTS,
    require_host: bool = False,
) -> str:
    """`owner/name` from a value that names a GitHub repository.

    `hosts` narrows which spellings count, because the callers disagree on
    purpose: a git remote may carry any of `GITHUB_HOSTS`, while a registered
    repository URL may carry only `GITHUB_CANONICAL_HOST`. `require_host`
    refuses the bare shorthand, which a remote never produces.
    """
    ref = parse(value)
    if ref.host:
        if ref.host not in hosts:
            raise RepoRefError(value)
    elif require_host:
        raise RepoRefError(value)
    if len(ref.segments) != GITHUB_PATH_DEPTH:
        raise RepoRefError(value)
    return ref.path


def try_github_slug(
    value: object,
    *,
    hosts: frozenset[str] = GITHUB_HOSTS,
    require_host: bool = False,
) -> str | None:
    """`github_slug`, for the callers whose contract is `None`."""
    try:
        return github_slug(value, hosts=hosts, require_host=require_host)
    except RepoRefError:
        return None


def is_github_slug(value: object) -> bool:
    """True for a bare `owner/name` that is safe to pass to a CLI.

    Bare only: a value carrying a host is not a slug, however well-formed. This
    is the allowlist shape, where the caller has already decided which
    repository it means and is checking that it may act on it.

    The value must already *be* the slug, not merely normalise to one.
    `parse` strips whitespace, surrounding slashes and a trailing `.git`, and a
    predicate that returned True about the normalised form would be answering a
    question about a string its caller does not hold: `is_valid_repository`
    guards the credential sidecar and its caller then execs
    `github_token_refresh.py` with the *original* value, which splits it on `/`
    and sends the left half to Minty as an org name. `" acme/toolkit\\n"` would
    reach the broker as `"  acme"`. Every caller here checks and then uses the
    raw string, so this is the one place that can refuse the difference.

    The owner slot may not be a spelling of GitHub's own host. `parse` lifts
    `github.com/acme` to a host and a one-segment path, so that shape fails the
    depth check on its own — but `www.github.com/acme` and `ssh.github.com/acme`
    are outside `KNOWN_HOSTS` by design (see "On the host") and read as an owner
    called `www.github.com`. That owner cannot exist, GitHub forbids a dot in a
    namespace, and treating it as one sends a hostname to Minty as an org name.
    Refusing all three spellings here is what makes the rule statable rather
    than an accident of which lifts `KNOWN_HOSTS` performs.
    """
    ref = try_parse(value)
    return (
        ref is not None
        and not ref.host
        and len(ref.segments) == GITHUB_PATH_DEPTH
        and ref.segments[0].lower() not in GITHUB_HOSTS
        and value == ref.path
    )
