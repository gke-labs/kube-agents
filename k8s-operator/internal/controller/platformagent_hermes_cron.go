/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The agent image's Hermes cron, turned off job by job (#5625, design in the
// issue's thread). spec.schedules.hermesCron Disabled, once in effect, makes every
// Hermes cron job that a live built-in AgentSchedule replaces yield to it: the
// operator renders the yielding job ids into a ConfigMap the agent mounts, and
// the image's cron patch skips them. Every other job keeps running on Hermes
// cron, so nothing is left running nowhere.
//
// Disabled is refused until this release replaces the roster (hermesCronGates) and
// this install runs the replacements; once in effect it stays in effect, and a
// replacement that is lost drops back out of the yield list (ReplacementLost).
const (
	hermesCronConditionType = "HermesCron"
	// hermesCronOff is spec.schedules.hermesCron's value that turns Hermes
	// cron off ("Disabled": not "Off", which YAML 1.1 reads as a boolean).
	hermesCronOff = "Disabled"

	reasonHermesCronGatesUnmet       = "GatesUnmet"
	reasonHermesCronInstallNotReady  = "InstallNotReady"
	reasonHermesCronReplacementLost  = "ReplacementLost"
	reasonHermesCronYieldNotApplied  = "YieldNotApplied"
	reasonHermesCronYieldUnreadable  = "YieldUnreadable"
	reasonHermesCronImagesOverridden = "ImagesOverridden"
	reasonHermesCronOverBound        = "YieldListOverBound"
	// hermesCronTickJob is the only ticker for every named profile's store,
	// the platform profile's included, and applies the spec.schedules suspend
	// policy before each tick (agents/chat/scripts/profile_cron_tick.py); it
	// runs no job of its own, so remaining leaves it out, as the agent's gauge
	// does.
	hermesCronTickJob   = "profile-cron-tick"
	reasonHermesCronOff = "Off"
	hermesCronMaxNamed  = 5
	// hermesCronMessageMaxChars bounds the HermesCron condition's message, which
	// can carry an API error and a list of job ids.
	hermesCronMessageMaxChars = 1024
	// hermesCronNewerField is the status field a CRD from before #5625 prunes
	// (hermesCronPruned).
	hermesCronNewerField = "status.hermesCron"
	// hermesCronRemainingNewerField is the one field of the block a CRD from
	// #9843's release lacks (hermesCronRemainingPruned).
	hermesCronRemainingNewerField    = "status.hermesCron.remaining"
	hermesCronSuspendedNewerField    = "status.hermesCron.suspendedMigrated"
	hermesCronYieldConfigMapSuffix   = "-hermes-cron-yield"
	hermesCronYieldKey               = "yield.json"
	hermesCronYieldVolumeName        = "hermes-cron-yield"
	hermesCronYieldDir               = "/etc/kube-agents-hermes-cron"
	hermesCronEnvVar                 = "KUBE_AGENTS_HERMES_CRON"
	hermesCronYieldFileEnvVar        = "KUBE_AGENTS_HERMES_CRON_YIELD_FILE"
	hermesCronEnvOff                 = "off"
	hermesCronMigrationPrerequisite  = "#5624 Track 7 piece 5 (the migration of hand-made jobs)"
	hermesCronYieldConfigMapFileMode = int32(0o444)
)

// hermesCronGate is one Hermes cron job's way off the roster. Every gate is
// release arithmetic: it reads this release's built-in rows and roster, never
// an install's state, so retiring Hermes cron never waits on a customer (#10647).
// Exactly one of the four kinds is set:
//   - replaced: the built-in AgentSchedule of the same name, once it is live;
//   - droppedWith: the job leaves the roster with the named change, its work
//     gone with what it served or moved elsewhere whole;
//   - sweeps: the job leaves the roster once each of its sweeps has a home
//     (sweep name to the change that moves it);
//   - derived: met when every other roster job's gate is met and the release
//     carries the migration (the tick, which every named profile's jobs need,
//     the platform roster's included). It never yields: a met derived gate
//     only lets Off take effect, and the tick keeps ticking until removal.
type hermesCronGate struct {
	replaced    bool
	droppedWith string
	sweeps      map[string]string
	derived     bool
	// liveSince is the release ("0.N.0") whose operator first renders the
	// replacing built-in row live, not as a canary. Required on a replaced row
	// once that row is live (TestEveryLiveReplacementCarriesItsRelease); it
	// decides whether the yielded job is marked (hermesCronMarked).
	liveSince string
}

// hermesCronGates names every job in the image's two Hermes cron rosters
// (agents/platform/cron/jobs.json and agents/chat/defaults/cron/jobs.json),
// held equal to them by TestHermesCronGatesCoverTheRosters. A replaced job's
// gate is met once builtinSchedules carries a row of its name that replaces it
// (hermesCronReplacingRow: live, not a canary, and ReplacesHermes); a retired
// job's once it leaves the roster.
var hermesCronGates = map[string]hermesCronGate{
	// The fleet audits (#5620).
	"compliance-audit":            {replaced: true},
	"obtainability-audit":         {replaced: true},
	"security-patch-orchestrator": {replaced: true},
	"fleet-wide-cost-analysis":    {replaced: true},
	"fleet-consistency-drift":     {replaced: true},
	"ai-security-audit":           {replaced: true},
	"stockout-prevention":         {replaced: true},
	"gcp-networking-fabric-audit": {replaced: true},
	"gce-compute-fleet-audit":     {replaced: true},
	"upgrade-retrospective":       {replaced: true},
	// The helper scripts (#5622) and post-merge-check (#9819).
	"findings-morning-nudge": {replaced: true},
	// It moves fully: it leaves the roster once every one of its six sweeps
	// (github_scan_gate.py's SWEEPS, held equal by
	// TestTheRepoWatcherGateNamesEverySweep) has its home. The pull request
	// that drops it from the roster also requires each memory sweep's live row
	// to carry the helpers pin gate and pins (after the pin gate lands); that
	// check belongs beside the roster edit, not here.
	"github-repo-watcher": {sweeps: map[string]string{
		"issues":           "#5622",
		"pr_comments":      "#5622",
		"memory_proposals": "#9951",
		"repo_memory":      "#9951",
		"memory_dream":     "#9951",
		"listing_none":     "#10647 (listing-none-watch, a helpers script row)",
	}},
	"feedback-prompt":                 {replaced: true},
	"eod-event-watcher-daily-report":  {replaced: true},
	"stall-watch":                     {replaced: true},
	"post-merge-check":                {replaced: true},
	"upgrade-preflight-check":         {replaced: true},
	"upgrade-readiness-watch":         {replaced: true},
	"upgrade-readiness-weekly-review": {replaced: true},
	"upgrade-readiness-weekly-brief":  {replaced: true},
	"sa-role-watch":                   {replaced: true},
	"leeway-watch":                    {replaced: true},
	// Replaced by the PlatformAgent's ChatDeliveryHealthy condition, not a
	// built-in row (#5622): the Hermes job watches Hermes-scheduled reports
	// only, and leaves the roster when the last chat-delivered Hermes job
	// moves to a built-in row.
	"chat-delivery-watch": {droppedWith: "#5622"},
	// Onboarding (#5623).
	"oobe":                         {replaced: true},
	"bootstrap-inventory-delivery": {droppedWith: "#5623"},
	// Retired with kanban and the Hermes volume (#6526, #6538).
	"kanban-workspace-gc":     {droppedWith: "#6526"},
	"kanban-board-health":     {droppedWith: "#6526"},
	"kanban-block-recheck":    {droppedWith: "#6526"},
	"session-retention":       {droppedWith: "#6526"},
	"cluster-agent-reconcile": {droppedWith: "#6526"},
	// Already off in the roster: oobe runs its work (oobe.py), so it leaves
	// with oobe's replacement, together with cron_jobs_sync's re-enable path.
	"bootstrap-inventory-scan": {droppedWith: "#5623"},
	// The tick runs every named profile's store, the platform roster's
	// included, so it goes only after every other job, the migration and the
	// idle hold (hermesCronIdleHoldInRelease).
	"profile-cron-tick": {derived: true},
}

// hermesCronShippedRoster is every job id the image's two rosters ship,
// sorted. TestHermesCronGatesCoverTheRosters holds it to the files.
var hermesCronShippedRoster = func() []string {
	ids := make([]string, 0, len(hermesCronGates))
	for id := range hermesCronGates {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}()

// hermesCronRoster is the roster the release gate checks: the shipped one.
// Tests narrow it.
var hermesCronRoster = hermesCronShippedRoster

// hermesCronMigrationInRelease is whether this release carries the migration
// of a person's hand-made Hermes cron jobs into AgentSchedules (#5624 Track 7
// piece 5). That pull request sets it.
var hermesCronMigrationInRelease = false

// hermesCronIdleHoldInRelease is whether this release's AgentSchedule
// reconciler holds an idle install's built-in, migrated and chat-made schedules
// (agentschedule_idle_hold.go, #10784), as profile-cron-tick's idle policy
// does on Hermes. The tick's derived gate waits for it, so stopping the tick
// never ends that hold before the operator's starts. True from the release
// that ports it.
var hermesCronIdleHoldInRelease = true

// hermesCronIdleHoldSince is the first release whose operator holds idle
// installs' schedules (hermesCronIdleHoldInRelease). The release a rollback
// out of removal lands on may already have the tick off, so its operator
// must already hold them: removal needs this strictly before that release,
// like the other removal prerequisites (hermesCronRemovalSinces). "" until
// that release is cut.
var hermesCronIdleHoldSince = ""

// hermesCronMigratedRefusedSince is the first release whose operator stops a
// migrated schedule the gateway keeps refusing (MigratedRunRefused, #10994),
// so its job runs on Hermes cron again rather than nowhere. The release a
// rollback out of removal lands on must already do that: removal needs this
// strictly before that release. The hold at removal on an install still on
// the Hermes image (hermesCronGoneHere in migratedYielded) needs no row: it
// acts only from the removal release, so the release a rollback lands on
// never runs it.
var hermesCronMigratedRefusedSince = "0.70.0"

// hermesCronMarkerSince is the first release whose agent image honours the
// yield mark (#9913: the cron syncs keep a marked job off while the list marks
// it, and #10537: they refresh a marked job's recorded enabled, so a lift
// gives back today's value). 0.62.0 is the first whose agent image carries
// both (#9913 and #10662, the fix for #10537, checked against the released
// platform-agent image, which 0.61.0's lacks). It marks nothing by itself: a
// job is marked only once its gate row's liveSince is set too
// (hermesCronMarked), and a live replacing row must go live at or after it
// (hermesCronLiveRowProblems).
var hermesCronMarkerSince = "0.62.0"

// hermesCronRemovalSince is the release that removes Hermes cron from the
// image, "" until it is known. TestTheRemovalReleaseMeetsEveryGate refuses a
// value while any roster job's gate is unmet or the release lacks the
// migration, and unless the release before it could keep every yielded job off
// (hermesCronRemovalProblems). A person's job the import doesn't carry still
// runs only through profile-cron-tick until then; #10783 makes the import carry
// every job.
var hermesCronRemovalSince = ""

// hermesCronScheduleSettingsSince is the first release whose operator carries
// a built-in row's helper settings (spec.settings and its render, #10787 in
// #11049): 0.66.0, checked against the released operator image, which 0.65.0's
// lacks. It turns nothing on by itself: no row sets spec.settings until a
// helper's row calls the render. A row carrying settings may replace its Hermes
// job only from the release after (hermesCronLiveRowProblems).
var hermesCronScheduleSettingsSince = "0.66.0"

// hermesCronThisRelease is this operator's release: the tag of OPERATOR_IMAGE,
// which the chart sets from its appVersion, taken only when checkOperatorImage
// confirms it is the image the operator's own pod runs (the run claims'
// version guard's check). The binary's own DefaultPlatformAgentVersion is
// "latest" in every released image (it is built once and released by retag),
// so it can't say. "" when unconfirmed: nothing is marked. Tests replace it.
var hermesCronThisRelease = func() string {
	opImg, _, check := checkOperatorImage()
	if check != operatorImageVerified {
		return ""
	}
	tag := imageRefTag(opImg)
	if _, _, _, ok := hermesCronRelease(tag); !ok {
		return "" // a custom, latest or mirrored tag names no release
	}
	return tag
}

// hermesCronReleasePattern is the only shape counted as a release: anything
// else (latest on a dev build, a pinned or mirrored tag, a v prefix, an -rc
// suffix, a digest) marks nothing.
var hermesCronReleasePattern = regexp.MustCompile(`^([0-9]+)\.([0-9]+)\.([0-9]+)$`)

// hermesCronRelease parses a release into (major, minor, patch); ok is false
// for any other shape.
func hermesCronRelease(v string) (major, minor, patch int, ok bool) {
	m := hermesCronReleasePattern.FindStringSubmatch(v)
	if m == nil {
		return 0, 0, 0, false
	}
	major, err1 := strconv.Atoi(m[1])
	minor, err2 := strconv.Atoi(m[2])
	patch, err3 := strconv.Atoi(m[3])
	return major, minor, patch, err1 == nil && err2 == nil && err3 == nil
}

// hermesCronRowRelease parses the release a gate row or the marker names: a
// release proper, patch 0 (a row goes live in a daily release, not a fix).
func hermesCronRowRelease(v string) (major, minor int, ok bool) {
	major, minor, patch, ok := hermesCronRelease(v)
	return major, minor, ok && patch == 0
}

// hermesCronBefore reports (aMajor, aMinor) < (bMajor, bMinor).
func hermesCronBefore(aMajor, aMinor, bMajor, bMinor int) bool {
	return aMajor < bMajor || (aMajor == bMajor && aMinor < bMinor)
}

// hermesCronLiveInReleaseBefore reports whether row release v (patch 0) is
// strictly before this release (major, minor): live in a release a rollback
// from this one lands on, since releases are cut daily, one minor each.
func hermesCronLiveInReleaseBefore(v string, major, minor int) bool {
	vMajor, vMinor, ok := hermesCronRowRelease(v)
	return ok && hermesCronBefore(vMajor, vMinor, major, minor)
}

// hermesCronMarked is the subset of yield the agent also turns off
// persistently. A yielded job is marked only when the previous release (a
// rollback's target) both renders its replacing row live and honours the mark:
// otherwise a rollback would either run it nowhere (the previous operator
// deletes a row it doesn't know, and the mark would hold the job off) or run it
// twice (the previous image gives enabled back to the image). This release
// unknown, or not a release, marks nothing: a rollback then runs the job on
// Hermes alone.
func hermesCronMarked(yield []string) []string {
	major, minor, _, ok := hermesCronRelease(hermesCronThisRelease())
	if !ok || !hermesCronLiveInReleaseBefore(hermesCronMarkerSince, major, minor) {
		return []string{}
	}
	marked := []string{}
	for _, id := range yield {
		if gate, known := hermesCronGates[id]; known && gate.replaced && hermesCronLiveInReleaseBefore(gate.liveSince, major, minor) {
			marked = append(marked, id)
		}
	}
	return marked
}

// hermesCronAgentImageVerified reports whether the agent image the operator
// renders (rendered, resolveAgentImage's answer) is the one this operator
// ships: the platform agent image derived from OPERATOR_IMAGE, which
// checkOperatorImage confirms is the image the operator's own pod runs. Only
// that image is known to skip the yield list, honour the mark and read sweeps;
// an older or custom one pinned through spec.deployment.image (or
// PLATFORM_AGENT_IMAGE) may do none of it. The derivation keeps the registry
// prefix, so a mirrored install, whose chart rewrites both, still matches.
// The yield, the mark and #9951's sweeps all gate on it.
func hermesCronAgentImageVerified(rendered string) (bool, string) {
	opImg, _, check := checkOperatorImage()
	if check != operatorImageVerified {
		return false, "the operator can't confirm its own image (OPERATOR_IMAGE must be tagged and be the image its pod runs), so it can't confirm the agent image " + rendered + " skips yielded jobs"
	}
	if expected := deriveAgentImageFromOperator(opImg); rendered != expected {
		return false, "the agent image is " + rendered + ", not " + expected + ", the one this operator ships"
	}
	return true, ""
}

// hermesCronReplacingRow is the one predicate for a built-in row that replaces
// the Hermes cron job of its name: live (not a canary) and delivering what the
// job delivers, to the same place. The release gate (hermesCronUnmetInRelease),
// the yield (hermesCronYield) and the table rule (hermesCronLiveRowProblems)
// all read it, so a store-only row is never a replacement in one and not
// another.
func hermesCronReplacingRow(row builtinSchedule) bool {
	return !row.Canary && row.ReplacesHermes
}

// hermesCronLiveRowProblems is the rule a live (non-canary) built-in row that
// takes a Hermes cron job's name must meet: its gate row is a replaced one that
// names the release it went live in, at or after the first release whose image
// honours the yield mark. A row live earlier would run beside the Hermes job on
// a rollback to a release between the two (that image gives enabled back), and
// with no marker release yet no live row may take a job's name at all.
func hermesCronLiveRowProblems(rows []builtinSchedule) []string {
	var problems []string
	for _, row := range rows {
		if row.ReplacesHermes && !slices.Contains(hermesCronShippedRoster, row.Name) {
			// A replacing row takes its Hermes job's name, which is also the
			// name spec.schedules.overrides suspends both by: a row named for
			// no shipped job would replace nothing and take no suspension
			// meant for the job (#10784).
			problems = append(problems, row.Name+": it sets ReplacesHermes, but no Hermes cron roster the image ships has a job of that name")
			continue
		}
		if row.Canary || !slices.Contains(hermesCronShippedRoster, row.Name) {
			continue
		}
		gate := hermesCronGates[row.Name]
		if !hermesCronReplacingRow(row) {
			// A live row beside the job it doesn't replace (a store-only A/B
			// row) is fine; a liveSince for it says it does, and it doesn't.
			if gate.liveSince != "" {
				problems = append(problems, row.Name+": its gate row names a liveSince but the row doesn't set ReplacesHermes")
			}
			continue
		}
		markerMajor, markerMinor, markerOK := hermesCronRowRelease(hermesCronMarkerSince)
		liveMajor, liveMinor, liveOK := hermesCronRowRelease(gate.liveSince)
		switch {
		case !gate.replaced:
			problems = append(problems, row.Name+": a live built-in row takes the name of a Hermes cron job whose gate isn't a replaced one")
		case !liveOK:
			problems = append(problems, row.Name+": its gate row names no release (X.Y.0) the replacement went live in (liveSince)")
		case !markerOK:
			problems = append(problems, row.Name+": no release (X.Y.0) honours the yield mark yet (hermesCronMarkerSince), so a rollback would run it twice")
		case hermesCronBefore(liveMajor, liveMinor, markerMajor, markerMinor):
			problems = append(problems, row.Name+": live since "+gate.liveSince+", before "+hermesCronMarkerSince+" honours the yield mark, so a rollback would run it twice")
		}
		// A row that carries helper settings (spec.settings, #10787) goes live
		// only once the release before it also wrote them: a rollback one
		// release then lands on an operator that keeps the row's settings, so
		// the script, which no longer has its Hermes job behind it, never runs
		// without them.
		if row.Spec.Settings != nil && liveOK {
			settingsMajor, settingsMinor, settingsOK := hermesCronRowRelease(hermesCronScheduleSettingsSince)
			if !settingsOK || !hermesCronBefore(settingsMajor, settingsMinor, liveMajor, liveMinor) {
				problems = append(problems, row.Name+": it carries settings, but the release that first writes them (hermesCronScheduleSettingsSince "+strconv.Quote(hermesCronScheduleSettingsSince)+") isn't strictly before the one it went live in, so a rollback would run its script without them")
			}
		}
	}
	return problems
}

// hermesCronSetting is spec.schedules.hermesCron, "" when unset.
func hermesCronSetting(agent *agentv1alpha1.PlatformAgent) string {
	if agent == nil || agent.Spec.Schedules == nil {
		return ""
	}
	return agent.Spec.Schedules.HermesCron
}

// hermesCronUnmetInRelease lists the release's unmet gates: each roster job
// with no built-in row of its name that replaces it (hermesCronReplacingRow),
// or still rostered though it retires, the migration when this release
// lacks it, and the derived gate while any of those, or the idle hold, is
// unmet.
func hermesCronUnmetInRelease(rows []builtinSchedule, roster []string) []string {
	return hermesCronUnmet(rows, roster, hermesCronMigrationInRelease, hermesCronIdleHoldInRelease)
}

// hermesCronUnmet is hermesCronUnmetInRelease for a release that does or
// doesn't carry the migration and the idle hold.
func hermesCronUnmet(rows []builtinSchedule, roster []string, migration, idleHold bool) []string {
	live := map[string]bool{}
	for _, row := range rows {
		if hermesCronReplacingRow(row) {
			live[row.Name] = true
		}
	}
	var unmet, derived []string
	for _, id := range roster {
		gate, known := hermesCronGates[id]
		switch {
		case !known:
			unmet = append(unmet, id+" (no gate)")
		case gate.replaced && !live[id]:
			unmet = append(unmet, id)
		case gate.droppedWith != "":
			unmet = append(unmet, fmt.Sprintf("%s (dropped with %s)", id, gate.droppedWith))
		case gate.sweeps != nil:
			unmet = append(unmet, fmt.Sprintf("%s (moves with its sweeps: %s)", id, hermesCronSweepHomes(gate.sweeps)))
		case gate.derived:
			derived = append(derived, id)
		}
	}
	if !migration {
		unmet = append(unmet, hermesCronMigrationPrerequisite)
	}
	// A derived gate is met by the others: it waits while any of them does,
	// and while this release lacks the idle hold that takes over the tick's
	// idle policy (#10784).
	if len(unmet) > 0 || !idleHold {
		for _, id := range derived {
			unmet = append(unmet, id+" (after every other job, the migration and the idle hold)")
		}
	}
	return unmet
}

// hermesCronRemovalSinces are the releases a removal release depends on: the
// ones whose operator first writes the yield marks, the profiles map, fires
// migrated schedules, marks time-zoned jobs and holds idle installs.
type hermesCronRemovalSinces struct {
	marker, profiles, migrated, timeZone, idleHold, migratedRefused string
}

// hermesCronRemovalProblems is why removal can't be the release that removes
// Hermes cron, given this release's built-in rows, roster and migration; nil
// when removal is "" (not yet chosen) or nothing stands in the way.
//
// A rollback out of removal lands on the release before it, which must be able
// to keep every yielded job off: its operator writes the marks and the
// profiles map, fires migrated schedules and marks zoned jobs only when each
// of those releases is strictly before its own, so each must be at least two
// releases before removal. With the tick off there, idle installs are held by
// the operator's idle hold alone, which is under the same rule. And Off must
// have been able to take effect there, so every replaced job's row must have
// gone live before removal.
func hermesCronRemovalProblems(removal string, rows []builtinSchedule, roster []string, migration bool, since hermesCronRemovalSinces) []string {
	if removal == "" {
		return nil
	}
	rMajor, rMinor, ok := hermesCronRowRelease(removal)
	if !ok {
		return []string{"the removal release " + removal + " isn't a release (X.Y.0)"}
	}
	if rMinor == 0 {
		return []string{"the removal release " + removal + " opens a major version, so the release before it can't be told"}
	}
	pMajor, pMinor := rMajor, rMinor-1
	prior := fmt.Sprintf("%d.%d.0", pMajor, pMinor)
	var problems []string
	for _, u := range hermesCronUnmet(rows, roster, migration, hermesCronIdleHoldInRelease) {
		problems = append(problems, "unmet: "+u)
	}
	const yielded, unheld, nowhere = "run yielded jobs again", "run idle installs' schedules unheld", "keep yielding migrated jobs whose runs the gateway refuses, so they run nowhere"
	for _, s := range []struct{ name, value, risk string }{
		{"hermesCronMarkerSince", since.marker, yielded}, {"hermesCronProfilesSince", since.profiles, yielded},
		{"hermesCronMigratedSince", since.migrated, yielded}, {"hermesCronTimeZoneSince", since.timeZone, yielded},
		{"hermesCronIdleHoldSince", since.idleHold, unheld},
		{"hermesCronMigratedRefusedSince", since.migratedRefused, nowhere},
	} {
		major, minor, ok := hermesCronRowRelease(s.value)
		switch {
		case !ok:
			problems = append(problems, s.name+" names no release (X.Y.0), so a rollback out of "+removal+" would "+s.risk)
		case !hermesCronBefore(major, minor, pMajor, pMinor):
			problems = append(problems, s.name+" "+s.value+" isn't strictly before "+prior+", the release a rollback out of "+removal+" lands on")
		}
	}
	for _, id := range roster {
		gate := hermesCronGates[id]
		if !gate.replaced {
			continue
		}
		major, minor, ok := hermesCronRowRelease(gate.liveSince)
		if !ok || !hermesCronBefore(major, minor, rMajor, rMinor) {
			problems = append(problems, id+": its replacement isn't live before "+removal+" (liveSince "+strconv.Quote(gate.liveSince)+"), so Off couldn't take effect in "+prior)
		}
	}
	return problems
}

// hermesCronSweepHomes is a sweeps gate's homes, "sweep (change)", in sweep
// order.
func hermesCronSweepHomes(sweeps map[string]string) string {
	names := make([]string, 0, len(sweeps))
	for name := range sweeps {
		names = append(names, name)
	}
	sort.Strings(names)
	parts := make([]string, 0, len(names))
	for _, name := range names {
		parts = append(parts, fmt.Sprintf("%s (%s)", name, sweeps[name]))
	}
	return strings.Join(parts, ", ")
}

// hermesCronYield is the job ids that yield: every replaced roster job whose
// live built-in AgentSchedule this install runs: applied, not suspended, not
// being deleted, and the operator's own (ownedBuiltinSchedule: controlled by
// this PlatformAgent and labelled a built-in), so a schedule someone else made
// at the same name never silences the Hermes cron job. lost are the replaced
// jobs with no such schedule.
func hermesCronYield(agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule, schedules map[string]*agentv1alpha1.AgentSchedule) (yield, lost []string) {
	for _, row := range rows {
		gate, known := hermesCronGates[row.Name]
		if !hermesCronReplacingRow(row) || !known || !gate.replaced {
			continue
		}
		s, ok := schedules[row.Name]
		if ok && ownedBuiltinSchedule(s, agent) && !s.Spec.Suspend && s.DeletionTimestamp == nil {
			yield = append(yield, row.Name)
		} else {
			lost = append(lost, row.Name)
		}
	}
	sort.Strings(yield)
	sort.Strings(lost)
	return yield, lost
}

// hermesCronVerdict is the HermesCron condition and whether Off is in effect.
type hermesCronVerdict struct {
	status   metav1.ConditionStatus
	reason   string
	message  string
	inEffect bool
	yield    []string
}

func namedList(items []string) string {
	if len(items) <= hermesCronMaxNamed {
		return strings.Join(items, ", ")
	}
	return fmt.Sprintf("%s and %d more", strings.Join(items[:hermesCronMaxNamed], ", "), len(items)-hermesCronMaxNamed)
}

// decideHermesCron decides the switch. unmet are the release's unmet gates;
// installMissing what this install lacks (replacing schedules, run claims);
// wasInEffect whether Off already took effect (sticky).
func decideHermesCron(wasInEffect bool, unmet, installMissing, yield, lost []string) hermesCronVerdict {
	if wasInEffect {
		v := hermesCronVerdict{status: metav1.ConditionTrue, reason: reasonHermesCronOff, inEffect: true, yield: yield,
			message: fmt.Sprintf("Hermes cron is off for %d jobs, which yield to their built-in AgentSchedules; every other job keeps running on Hermes cron", len(yield))}
		if len(lost) > 0 {
			v.status, v.reason = metav1.ConditionFalse, reasonHermesCronReplacementLost
			v.message = fmt.Sprintf("the built-in AgentSchedules of %s are missing or suspended, so those jobs run on Hermes cron again until they're back; %d jobs still yield", namedList(lost), len(yield))
		}
		return v
	}
	if len(unmet) > 0 {
		return hermesCronVerdict{status: metav1.ConditionFalse, reason: reasonHermesCronGatesUnmet,
			message: "spec.schedules.hermesCron Disabled can't take effect in this release; it needs: " + namedList(unmet) + "; nothing has changed"}
	}
	if len(installMissing) > 0 {
		return hermesCronVerdict{status: metav1.ConditionFalse, reason: reasonHermesCronInstallNotReady,
			message: "spec.schedules.hermesCron Disabled can't take effect on this install yet: " + namedList(installMissing) + "; nothing has changed"}
	}
	return hermesCronVerdict{status: metav1.ConditionTrue, reason: reasonHermesCronOff, inEffect: true, yield: yield,
		message: fmt.Sprintf("Hermes cron is off for %d jobs, which yield to their built-in AgentSchedules; every other job keeps running on Hermes cron", len(yield))}
}

// hermesCronInEffect is whether the yield list renders: Off, and it took
// effect (status.hermesCron.offSinceGeneration).
func hermesCronInEffect(agent *agentv1alpha1.PlatformAgent) bool {
	return hermesCronSetting(agent) == hermesCronOff && agent.Status.HermesCron != nil && agent.Status.HermesCron.OffSinceGeneration > 0
}

func hermesCronYieldConfigMapName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + hermesCronYieldConfigMapSuffix
}

// hermesCronEnv, hermesCronVolumes and hermesCronMounts are the platform agent
// container's share of the switch: the env and the mounted yield list, while
// Off is in effect; nothing otherwise.
func hermesCronEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.EnvVar{
		{Name: hermesCronEnvVar, Value: hermesCronEnvOff},
		{Name: hermesCronYieldFileEnvVar, Value: hermesCronYieldDir + "/" + hermesCronYieldKey},
	}
}

func hermesCronVolumes(agent *agentv1alpha1.PlatformAgent) []corev1.Volume {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.Volume{{
		Name: hermesCronYieldVolumeName,
		VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
			LocalObjectReference: corev1.LocalObjectReference{Name: hermesCronYieldConfigMapName(agent)},
			// Optional: a pod that starts before the ConfigMap exists runs with
			// nothing yielded, which is the safe side (every job on Hermes cron).
			Optional:    ptr.To(true),
			DefaultMode: ptr.To(hermesCronYieldConfigMapFileMode),
		}},
	}}
}

func hermesCronMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !hermesCronInEffect(agent) {
		return nil
	}
	return []corev1.VolumeMount{{Name: hermesCronYieldVolumeName, MountPath: hermesCronYieldDir, ReadOnly: true}}
}

// hermesCronYieldConfigMap is the yield list the agent mounts read-only.
// profiles (migrated jobs, profile to ids) is rendered as version 2 only from
// the release after the one whose agent reads it (hermesCronProfilesWritable),
// and only with an entry; otherwise the list is version 1, which any reader
// takes.
func hermesCronYieldConfigMap(agent *agentv1alpha1.PlatformAgent, yield []string, profiles map[string][]string, zoned map[string]map[string]bool) (*corev1.ConfigMap, error) {
	if yield == nil {
		yield = []string{}
	}
	// The image's reader (deploy/docker/patches/cron_off_gate.py) takes
	// version 1 with yield and mark, and version 2 adds profiles; every mark
	// is a list, never null, and within its yield list.
	doc := map[string]any{"version": 1, "yield": yield, "mark": hermesCronMarked(yield)}
	// With no migrated entry the list stays version 1, which every reader
	// takes, so a rollout never hands an older agent a list it can't read.
	if hermesCronProfilesWritable() && len(profiles) > 0 {
		entries := map[string]any{}
		marks := hermesCronMarkedProfiles(profiles, zoned)
		for p, ids := range profiles {
			entries[p] = map[string][]string{"yield": ids, "mark": marks[p]}
		}
		doc["version"], doc["profiles"] = 2, entries
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		return nil, err
	}
	return &corev1.ConfigMap{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ConfigMap"},
		// No labels of its own: applyManaged adds commonLabels, so the
		// managed-by label matches the operator's field owner and the agent's
		// name reaches a label value only through instanceLabel's truncation.
		ObjectMeta: metav1.ObjectMeta{
			Name:      hermesCronYieldConfigMapName(agent),
			Namespace: agent.Namespace,
		},
		Data: map[string]string{hermesCronYieldKey: string(raw) + "\n"},
	}, nil
}

// reconcileHermesCron writes the HermesCron condition and status.hermesCron
// onto agent and applies the yield list, before the render copy is taken so
// the platform agent's builder reads what it records. lastImage is the image
// the agent runs, which carries Hermes cron. It never fails the reconcile.
func (r *PlatformAgentReconciler) reconcileHermesCron(ctx context.Context, agent *agentv1alpha1.PlatformAgent, lastImage string) error {
	log := logf.FromContext(ctx)
	before := agent.Status.DeepCopy()
	st := agent.Status.HermesCron
	if st == nil {
		st = &agentv1alpha1.HermesCronStatus{}
	}
	st.LastImage = lastImage
	setting := hermesCronSetting(agent)
	var yield []string
	var profiles map[string][]string
	var migrated hermesCronMigrated
	var gauge *hermesCronGauge
	if setting != hermesCronOff {
		apimeta.RemoveStatusCondition(&agent.Status.Conditions, hermesCronConditionType)
		st.OffSinceGeneration, st.Yielded, st.SuspendedMigrated = 0, 0, 0
	} else {
		rows := r.builtinScheduleRows(agent)
		unmet := hermesCronUnmetInRelease(rows, hermesCronRoster)
		schedules := map[string]*agentv1alpha1.AgentSchedule{}
		var installMissing []string
		var list agentv1alpha1.AgentScheduleList
		// A role that can't read AgentSchedules, or a cluster without the CRD,
		// gets no list call: one would wait on an informer that never syncs
		// (schedulesUnreadable). Nothing then yields.
		if r.schedulesUnreadable {
			installMissing = append(installMissing, "the operator can't read AgentSchedules (the CRD is missing or the role can't list them)")
		} else if err := r.List(ctx, &list, client.InNamespace(agent.Namespace)); err != nil {
			installMissing = append(installMissing, "the operator can't list AgentSchedules: "+err.Error())
		} else {
			for i := range list.Items {
				schedules[list.Items[i].Name] = &list.Items[i]
			}
		}
		yielding, lost := hermesCronYield(agent, rows, schedules)
		policyTrue, policy := r.hermesCronProvenancePolicy(ctx, agent, schedules)
		migrated = hermesCronMigratedJobs(schedules, policyTrue, policy)
		profilesWritable := hermesCronProfilesWritable()
		if !profilesWritable {
			migrated.clear()
		}
		if !hermesCronMigratedFiringSettled() {
			// The upgrade into the release that first fires migrated
			// schedules can leave gateway pods that refuse their runs while
			// the schedules read Accepted: stand nothing migrated down yet.
			migrated.clear()
			migrated.fireUnsettled = true
		} else if migrated.yielded > 0 {
			// An upgrade that skipped a release can leave gateway pods from
			// before the fire path: while any pod runs another image,
			// nothing migrated stands down.
			if ok, why := r.hermesCronGatewayImagesSettled(ctx, agent); !ok {
				migrated.clear()
				migrated.gatewayMixed = why
			}
		}
		runClaimsOn := runClaimsDecide(agent).on
		if !runClaimsOn {
			// Off requires run claims, and their check is also what verifies
			// the gateway is the operator's own (an older gateway refuses
			// every migrated run, whatever the schedule's Accepted says). So
			// while they aren't on, no migrated job stands down: its Hermes
			// copy keeps running.
			migrated.clear()
			migrated.runClaimsOff = true
		}
		imageVerified, imageWhy := hermesCronAgentImageVerified(lastImage)
		if !imageVerified {
			installMissing = append(installMissing, imageWhy)
		}
		if !runClaimsOn {
			installMissing = append(installMissing, "run claims (spec.harness.tuning.runClaims true, and the RunClaims condition Enabled), so migrated user schedules can run")
		}
		for _, name := range lost {
			installMissing = append(installMissing, "the built-in AgentSchedule "+name)
		}
		v := decideHermesCron(st.OffSinceGeneration > 0, unmet, installMissing, yielding, lost)
		if v.inEffect && !imageVerified {
			// In effect, then an override: the agent image may not skip the
			// list at all. Empty the list, so no job runs nowhere: every job
			// runs on Hermes cron (a job a mark holds off is lifted by a
			// readable empty list), and each that yielded is held on its
			// built-in AgentSchedule (Submitted False, HermesStillRunning,
			// replacingBuiltinYielded), so none runs twice. The switch stays
			// on, degraded, until the image is the operator's again.
			v.status, v.reason, v.yield = metav1.ConditionFalse, reasonHermesCronImagesOverridden, nil
			migrated.clear()
			v.message = imageWhy + ", so no job yields: every job runs on Hermes cron, and its built-in AgentSchedule holds its runs, until the agent image is the one this operator ships"
		}
		if v.inEffect && st.OffSinceGeneration == 0 {
			st.OffSinceGeneration = agent.Generation
		}
		if !v.inEffect {
			migrated.clear()
		}
		st.Yielded = int32(min(len(v.yield)+migrated.yielded, math.MaxInt32))  // #nosec G115 -- clamped to int32's range
		st.SuspendedMigrated = int32(min(len(migrated.nonUTC), math.MaxInt32)) // #nosec G115 -- clamped to int32's range
		yield, profiles = v.yield, migrated.yield
		if v.inEffect {
			// The agent's own count, for remaining below, and whether it can
			// read the list it mounts: if not, nothing yields there, so every
			// job runs on Hermes cron and its replacement is held.
			var why string
			gauge, why = r.hermesCronGaugeOf(ctx, agent)
			if gauge == nil {
				log.V(1).Info("Hermes cron: the agent's gauge can't be read; remaining is a lower bound or unset", "why", why)
			}
			// An overridden image already empties the list and says so; the
			// override, not the reader, is what to fix first.
			if gauge != nil && gauge.YieldUnreadable && v.reason != reasonHermesCronImagesOverridden {
				v.status, v.reason = metav1.ConditionFalse, reasonHermesCronYieldUnreadable
				v.message = "the agent can't read the yield list it mounts, so no job yields there"
				if len(v.yield) > 0 {
					v.message += ", and a job whose built-in AgentSchedule would run stays on Hermes cron, its AgentSchedule holding its runs; it should yield: " + namedList(v.yield)
				}
				if len(lost) > 0 {
					v.message += "; and these replacing AgentSchedules are missing or suspended: " + namedList(lost)
				}
			}
		}
		if v.inEffect && migrated.overBound > 0 && v.status == metav1.ConditionTrue {
			// The list is written within the reader's bounds (a list past them
			// would read as unreadable, so nothing at all would yield);
			// the jobs left off run on Hermes cron alone, held by their schedules
			// (migratedYielded).
			v.status, v.reason = metav1.ConditionFalse, reasonHermesCronOverBound
		}
		v.message += hermesCronMigratedClause(migrated, profilesWritable, v.reason != reasonHermesCronYieldUnreadable)
		apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type: hermesCronConditionType, Status: v.status, Reason: v.reason,
			Message: truncateForCondition(v.message, hermesCronMessageMaxChars), ObservedGeneration: agent.Generation,
		})
	}
	st.Remaining = hermesCronRemaining(yield, gauge, migrated.running)
	if r.hermesCronRemainingPruned(agent) {
		st.Remaining = nil
	}
	if r.hermesCronSuspendedMigratedPruned(agent) {
		st.SuspendedMigrated = 0
	}
	agent.Status.HermesCron = st
	wasInEffect := before.HermesCron != nil && before.HermesCron.OffSinceGeneration > 0
	if err := r.syncHermesCronYield(ctx, agent, yield, profiles, migrated.zoned, wasInEffect); err != nil {
		if !wasInEffect || !hermesCronInEffect(agent) {
			// Not yet in effect (or leaving it): leave the status as it was, so
			// nothing renders a switch whose list wasn't applied.
			log.Error(err, "Hermes cron: can't apply the yield list; leaving the status as it was")
			agent.Status = *before
			return nil
		}
		// In effect: the list the agent mounts may be stale, so a job whose
		// replacement was lost may still yield and run nowhere. Say so,
		// loudly, naming the jobs the list should hold. An overridden image
		// stays the reason, with the failed write added: fixing the image
		// comes first.
		should := "no job"
		n := hermesCronProfileIDs(profiles)
		switch {
		case len(yield) > 0 && n > 0:
			should = namedList(yield) + fmt.Sprintf(", and %d migrated jobs under their profiles", n)
		case len(yield) > 0:
			should = namedList(yield)
		case n > 0:
			should = fmt.Sprintf("%d migrated jobs under their profiles", n)
		}
		reason := reasonHermesCronYieldNotApplied
		msg := fmt.Sprintf("the yield list can't be updated (%v); the agent may still skip a job whose built-in AgentSchedule was lost; it should yield exactly: %s", err, should)
		if prior := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType); prior != nil && prior.Reason == reasonHermesCronImagesOverridden {
			reason = reasonHermesCronImagesOverridden
			msg = prior.Message + fmt.Sprintf("; and the yield list can't be emptied (%v), so the agent may still skip what it last listed", err)
		}
		apimeta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
			Type: hermesCronConditionType, Status: metav1.ConditionFalse, Reason: reason,
			Message: truncateForCondition(msg, hermesCronMessageMaxChars), ObservedGeneration: agent.Generation,
		})
	}
	r.recordHermesCronWarning(agent, before)
	if hermesCronStatusEqual(before, &agent.Status) {
		return nil
	}
	// A CRD from before #5625 prunes status.hermesCron, so the cache never
	// holds what was written and every pass would differ: while the echo
	// record is fresh, write only a change to the condition.
	if r.hermesCronPruned(agent) && hermesCronConditionEqual(before, &agent.Status) {
		return nil
	}
	wrote := agent.Status.HermesCron.DeepCopy()
	if err := r.Status().Update(ctx, agent); err != nil {
		log.Error(err, "Hermes cron: can't write the HermesCron condition; leaving the status as it was")
		agent.Status = *before
		return nil
	}
	r.noteHermesCronEcho(ctx, agent, wrote)
	return nil
}

// hermesCronPruned reports a fresh record that the served CRD prunes
// status.hermesCron, as universeDomainPruned does for its field.
func (r *PlatformAgentReconciler) hermesCronPruned(agent *agentv1alpha1.PlatformAgent) bool {
	return r.hermesCronFieldPruned(agent, hermesCronNewerField)
}

// hermesCronRemainingPruned reports a fresh record that the served CRD stores
// status.hermesCron but prunes its remaining (a CRD from #9843's release):
// remaining is then left out of the write, so the rest of the block is still
// written rather than stalled behind a field the CRD can't hold.
func (r *PlatformAgentReconciler) hermesCronRemainingPruned(agent *agentv1alpha1.PlatformAgent) bool {
	return r.hermesCronFieldPruned(agent, hermesCronRemainingNewerField)
}

// hermesCronSuspendedMigratedPruned reports a fresh record that the served
// CRD stores status.hermesCron but prunes its suspendedMigrated (a CRD from
// before piece 3), so the rest of the block is still written.
func (r *PlatformAgentReconciler) hermesCronSuspendedMigratedPruned(agent *agentv1alpha1.PlatformAgent) bool {
	return r.hermesCronFieldPruned(agent, hermesCronSuspendedNewerField)
}

func (r *PlatformAgentReconciler) hermesCronFieldPruned(agent *agentv1alpha1.PlatformAgent, field string) bool {
	r.prunedNewerFieldsMu.Lock()
	defer r.prunedNewerFieldsMu.Unlock()
	recorded, ok := r.prunedNewerFields[usagePollKey(agent)][field]
	return ok && time.Since(recorded) < usageStatusReprobeInterval
}

// noteHermesCronEcho compares the status.hermesCron the write sent with the
// one the API server stored: a CRD that prunes the block, or only its
// remaining, gets a record for that field, re-probed after
// usageStatusReprobeInterval; one that stores what was sent clears both.
func (r *PlatformAgentReconciler) noteHermesCronEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, wrote *agentv1alpha1.HermesCronStatus) {
	key := usagePollKey(agent)
	stored := agent.Status.HermesCron
	// The fields to record: none when what was sent is what was stored; the
	// whole block when the CRD dropped it, or something besides the newer
	// fields differs; otherwise each newer field the stored copy lacks (a
	// CRD from #9843's release lacks both remaining and suspendedMigrated).
	var fields []string
	switch {
	case wrote == nil || hermesCronStatusValuesEqual(stored, wrote):
	case stored == nil:
		fields = []string{hermesCronNewerField}
	default:
		without := *wrote
		if stored.Remaining == nil && wrote.Remaining != nil {
			without.Remaining = nil
			fields = append(fields, hermesCronRemainingNewerField)
		}
		if stored.SuspendedMigrated == 0 && wrote.SuspendedMigrated != 0 {
			without.SuspendedMigrated = 0
			fields = append(fields, hermesCronSuspendedNewerField)
		}
		if len(fields) == 0 || !hermesCronStatusValuesEqual(stored, &without) {
			fields = []string{hermesCronNewerField}
		}
	}
	r.prunedNewerFieldsMu.Lock()
	defer r.prunedNewerFieldsMu.Unlock()
	if len(fields) == 0 {
		// Only a write that sent a field and saw it stored clears its record:
		// one that left remaining (or suspendedMigrated) out, its record
		// fresh, says nothing about it.
		if wrote != nil {
			delete(r.prunedNewerFields[key], hermesCronNewerField)
			if wrote.Remaining != nil {
				delete(r.prunedNewerFields[key], hermesCronRemainingNewerField)
			}
			if wrote.SuspendedMigrated != 0 {
				delete(r.prunedNewerFields[key], hermesCronSuspendedNewerField)
			}
		}
		return
	}
	if r.prunedNewerFields == nil {
		r.prunedNewerFields = map[string]map[string]time.Time{}
	}
	if r.prunedNewerFields[key] == nil {
		r.prunedNewerFields[key] = map[string]time.Time{}
	}
	for _, field := range fields {
		recorded, held := r.prunedNewerFields[key][field]
		fresh := held && time.Since(recorded) < usageStatusReprobeInterval
		r.prunedNewerFields[key][field] = time.Now()
		if !fresh {
			logf.FromContext(ctx).Info("the served CRD does not serve a status field this operator writes; apply this release's CRD to get it, which is probed again after the interval",
				"platformagent", key, "field", field, "reprobeAfter", usageStatusReprobeInterval.String())
		}
	}
}

// syncHermesCronYield applies the yield list while Off is in effect, and
// removes it on the pass that leaves Off (wasInEffect), so an install that
// never turned it off makes no call.
func (r *PlatformAgentReconciler) syncHermesCronYield(ctx context.Context, agent *agentv1alpha1.PlatformAgent, yield []string, profiles map[string][]string, zoned map[string]map[string]bool, wasInEffect bool) error {
	if !hermesCronInEffect(agent) {
		if !wasInEffect {
			return nil
		}
		cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: hermesCronYieldConfigMapName(agent), Namespace: agent.Namespace}}
		if err := r.Delete(ctx, cm); err != nil && !apierrors.IsNotFound(err) {
			return err
		}
		return nil
	}
	cm, err := hermesCronYieldConfigMap(agent, yield, profiles, zoned)
	if err != nil {
		return err
	}
	if err := ctrl.SetControllerReference(agent, cm, r.Scheme); err != nil {
		return err
	}
	return r.applyManaged(ctx, agent, cm)
}

// hermesCronStatusEqual compares what the switch writes: its condition (time
// aside) and status.hermesCron.
func hermesCronStatusEqual(a, b *agentv1alpha1.AgentStatus) bool {
	if !hermesCronConditionEqual(a, b) {
		return false
	}
	return hermesCronStatusValuesEqual(a.HermesCron, b.HermesCron)
}

// recordHermesCronWarning records a Warning for the condition the pass
// settled on, once its reason (sync result included) is final: for a lost
// replacement or an unreadable list when the reason or message changed, for an
// unapplied list when the reason changed (its message carries the API error,
// which varies). So two faults at once don't alternate into a Warning a pass.
func (r *PlatformAgentReconciler) recordHermesCronWarning(agent *agentv1alpha1.PlatformAgent, before *agentv1alpha1.AgentStatus) {
	final := apimeta.FindStatusCondition(agent.Status.Conditions, hermesCronConditionType)
	if final == nil {
		return
	}
	prior := apimeta.FindStatusCondition(before.Conditions, hermesCronConditionType)
	switch final.Reason {
	case reasonHermesCronReplacementLost, reasonHermesCronYieldUnreadable, reasonHermesCronImagesOverridden, reasonHermesCronOverBound:
		if prior == nil || prior.Reason != final.Reason || prior.Message != final.Message {
			r.recordEvent(agent, corev1.EventTypeWarning, final.Reason, final.Message)
		}
	case reasonHermesCronYieldNotApplied:
		if prior == nil || prior.Reason != final.Reason {
			r.recordEvent(agent, corev1.EventTypeWarning, final.Reason, final.Message)
		}
	}
}

// hermesCronRemaining is status.hermesCron.remaining: the larger of the
// agent's count (running and paused jobs, read from its gauge while the switch
// is in effect) and the operator's (roster jobs not yielded, the tick aside).
// Nil when it can't be told: the operator's count is zero and the agent's
// wasn't read, which the release removing Hermes cron must not read as zero.
func hermesCronRemaining(yield []string, gauge *hermesCronGauge, migratedRunning int) *int32 {
	yielded := map[string]bool{}
	for _, id := range yield {
		yielded[id] = true
	}
	own := int64(migratedRunning)
	for _, id := range hermesCronRoster {
		if id != hermesCronTickJob && !yielded[id] {
			own++
		}
	}
	if gauge != nil && gauge.Counted {
		own = max(own, gauge.Running+gauge.Paused)
	} else if own == 0 {
		return nil
	}
	n := int32(min(own, int64(math.MaxInt32))) // #nosec G115 -- clamped to int32's range
	return &n
}

// hermesCronStatusValuesEqual compares two status blocks by value.
func hermesCronStatusValuesEqual(a, b *agentv1alpha1.HermesCronStatus) bool {
	if (a == nil) != (b == nil) {
		return false
	}
	if a == nil {
		return true
	}
	if a.LastImage != b.LastImage || a.OffSinceGeneration != b.OffSinceGeneration || a.Yielded != b.Yielded || a.SuspendedMigrated != b.SuspendedMigrated {
		return false
	}
	if (a.Remaining == nil) != (b.Remaining == nil) {
		return false
	}
	return a.Remaining == nil || *a.Remaining == *b.Remaining
}

// hermesCronConditionEqual compares the HermesCron condition of two statuses.
func hermesCronConditionEqual(a, b *agentv1alpha1.AgentStatus) bool {
	ca := apimeta.FindStatusCondition(a.Conditions, hermesCronConditionType)
	cb := apimeta.FindStatusCondition(b.Conditions, hermesCronConditionType)
	if (ca == nil) != (cb == nil) {
		return false
	}
	return ca == nil || (ca.Status == cb.Status && ca.Reason == cb.Reason && ca.Message == cb.Message && ca.ObservedGeneration == cb.ObservedGeneration)
}
