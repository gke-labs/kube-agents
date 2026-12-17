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
// with the post's channel, jobKey and id, says when the steps have expired
// or the gateway can't give them, and pages with the answer's next.
func TestThePageDrawsARunsStepsAsTextAndPagesThem(t *testing.T) {
	script := `function el(tag) {
  return { tag, children: [], className: "", isConnected: true, listeners: {},
    append(...c) { this.children.push(...c); },
    replaceChildren(...c) { this.children = c; },
    remove() { this.gone = true; if (this.parent) this.parent.children = this.parent.children.filter((x) => x !== this); },
    querySelector(sel) { const cls = sel.replace(".", ""); return this.children.find((c) => c.className === cls && !c.gone) || null; },
    addEventListener(name, fn) { this.listeners[name] = fn; },
    set innerHTML(_) { throw new Error("innerHTML is set"); } };
}
const document = { createElement: el };
const pane = { mode: "post", id: "task/9" };
const asked = [];
let answers = [];
async function fetch(url) { asked.push(url); const a = answers.shift(); return { ok: a.ok !== false, status: a.status || 200, body: a.body }; }
async function readBody(resp) { return resp.body; }
function readErrorText(status, data) { return "error " + status + " " + (data.error || ""); }
` + pageJS(t, "loadRunSteps", "runStepRow", "runStepsNote") + `
(async () => {
  const out = [];
  const post = { id: "task/9", kind: "scheduled", report: { jobKey: "daily-audit" } };
  const box = el("div");
  const origAppend = box.append.bind(box);
  box.append = (...c) => { c.forEach((x) => (x.parent = box)); origAppend(...c); };
  answers = [{ body: { available: true, steps: [
    { kind: "thinking", text: "<b>reading</b>" }, { kind: "tool", tool: "kubectl", text: "kubectl get pods" }],
    more: true, next: "s1.2" } }];
  await loadRunSteps(post, box, "");
  if (asked[0] !== "/api/channels/scheduled/posts/task%2F9/steps?jobKey=daily-audit") out.push("asked " + asked[0]);
  const texts = box.children.map((c) => c.textContent || (c.children || []).map((x) => x.textContent).join(":"));
  if (texts.join("|") !== "Steps|thinking:<b>reading</b>|kubectl:kubectl get pods|Show more steps") out.push("drew " + texts.join("|"));
  answers = [{ body: { available: true, steps: [{ kind: "progress", text: "done" }] } }];
  await box.querySelector(".run-steps-more").listeners.click();
  if (asked[1] !== "/api/channels/scheduled/posts/task%2F9/steps?jobKey=daily-audit&before=s1.2") out.push("asked " + asked[1]);
  if (box.querySelector(".run-steps-more")) out.push("the more button stayed after the last page");
  const last = box.children[box.children.length - 1];
  if (last.children.map((x) => x.textContent).join(":") !== "progress:done") out.push("second page drew " + last.className + "=" + (last.children || []).map((x) => x.textContent).join(":"));

  for (const [answer, want] of [
    [{ body: { available: true, expired: true, steps: [] } }, "expired"],
    [{ body: { available: false, steps: [] } }, "aren't available from this gateway"],
    [{ ok: false, status: 404, body: { error: "run_not_found" } }, "error 404 run_not_found"],
  ]) {
    const b = el("div");
    answers = [answer];
    await loadRunSteps({ id: "task/9", kind: "event_triage", report: { jobKey: "k8s-event" } }, b, "");
    if (!asked[asked.length - 1].startsWith("/api/channels/alerts/")) out.push("an event post asked " + asked[asked.length - 1]);
    if (b.children.length !== 1 || !String(b.children[0].textContent).includes(want)) out.push("for " + want + " drew " + b.children.map((c) => c.className + "=" + c.textContent).join(","));
  }

  // The pane moved on while the read was out: nothing is drawn.
  const stale = el("div");
  answers = [{ body: { available: true, steps: [{ kind: "progress", text: "late" }] } }];
  pane.id = "another";
  await loadRunSteps(post, stale, "");
  if (stale.children.length !== 0) out.push("drew into a pane that moved on");
  console.log(out.join("\n") || "ok");
})();`
	if got := runPageJS(t, script); got != "ok" {
		t.Errorf("page run steps:\n%s", got)
	}
	page := strings.Join(strings.Fields(pageSource(t)), " ")
	if want := `if (gatewayDoor() && r.jobKey) loadRunSteps(post, steps, "");`; strings.Count(page, want) != 1 {
		t.Errorf("showReportPost does not load the steps once: %q", want)
	}
}
