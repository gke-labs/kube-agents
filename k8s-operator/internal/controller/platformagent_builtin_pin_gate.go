/*
Copyright 2026 The Kubernetes Authors.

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
	"errors"
	"fmt"
	"os"
	"slices"
	"sort"
	"strings"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The pin gate (#9839, generalising #9905's sa-role-watch gate): a built-in row that sets
// PinGate renders only while the live AgentProfile it names passes that profile's pins, read
// on every pass. An admission policy checks a profile on create and update only, so a
// profile written before the policy, or where it doesn't render, is never checked by it; the
// gate re-checks the live object.
//
// The pins come from one document the chart renders (kube-agents.profilePins) and sets on
// the operator as profilePinsEnv: JSON keyed by profile name. The chart renders each
// profile's admission policy constants from the same helpers, so the policy and the gate
// can't drift apart, and the operator holds no pin of its own. The helpers entry renders
// always, whether or not the chart ships the profile (profileShips) or its policy renders
// (admissionPolicy), since that policy can pin a hand-made profile.
const (
	profilePinsEnv = "KUBE_AGENTS_PROFILE_PINS"

	// profilePinsDocument and noPinDocumentLogMsg: the document unset is an operator ahead
	// of its chart (an upgrade in flight). Every gated row is withheld, logged once per
	// process where its profile is installed, with no condition: there is no admission
	// policy from that chart for the profile either.
	noPinDocumentLogMsg = "pin-gated built-in rows withheld: no pin document (" + profilePinsEnv + " unset)"

	// olderPinDocumentLogMsg: a document whose profile entry lacks a pin this operator
	// checks (errOlderPinDocument) is from an older chart, an upgrade in flight. Each row
	// gated on that profile is withheld with no condition, logged once per process.
	olderPinDocumentLogMsg = "pin-gated built-in rows withheld: the pin document (" + profilePinsEnv + ") is from an older chart, and lacks a pin this operator checks"

	// pinValueCap caps a value a namespace admin wrote, in a condition message.
	pinValueCap = 200

	// scriptBusFailureFmt is a spec.scripts entry whose bus isn't the chart's: the entry's
	// name, the bus seen and the bus expected.
	scriptBusFailureFmt = "scripts.%s.bus: its bus is %t, not %t"
	// scriptBusNullMsg: a null scriptBus is malformed, never an older chart's entry, which
	// leaves the key out.
	scriptBusNullMsg = "scriptBus is null, not the list of script names the chart writes"
)

// errOlderPinDocument is a profile entry that lacks a pin this operator checks, as an older
// chart writes it (the helpers entry's scriptBus key left out, say). Mixed versions, an
// operator ahead of its chart: pinVerdict returns it, and the row is withheld silently, as with
// no document at all, until the chart catches up. Not read as an empty pin, which an older
// chart's profile could pass without the chart meaning it. A check returns it only once the
// pins an older chart does write (admissionPolicy, profileShips) pass, so those stay loud.
var errOlderPinDocument = errors.New("the pin document is from an older chart")

// profilePinChecks is each profile the operator can check, by name: the profile's pin
// failures for a row, each prefixed with the pin it names. A profile the document names that
// isn't here is withheld loudly ("the operator has no pin checks for it"), and a key in the
// document the operator doesn't know of is otherwise ignored, so a newer chart's extra
// profile doesn't break an older operator in a rollback.
var profilePinChecks = map[string]func(entry json.RawMessage, profile *agentv1alpha1.AgentProfile, row builtinSchedule) ([]string, error){
	helpersProfileName: helpersPinFailures,
}

// pinRowRequirements is each gated row's own requirement, outside its profile's pins: a
// parameter its script refuses to run without, say. "" passes.
var pinRowRequirements = map[string]func(row builtinSchedule) string{
	saRoleWatchCanaryName: func(row builtinSchedule) string {
		if row.Spec.Parameters[saRoleWatchManagementProjectParameter] == "" {
			return "the PlatformAgent sets no management project (spec.harness.projectId), which the script requires"
		}
		return ""
	},
}

// readProfilePins reads profilePinsEnv: set is false when it is unset or blank, and err
// non-nil when it isn't a JSON object, or is null. An empty object, which the chart never
// writes, is a document that covers no profile: each gated row is then withheld as one its
// document doesn't cover.
func readProfilePins() (doc map[string]json.RawMessage, set bool, err error) {
	raw := strings.TrimSpace(os.Getenv(profilePinsEnv))
	if raw == "" {
		return nil, false, nil
	}
	if err := json.Unmarshal([]byte(raw), &doc); err != nil {
		return nil, true, fmt.Errorf("%s is not a JSON object: %v", profilePinsEnv, err)
	}
	if doc == nil {
		return nil, true, fmt.Errorf("%s is null", profilePinsEnv)
	}
	return doc, true, nil
}

// pinVerdict is the pure verdict on a gated row against the live profile it names, given
// the pin document: pass, or each reason it fails, named by pin. No client, env or clock, so
// the tests drive it table by table. In order:
//   - the document names the profile ("no pins configured for profile X" otherwise: the
//     document exists but doesn't cover it, so it fails closed, loudly);
//   - the operator has checks for that profile;
//   - the profile passes them (each failure named with its pin's prefix);
//   - the row's own requirement (pinRowRequirements).
//
// older is errOlderPinDocument where the document is an older chart's, and nil otherwise:
// the row fails then, with no reason, and is withheld silently.
func pinVerdict(doc map[string]json.RawMessage, profile *agentv1alpha1.AgentProfile, row builtinSchedule) (pass bool, failed []string, older error) {
	name := row.Spec.ProfileRef.Name
	entry, ok := doc[name]
	if !ok || len(entry) == 0 || string(entry) == "null" {
		return false, []string{"no pins configured for profile " + name}, nil
	}
	check, ok := profilePinChecks[name]
	if !ok {
		return false, []string{"the operator has no pin checks for profile " + name}, nil
	}
	failed, err := check(entry, profile, row)
	if errors.Is(err, errOlderPinDocument) {
		return false, nil, errOlderPinDocument
	}
	if err != nil {
		return false, []string{fmt.Sprintf("the pins for profile %s are malformed: %v", name, err)}, nil
	}
	if req, ok := pinRowRequirements[row.Name]; ok {
		if why := req(row); why != "" {
			failed = append(failed, why)
		}
	}
	return len(failed) == 0, failed, nil
}

// helpersPins is the helpers profile's entry in the pin document, as the chart writes it:
// whether its admission policy renders, its image repositories, scriptsOnly, tools "none",
// each script entry's pinned path, and the scripts that opt in to the bus.
type helpersPins struct {
	AdmissionPolicy *bool `json:"admissionPolicy"`
	// ProfileShips is whether the chart ships the helpers profile. The entry renders
	// whether or not it does (its admission policy can pin a hand-made helpers profile),
	// and a gated row on a profile the chart doesn't ship is withheld.
	ProfileShips *bool `json:"profileShips"`
	Images       struct {
		Harness string `json:"harness"`
		Persona string `json:"persona"`
	} `json:"images"`
	ScriptsOnly *bool             `json:"scriptsOnly"`
	Tools       string            `json:"tools"`
	ScriptPaths map[string]string `json:"scriptPaths"`
	// ScriptBus is the script names whose spec.scripts entry sets bus
	// (kube-agents.helpersScriptBus); every other entry leaves it false. Raw, so the key
	// absent (empty: an older chart's entry, errOlderPinDocument, not an empty list) and
	// null (malformed) differ.
	ScriptBus json.RawMessage `json:"scriptBus"`
}

// helpersPinFailures is each helpers pin the profile fails for row, named: the admission
// policy rendering (every gated helpers row's script reaches broker routes that trust the
// profile, so it renders only where the policy pins it too), the row's script entry and its
// pinned path, every script entry's bus, scriptsOnly, tools, and the persona and harness
// images. An entry with no scriptBus is an older chart's (errOlderPinDocument).
func helpersPinFailures(entry json.RawMessage, profile *agentv1alpha1.AgentProfile, row builtinSchedule) ([]string, error) {
	var pins helpersPins
	if err := json.Unmarshal(entry, &pins); err != nil {
		return nil, err
	}
	if pins.AdmissionPolicy == nil || pins.ProfileShips == nil || pins.ScriptsOnly == nil || pins.Images.Harness == "" || pins.Images.Persona == "" || pins.Tools != "none" {
		return nil, fmt.Errorf("not the {admissionPolicy, profileShips, images: {harness, persona}, scriptsOnly, tools: \"none\", scriptPaths, scriptBus} the chart writes")
	}
	var scriptBus []string
	if len(pins.ScriptBus) > 0 {
		if string(pins.ScriptBus) == "null" {
			return nil, errors.New(scriptBusNullMsg)
		}
		if err := json.Unmarshal(pins.ScriptBus, &scriptBus); err != nil {
			return nil, err
		}
	}
	var failed []string
	if !*pins.ProfileShips {
		failed = append(failed, "profile-not-shipped: the chart doesn't ship the helpers profile, so this one isn't the chart's")
	}
	if !*pins.AdmissionPolicy {
		failed = append(failed, "no-admission-policy: the kube-agents-helpers-script-paths admission policy doesn't render on this install")
	}
	// An older chart's entry (no scriptBus), after the pins it does write: those stay loud.
	if len(pins.ScriptBus) == 0 {
		if len(failed) > 0 {
			return failed, nil
		}
		return nil, errOlderPinDocument
	}
	script := row.Spec.Script
	want, pinned := pins.ScriptPaths[script]
	switch {
	case script == "":
		failed = append(failed, "scriptPaths: the row runs no script")
	case !pinned:
		failed = append(failed, fmt.Sprintf("scriptPaths.%s: no pinned path", script))
	default:
		found := false
		for _, s := range profile.Spec.Scripts {
			if s.Name != script {
				continue
			}
			found = true
			if s.Path != want {
				failed = append(failed, fmt.Sprintf("scriptPaths.%s: its path is %q, not %q", script, truncateForCondition(s.Path, pinValueCap), want))
			}
		}
		if !found {
			failed = append(failed, fmt.Sprintf("scriptPaths.%s: spec.scripts has no %s entry", script, script))
		}
	}
	failed = append(failed, helpersScriptBusFailures(profile.Spec.Scripts, scriptBus)...)
	if *pins.ScriptsOnly && !profile.Spec.ScriptsOnly {
		failed = append(failed, "scriptsOnly: spec.scriptsOnly isn't true")
	}
	if n := len(profile.Spec.Tools); n > 0 {
		failed = append(failed, fmt.Sprintf("tools: spec.tools has %d entries, and must have none", n))
	}
	if !helpersImageInRepository(profile.Spec.Persona.Image, pins.Images.Persona) {
		failed = append(failed, fmt.Sprintf("images.persona: %q isn't in the repository %q", truncateForCondition(profile.Spec.Persona.Image, pinValueCap), pins.Images.Persona))
	}
	if !helpersImageInRepository(profile.Spec.Harness.Image, pins.Images.Harness) {
		failed = append(failed, fmt.Sprintf("images.harness: %q isn't in the repository %q", truncateForCondition(profile.Spec.Harness.Image, pinValueCap), pins.Images.Harness))
	}
	return failed, nil
}

// helpersScriptBusFailures is each spec.scripts entry whose bus isn't the chart's: true
// exactly where listed (scriptBus) names it. Every entry, not only the row's script: the pin
// keeps the whole profile to the chart's declared intent. A convenience, not a boundary
// (AgentProfileScript.Bus): a script can read the pod's bus token either way.
func helpersScriptBusFailures(scripts []agentv1alpha1.AgentProfileScript, listed []string) []string {
	var failed []string
	for _, s := range scripts {
		if want := slices.Contains(listed, s.Name); s.Bus != want {
			failed = append(failed, fmt.Sprintf(scriptBusFailureFmt, s.Name, s.Bus, want))
		}
	}
	return failed
}

// pinGateVerdict decides whether a PinGate row renders: render, or the reason not to (empty
// to withhold it silently). The impure steps around pinVerdict:
//   - the agent is in the release's own namespace (r.OperatorNamespace), where the chart's
//     admission policies hold its profiles. Silent anywhere else;
//   - its profile is installed. Not installed (absent, being deleted, no AgentProfile CRD,
//     or a role that can't read AgentProfiles) is silent, as installedProfileRows drops any
//     row whose profile isn't installed;
//   - the profile reads. Any other error, a 403 included, withholds it with the error;
//   - the pin document is set. Unset, an operator ahead of its chart, withholds it with no
//     condition and one log line per process (noPinDocumentNoted); malformed withholds it
//     loudly;
//   - pinVerdict passes. An older chart's document (errOlderPinDocument) withholds it
//     with no condition and one log line per process (olderPinDocumentLogged).
func (r *PlatformAgentReconciler) pinGateVerdict(ctx context.Context, agent *agentv1alpha1.PlatformAgent, row builtinSchedule) (reason string, render bool) {
	if r.OperatorNamespace == "" || agent.Namespace != r.OperatorNamespace {
		return "", false
	}
	if r.agentProfilesUnreadable {
		return "", false
	}
	name := row.Spec.ProfileRef.Name
	// No pin document: an operator ahead of its chart, with no admission policy from that
	// chart either. No condition, whatever a profile read would say; logged once per
	// process where the profile is installed (noPinDocumentNoted).
	doc, set, docErr := readProfilePins()
	if !set {
		r.noPinDocumentNoted(ctx, agent.Namespace, name)
		return "", false
	}
	var profile agentv1alpha1.AgentProfile
	err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, &profile)
	switch {
	case apierrors.IsNotFound(err), meta.IsNoMatchError(err):
		return "", false
	case err != nil:
		return fmt.Sprintf("the %s AgentProfile could not be read (%v)", name, err), false
	case profile.DeletionTimestamp != nil:
		return "", false
	}
	if docErr != nil {
		return "the pin document is malformed: " + docErr.Error(), false
	}
	if pass, failed, older := pinVerdict(doc, &profile, row); !pass {
		if errors.Is(older, errOlderPinDocument) {
			if r.olderPinDocumentLogged.CompareAndSwap(false, true) {
				logf.FromContext(ctx).Info(olderPinDocumentLogMsg, "profile", name)
			}
			return "", false
		}
		return fmt.Sprintf("the %s AgentProfile fails its pins: %s", name, strings.Join(failed, "; ")), false
	}
	return "", true
}

// noPinDocumentNoted logs noPinDocumentLogMsg once per operator process, and only where the
// profile is installed: where it isn't, the row wouldn't render anyway. A read that fails
// says nothing, as the verdict says nothing without the document.
func (r *PlatformAgentReconciler) noPinDocumentNoted(ctx context.Context, namespace, name string) {
	if r.noPinDocumentLogged.Load() {
		return
	}
	var profile agentv1alpha1.AgentProfile
	if err := r.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &profile); err != nil || profile.DeletionTimestamp != nil {
		return
	}
	if r.noPinDocumentLogged.CompareAndSwap(false, true) {
		logf.FromContext(ctx).Info(noPinDocumentLogMsg)
	}
}

// withheldPinGateRows is rows less each PinGate row that may not render, and why, one entry
// per row withheld with a reason (a row withheld silently has none), sorted by row name. It
// fails closed: a row it withholds is not rendered, and one already rendered is deleted
// (deleteWithheldPinGateRows, and withdrawPinGateRows at the top of every pass).
func (r *PlatformAgentReconciler) withheldPinGateRows(ctx context.Context, agent *agentv1alpha1.PlatformAgent, rows []builtinSchedule) (kept []builtinSchedule, withheld []string) {
	for _, row := range rows {
		if !row.PinGate {
			kept = append(kept, row)
			continue
		}
		reason, render := r.pinGateVerdict(ctx, agent, row)
		if render {
			kept = append(kept, row)
			continue
		}
		if reason != "" {
			withheld = append(withheld, row.Name+" is not rendered: "+reason)
		}
	}
	sort.Strings(withheld)
	return kept, withheld
}
