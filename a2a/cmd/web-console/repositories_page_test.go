package main

import (
	"encoding/json"
	"strings"
	"testing"
)

// The page at a long repository list, run under node as the other page tests
// are: it shows a page of the list at a time, a save sends the whole list or
// says why it cannot, and nothing is cut without a word.

// repoPageStubs is a stand-in for the browser: $ hands back one fake element
// per id, which records what the page writes to it.
const repoPageStubs = `
const els = {};
function fakeEl() {
  return {
    style: {}, dataset: {}, children: [], hidden: false, disabled: false, value: "", textContent: "", innerHTML: "",
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {}, focus() {},
    replaceChildren() { this.children = []; this.textContent = ""; },
    appendChild(c) { this.children.push(c); },
    querySelectorAll() { return []; },
  };
}
const $ = (id) => els[id] || (els[id] = fakeEl());
const document = { querySelectorAll: () => [], createElement: () => fakeEl() };
const console_warn = console.warn; console.warn = () => {};
const escapeHtml = (s) => String(s);
const CONSOLE_HEADER = "X-Kube-Agents-Console";
function longList(n) {
  const out = [];
  for (let i = 0; i < n; i++)
    out.push({ forge: "github", provider: "github", repository: "acme/service-" + String(i).padStart(4, "0"), role: i === 0 ? "gitops" : "managed", category: "workloads", base_branch: "main" });
  return out;
}
`

var repoListState = []string{"lastRepos", "REPO_PREVIEW_SIZE", "sideReposView", "sideReposSeq", "customRepoModel", "customRepoView"}

func runRepoPageJS(t *testing.T, names []string, script string) []any {
	t.Helper()
	raw := runPageJS(t, repoPageStubs+pageJS(t, append(append([]string{}, repoListState...), names...)...)+script)
	var got []any
	if err := json.Unmarshal([]byte(raw), &got); err != nil {
		t.Fatalf("node printed %q, want a JSON list: %v", raw, err)
	}
	return got
}

func wantJSON(t *testing.T, got []any, want string) {
	t.Helper()
	var raw strings.Builder
	enc := json.NewEncoder(&raw)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(got)
	if got := strings.TrimSpace(raw.String()); got != want {
		t.Errorf("got  %s\nwant %s", got, want)
	}
}

func TestPageCustomListShowsOnePageOfALongList(t *testing.T) {
	got := runRepoPageJS(t, []string{"repoListPage", "repoPagerStatus", "setRepoPager", "renderCustomRepoRows"}, `
const rendered = [];
function addCustomRepoRow(entry) { rendered.push(entry.repository); }
function updateLiveHelmYAML() {}
customRepoModel = longList(2000);
const out = [];
renderCustomRepoRows();
out.push(rendered.length, rendered[0], rendered[24], $("repo-custom-page-status").textContent, $("repo-custom-prev").disabled, $("repo-custom-next").disabled);
rendered.length = 0; customRepoView.page = 80; renderCustomRepoRows();
out.push(rendered.length, rendered[24], $("repo-custom-prev").disabled, $("repo-custom-next").disabled);
rendered.length = 0; customRepoView.page = 500; customRepoView.size = 100; renderCustomRepoRows();
out.push(rendered.length, customRepoView.page, rendered[99]);
rendered.length = 0; customRepoView.q = " SERVICE-19 "; customRepoView.page = 1; customRepoView.size = 25; renderCustomRepoRows();
out.push(rendered.length, rendered[0], $("repo-custom-page-status").textContent);
rendered.length = 0; customRepoView.q = "nothing-like-it"; renderCustomRepoRows();
out.push(rendered.length, $("repo-custom-rows").textContent, $("repo-custom-page-status").textContent);
const page = repoListPage(longList(3), "", 0, 25);
out.push(page.number, page.pages, page.indexes.length);
console.log(JSON.stringify(out));`)
	wantJSON(t, got, `[25,"acme/service-0000","acme/service-0024","Page 1 of 80 · 2000 repositories",true,false,`+
		`25,"acme/service-1999",false,true,`+
		`100,20,"acme/service-1999",`+
		`25,"acme/service-1900","Page 1 of 4 · 100 of 2000 match",`+
		`0,"No repository name contains \"nothing-like-it\".","Page 1 of 1 · 0 of 2000 match",`+
		`1,1,3]`)
}

func TestPageSaveSendsTheWholeCustomListNotThePageOnScreen(t *testing.T) {
	got := runRepoPageJS(t, []string{"activeReposTopology", "resolveForgeName", "customRepoEntry", "buildCurrentReposList"}, `
activeReposTopology = "custom";
lastRepos = { forges: [{ name: "ghe", provider: "github" }] };
customRepoModel = longList(2000).map((r) => customRepoEntry(r));
customRepoModel[1700] = customRepoEntry({ repository: "acme/docs", role: "context", provider: "github", category: "context", base_branch: "main" });
customRepoModel[1800].repository = "  ";
customRepoModel.push(customRepoEntry());
const list = buildCurrentReposList();
console.log(JSON.stringify([list.length, list[0], list[1700], list[1998].repository]));`)
	wantJSON(t, got, `[1999,`+
		`{"base_branch":"main","category":"workloads","forge":"ghe","provider":"github","repository":"acme/service-0000","role":"gitops"},`+
		`{"base_branch":"","category":"context","forge":"ghe","provider":"github","repository":"acme/docs","role":"context"},`+
		`"acme/service-1999"]`)
}

func TestPageSaveOverTheLimitOrRefusedSaysSoAndKeepsTheDialog(t *testing.T) {
	got := runRepoPageJS(t, []string{"activeReposTopology", "lastInsights", "resolveForgeName", "customRepoEntry", "buildCurrentReposList", "repoLimitMessage", "adoptSavedRepos", "saveRepositories"}, `
activeReposTopology = "custom";
let closed = 0, rendered = 0;
const sent = [];
function closeReposModal() { closed++; }
function renderRepos() { rendered++; }
function fetchInsights() {}
const setTimeout = (fn) => fn();
let answer = null;
const fetch = async (url, init) => { sent.push(JSON.parse(init.body).repositories.length); return answer; };
(async () => {
  const out = [];
  const alertEl = $("repos-status-alert"), saveBtn = $("repos-save-btn");
  lastRepos = { forges: [], max_repositories: 2000 };
  customRepoModel = longList(2001).map((r) => customRepoEntry(r));
  await saveRepositories();
  out.push(sent.length, alertEl.textContent, alertEl.style.display, closed);

  customRepoModel.pop();
  answer = { ok: false, status: 422, json: async () => ({ error: "save_refused", detail: "The cluster refused the repository list, so nothing was saved: Too many: 2000: must have at most 64 items" }) };
  await saveRepositories();
  out.push(sent.slice(), alertEl.textContent, saveBtn.disabled, closed, rendered);

  lastInsights = {};
  answer = { ok: true, json: async () => ({ repositories: longList(2000), forges: [], topology: "custom", total: 2000, max_repositories: 2000 }) };
  await saveRepositories();
  out.push(sent.length, alertEl.textContent, closed, lastInsights.repositories.length, lastInsights.repositories_total);
  console.log(JSON.stringify(out));
})();`)
	wantJSON(t, got, `[0,"The list has 2001 repositories and at most 2000 can be saved. Remove 1 and save again. Nothing was saved.","block",0,`+
		`[2000],"Failed to update repositories: The cluster refused the repository list, so nothing was saved: Too many: 2000: must have at most 64 items",false,0,0,`+
		`2,"✓ Repositories saved to PlatformAgent.",1,50,2000]`)
}

func TestPageRepositoriesPanelAsksTheServerForOnePage(t *testing.T) {
	got := runRepoPageJS(t, []string{"lastInsights", "repoRoleBadge", "repoCategoryBadge", "repoPagerStatus", "setRepoPager", "sideReposURL", "renderSideRepos", "pane", "paneToken", "openSide", "openRepos"}, `
function openReposModal() {}
function renderFeed() {}
const asked = [];
let answers = [];
const fetch = async (url) => { asked.push(url); const a = answers.shift(); if (a.wait) await a.wait; return { ok: !a.fail, json: async () => a.body }; };
const pageOf = (all, number, size, matched, q, notice) => ({ body: { repositories: all, topology: "custom", total: 2000, max_repositories: 2000, notice: notice, page: { number: number, size: size, pages: Math.max(1, Math.ceil(matched / size)), matched: matched, query: q } } });
const cards = () => ($("side-repos-list").innerHTML.match(/class="skill-card[ "]/g) || []).length;
(async () => {
  const out = [];
  lastInsights = { repositories: longList(50), repositories_total: 2000, topology: "custom" };
  answers = [pageOf(longList(25), 1, 25, 2000, "")];
  await renderSideRepos();
  out.push(asked[0], cards(), $("side-repos-count").textContent, $("side-repos-page-status").textContent, $("side-repos-notice").hidden);

  sideReposView.q = "pay ments&x"; sideReposView.page = 7; sideReposView.size = 100;
  answers = [pageOf(longList(2), 1, 100, 2, "pay ments&x", "The repository list could not be read from the PlatformAgent (HTTP 503). What is shown may be out of date.")];
  await renderSideRepos();
  out.push(asked[1], cards(), sideReposView.page, $("side-repos-page-status").textContent, $("side-repos-notice").hidden, $("side-repos-notice").textContent.slice(0, 42));

  answers = [pageOf([], 1, 100, 0, "pay ments&x")];
  await renderSideRepos();
  out.push(cards(), $("side-repos-list").innerHTML.includes("No repository name contains"));

  // An answer that arrives after a later request's is dropped.
  let release;
  const slow = pageOf(longList(25), 1, 25, 2000, ""); slow.wait = new Promise((r) => (release = r));
  answers = [slow, pageOf(longList(3), 1, 25, 3, "abc")];
  const first = renderSideRepos();
  await renderSideRepos();
  release(); await first;
  out.push(cards());

  answers = [{ fail: true, body: {} }];
  await renderSideRepos();
  out.push($("side-repos-list").innerHTML.includes("could not be read"));

  // Opening the panel sends one request for its page, not two.
  sideReposView.q = ""; sideReposView.page = 1; sideReposView.size = 25;
  const before = asked.length;
  answers = [pageOf(longList(25), 1, 25, 2000, ""), pageOf(longList(25), 1, 25, 2000, "")];
  openRepos();
  await new Promise((r) => setTimeout(r, 0));
  out.push(asked.length - before, cards());
  console.log(JSON.stringify(out));
})();`)
	wantJSON(t, got, `["/api/repositories?page=1&page_size=25&q=",25,2000,"Page 1 of 80 · 2000 repositories",true,`+
		`"/api/repositories?page=7&page_size=100&q=pay%20ments%26x",2,1,"Page 1 of 1 · 2 of 2000 match",false,"The repository list could not be read from",`+
		`1,true,`+
		`3,`+
		`true,`+
		`1,25]`)
}

// One action asks for the panel's page once. A connect and a disconnect take
// the list their answer carries and refresh the panel through the insights
// read; before any insights answer has been read they refresh it directly.
// renderInsights here is the part of the page's own that concerns the panel.
func TestPageConnectAndDisconnectAskForThePanelPageOnce(t *testing.T) {
	got := runRepoPageJS(t, []string{"lastInsights", "repoRoleBadge", "repoCategoryBadge", "repoPagerStatus", "setRepoPager", "sideReposURL", "renderSideRepos", "pane", "readBody", "fetchInsights", "adoptSavedRepos", "quickConnectRepo", "disconnectRepo"}, `
function openReposModal() {}
function renderRepos() {}
function setText() {}
const confirm = () => true, alert = () => {};
function renderInsights(data) { lastInsights = data; if (pane.mode === "repos") renderSideRepos(); }
const asked = [];
const saved = { repositories: longList(3), forges: [{ name: "github", provider: "github" }], topology: "custom", total: 3, max_repositories: 2000 };
const pageAnswer = { repositories: longList(3), topology: "custom", total: 3, max_repositories: 2000, page: { number: 1, size: 25, pages: 1, matched: 3, query: "" } };
const fetch = async (url) => {
  asked.push(url);
  const body = url === "/api/insights" ? { repositories: longList(3), repositories_total: 3, topology: "custom" } : url.startsWith("/api/repositories?") ? pageAnswer : saved;
  return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
};
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };
const pages = () => asked.filter((u) => u.startsWith("/api/repositories?page=")).length;
(async () => {
  const out = [];
  pane.mode = "repos";
  lastRepos = saved;
  lastInsights = { repositories: longList(2), repositories_total: 2 };
  await quickConnectRepo("acme/new", "managed", "workloads"); await settle();
  out.push(pages(), asked.includes("/api/insights"));
  asked.length = 0;
  await disconnectRepo("acme/new"); await settle();
  out.push(pages(), asked.includes("/api/insights"));

  // Before the first insights answer the panel is refreshed directly, once.
  asked.length = 0; lastInsights = null;
  await quickConnectRepo("acme/new", "managed", "workloads"); await settle();
  out.push(pages(), asked.includes("/api/insights"));
  asked.length = 0; lastInsights = null;
  await disconnectRepo("acme/new"); await settle();
  out.push(pages(), asked.includes("/api/insights"));

  // With the panel closed no page of it is asked for.
  asked.length = 0; pane.mode = null; lastInsights = { repositories: [], repositories_total: 0 };
  await disconnectRepo("acme/new"); await settle();
  out.push(pages());
  console.log(JSON.stringify(out));
})();`)
	wantJSON(t, got, `[1,true,1,true,1,false,1,false,0]`)
}

func TestPageAboutAndTopbarNameTheRestOfALongList(t *testing.T) {
	got := runRepoPageJS(t, []string{"lastInsights", "repoRoleBadge", "repoCategoryBadge", "reposTotal", "reposSummaryLine", "renderRepos"}, `
let sideFetches = 0;
function renderSideRepos() { sideFetches++; }
function openReposModal() {}
const cards = () => ($("about-repos").innerHTML.match(/class="skill-card[ "]/g) || []).length;
const out = [];
lastInsights = { repositories: longList(50), repositories_total: 2000 };
renderRepos();
out.push(cards(), $("about-repos").innerHTML.includes("Showing 50 of 2000 repositories"), reposSummaryLine());
lastInsights = { repositories: longList(3), repositories_total: 3 };
renderRepos();
out.push(cards(), $("about-repos").innerHTML.includes("Showing"), reposSummaryLine());
lastInsights = { repositories: longList(2) };
out.push(reposTotal());
// Rendering the insights answer, which the page polls, does not read the
// panel's page from the server: the poll does that only while the panel shows.
out.push(sideFetches);
console.log(JSON.stringify(out));`)
	wantJSON(t, got, `[50,true,"acme/service-0000 +1999 more",3,false,"acme/service-0000 +2 more",2,0]`)
}

// The Configure dialog saves what it holds. When the whole list cannot be
// read it holds only the head of it, so it must not offer a save: that save
// would drop every repository past the head.
func TestPageConfigureDialogDoesNotSaveFromPartOfTheList(t *testing.T) {
	got := runRepoPageJS(t, []string{"lastInsights", "activeReposTopology", "reposTotal", "repoListPage", "repoPagerStatus", "setRepoPager", "customRepoEntry", "renderCustomRepoRows", "openReposModal"}, `
function addCustomRepoRow() {}
function updateLiveHelmYAML() {}
function setReposTopology() {}
let answer = null;
const fetch = async () => { if (!answer) throw new Error("offline"); return answer; };
(async () => {
  const out = [];
  const alertEl = $("repos-status-alert"), saveBtn = $("repos-save-btn");
  lastInsights = { repositories: longList(50), repositories_total: 2000 };
  await openReposModal();
  out.push(saveBtn.disabled, alertEl.textContent.slice(0, 46), customRepoModel.length);

  answer = { ok: true, json: async () => ({ repositories: longList(2000), forges: [], topology: "custom", total: 2000, max_repositories: 2000 }) };
  await openReposModal();
  out.push(saveBtn.disabled, alertEl.textContent, customRepoModel.length, $("repo-custom-page-status").textContent);

  // A list the server could not read the PlatformAgent for is not the
  // whole list either, though the request itself went through.
  answer = { ok: true, json: async () => ({ repositories: [], forges: [], topology: "none", total: 0, max_repositories: 2000, unread: true, notice: "The repository list could not be read from the PlatformAgent (HTTP 503). What is shown may be out of date." }) };
  await openReposModal();
  out.push(saveBtn.disabled, alertEl.textContent.includes("HTTP 503"), alertEl.textContent.includes("cannot be changed here"));
  saveBtn.disabled = false;

  // A short insights answer does not say the list is whole: it is as short
  // when the server could not read the PlatformAgent. With the list request
  // failing too, the dialog must not save.
  answer = null;
  lastInsights = { repositories: [], repositories_total: 0 };
  await openReposModal();
  out.push(saveBtn.disabled, alertEl.textContent.includes("cannot be changed here"));
  lastInsights = { repositories: longList(3), repositories_total: 3 };
  await openReposModal();
  out.push(saveBtn.disabled, customRepoModel.length);
  console.log(JSON.stringify(out));
})();`)
	wantJSON(t, got, `[true,"The whole repository list could not be read, s",50,`+
		`false,"",2000,"Page 1 of 80 · 2000 repositories",`+
		`true,true,true,`+
		`true,true,`+
		`true,3]`)
}

// The search boxes and page-size selects have labels, and the save's result
// is announced.
func TestPageRepositoryListControlsAreLabelled(t *testing.T) {
	page := pageSource(t)
	for _, want := range []string{
		`for="side-repos-search"`, `id="side-repos-search"`,
		`for="repo-custom-search"`, `id="repo-custom-search"`,
		`for="side-repos-page-size"`, `for="repo-custom-page-size"`,
		`id="side-repos-prev"`, `id="side-repos-next"`, `id="repo-custom-prev"`, `id="repo-custom-next"`,
		`id="side-repos-page-status" role="status" aria-live="polite"`,
		`id="repo-custom-page-status" role="status" aria-live="polite"`,
		`class="input-box custom-repo-path" aria-label="Repository"`,
	} {
		if !strings.Contains(page, want) {
			t.Errorf("the page has no %s", want)
		}
	}
	if alert := pageSnippet(t, `id="repos-status-alert"`, ">"); !strings.Contains(alert, `role="alert"`) {
		t.Errorf("the save's status is not an alert: %s", alert)
	}
}

// rowDOMStubs is a browser stand-in that keeps the listeners the page adds:
// a row's inputs can be typed in and its buttons clicked.
const rowDOMStubs = `
const els = {};
function fakeEl() {
  const el = {
    style: {}, dataset: {}, children: [], parts: {}, handlers: {}, hidden: false, disabled: false, value: "", textContent: "", innerHTML: "", placeholder: "", focused: 0,
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); },
    fire(type) { (this.handlers[type] || []).forEach((fn) => fn()); },
    focus() { this.focused++; },
    replaceChildren() { this.children = []; this.textContent = ""; },
    appendChild(c) { this.children.push(c); },
    querySelector(sel) { return this.parts[sel] || (this.parts[sel] = fakeEl()); },
    querySelectorAll() { return [".custom-repo-cat", ".custom-repo-role", ".custom-repo-provider", ".custom-repo-path", ".custom-repo-branch"].map((sel) => this.querySelector(sel)); },
  };
  return el;
}
const $ = (id) => els[id] || (els[id] = fakeEl());
const document = { createElement: () => fakeEl(), querySelectorAll: () => $("repo-custom-rows").children.map((row) => row.querySelector(".custom-repo-path")) };
const escapeHtml = (s) => String(s);
function updateLiveHelmYAML() {}
// A browser fills a row's inputs from its HTML; here the entry does.
function shown(row, entry) {
  row.querySelector(".custom-repo-cat").value = entry.category;
  row.querySelector(".custom-repo-role").value = entry.role;
  row.querySelector(".custom-repo-provider").value = entry.provider;
  row.querySelector(".custom-repo-path").value = entry.repository;
  row.querySelector(".custom-repo-branch").value = entry.base_branch;
}
`

// What is typed or picked in a row reaches the list a save sends, a removed
// row leaves it, and a new row is shown and focused even while a search is
// pending.
func TestPageCustomRowEditsReachTheListASaveSends(t *testing.T) {
	raw := runPageJS(t, rowDOMStubs+pageJS(t, "lastRepos", "customRepoModel", "customRepoView", "customRepoIndex", "activeReposTopology",
		"repoListPage", "repoPagerStatus", "setRepoPager", "resolveForgeName", "customRepoEntry", "addCustomRepo", "renderCustomRepoRows", "addCustomRepoRow", "buildCurrentReposList")+`
activeReposTopology = "custom";
const out = [];
customRepoModel = [];
for (let i = 0; i < 60; i++) customRepoModel.push(customRepoEntry({ repository: "acme/service-" + i, role: "managed", provider: "github", category: "workloads", base_branch: "main" }));
renderCustomRepoRows();
const rows = () => $("repo-custom-rows").children;
out.push(rows().length);

// Type a new name and branch in the third row, then leave the page.
let row = rows()[2];
shown(row, customRepoModel[2]);
row.querySelector(".custom-repo-path").value = "acme/renamed";
row.querySelector(".custom-repo-path").fire("input");
row.querySelector(".custom-repo-branch").value = "release";
row.querySelector(".custom-repo-branch").fire("input");
customRepoView.page = 3; renderCustomRepoRows();
out.push(rows().length, buildCurrentReposList()[2].repository, buildCurrentReposList()[2].base_branch);

// Make the first row on this page a context repository: no base branch.
row = rows()[0];
shown(row, customRepoModel[50]);
row.querySelector(".custom-repo-role").value = "context";
row.querySelector(".custom-repo-role").fire("change");
out.push(row.querySelector(".custom-repo-branch").disabled, customRepoModel[50].role, buildCurrentReposList()[50].base_branch);

// Remove the second row on this page.
rows()[1].querySelector(".btn-close").fire("click");
out.push(customRepoModel.length, buildCurrentReposList().some((r) => r.repository === "acme/service-51"), rows().length);

// Add a row while a search is typed and its delay has not run out.
let pending = 0;
const clearTimeout = () => { pending++; };
customRepoView.q = "service-1"; customRepoView.page = 1; customRepoView.timer = 7; renderCustomRepoRows();
addCustomRepo();
out.push(pending, customRepoView.q, customRepoView.page, customRepoModel.length, rows().length, rows()[rows().length - 1].querySelector(".custom-repo-path").focused);
console.log(JSON.stringify(out));`)
	if want := `[25,10,"acme/renamed","release",true,"context","",59,false,9,1,"",3,60,10,1]`; raw != want {
		t.Errorf("got  %s\nwant %s", raw, want)
	}
}
