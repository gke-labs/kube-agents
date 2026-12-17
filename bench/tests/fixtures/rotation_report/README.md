`eval-verdict.json` has the shape of a model-rotation build's verdict (`bench-gate suite
--json-out`): two cases with the keys a real build writes, and placeholder values for the setup,
the judge, each repetition's outcome, scores and timings, and the run directories.
`release-under-test.json` carries three of the keys the rotation job writes; it has no `commit`,
so the comparison tests read fixture roles from a task directory they write, unless they add one.
Each comparison test copies this directory, adds each repetition's `results.json`, and changes the
field under test.
