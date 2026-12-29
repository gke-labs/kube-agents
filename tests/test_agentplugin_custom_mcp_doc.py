"""The custom MCP guide makes its Secret from a key file, and its sample strips the key."""

import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
GUIDE = REPO / "docs" / "site" / "src" / "content" / "docs" / "operator" / "agentplugin-custom-mcp.md"
# The `kubectl` line of step 3 that makes the Secret which the `AgentPlugin` of the guide names.
CREATE_COMMAND_RE = re.compile(r"kubectl[^\n]*create secret generic examplemcp-token[^\n]*")
KEY_FROM_FILE = "--from-file=token="
# The flag that puts a value into the command line, and so into the shell history.
VALUE_AS_ARGUMENT = "--from-literal"
SAMPLE_RE = re.compile(r"```python\n(.*?)```", re.S)
# `--from-file` keeps a line break at the end of the key file, and a header cannot hold one.
STRIPPED_KEY = "os.environ[TOKEN_ENV].strip()"


class CustomMcpGuideKeyStepTest(unittest.TestCase):
    def setUp(self):
        self.text = GUIDE.read_text(encoding="utf-8")

    def test_the_create_command_takes_the_key_from_a_file(self):
        match = CREATE_COMMAND_RE.search(self.text)
        self.assertIsNotNone(match, f"{GUIDE}: step 3 has no `kubectl ... create secret generic examplemcp-token` command, so a reader cannot make the Secret that the AgentPlugin names")
        self.assertIn(KEY_FROM_FILE, match.group(0), f"{GUIDE}: the command of step 3 does not take the key from a file, so a reader who follows it types the key into a command line")

    def test_no_command_of_the_page_takes_a_value_as_an_argument(self):
        # assertFalse and assertTrue below: assertNotIn and assertIn would print the whole page.
        self.assertFalse(VALUE_AS_ARGUMENT in self.text, f"{GUIDE}: a command passes a value with {VALUE_AS_ARGUMENT}, so a reader who follows it leaves that value in the shell history and in the process arguments")

    def test_the_sample_strips_the_key_that_comes_from_the_file(self):
        match = SAMPLE_RE.search(self.text)
        self.assertIsNotNone(match, f"{GUIDE}: the page has no Python sample, so a reader has no plugin code to start from")
        self.assertTrue(STRIPPED_KEY in match.group(1), f"{GUIDE}: the sample does not strip the key, so a key file that ends with a line break makes each call of the sample fail")


if __name__ == "__main__":
    unittest.main()
