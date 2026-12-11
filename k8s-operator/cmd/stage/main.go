// Command stage is the static copier the staging init containers run
// (internal/stagecopy, #9327). It ships in the operator's image beside the
// manager, so the images it stages need no shell.
//
//	stage install <dst>        copy this executable to dst (the copier init container)
//	stage plugin <dst>         stage an AgentPlugin image rooted at /
//	stage payload <src> <dst>  stage a persona or tools image's payload directory
//
// A failure is printed to stderr and written to the container's termination
// message, which the operator quotes in the plugin's failure condition.
package main

import (
	"fmt"
	"os"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/stagecopy"
)

// terminationLog is the kubelet's default terminationMessagePath.
const terminationLog = "/dev/termination-log"

const usage = "usage: stage install <dst> | stage plugin <dst> | stage payload <src> <dst>"

func main() {
	if err := run(os.Args[1:]); err != nil {
		msg := "stage: " + err.Error()
		fmt.Fprintln(os.Stderr, msg)
		_ = os.WriteFile(terminationLog, []byte(msg), 0o644) // #nosec G306 -- the kubelet's termination message, read by the kubelet
		os.Exit(1)
	}
}

func run(args []string) error {
	switch {
	case len(args) == 2 && args[0] == "install":
		return stagecopy.Install(args[1])
	case len(args) == 2 && args[0] == "plugin":
		return stagecopy.Plugin("/", args[1])
	case len(args) == 3 && args[0] == "payload":
		return stagecopy.Payload(args[1], args[2])
	default:
		return fmt.Errorf("%s", usage)
	}
}
