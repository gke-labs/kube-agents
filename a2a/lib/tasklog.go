package lib

import "log/slog"

// WithTaskLogger is WithLogger for a client that serves one task and whose
// logger is the logger of that task, as a worker's task connection has it.
// The client's lines then pass no task key and no correlation id of their
// own: their keys are the logger's, so no line holds a key two times.
func WithTaskLogger(l *slog.Logger) ClientOption {
	return func(o *clientOptions) { o.logger, o.loggerOfTask = l, true }
}

// taskAttr is the log attribute of the id of the task of a line
// (LogKeyTask). It is the empty attribute, for which slog writes no key, for
// an empty id and for a client whose logger carries the key (WithTaskLogger).
func (c *Client) taskAttr(id string) slog.Attr {
	if id == "" || c.opts.loggerOfTask {
		return slog.Attr{}
	}
	return slog.String(LogKeyTask, id)
}

// correlationAttr is the log attribute of the correlation id of the task of
// a line (LogKeyCorrelationID). It is empty for an empty id and on the
// logger of a task (WithTaskLogger), also when that logger has no
// correlation id: the line then has the keys of its logger alone. A line
// passes it only for an envelope that this client's own process made: the
// correlation id of a stored or delivered envelope is its writer's word.
func (c *Client) correlationAttr(id string) slog.Attr {
	if id == "" || c.opts.loggerOfTask {
		return slog.Attr{}
	}
	return slog.String(LogKeyCorrelationID, id)
}
