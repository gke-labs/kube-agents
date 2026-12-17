`eval-verdict.json` has the shape of a model-rotation build's verdict (`bench-gate suite
--json-out`): two cases with the keys a real build writes, and placeholder values for the setup,
the judge, the results and the run directories. Each test copies this directory and changes the
field under test.
