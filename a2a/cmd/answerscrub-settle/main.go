// Command answerscrub-settle prints its input as the answer scrub leaves it
// for good (#9847): standard input through the whole chain after a last
// scrub (ScrubInline, ScrubKeySeparatorForms, ScrubMarkerBracketRuns, which
// settles the text), to standard output. A fleet-audit child's
// record seal (audit_report.py) runs it, so a record is sealed over what the
// executor's and the gateway's scrubs leave unchanged, and its digest holds
// on the way to the parent.
//
// It is pure: it reads standard input and writes standard output and
// standard error, and reads no file, no environment variable and no network
// (TestTheCommandReadsOnlyStandardInput pins its imports).
//
// Exit status: 0 with the settled text on standard output; 2 when the input
// is over maxInputBytes or can't be read, or the output can't be written; 3 when the chain didn't settle
// within its bound, so the text is not one a seal may cover.
package main

import (
	"fmt"
	"io"
	"os"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// maxInputBytes bounds what one call reads: a child's result's cap
// (lib.ChildResultTextCap, 64 KiB), well past a sealed record's
// (audit_report.RECORD_MAX_BYTES, 24 KiB). Each call runs the chain twice,
// and a text that takes every round costs about ten scrub passes.
const maxInputBytes = 64 << 10

func main() {
	os.Exit(run(os.Stdin, os.Stdout, os.Stderr))
}

func run(in io.Reader, out, errOut io.Writer) int {
	raw, err := io.ReadAll(io.LimitReader(in, maxInputBytes+1))
	if err != nil {
		fmt.Fprintln(errOut, "answerscrub-settle: the input could not be read")
		return 2
	}
	if len(raw) > maxInputBytes {
		fmt.Fprintf(errOut, "answerscrub-settle: the input is over %d bytes\n", maxInputBytes)
		return 2
	}
	settled := chain(string(raw))
	if chain(settled) != settled {
		fmt.Fprintln(errOut, "answerscrub-settle: the text did not settle within the bound")
		return 3
	}
	if _, err := io.WriteString(out, settled); err != nil {
		return 2
	}
	return 0
}

// chain is the gateway's pass over a child's result, and what an executor
// runs after its last scrub with no seen values.
func chain(s string) string {
	return answerscrub.ScrubMarkerBracketRuns(answerscrub.ScrubKeySeparatorForms(answerscrub.ScrubInline(s)))
}
