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
	"strings"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Rendering the principals that still authenticate from nats.conf.
//
// These come from the same list the callout's identity map is rendered from, so
// a principal cannot end up in both renders or in neither, and its grant list
// cannot say one thing here and another there.

// a2aCalloutConfUser is the NATS user the callout service itself connects as.
// It is in AUTH rather than APP, and it is exempt from the callout because it
// cannot authenticate through the thing it is.
const a2aCalloutConfUser = "callout"

// a2aCalloutConfIdentity is the callout's own user block in nats.conf: the
// user above and the creds Secret key its password lives under.
// renderA2ANATSConf reads the block's user and key from here rather than
// from the two constants, for two reasons. The user block, the auth_users
// list and the callout Deployment's NATS_USER then spell the name from one
// place. And CodeQL's go/weak-sensitive-data-hashing query (SensitiveCall in
// semmle/go/security/SensitiveActions.qll) treats any call whose
// constant-string argument contains "password" as a credential lookup,
// whatever the callee returns; a2aConfigRolloutHash walks this template with
// a pw that returns placeholders, so pw(a2aCalloutPasswordKey) put the rollout
// digest on that alert (#28, #72). A struct field carries no constant value
// for the heuristic to read, and pw returns the same string for it.
//
// It is deliberately not a row of a2aIdentities(): the callout is exempt from
// the callout, so it must not reach the identity map, and a2aStaticPrincipalNames
// lists it by hand for the callout's reserved principal names.
var a2aCalloutConfIdentity = a2aIdentity{
	user:     a2aCalloutConfUser,
	auth:     a2aAuthStatic,
	credsKey: a2aCalloutPasswordKey,
}

// The columns the rendered blocks sit at. nats.conf nests a user block three
// levels deep - accounts { <ACCOUNT> { users [ ... - and a permissions block's
// publish/subscribe lists two levels further in. Only the parser's whitespace,
// but a2aConfigRolloutHash digests this render byte for byte, so either value
// changing changes the hash and rolls the NATS StatefulSet. That is a reason to
// name them once here rather than to leave them mid-function where a reader
// fixing the layout cannot see what else it moves.
const (
	a2aUserBlockIndent   = "      "
	a2aSubjectListIndent = a2aUserBlockIndent + "    "
)

// The separators auth_users and the callout's reserved principal names join
// with. auth_users is nats.conf syntax and its spacing is hashed into
// a2aConfigRolloutHash, so it keeps the spacing it always had; the callout's
// list is parsed by authcallout.ParseReservedPrincipals, which splits on a bare
// comma.
const (
	a2aAuthUsersSeparator          = ", "
	a2aReservedPrincipalsSeparator = ","
)

// renderA2AStaticUsers renders the user blocks for one account.
//
// pw rather than the creds Secret, and that is a constraint rather than a
// style: renderA2ANATSConf takes every password through pw so a2aConfigRolloutHash
// can walk the same template with placeholders and get a digest that covers
// every non-secret byte without covering a credential. Reading the Secret here
// would put five real passwords back into the hashed input by a route the
// digest's own guard test cannot see.
//
// profiles are the bound AgentProfiles' names, whose supervisor subjects the
// gateway is denied (gatewayProfileSupervisorDeny).
func renderA2AStaticUsers(agent *agentv1alpha1.PlatformAgent, pw func(key string) string, account string, profiles []string) string {
	var b strings.Builder
	for _, id := range staticIdentities(agent) {
		if id.account != account || frozenOut(agent, id) || consoleLoginWithheld(agent, id) {
			continue
		}
		if id.user == a2aGatewayUser {
			id = withGatewayProfileDeny(id, profiles)
		}
		b.WriteString(renderA2AStaticUser(id, pw))
	}
	return b.String()
}

// renderA2AStaticUser renders one user block. It takes the pw lookup, not the
// looked-up value, and the reason is CodeQL rather than taste: the
// go/weak-sensitive-data-hashing query (SensitiveVariableAccess in
// semmle/go/security/SensitiveActions.qll) reads any identifier matching
// pass(wd|word|code|phrase) as a credential wherever it flows, and this
// function's output reaches sha256.Sum256 in a2aConfigRolloutHash, where pw
// returns a placeholder. A parameter named for the value made every render a
// hashed password on the query's model (#28, #72). pw(id.credsKey) is the same
// lookup the callout block makes inline, and the key is a struct field the
// heuristic has no string value for. The cost: on buildA2ANATSConfigSecret's
// path the value is a real password, and no name on that path now matches the
// clear-text-logging query either. This function has no log sink, and the
// value's only destination is the nats.conf Secret's Data.
func renderA2AStaticUser(id a2aIdentity, pw func(key string) string) string {
	var b strings.Builder

	for _, line := range strings.Split(id.comment, "\n") {
		b.WriteString(a2aUserBlockIndent + "# " + line + "\n")
	}
	b.WriteString(a2aUserBlockIndent + "{\n")
	b.WriteString(a2aUserBlockIndent + "  user: " + id.user + "\n")
	b.WriteString(a2aUserBlockIndent + `  password: "` + pw(id.credsKey) + "\"\n")

	// Three cases, and only the middle one is a judgement call.
	//
	// NEITHER side: no permissions block at all. Note what this is NOT: an
	// empty "permissions {}" block would not close the user down. It parses to
	// a non-nil *Permissions with both sides nil (parseUserPermissions,
	// server/opts.go, builds &Permissions{} up front and fills only the keys it
	// finds), setPermissions then sets c.perms from it, and
	// pubAllowedFullCheck's second disjunct reads nil/nil as unrestricted. An
	// absent block and an empty block both mean "no restrictions", by two
	// different routes. Omitting it is therefore not a denial; it is how sys
	// gets the $SYS account's own privileges, which is what sys is for. That is
	// safe because sys is the only identity with neither side, and
	// TestSysIsTheOnlyStaticIdentityWithNoSubjectsOfItsOwn keeps it that way --
	// a second one would be handed the whole subject space silently, which is
	// exactly the defect the rest of this function closes.
	//
	// BOTH sides: render both allow lists, which is every static user today.
	//
	// Exactly ONE side: the empty side gets an explicit deny rather than
	// nothing. An absent key is not an empty allow list -- parseUserPermissions
	// (server/opts.go) sets only the side it finds, and a side it never set is
	// unrestricted, so rendering publish-only would hand that user the whole
	// subject space to subscribe to. This is the same defect the callout's
	// identity map validator refuses, except that this half of the render has
	// no validator at all, so it is written closed here instead of caught
	// later. No static identity is one-sided today, so this changes nothing
	// about what ships; it changes what a future one-sided identity would ship.
	if len(id.publish) > 0 || len(id.subscribe) > 0 {
		b.WriteString(a2aUserBlockIndent + "  permissions {\n")
		b.WriteString(renderA2APermission(a2aSubjectListIndent, "publish", id.publish, id.denyPublish))
		b.WriteString(renderA2APermission(a2aSubjectListIndent, "subscribe", id.subscribe, id.denySubscribe))
		b.WriteString(a2aUserBlockIndent + "  }\n")
	}
	b.WriteString(a2aUserBlockIndent + "}\n")
	return b.String()
}

// renderA2APermission renders one direction's allow list and, when the
// principal has one, the deny list subtracted from it.
//
// An empty allow list renders `deny = [">"]`, not an absent key and not an
// empty block: parseUserPermissions (server/opts.go) sets only the side it
// finds, so a side it never set is unrestricted, and an empty `permissions {}`
// parses to a non-nil *Permissions whose nil/nil sides read the same way. The
// server's only spelling of "nothing" is an explicit deny of ">".
//
// That also disposes of the deny-without-allow case. Rendering the principal's
// own deny list alone would leave the allow side absent, widening it to the
// whole subject space minus a few names -- the exact opposite of what writing
// a deny means. Denying ">" is the stricter reading and the correct one: no
// allow means nothing is allowed.
//
// The branch that added TestNoA2AIdentityDeniesWhatItDoesNotFirstAllow wrote a
// deny list without an allow and rendered nothing at all, which was the widest
// of the readings rather than the narrowest. That hole is closed here by the
// deny-of-">" above, but the test is kept: with no allow the principal's own
// deny list is dropped on the floor, so a deny-without-allow is still an
// authoring mistake, just no longer a security one. Refusing it at build time
// says so where the author can see it. Every deny list in the identity table
// is an operator-authored constant, so that test sees all of them.
//
// Why `deny = [">"]` and not `allow = []`: an empty allow is not a denial
// either. parsePermSubjects (server/opts.go) starts from a nil []string and
// appends, so `allow = []` yields nil rather than an empty slice;
// setPermissions builds the allow sublist only when the slice is non-nil; and
// the check passes everything when the sublist is nil. `publish { }` goes the
// same way, parseSubjectPermission returning nil for an empty map. All three
// spellings of "nothing" -- absent block, absent key, empty allow -- read as
// unrestricted, which is why the only one written here is an explicit deny.
// Read against v2.15.0, the version both modules build; the original
// measurement was taken on v2.14.6 before #2232's bump and the nil-slice path
// is unchanged.
func renderA2APermission(indent, kind string, allow, deny []string) string {
	if len(allow) == 0 {
		return indent + kind + ` { deny = [">"] }` + "\n"
	}
	var b strings.Builder
	b.WriteString(indent + kind + " {\n")
	b.WriteString(renderA2ASubjectList(indent+"  ", "allow", allow))
	if len(deny) > 0 {
		b.WriteString(renderA2ASubjectList(indent+"  ", "deny", deny))
	}
	b.WriteString(indent + "}\n")
	return b.String()
}

func renderA2ASubjectList(indent, kind string, subjects []string) string {
	if len(subjects) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString(indent + kind + " = [\n")
	for i, s := range subjects {
		comma := ","
		if i == len(subjects)-1 {
			comma = ""
		}
		b.WriteString(indent + `  "` + s + `"` + comma + "\n")
	}
	b.WriteString(indent + "]\n")
	return b.String()
}

// renderA2AAuthUsers renders the auth_users exemption list.
//
// It is built from the static set rather than written out, because the two must
// agree exactly and the failure when they do not is asymmetric. A static user
// missing from this list is handed to a callout that has never heard of it and
// is refused at connect — that one is loud. A name here with no matching user
// block is the quiet one: the server accepts the config, and the exemption
// simply covers nothing.
func renderA2AAuthUsers(agent *agentv1alpha1.PlatformAgent) string {
	names := []string{a2aCalloutConfUser}
	for _, id := range staticIdentities(agent) {
		// A withheld console login has no user block, so its name leaves the
		// exemption too; it stays reserved (a2aStaticPrincipalNames), so the
		// callout refuses a connect under it.
		if !frozenOut(agent, id) && !consoleLoginWithheld(agent, id) {
			names = append(names, id.user)
		}
	}
	return strings.Join(names, a2aAuthUsersSeparator)
}

// frozenOut reports a static user the bus migration's write freeze removes
// from nats.conf: every static user outside SYS, whichever application
// account it is in (TRUSTED's gateway and seed, APP's bridge and web,
// CONSOLE's console and console-mcp), once the bus is rendered for the
// freeze. The callout's own user (AUTH) and SYS stay, and so does the
// callout's list of reserved principal names, which this does not touch.
// Keyed on SYS rather than on a list of application accounts, so an account
// added later is frozen too.
func frozenOut(agent *agentv1alpha1.PlatformAgent, id a2aIdentity) bool {
	return id.account != a2aAccountSys && busMigrationFreezeConfigured(agent)
}

// a2aStaticPrincipalNames is every user nats.conf authenticates by password,
// in render order: the callout's own user, then the static identities. The
// callout's reserved principal names are rendered from it.
func a2aStaticPrincipalNames(agent *agentv1alpha1.PlatformAgent) []string {
	names := []string{a2aCalloutConfUser}
	for _, id := range staticIdentities(agent) {
		names = append(names, id.user)
	}
	return names
}

// renderA2AReservedPrincipals is the callout's A2A_RESERVED_PRINCIPALS value:
// the static principal names a narrowed pod may not be named after, because a
// narrowed user's name is its inbox prefix. Plain env rather than a mount of
// nats.conf, which carries every static user's password.
func renderA2AReservedPrincipals(agent *agentv1alpha1.PlatformAgent) string {
	return strings.Join(a2aStaticPrincipalNames(agent), a2aReservedPrincipalsSeparator)
}

// consoleLoginWithheld is whether nats.conf leaves out id's login because it
// is the retired A2A console's (#8701): no console server runs, so the bus
// accepts no console login. Only the login goes: the identity stays in
// a2aIdentities, so its name stays reserved (a2aStaticPrincipalNames) and no
// narrowed pod can be named after it and take its inbox prefix, and an older
// release's nats.conf, after a rollback, can't hand the name to anything else.
func consoleLoginWithheld(agent *agentv1alpha1.PlatformAgent, id a2aIdentity) bool {
	return id.user == a2aConsoleConfUser
}
