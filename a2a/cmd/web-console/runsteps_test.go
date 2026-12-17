package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// With the door on, a report post's steps are the gateway's run op, asked
// with the post's channel, its report's jobKey and its id (the run's
// taskId); before passes the last page's next back.
func TestARunsStepsAreTheGatewaysRunOpWithTheDoorOn(t *testing.T) {
	s := startDoorServer(t)
	var gotOp string
	var gotAsk lib.ConsoleReadAsk
	fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		gotOp, gotAsk = op, ask
		if ask.TaskID == "task-gone" {
			return lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound}
		}
		if ask.TaskID == "task-old" {
			return lib.ConsoleReadAnswer{Run: &lib.ConsoleRun{TaskID: ask.TaskID, State: "completed", Expired: true}}
		}
		return lib.ConsoleReadAnswer{More: true, Next: "s1.2", Run: &lib.ConsoleRun{TaskID: ask.TaskID, State: "completed", Steps: []lib.ConsoleStep{
			{Kind: lib.ConsoleStepThinking, Text: "reading the event"},
			{Kind: lib.ConsoleStepTool, Tool: "kubectl", Text: "kubectl get pods"},
		}}}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	srv.identity = writtenInVerifier(t, newIdentityKeys(t), nil)

	rec := serve(srv.routes(), doorGet("/api/channels/scheduled/posts/task-9/steps?jobKey=daily-audit&before=s1.0x", "Bearer tok"))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	if gotOp != lib.ConsoleReadRun || gotAsk != (lib.ConsoleReadAsk{Token: "Bearer tok", Channel: "scheduled", JobKey: "daily-audit", TaskID: "task-9", Before: "s1.0x"}) {
		t.Fatalf("route got op %q ask %+v", gotOp, gotAsk)
	}
	got := decode[runStepsResponse](t, rec)
	if !got.Available || got.State != "completed" || got.Expired || len(got.Steps) != 2 || !got.More || got.Next != "s1.2" ||
		got.Steps[1].Tool != "kubectl" || got.Steps[1].Text != "kubectl get pods" {
		t.Fatalf("answer = %+v", got)
	}

	old := decode[runStepsResponse](t, serve(srv.routes(), doorGet("/api/channels/alerts/posts/task-old/steps?jobKey=k8s-event", "Bearer tok")))
	if !old.Available || !old.Expired || len(old.Steps) != 0 || old.Steps == nil {
		t.Fatalf("an expired run = %+v, want available, expired, and an empty step list", old)
	}
	if rec := serve(srv.routes(), doorGet("/api/channels/alerts/posts/task-gone/steps?jobKey=k8s-event", "Bearer tok")); rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), "run_not_found") {
		t.Fatalf("a run the asker may not read: %d %s", rec.Code, rec.Body.String())
	}
	if rec := serve(srv.routes(), doorGet("/api/channels/alerts/posts/task-9/steps?jobKey=k8s-event", "")); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "history_needs_login") {
		t.Fatalf("no login: %d %s", rec.Code, rec.Body.String())
	}
	if rec := serve(srv.routes(), doorGet("/api/channels/elsewhere/posts/task-9/steps?jobKey=x", "Bearer tok")); rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), "unknown_channel") {
		t.Fatalf("an unknown channel: %d %s", rec.Code, rec.Body.String())
	}
}

// Without the door, a post's steps are its session's transcript, not this
// route's.
func TestARunsStepsNeedTheGatewayDoor(t *testing.T) {
	_, srv := setupServer(t)
	if rec := serve(srv.routes(), doorGet("/api/channels/alerts/posts/task-9/steps?jobKey=k8s-event", "Bearer tok")); rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), "steps_need_gateway") {
		t.Fatalf("with the door off: %d %s", rec.Code, rec.Body.String())
	}
}

// A gateway older than this console never answers the run op: the page is
// told the steps aren't available, not shown an error.
func TestASilentGatewayMeansTheStepsArentAvailable(t *testing.T) {
	rec := httptest.NewRecorder()
	writeRunSteps(rec, lib.ConsoleReadAnswer{}, errConsoleReadSilent)
	got := decode[runStepsResponse](t, rec)
	if rec.Code != 200 || got.Available || got.Steps == nil {
		t.Fatalf("%d %+v, want 200, not available, an empty step list", rec.Code, got)
	}
}

// The page draws a report post's steps under its report, as text: it asks
// with the post's channel, jobKey and id, says when the steps are no longer
// kept or the gateway didn't answer (with a retry), and pages with next.
func TestThePageDrawsARunsStepsAsTextAndPagesThem(t *testing.T) {
	script := `function el(tag) {
  const e = { tag, children: [], className: "", isConnected: true, listeners: {}, parent: null, disabled: false,
    append(...c) { for (const x of c) { x.parent = this; x.isConnected = this.isConnected; this.children.push(x); } },
    replaceChildren(...c) { this.children.forEach((x) => (x.isConnected = false)); this.children = []; this.append(...c); },
    remove() { this.isConnected = false; if (this.parent) this.parent.children = this.parent.children.filter((x) => x !== this); },
    querySelector(sel) { const cls = sel.replace(".", ""); return this.children.find((c) => c.className === cls) || null; },
    addEventListener(name, fn) { this.listeners[name] = fn; },
    set innerHTML(_) { throw new Error("innerHTML is set"); } };
  return e;
}
const document = { createElement: el };
const side = el("div");
function $(id) { if (id !== "side-body") throw new Error(id); return side; }
function messageRow(role, text) { const r = el("div"); r.className = "message"; r.textContent = text; return r; }
let door = true;
function gatewayDoor() { return door; }
const pane = { mode: "post", id: "task/9" };
const asked = [];
let answers = [];
async function fetch(url) { asked.push(url); const a = answers.shift(); if (a.throws) throw new Error(a.throws); return { ok: a.ok !== false, status: a.status || 200, body: a.body }; }
async function readBody(resp) { return resp.body; }
function readErrorText(status, data) { return "generic " + status; }
const tick = () => new Promise((r) => setTimeout(r, 0));
const texts = (box) => box.children.map((c) => c.textContent || (c.children || []).map((x) => x.textContent).join(":")).join("|");
` + pageJS(t, "showReportPost", "loadRunSteps", "runStepsErrorText", "runStepsRetryable", "runStepRow", "runStepsNote") + `
(async () => {
  const out = [];
  const post = { id: "task/9", kind: "scheduled", last_active: 1, report: { jobKey: "daily-audit", text: "All clear.", state: "completed" } };

  // showReportPost mounts the steps under the report and loads them.
  answers = [{ body: { available: true, steps: [
    { kind: "thinking", text: "<b>reading</b>" }, { kind: "tool", tool: "kubectl", text: "kubectl get pods" }, { kind: "future", text: "x" }],
    more: true, next: "s1.3" } }];
  showReportPost(post);
  if (side.children.length !== 2 || side.children[0].className !== "message") out.push("side holds " + side.children.length);
  const box = side.children[1];
  if (texts(box) !== "Loading the run's steps…") out.push("before the answer: " + texts(box));
  await tick(); await tick();
  if (asked[0] !== "/api/channels/scheduled/posts/task%2F9/steps?jobKey=daily-audit") out.push("asked " + asked[0]);
  if (texts(box) !== "Steps|thinking:<b>reading</b>|kubectl:kubectl get pods|future:x|Show more steps") out.push("drew " + texts(box));

  // A double click on more asks once; a failed page leaves a retry, not the dead button.
  answers = [{ ok: false, status: 503, body: { error: "gateway_unavailable" } }];
  const more = box.querySelector(".run-steps-more");
  const first = more.listeners.click();
  more.listeners.click();
  await first;
  if (asked.length !== 2 || asked[1] !== "/api/channels/scheduled/posts/task%2F9/steps?jobKey=daily-audit&before=s1.3") out.push("more asked " + asked.slice(1).join(","));
  if (!texts(box).endsWith("The A2A gateway can't read this run's steps right now.|Try again")) out.push("after a failed page: " + texts(box));
  answers = [{ body: { available: true, steps: [{ kind: "progress", text: "done" }] } }];
  await box.querySelector(".run-steps-more").listeners.click();
  if (asked[2] !== asked[1]) out.push("the retry asked " + asked[2]);
  if (!texts(box).endsWith("kubectl:kubectl get pods|future:x|progress:done") || box.querySelector(".run-steps-more")) out.push("after the retry: " + texts(box));

  // Each answer the page can't draw as steps says what happened.
  for (const [answer, want, retry] of [
    [{ body: { available: true, expired: true, steps: [] } }, "This run's steps are no longer kept. Its report is above.", false],
    [{ body: { available: false, steps: [] } }, "The gateway didn't answer for this run's steps. It may be older than this console, or not answering right now.", true],
    [{ body: { detail: "<html>sign in</html>" } }, "The console got an answer it couldn't read; reload the page.", false],
    [{ ok: false, status: 404, body: { error: "run_not_found" } }, "generic 404", false],
    [{ ok: false, status: 403, body: { error: "history_needs_login" } }, "A run's steps need the ingress login; reload the page to sign in.", false],
    [{ ok: false, status: 500, body: { error: "read_malformed" } }, "generic 500", false],
    [{ ok: false, status: 504, body: { error: "gateway_not_answering" } }, "The A2A gateway can't read this run's steps right now.", true],
    [{ throws: "network down" }, "network down", true],
  ]) {
    const b = el("div");
    answers = [answer];
    await loadRunSteps({ id: "task/9", kind: "event_triage", report: { jobKey: "k8s-event" } }, b, "");
    if (!asked[asked.length - 1].startsWith("/api/channels/alerts/")) out.push("an event post asked " + asked[asked.length - 1]);
    const want2 = retry ? want + "|Try again" : want;
    if (texts(b) !== want2) out.push("drew " + texts(b) + ", want " + want2);
  }

  // The pane moved on while the read was out: nothing is drawn, whether the
  // read answered, failed, or threw.
  for (const answer of [
    { body: { available: true, steps: [{ kind: "progress", text: "late" }] } },
    { ok: false, status: 503, body: { error: "gateway_unavailable" } },
    { throws: "network down" },
  ]) {
    const stale = el("div");
    pane.id = "task/9";
    answers = [answer];
    const p = loadRunSteps(post, stale, "");
    pane.id = "another";
    await p;
    if (texts(stale) !== "Loading the run's steps…") out.push("drew into a pane that moved on: " + texts(stale));
  }

  // A report with no jobKey reads no steps.
  pane.id = "task/9";
  const noKey = asked.length;
  showReportPost({ id: "task/9", kind: "scheduled", report: { text: "x" } });
  await tick();
  if (asked.length !== noKey) out.push("read steps for a report with no jobKey");

  // With the door off, the report alone, and no read.
  door = false; pane.id = "task/9";
  const before = asked.length;
  showReportPost(post);
  await tick();
  if (asked.length !== before) out.push("read steps with the door off");
  console.log(out.join("\n") || "ok");
})();`
	if got := runPageJS(t, script); got != "ok" {
		t.Errorf("page run steps:\n%s", got)
	}
}

// The route's other refusals reach the page as the door reads' errors.
func TestARunsStepsRefusalsMapAsTheDoorReadsDo(t *testing.T) {
	for _, c := range []struct {
		code   lib.ConsoleReadCode
		status int
		want   string
	}{
		{lib.ConsoleReadRefused, http.StatusUnauthorized, "login_refused"},
		{lib.ConsoleReadUnavailable, http.StatusServiceUnavailable, "gateway_unavailable"},
		{lib.ConsoleReadMalformed, http.StatusInternalServerError, "read_malformed"},
	} {
		rec := httptest.NewRecorder()
		writeRunSteps(rec, lib.ConsoleReadAnswer{}, &consoleReadRefusal{Code: c.code})
		if rec.Code != c.status || !strings.Contains(rec.Body.String(), c.want) {
			t.Errorf("%s: %d %s, want %d %s", c.code, rec.Code, rec.Body.String(), c.status, c.want)
		}
	}
	rec := httptest.NewRecorder()
	writeRunSteps(rec, lib.ConsoleReadAnswer{}, errConsoleDoorDown)
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "bus_not_connected") {
		t.Errorf("bus down: %d %s", rec.Code, rec.Body.String())
	}
}
