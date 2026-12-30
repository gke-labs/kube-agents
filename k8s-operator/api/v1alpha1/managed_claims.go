package v1alpha1

import "regexp"

// managedClaimPatterns match the names of the PersistentVolumeClaims the
// operator or the chart manages for a component other than the agent Pod: a
// claim a StatefulSet template of another workload creates, or one the
// operator creates for another workload. A PlatformAgent volume source may
// not name one. The webhook refuses a new entry that does, and the render
// leaves one out of the agent Pod and reports it. The patterns take any prefix
// before the component's own suffix, so they hold whatever the agent is named.
//
// A StatefulSet template's claim is named <template>-<StatefulSet>-<ordinal>.
// The coverage tests fail on a claim these miss: TestEveryManagedClaimIsMatched
// renders each operator builder that constructs a claim, which
// TestEveryClaimBuilderIsCoveredByTheManagedClaimTest keeps complete by
// scanning the module's sources, and TestTheChartsClaimsAreManagedClaims
// checks every claim in the chart renders.
var managedClaimPatterns = []*regexp.Regexp{
	// The shell sandbox StatefulSet <agent>-shell, templates "data" and "sshd".
	regexp.MustCompile(`^(data|sshd)-.+-shell-[0-9]+$`),
	// The A2A bus StatefulSet <agent>-a2a-nats, template "data".
	regexp.MustCompile(`^data-.+` + regexp.QuoteMeta(a2aNATSNameSuffix) + `-[0-9]+$`),
	// The bus migration's staging claim, <agent>-bus-stage-<run>, or with a
	// hashed tail when that is over 63 characters.
	regexp.MustCompile(`^.+-bus-stage-.+$`),
	// The chart's hindsight StatefulSet hindsight-postgresql, template "data".
	regexp.MustCompile(`^data-hindsight-postgresql-[0-9]+$`),
	// The report seed grant's short-lived clone of the shell sandbox's data
	// claim, <agent>-report-seed-clone: a full copy of the sandbox's data.
	regexp.MustCompile(`^.+` + regexp.QuoteMeta(ReportSeedCloneSuffix) + `$`),
}

// ReportSeedCloneSuffix names the operator's clone of the shell sandbox's
// data claim for a report seed grant, <agent>-report-seed-clone. Here so the
// render and the managed-claim pattern share one spelling.
const ReportSeedCloneSuffix = "-report-seed-clone"

// AgentDataClaimSuffix and SystemMetadataClaimName name the agent Pod's own
// claims, which a volume source may name: <agent>-data and system-metadata.
const (
	AgentDataClaimSuffix    = "-data"
	SystemMetadataClaimName = "system-metadata"
)

// ManagedClaimName reports whether claim is a claim the operator or the chart
// manages for a component other than agentName's agent Pod, which a
// PlatformAgent volume source may not name. The agent's own claims are not.
func ManagedClaimName(agentName, claim string) bool {
	if claim == agentName+AgentDataClaimSuffix || claim == SystemMetadataClaimName {
		return false
	}
	for _, p := range managedClaimPatterns {
		if p.MatchString(claim) {
			return true
		}
	}
	return false
}
