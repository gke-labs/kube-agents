package lib

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
)

// The schedule destinations table
// (docs/designs/scheduling-on-profiles.md, "A destination override per
// schedule"): the channels a built-in schedule's reports post to instead of
// the home channel. The operator owns it, a ConfigMap of one JSON document
// (schedule name to platform key to channel) mounted read-only as a
// directory in the gateway pod and in the Hermes bridge's container. A
// reader opens the file on every use, so a change needs no restart. The
// bridge's incident route is the one reader today; the gateway's delivery
// path is the design's second and does not read it yet.
// This file holds what the readers share: the file's name, the platform
// keys, the decoder, and the shapes a channel takes on Slack and Google
// Chat, which are a home channel's.
const (
	// ScheduleDestinationsFileName is the table's file in the mounted
	// directory, the ConfigMap's one key (the operator's
	// scheduleDestinationsKey).
	ScheduleDestinationsFileName = "destinations.json"
	// ScheduleDestinationKeySlack, ScheduleDestinationKeyGchat and
	// ScheduleDestinationKeyTeams are an entry's platform keys, spelled as
	// the design spells the fields of a spec.schedules.destinations entry,
	// a list the PlatformAgent does not have yet.
	ScheduleDestinationKeySlack = "slack"
	ScheduleDestinationKeyGchat = "googleChat"
	ScheduleDestinationKeyTeams = "teams"
	// ScheduleDestinationsMaxBytes bounds a read of the table: the size a
	// ConfigMap's data cannot pass, so a larger file is not the operator's.
	ScheduleDestinationsMaxBytes = 1 << 20
	// slackMinChannelIDLen is the shortest id SlackIsHomeChannelID takes:
	// the prefix letter and at least two characters after it.
	slackMinChannelIDLen = 3
	// slackPublicChannelPrefix and slackPrivateChannelPrefix start a public
	// and a private channel's id; a direct message's starts with "D".
	slackPublicChannelPrefix  = 'C'
	slackPrivateChannelPrefix = 'G'
	// gchatSpacesPrefix starts a Google Chat space's resource name.
	gchatSpacesPrefix = "spaces/"
	// gchatNameSep separates the parts of a Google Chat resource name.
	gchatNameSep = "/"
)

// ScheduleDestinations is the decoded table: schedule name, then platform
// key (ScheduleDestinationKeySlack and the rest), then channel. A value is
// as the file holds it; a reader checks its shape on every use.
type ScheduleDestinations map[string]map[string]string

// ReadScheduleDestinations decodes the table file at path. A file that is
// missing, unreadable, over ScheduleDestinationsMaxBytes or not the one
// document is an error and no table; the caller reads that as an empty
// table and logs it. A platform key this release does not know is kept and
// ignored.
func ReadScheduleDestinations(path string) (ScheduleDestinations, error) {
	f, err := os.Open(path) // #nosec G304 -- the operator-projected table file, named by the reader's own configuration, not task data
	if err != nil {
		return nil, err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, ScheduleDestinationsMaxBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > ScheduleDestinationsMaxBytes {
		return nil, fmt.Errorf("the table is over %d bytes", ScheduleDestinationsMaxBytes)
	}
	var table ScheduleDestinations
	if err := json.Unmarshal(raw, &table); err != nil {
		return nil, fmt.Errorf("the table is not a JSON object of schedule name to platform to channel: %w", err)
	}
	return table, nil
}

// SlackIsHomeChannelID reports a public ("C...") or private ("G...")
// channel id: a prefix letter and upper-case letters or digits after it. A
// DM ("D...") is not a home channel.
func SlackIsHomeChannelID(id string) bool {
	if len(id) < slackMinChannelIDLen || (id[0] != slackPublicChannelPrefix && id[0] != slackPrivateChannelPrefix) {
		return false
	}
	for _, r := range id[1:] {
		if (r < 'A' || r > 'Z') && (r < '0' || r > '9') {
			return false
		}
	}
	return true
}

// GchatIsSpaceName reports whether s is a bare space resource name
// ("spaces/AAA", nothing nested under it).
func GchatIsSpaceName(s string) bool {
	id, found := strings.CutPrefix(s, gchatSpacesPrefix)
	return found && id != "" && !strings.Contains(id, gchatNameSep)
}
