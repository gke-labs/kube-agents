"""One row of the upgrade table has the commands for a rollback past the profile worker key.

After a rollback past the release that brings the profile worker key, two sets
of objects stay until a person deletes them: the auth callout's Role and
RoleBinding in the profile namespace, and the admission policy with its
binding. One row of the upgrade table gives the command for each. This test
takes the names from their sources (the two name suffixes in the operator's Go
code, and the objects of the policy file) and wants one row with both commands.

A row that no release has yet is a fragment in `docs/upgrade-pending/`. A
release moves the row into the upgrade page and deletes the fragment, so the
test reads both places.
"""

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
FRAGMENTS = REPO_ROOT / "docs" / "upgrade-pending"
UPGRADE_PAGE = REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "install" / "upgrade.md"
POLICY_FILE = REPO_ROOT / "k8s-operator" / "config" / "admission" / "a2a-worker-key-lease-policy.yaml"
CALLOUT_NAME_SOURCE = REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go"
PROFILE_NAMESPACE_SOURCE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "agentprofile_namespace.go"

# The two Go constants that end the callout's name and the profile namespace's name.
CALLOUT_SUFFIX_RE = re.compile(r'^\s*a2aCalloutNameSuffix\s*=\s*"([^"]+)"', re.MULTILINE)
PROFILE_NAMESPACE_SUFFIX_RE = re.compile(r'^\s*profileNamespaceSuffix\s*=\s*"([^"]+)"', re.MULTILINE)

# The placeholders that the upgrade table uses for the names of an install.
AGENT_PLACEHOLDER = "<agent>"
NAMESPACE_PLACEHOLDER = "<namespace>"
# The mark that the upgrade table puts around a command.
CODE_MARK = "`"
# A line of the upgrade page that is a table row starts with this.
TABLE_ROW_PREFIX = "|"
POLICY_KIND = "ValidatingAdmissionPolicy"
BINDING_KIND = "ValidatingAdmissionPolicyBinding"


def _the_one_match(pattern, path):
    """The value of the one constant that the pattern finds in the file."""
    found = pattern.findall(path.read_text(encoding="utf-8"))
    if len(found) != 1:
        raise AssertionError(f"{path.relative_to(REPO_ROOT)}: want one match of {pattern.pattern}, got {found}")
    return found[0]


def _upgrade_rows():
    """Each row of the upgrade table: each fragment, and each table line of the upgrade page."""
    rows = [path.read_text(encoding="utf-8") for path in sorted(FRAGMENTS.glob("*.yaml"))]
    rows += [
        line
        for line in UPGRADE_PAGE.read_text(encoding="utf-8").splitlines()
        if line.startswith(TABLE_ROW_PREFIX)
    ]
    return rows


def _policy_names():
    """The name of each object of the policy file, by its kind."""
    documents = yaml.safe_load_all(POLICY_FILE.read_text(encoding="utf-8"))
    return {doc["kind"]: doc["metadata"]["name"] for doc in documents if doc}


class OneUpgradeRowHasTheRollbackCommands(unittest.TestCase):
    def test_the_policy_and_its_binding_have_one_name(self):
        names = _policy_names()
        self.assertIn(POLICY_KIND, names)
        self.assertIn(BINDING_KIND, names)
        self.assertEqual(
            names[POLICY_KIND],
            names[BINDING_KIND],
            "the row deletes the policy and its binding with one name; with two names, "
            "give the row a command for each name and change this test",
        )

    def test_one_row_has_both_commands(self):
        callout = AGENT_PLACEHOLDER + _the_one_match(CALLOUT_SUFFIX_RE, CALLOUT_NAME_SOURCE)
        profile_namespace = NAMESPACE_PLACEHOLDER + _the_one_match(
            PROFILE_NAMESPACE_SUFFIX_RE, PROFILE_NAMESPACE_SOURCE
        )
        # A row writes a command as code, and the test wants the whole command:
        # a name that is only the start of another name does not count.
        role_command = f"{CODE_MARK}kubectl delete role,rolebinding {callout} -n {profile_namespace}{CODE_MARK}"
        policy_command = (
            f"{CODE_MARK}kubectl delete validatingadmissionpolicy,validatingadmissionpolicybinding "
            f"{_policy_names()[POLICY_KIND]}{CODE_MARK}"
        )
        rows = [row for row in _upgrade_rows() if role_command in row and policy_command in row]
        self.assertTrue(
            rows,
            "no row of the upgrade table (docs/upgrade-pending/*.yaml, the upgrade page) has both "
            f"commands for a rollback:\n  {role_command}\n  {policy_command}",
        )


if __name__ == "__main__":
    unittest.main()
