#!/usr/bin/env python3
# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""One agent turn through the A2A gateway's inject door, for the deploy's
connectivity check (hack/ci-deploy.sh step 7, #10236).

It submits "ping" on a fresh conversation (``POST /inject``), then reads the
conversation (``GET /conversations/<key>``) until the task it got back has a
terminal. It passes, printing a line that starts ``output:``, on a completed
terminal with a reply posted; anything else exits non-zero with the reason on
stderr, which the deploy logs as the attempt's failure.

The door's bearer token comes from the ``INJECT_TOKEN`` environment variable,
never an argument, so it shows in no process list or log.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

# The one author the inject door's principal map admits (the operator's
# inject:devops-bench entry); any other is refused as an unverified author.
AUTHOR = "devops-bench"
TEXT = "ping"
ENTRY_TASK = "task"
ENTRY_TERMINAL = "terminal"
ENTRY_POST = "post"
ENTRY_EDIT = "edit"
STATE_COMPLETED = "completed"
# The gateway's status placeholder, posted before the task's first event.
PLACEHOLDER_PREFIX = "⏳ submitted"
# The door may hold a submit for up to its injectSubmitWait (70s).
SUBMIT_TIMEOUT_SECONDS = 75
READ_TIMEOUT_SECONDS = 30


def _call(opener, base, token, method, path, body=None, timeout=READ_TIMEOUT_SECONDS):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    return json.loads(opener.open(req, timeout=timeout).read())


def answers(entries, task):
    """The task's answer posts: in its window (after its task entry, before
    the next task's; every entry when its marker isn't there), not a relayed
    report, not rewritten by a later edit (the status placeholder is), and
    not the placeholder itself."""
    start = next((i for i, e in enumerate(entries) if e.get("kind") == ENTRY_TASK and e.get("taskId") == task), None)
    window = entries
    if start is not None:
        rest = entries[start + 1:]
        end = next((i for i, e in enumerate(rest) if e.get("kind") == ENTRY_TASK), len(rest))
        window = rest[:end]
    edited = {e.get("messageId") for e in window if e.get("kind") == ENTRY_EDIT}
    return [
        e for e in window
        if e.get("kind") == ENTRY_POST
        and not e.get("report")
        and e.get("messageId") not in edited
        and (e.get("text") or "").strip()
        and not (e.get("text") or "").startswith(PLACEHOLDER_PREFIX)
    ]


def ping(base, token, conversation, deadline_seconds, poll_seconds, clock=time.monotonic, sleep=time.sleep):
    """Run one turn; return (ok, message)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        res = _call(opener, base, token, "POST", "/inject",
                    {"conversation": conversation, "author": AUTHOR, "text": TEXT, "messageId": conversation},
                    timeout=SUBMIT_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        return False, f"inject HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}"
    except Exception as exc:  # noqa: BLE001 - any transport failure is the attempt's reason
        return False, f"inject failed: {exc}"
    task = res.get("taskId")
    if not res.get("accepted") or not task:
        return False, f"inject refused: {json.dumps(res)[:300]}"
    end = clock() + deadline_seconds
    last = f"task {task} not ended"
    while clock() < end:
        sleep(poll_seconds)
        try:
            doc = _call(opener, base, token, "GET", "/conversations/" + conversation)
        except Exception as exc:  # noqa: BLE001
            last = f"read failed: {exc}"
            continue
        entries = doc.get("entries") or []
        terminal = next((e for e in entries if e.get("kind") == ENTRY_TERMINAL and e.get("taskId") == task), None)
        if terminal is None:
            last = f"task {task} not ended ({len(entries)} entries)"
            continue
        replied = bool(answers(entries, task))
        if terminal.get("state") == STATE_COMPLETED and replied:
            return True, f"task {task} completed with a reply"
        return False, (f"task {task} ended {terminal.get('state')} (source {terminal.get('source', '')},"
                       f" reason {terminal.get('reason', '')}, reply posted: {replied})")
    return False, f"no terminal for task {task} within {deadline_seconds}s; last: {last}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the inject door, e.g. http://localhost:28099")
    parser.add_argument("--conversation", required=True, help="a fresh conversation key for this attempt")
    parser.add_argument("--deadline", type=int, required=True, help="seconds to wait for the turn's terminal")
    parser.add_argument("--poll", type=int, default=5, help="seconds between reads")
    args = parser.parse_args(argv)
    token = os.environ.get("INJECT_TOKEN", "")
    if not token:
        print("INJECT_TOKEN is empty", file=sys.stderr)
        return 2
    ok, message = ping(args.base, token, args.conversation, args.deadline, args.poll)
    if ok:
        print(f"output: {message}")
        return 0
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
