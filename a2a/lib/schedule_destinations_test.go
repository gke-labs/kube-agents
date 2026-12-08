package lib

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestHomeChannelShapes: the shapes a home channel and a schedule
// destination take on Slack and Google Chat.
func TestHomeChannelShapes(t *testing.T) {
	t.Parallel()
	for id, want := range map[string]bool{
		"C0123ABCDEF": true, "G0123ABCDEF": true, "C01": true,
		"": false, "C0": false, "D0123ABCDEF": false, "c0123abcdef": false, "C0123abc": false,
		"C0123/1763100000.000100": false, " C0123ABCDEF": false, "spaces/AAA": false,
	} {
		if got := SlackIsHomeChannelID(id); got != want {
			t.Errorf("SlackIsHomeChannelID(%q) = %v, want %v", id, got, want)
		}
	}
	for name, want := range map[string]bool{
		"spaces/AAA": true, "spaces/AAAAexample-_1": true,
		"": false, "spaces/": false, "spaces": false, "spaces/AAA/threads/t1": false, "AAA": false, "C0123ABCDEF": false,
	} {
		if got := GchatIsSpaceName(name); got != want {
			t.Errorf("GchatIsSpaceName(%q) = %v, want %v", name, got, want)
		}
	}
}

// TestReadScheduleDestinations: the operator's document decodes to schedule
// name, platform key, channel; anything else is an error and no table.
func TestReadScheduleDestinations(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	write := func(name, body string) string {
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	table, err := ReadScheduleDestinations(write("full.json", `{"compliance-audit": {"slack": "C0DEST", "googleChat": "spaces/DEST", "teams": "19:a@thread.tacv2", "later": "x"}}`))
	if err != nil {
		t.Fatal(err)
	}
	entry := table["compliance-audit"]
	if entry[ScheduleDestinationKeySlack] != "C0DEST" || entry[ScheduleDestinationKeyGchat] != "spaces/DEST" || entry[ScheduleDestinationKeyTeams] != "19:a@thread.tacv2" {
		t.Errorf("entry = %v", entry)
	}
	for name, body := range map[string]string{"empty.json": `{}`, "null.json": `null`} {
		if table, err := ReadScheduleDestinations(write(name, body)); err != nil || len(table) != 0 {
			t.Errorf("%s: table %v, err %v; want an empty table", name, table, err)
		}
	}
	for name, body := range map[string]string{
		"blank.json":   ``,
		"cut.json":     `{"a": {"slack": "C0DEST"`,
		"array.json":   `[]`,
		"flat.json":    `{"a": "C0DEST"}`,
		"number.json":  `{"a": {"slack": 5}}`,
		"trailer.json": `{} {}`,
		"big.json":     `{}` + strings.Repeat(" ", ScheduleDestinationsMaxBytes),
	} {
		if table, err := ReadScheduleDestinations(write(name, body)); err == nil || table != nil {
			t.Errorf("%s: table %v, err %v; want an error and no table", name, table, err)
		}
	}
	if table, err := ReadScheduleDestinations(filepath.Join(dir, "absent.json")); err == nil || table != nil {
		t.Errorf("absent file: table %v, err %v", table, err)
	}
	// A document of exactly the limit still reads.
	atLimit := `{}` + strings.Repeat(" ", ScheduleDestinationsMaxBytes-len(`{}`))
	if _, err := ReadScheduleDestinations(write("limit.json", atLimit)); err != nil {
		t.Errorf("a document of exactly the limit: %v", err)
	}
}
