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

package alertwebhook

import "fmt"

const (
	// FormatGeneric is the format of a record that ParseGeneric makes, by the
	// name that the design gives a sender's configuration.
	FormatGeneric = "generic"

	// genericFormatName names the generic format in an error text.
	genericFormatName = "the generic format"
)

// ParseGeneric reads one notice of the generic format, which is the
// normalized alert itself: a sender that writes its own payload sends that
// form. sender is the configured name of the sender.
//
// The notice must name the schema of this package, one of the two states and
// an identifier of the episode (dedupeId). A severity that the notice does
// not give is SeverityUnknown; another severity than the four is refused,
// and so is a startsAt that is no RFC 3339 time. The record has startsAt in
// UTC. The sender and the format of the record come from the caller, never
// from the notice: what a notice gives in these two fields is dropped. A
// notice in which a field has another JSON type than the record gives it (a
// number as the sender, a list as the labels) is refused. The result is the
// record, held to the limits of the package, and the sorted names of the
// fields that it changed to hold them.
func ParseGeneric(sender string, body []byte) (Alert, []string, error) {
	var a Alert
	if err := decodeNotice(body, &a, genericFormatName); err != nil {
		return Alert{}, nil, err
	}
	if a.Schema != Schema {
		return Alert{}, nil, fmt.Errorf("the notice does not name the schema %q", Schema)
	}
	if a.Severity == "" {
		a.Severity = SeverityUnknown
	}
	return Normalize(a, sender, FormatGeneric)
}
