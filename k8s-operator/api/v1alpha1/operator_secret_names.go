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

package v1alpha1

import (
	"crypto/sha256"
	"encoding/hex"
	"slices"
	"strings"
)

// The fixed part of the name of each Secret that the operator writes beside
// the bus credential Secrets (A2ACredentialSecretNames) and the inference
// gateway's caller keys (inferenceKeySecretInfix,
// InferenceCallerKeysSecretName). The operator package builds each name with
// the function of this file that adds the part, and the name of a bus
// migration run's Secret from BusRunSecretInfix. OperatorSecretNameForms
// lists each form.
const (
	a2aMCPTokenSecretSuffix            = "-a2a-mcp-token"            // #nosec G101 -- Secret name suffix, not a credential
	a2aInjectNameSuffix                = "-a2a-inject"               // #nosec G101 -- Object name suffix, not a credential
	a2aDoorNameSuffix                  = "-a2a-door"                 // #nosec G101 -- Object name suffix, not a credential
	kubeProxyTLSSecretSuffix           = "-kube-proxy-tls"           // #nosec G101 -- Secret name suffix, not a credential
	credentialProxyControlSecretSuffix = "-credential-proxy-control" // #nosec G101 -- Secret name suffix, not a credential
	profileIdentitiesSecretSuffix      = "-profile-identities"
	reportSeedGrantSecretSuffix        = "-report-seed-grant" // #nosec G101 -- Secret name suffix, not a credential

	// BusRunSecretInfix is between the agent's name and the run in the name
	// of the Secret that the operator writes for a bus migration run:
	// <name>-bus-run-<run>. That Secret holds the stream digests and the
	// stream policies of the run, and no credential. The operator package
	// builds the name from it, and ends a name that is too long in a hash
	// in place of the run.
	BusRunSecretInfix = "-bus-run-" // #nosec G101 -- Part of a Secret name, not a credential
	// HermesCronOriginalsSecretInfix names the Secret keeping one profile's
	// original Hermes cron records, <name>-hermes-cron-originals-<profile hash>
	// (the cron import, #10780): records hold job prompts and chat or DM ids.
	HermesCronOriginalsSecretInfix = "-hermes-cron-originals-" // #nosec G101 -- Part of a Secret name, not a credential

	// operatorSecretNameAgent stands for the agent's name in the written
	// form of a name form.
	operatorSecretNameAgent = "<name>"
	// operatorSecretNameClass and operatorSecretNameRun stand for the part
	// behind the infix in the written form of the two infix forms.
	operatorSecretNameClass = "<class>"
	operatorSecretNameRun   = "<run>"
	// operatorSecretNameProfileHash stands for a profile's name hash behind
	// the cron originals infix.
	operatorSecretNameProfileHash = "<profilehash>"
)

// operatorSecretNameKind says how a name form is made.
type operatorSecretNameKind int

const (
	// operatorSecretNameEnding is the agent's name and a fixed ending.
	operatorSecretNameEnding operatorSecretNameKind = iota
	// operatorSecretNameInfix is the agent's name, a fixed part, and one
	// more part.
	operatorSecretNameInfix
	// operatorSecretNameFixed is one fixed name.
	operatorSecretNameFixed
)

// operatorSecretNameFamily groups the name forms by the rule that reads
// them beside the rule of credentialsRef.
type operatorSecretNameFamily int

const (
	// operatorSecretNameOther is a form that only the rule of an external
	// MCP server's credentialsRef reads.
	operatorSecretNameOther operatorSecretNameFamily = iota
	// operatorSecretNameBus is a Secret with a bus credential
	// (IsA2ACredentialSecretName).
	operatorSecretNameBus
	// operatorSecretNameInference is a caller key of the inference gateway
	// or the map of the caller keys (IsInferenceKeySecretName).
	operatorSecretNameInference
)

// OperatorSecretNameForm is the form of the name of one Secret that the
// operator writes.
type OperatorSecretNameForm struct {
	// Form is the form as the documents write it, such as
	// <name>-kube-proxy-tls or <name>-inference-key-<class>.
	Form string
	// VolumeRefused says that the volume refusals of spec.deployment read
	// the form (IsOperatorCredentialSecretName). The rule of an external MCP
	// server's credentialsRef reads each form.
	VolumeRefused bool

	kind   operatorSecretNameKind
	part   string
	family operatorSecretNameFamily
}

// Matches reports whether name has the form, for a PlatformAgent of any name.
// It reads the form of the name and no agent's name.
func (f OperatorSecretNameForm) Matches(name string) bool {
	switch f.kind {
	case operatorSecretNameEnding:
		return len(name) > len(f.part) && strings.HasSuffix(name, f.part)
	case operatorSecretNameInfix:
		agent, rest, found := strings.Cut(name, f.part)
		return found && agent != "" && rest != ""
	default:
		return name == f.part
	}
}

// OperatorSecretNameForms is the one list of the name forms of the Secrets
// that the operator writes: the Secrets with a bus credential
// (A2ACredentialSecretNames), the caller keys of the inference gateway and
// their map, the access token of the A2A MCP server, the tokens of the inject
// door and of the A2A door, the serving key of the kube-proxy, the control
// token of the credential broker, the profile identity map, the audit-report
// store's seed grant, and the Secret of a bus migration run. The operator package builds each name from the same
// parts. Tests there hold that each function that makes a Secret object
// with a name is listed with its form, that each name function gives a name
// with its form, and that each Secret of the golden renders has a form.
// Each rule that reads the form of a
// Secret name reads this list: IsOperatorSecretName, and by the family of a
// form IsA2ACredentialSecretName, IsInferenceKeySecretName and
// IsOperatorCredentialSecretName.
func OperatorSecretNameForms() []OperatorSecretNameForm {
	form := func(kind operatorSecretNameKind, written, part string, family operatorSecretNameFamily) OperatorSecretNameForm {
		return OperatorSecretNameForm{Form: written, VolumeRefused: family != operatorSecretNameOther, kind: kind, part: part, family: family}
	}
	ending := func(part string, family operatorSecretNameFamily) OperatorSecretNameForm {
		return form(operatorSecretNameEnding, operatorSecretNameAgent+part, part, family)
	}
	infix := func(part, rest string, family operatorSecretNameFamily) OperatorSecretNameForm {
		return form(operatorSecretNameInfix, operatorSecretNameAgent+part+rest, part, family)
	}
	var forms []OperatorSecretNameForm
	for _, part := range A2ACredentialSecretNames("") {
		forms = append(forms, ending(part, operatorSecretNameBus))
	}
	return append(forms,
		infix(inferenceKeySecretInfix, operatorSecretNameClass, operatorSecretNameInference),
		form(operatorSecretNameFixed, InferenceCallerKeysSecretName, InferenceCallerKeysSecretName, operatorSecretNameInference),
		ending(a2aMCPTokenSecretSuffix, operatorSecretNameOther),
		ending(a2aInjectNameSuffix, operatorSecretNameOther),
		ending(a2aDoorNameSuffix, operatorSecretNameOther),
		ending(kubeProxyTLSSecretSuffix, operatorSecretNameOther),
		ending(credentialProxyControlSecretSuffix, operatorSecretNameOther),
		ending(profileIdentitiesSecretSuffix, operatorSecretNameOther),
		ending(reportSeedGrantSecretSuffix, operatorSecretNameOther),
		infix(BusRunSecretInfix, operatorSecretNameRun, operatorSecretNameOther),
		infix(HermesCronOriginalsSecretInfix, operatorSecretNameProfileHash, operatorSecretNameOther),
	)
}

// operatorSecretNameHasFamily reports whether name has a form of the list
// with that family.
func operatorSecretNameHasFamily(name string, family operatorSecretNameFamily) bool {
	return slices.ContainsFunc(OperatorSecretNameForms(), func(f OperatorSecretNameForm) bool {
		return f.family == family && f.Matches(name)
	})
}

// IsOperatorSecretName reports whether name has one of the forms of
// OperatorSecretNameForms, for a PlatformAgent of any name. The rule reads the
// form of the name and no agent's name, so a Secret of an administrator's own
// that has such a name has the form too. It says nothing of a Secret with
// another name.
func IsOperatorSecretName(name string) bool {
	return slices.ContainsFunc(OperatorSecretNameForms(), func(f OperatorSecretNameForm) bool { return f.Matches(name) })
}

// InferenceKeySecretName is the Secret that holds the inference gateway
// caller key of one class, for a PlatformAgent of that name.
func InferenceKeySecretName(agentName, class string) string {
	return agentName + inferenceKeySecretInfix + class
}

// A2AMCPTokenSecretName is the Secret that holds the access token of the A2A
// MCP server, for a PlatformAgent of that name.
func A2AMCPTokenSecretName(agentName string) string { return agentName + a2aMCPTokenSecretSuffix }

// A2AInjectName is the name of the objects of the inject door, the Secret
// with its token among them, for a PlatformAgent of that name.
func A2AInjectName(agentName string) string { return agentName + a2aInjectNameSuffix }

// A2ADoorName is the name of the objects of the A2A door, the Secret with its
// token among them, for a PlatformAgent of that name.
func A2ADoorName(agentName string) string { return agentName + a2aDoorNameSuffix }

// KubeProxyTLSSecretName is the Secret that holds the serving key of the
// kube-proxy, for a PlatformAgent of that name.
func KubeProxyTLSSecretName(agentName string) string { return agentName + kubeProxyTLSSecretSuffix }

// CredentialProxyControlSecretName is the Secret that holds the control token
// of the credential broker, for a PlatformAgent of that name.
func CredentialProxyControlSecretName(agentName string) string {
	return agentName + credentialProxyControlSecretSuffix
}

// ProfileIdentitiesSecretName is the Secret that holds the profile identity
// map, which the credential broker and the kube-proxy mount, for a
// PlatformAgent of that name. It holds no credential.
func ProfileIdentitiesSecretName(agentName string) string {
	return agentName + profileIdentitiesSecretSuffix
}

// ReportSeedGrantSecretName is the Secret that holds the audit-report
// store's seed grant, which the gateway's agent-api-auth container mounts,
// for a PlatformAgent of that name. It holds digests and no credential.
func ReportSeedGrantSecretName(agentName string) string {
	return agentName + reportSeedGrantSecretSuffix
}

// SharedCredentialsSecretName is the default name of the shared credentials
// Secret: the Secret that the chart renders, or that an administrator makes,
// with the credentials of the install. The operator reads its keys by this
// name where the PlatformAgent names no other Secret.
const SharedCredentialsSecretName = "platform-agent-secrets" // #nosec G101 -- Secret name, not a credential

// sharedCredentialsSecretKeys are the keys that the chart, the installer and
// the operator use in the shared credentials Secret: the key of the agent's
// API server, the token and the salt of the session store, the key pair of
// the shell sandbox, the keys of the model providers, and the credentials of
// the Slack and Teams apps. An external MCP server's credentialsRef may name
// the Secret, and not one of these keys (IsSharedCredentialsSecretKey). A test
// in the operator package holds the list against the chart's templates and the
// operator's own reads.
var sharedCredentialsSecretKeys = []string{ // #nosec G101 -- Secret key names, not credentials
	"API_SERVER_KEY",
	"SESSION_KV_API_KEY",
	"SESSION_KV_SALT",
	"SANDBOX_SSH_PRIVATE_KEY",
	"SANDBOX_SSH_PUBLIC_KEY",
	"ANTHROPIC_API_KEY",
	"GEMINI_API_KEY",
	"OPENAI_API_KEY",
	"OPENAI_COMPATIBLE_API_KEY",
	"SLACK_BOT_TOKEN",
	"SLACK_APP_TOKEN",
	"TEAMS_APP_ID",
	"TEAMS_APP_PASSWORD",
}

// SharedCredentialsSecretKeys returns the keys that the chart, the installer
// and the operator use in the shared credentials Secret.
func SharedCredentialsSecretKeys() []string {
	return slices.Clone(sharedCredentialsSecretKeys)
}

// IsSharedCredentialsSecretKey reports whether name is the shared credentials
// Secret by its default name (SharedCredentialsSecretName) and key is one of
// the keys that the chart, the installer and the operator use in it. An
// external MCP server's credentialsRef may not name such a key: the server
// would get a credential of the install. Another key of that Secret is
// permitted, so an administrator can keep the key of an external MCP server
// there. The rule reads the default name only: it says nothing of a shared
// credentials Secret that an install renders under another name.
func IsSharedCredentialsSecretKey(name, key string) bool {
	return name == SharedCredentialsSecretName && slices.Contains(sharedCredentialsSecretKeys, key)
}

// HermesCronOriginalsSecretName is the Secret keeping profile's original
// Hermes cron records for the PlatformAgent agentName (the cron import,
// #10780): one per profile, named from a hash of the profile so any profile
// name fits.
func HermesCronOriginalsSecretName(agentName, profile string) string {
	sum := sha256.Sum256([]byte(profile))
	return agentName + HermesCronOriginalsSecretInfix + hex.EncodeToString(sum[:])[:hermesCronOriginalsHashLen]
}

// hermesCronOriginalsHashLen is how much of the profile's hash names its
// originals Secret.
const hermesCronOriginalsHashLen = 10
