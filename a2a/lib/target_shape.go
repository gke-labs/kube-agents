package lib

import "encoding/json"

// TargetShape is the target-shape mark of a profile
// (docs/designs/profile-namespace-bound.md, "Names for the build"), as the
// profile's card (AgentCard.TargetShape) and its line for the dispatcher
// (DispatchProfile.TargetShape) carry it. The empty value is no mark. This
// change adds the type and the check only: it adds no writer of the mark and
// no code that acts on it.
type TargetShape string

// TargetShapeNamespace is the one mark of the design: a profile with it is
// bound to a namespace.
const TargetShapeNamespace TargetShape = "namespace"

// UnmarshalJSON never fails, so a mark that this build cannot read does not
// refuse the card or the dispatch config that has it. A JSON string is the
// mark, and a null is no mark. A value of another JSON type is kept as its
// JSON text, which ValidTargetShape does not know.
func (s *TargetShape) UnmarshalJSON(raw []byte) error {
	var text string
	if err := json.Unmarshal(raw, &text); err != nil {
		text = string(raw)
	}
	*s = TargetShape(text)
	return nil
}

// ValidTargetShape reports whether shape is a mark this build knows: no mark
// or TargetShapeNamespace. A card or a dispatch line with another mark still
// decodes and is kept with that mark, so that a later change can refuse the
// tasks of that one profile, and not the card or the whole config.
func ValidTargetShape(shape TargetShape) bool {
	return shape == "" || shape == TargetShapeNamespace
}
