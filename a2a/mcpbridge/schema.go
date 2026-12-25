package mcpbridge

import (
	"context"
	"encoding/json"
	"fmt"
)

func (s *Server) readResource(ctx context.Context, uri string) (string, error) {
	switch uri {
	case resourceURIStatus:
		return s.handleConnectionStatus(ctx)
	case resourceURIDeployments:
		return s.handleDiscoverDeployments(ctx, nil)
	case resourceURITopics:
		return s.handleReadTopics(ctx, nil)
	case resourceURITasks:
		// Gated with task_control list (upstreamTaskListAndSteer): refused, not forwarded.
		txt, _, _, err := s.handleTaskControl(ctx, json.RawMessage(`{"action":"list"}`))
		return txt, err
	case resourceURIEvents:
		if s.host != nil {
			raw, _ := json.Marshal(map[string]any{"peek_only": true})
			return s.host.HandlePollEvents(ctx, s, raw)
		}
		return "", fmt.Errorf("unknown resource URI %q", uri)
	default:
		return "", fmt.Errorf("unknown resource URI %q", uri)
	}
}

func (s *Server) resourceDefinitions() []Resource {
	defs := []Resource{
		{
			URI:         resourceURIStatus,
			Name:        "Kube-Agents Bus & Connection Status",
			Description: "Live connection health, JetStream stream usage, durable consumer liveness, and agent directory cards.",
			MIMEType:    mimeTypeMarkdown,
		},
		{
			URI:         resourceURIDeployments,
			Name:        "Discovered Kube-Agents Deployments",
			Description: "All discovered and saved kube-agents deployments across Kubernetes contexts.",
			MIMEType:    mimeTypeMarkdown,
		},
		{
			URI:         resourceURITopics,
			Name:        "Kube-Agents Blackboard Topics",
			Description: "Standing fleet and cluster state on TOPICS-STATE and TOPICS-JOURNAL.",
			MIMEType:    mimeTypeMarkdown,
		},
	}
	if upstreamTaskListAndSteer {
		defs = append(defs, Resource{
			URI:         resourceURITasks,
			Name:        "Recent Kube-Agents Tasks",
			Description: "Recent and in-flight tasks on the TASKS JetStream stream.",
			MIMEType:    mimeTypeMarkdown,
		})
	}
	if s.host != nil {
		defs = append(defs, Resource{
			URI:         resourceURIEvents,
			Name:        "Pending Push Events",
			Description: "Unread asynchronous push notifications and task events from kube-agents.",
			MIMEType:    mimeTypeMarkdown,
		})
	}
	return defs
}

// manageSessionDeleteGuidance tells the model how a delete by description works: delete never
// guesses which conversations a phrase like "both players" means, so the model lists first and
// deletes each exact alias.
const manageSessionDeleteGuidance = "delete removes exactly one conversation per call and never guesses: to delete by a description (\"both players\", \"the old triage sessions\"), call list first, then delete each exact alias it shows. A name that is not an exact alias or console token deletes nothing and returns close matches, if any."

func boolPtr(v bool) *bool { return &v }

func readOnlyAnnotations() *ToolAnnotations {
	return &ToolAnnotations{
		ReadOnlyHint:    boolPtr(true),
		DestructiveHint: boolPtr(false),
		IdempotentHint:  boolPtr(true),
		OpenWorldHint:   boolPtr(true),
	}
}

func inspectPRAnnotations() *ToolAnnotations {
	return &ToolAnnotations{
		ReadOnlyHint:    boolPtr(false),
		DestructiveHint: boolPtr(false),
		IdempotentHint:  boolPtr(true),
		OpenWorldHint:   boolPtr(true),
	}
}

func (s *Server) toolDefinitions() []ToolDefinition {
	defs := []ToolDefinition{
		{
			Name:        ToolDiscoverDeployments,
			Description: "Discover remote kube-agents deployments across Kubernetes contexts in ~/.kube/config and list saved deployment profiles.",
			Annotations: readOnlyAnnotations(),
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"kube_context": map[string]any{
						"type":        "string",
						"description": "Optional specific kubeconfig context to probe. Omit to probe all contexts in parallel.",
					},
				},
			},
		},
		{
			Name:        ToolConnectDeployment,
			Description: "Connect or switch to a remote kube-agents deployment (by name, cluster name, or kubeconfig context). Automatically manages the in-process port-forward to the in-cluster a2a-mcp listener and bearer token authentication.",
			Annotations: &ToolAnnotations{
				ReadOnlyHint:    boolPtr(false),
				DestructiveHint: boolPtr(false),
				IdempotentHint:  boolPtr(true),
				OpenWorldHint:   boolPtr(true),
			},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"deployment": map[string]any{
						"type":        "string",
						"description": "Deployment name, cluster name, or kubeconfig context to connect to. Omit to connect to the default/active deployment.",
					},
					"kube_context": map[string]any{
						"type":        "string",
						"description": "Optional kubeconfig context override: an exact context name, or a case-insensitive part of exactly one. An override applies to this connection only: it is not saved, the active deployment does not change, and reconnects keep it until the next connect_deployment.",
					},
					"namespace": map[string]any{
						"type":        "string",
						"description": "Optional Kubernetes namespace override (default: the deployment's saved namespace). An override applies to this connection only: it is not saved, the active deployment does not change, and reconnects keep it until the next connect_deployment.",
					},
				},
			},
		},
		{
			Name:        ToolConnectionStatus,
			Description: "Inspect the current kube-agents connection, A2A v2 JetStream stream capacities (TASKS, DIRECTORY, TOPICS-STATE, TOPICS-JOURNAL), durable consumer health, registered agent cards, and active session state.",
			Annotations: readOnlyAnnotations(),
			InputSchema: map[string]any{
				"type":       "object",
				"properties": map[string]any{},
			},
		},
		{
			Name: ToolSendMessage,
			Description: "Send a prompt, question, task, or command to kube-agents over the A2A v2 JetStream bus and wait for the answer (or stream live step envelopes when _meta.conversation_id is set). A turn still running when the wait ends returns its task, to read later with task_control. " +
				"To send the turn straight to an AgentProfile, name it in addressee (for example cluster) and pass its task parameters in parameters " +
				"(for cluster: project, location and cluster); read_topics with action cards lists the agent cards by profile. " +
				"The gateway refuses an unknown profile, a tier the profile doesn't run at, or a target outside the install's scope, and its notice is the answer.",
			Annotations: &ToolAnnotations{
				ReadOnlyHint:    boolPtr(false),
				DestructiveHint: boolPtr(false),
				IdempotentHint:  boolPtr(false),
				OpenWorldHint:   boolPtr(true),
			},
			InputSchema: map[string]any{
				"type":     "object",
				"required": []string{"message"},
				"properties": map[string]any{
					"message": map[string]any{
						"type":        "string",
						"description": "The prompt, question, or command (/session, /session off, delegate: ..., status, stop) to send to kube-agents.",
					},
					"mode": sendModeProperty(),
					"conversation": map[string]any{
						"type":        "string",
						"description": "Optional conversation alias or console token to send on (defaults to active conversation).",
					},
					"conversation_token": map[string]any{
						"type":        "string",
						"description": "Optional conversation token alias for conversation (for resuming a conversation by its token).",
					},
					"wait_timeout_seconds": map[string]any{
						"type":        "integer",
						"description": fmt.Sprintf("Seconds to wait for the answer before returning the still-running task to read later with task_control (default: %d, at most %d; larger values are clamped to %d).", defaultSendWaitSeconds, maxSendWaitSeconds, maxSendWaitSeconds),
					},
					"addressee": map[string]any{
						"type":        "string",
						"description": "Optional AgentProfile to send the turn to, by name (for example cluster), as a new task for it. Default: the conversation's agent. Refused on a stop word, a bare /feedback or /feedback summary, and on any /session text, a message after it included: an addressed turn is a new task for the profile, not a session.",
					},
					"parameters": map[string]any{
						"type":                 "object",
						"additionalProperties": map[string]any{"type": "string"},
						"description":          "Optional task parameters for the addressed profile, as string values (for cluster: project, location and cluster). Only with addressee.",
					},
					"reply_to": map[string]any{
						"type":        "string",
						"description": "When this message answers a card's report, the task the report said it was on (`on task <id>` in its heading); the agent then reads that report before answering. Omit for a message that answers no report.",
					},
				},
			},
		},
		manageSessionDefinition(),
		taskControlDefinition(),
		{
			Name:        ToolReadTopics,
			Description: "Read standing blackboard topics from TOPICS-STATE and TOPICS-JOURNAL (e.g. upgrade-readiness, blueprint, annotations) or DIRECTORY agent cards.",
			Annotations: readOnlyAnnotations(),
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"action": map[string]any{
						"type":        "string",
						"enum":        []string{"list", "read", "cards"},
						"description": "Action: 'list' all topics, 'read' a specific topic's latest envelope and JSON data, or 'cards' for DIRECTORY agent cards.",
					},
					"topic": map[string]any{
						"type":        "string",
						"description": "Topic name (e.g. 'upgrade-readiness', 'blueprint', 'annotations') or full subject when action is 'read'.",
					},
					"full": map[string]any{
						"type":        "boolean",
						"description": "When action is 'read', set true to return up to 64 KiB per entry instead of the default 2 KiB preview.",
					},
					"cluster": map[string]any{
						"type":        "string",
						"description": "Optional cluster name filter when action is 'read' to narrow topic entries and JSON data to a specific cluster.",
					},
				},
			},
		},
		{
			Name:        ToolInspectPR,
			Description: "Fetch a GitHub Pull Request opened or referenced by kube-agents (metadata, changed files, unified diff) and save local .diff and per-file .patch files so the PR and diffs can be opened in a local viewer.",
			Annotations: inspectPRAnnotations(),
			InputSchema: map[string]any{
				"type":     "object",
				"required": []string{"pr"},
				"properties": map[string]any{
					"pr": map[string]any{
						"type":        "string",
						"description": "GitHub PR URL (https://github.com/owner/repo/pull/123), shorthand (owner/repo#123), or PR number (#123, resolved against the deployment's configured githubRepo).",
					},
					"repo": map[string]any{
						"type":        "string",
						"description": "Optional owner/repo override if passing a bare PR number.",
					},
					"output_dir": map[string]any{
						"type":        "string",
						"description": "Optional local directory to write .diff and .patch files into.",
					},
				},
			},
		},
	}
	if upstreamDebug {
		for _, d := range defs {
			if d.Name == ToolSendMessage {
				d.InputSchema["properties"].(map[string]any)["debug"] = debugProperty()
			}
		}
	}
	if s.host != nil {
		defs = s.host.AugmentToolSchemas(defs)
	} else {
		// With no host integration, poll_events goes to the in-cluster server (handlePollEvents).
		for i := range defs {
			if defs[i].Name == ToolSendMessage {
				defs[i].Description += " " + sendMessagePollHint
			}
		}
		defs = append(defs, pollEventsDefinition())
	}
	return defs
}

// sendMessagePollHint points send_message's caller at poll_events for the card reports that
// arrive after the answer; it is advertised only when the bridge forwards poll_events.
const sendMessagePollHint = "Card reports, and a pending turn's delegated chain result, that arrive after the answer can be read with poll_events, passing the conversation_token and since cursor the answer gives."

// pollEventsDefinition is poll_events' schema in the stock bridge, which forwards the call to the
// in-cluster server. conversation_token is the server's own name for its argument, so the hint a
// send_message answer gives ("poll_events (conversation_token ..., since N)") can be followed
// as written.
func pollEventsDefinition() ToolDefinition {
	return ToolDefinition{
		Name: ToolPollEvents,
		Description: "Read the card reports, and the delegated chain results labelled with their root task id, posted to a kube-agents conversation after a send_message answer returned, newer than a cursor. " +
			"Pass the conversation_token and since that the send_message answer (or the previous poll_events answer) gives; the answer returns the new cursor for the next call. " +
			"The in-cluster server keeps reports live only: reports posted before it first heard of the conversation, or before it restarted, are gone.",
		Annotations: readOnlyAnnotations(),
		InputSchema: map[string]any{
			"type": "object",
			"properties": map[string]any{
				"conversation_token": map[string]any{
					"type":        "string",
					"description": "The server's token for the conversation, as a send_message answer reports it (\"poll_events (conversation_token ...)\"). Takes precedence over conversation. A console:conv-… token from manage_session list belongs in conversation, though the bridge maps it here too.",
				},
				"conversation": map[string]any{
					"type":        "string",
					"description": "Optional conversation alias or console token as manage_session lists it, when no conversation_token is given (defaults to the active conversation). The conversation must have had a turn sent on it.",
				},
				"since": map[string]any{
					"type":        "integer",
					"description": "Return reports newer than this cursor, as the send_message answer or the previous poll_events answer gave it (default 0: everything the server kept).",
				},
				"wait_seconds": map[string]any{
					"type":        "integer",
					"description": fmt.Sprintf("When nothing is newer than since, wait up to this many seconds for a report (default 0, at most %d; larger values are clamped to %d).", maxPollWaitSeconds, maxPollWaitSeconds),
				},
			},
		},
	}
}

// debugProperty is send_message's and task_control's debug argument, advertised only once
// something reads it (upstreamDebug).
func debugProperty() map[string]any {
	return map[string]any{
		"type":        "boolean",
		"description": "Optional debug mode (default: false). Set to true ONLY when the user explicitly asks to debug kube-agents itself (shows tool call tables, timings, and task metadata).",
	}
}

// manageSessionDefinition is manage_session's schema. transcript and clear_killed, and the
// debug argument only transcript takes, are advertised only once the in-cluster server offers
// them (upstreamTranscriptAndClearKilled).
func manageSessionDefinition() ToolDefinition {
	description := "Manage kube-agents conversations and persistent /session worker pods: list conversations, create a new conversation, switch conversations, toggle /session worker mode on/off, or delete a conversation/session."
	actions := []string{"list", "new", "switch", "session_on", "session_off", "delete"}
	if upstreamDebug {
		description = "Manage kube-agents conversations and persistent /session worker pods: list conversations, create a new conversation, switch conversations, toggle /session worker mode on/off, delete a conversation/session, or toggle debug mode on/off."
		actions = append(actions, actionDebugOn, actionDebugOff)
	}
	aliasFor := "new/switch/session_on/session_off/delete"
	props := map[string]any{
		"description": map[string]any{
			"type":        "string",
			"description": "Optional human-readable description for the conversation manage_session new creates.",
		},
	}
	if upstreamTranscriptAndClearKilled {
		description = "Manage kube-agents conversations and persistent /session worker pods: list conversations, create a new conversation, switch conversations, toggle /session worker mode on/off, delete a conversation/session, clear all killed/terminated sessions, or view the conversation transcript."
		actions = []string{"list", "new", "switch", "session_on", "session_off", "delete", "clear_killed", "transcript"}
		aliasFor = "new/switch/session_on/session_off/delete/transcript"
		if upstreamDebug {
			description = "Manage kube-agents conversations and persistent /session worker pods: list conversations, create a new conversation, switch conversations, toggle /session worker mode on/off, delete a conversation/session, clear all killed/terminated sessions, toggle debug mode on/off, or view the conversation transcript."
			actions = append(actions, actionDebugOn, actionDebugOff)
			props["debug"] = map[string]any{
				"type":        "boolean",
				"description": "Optional debug flag (default: false) to include tool call tables and timings when viewing a transcript.",
			}
		}
	}
	props["action"] = map[string]any{
		"type":        "string",
		"enum":        actions,
		"description": "Session management action to perform.",
	}
	props["alias"] = map[string]any{
		"type":        "string",
		"description": "Conversation alias (e.g. 'upgrade-triage', 'default') for " + aliasFor + ". For delete, one exact alias or console token as list shows it.",
	}
	return ToolDefinition{
		Name:        ToolManageSession,
		Description: description + " " + manageSessionDeleteGuidance,
		Annotations: &ToolAnnotations{
			ReadOnlyHint:    boolPtr(false),
			DestructiveHint: boolPtr(true),
			IdempotentHint:  boolPtr(false),
			OpenWorldHint:   boolPtr(true),
		},
		InputSchema: map[string]any{
			"type":       "object",
			"properties": props,
		},
	}
}

// sendModeProperty is send_message's mode argument. Only auto is advertised until the in-cluster
// server offers the other modes (upstreamSendModes).
func sendModeProperty() map[string]any {
	if upstreamSendModes {
		return map[string]any{
			"type":        "string",
			"enum":        []string{sendModeAuto, "platform", "session", "delegate"},
			"description": "Routing mode: 'auto' (use current conversation mode), 'platform' (route to Hermes platform agent), 'session' (ensure /session persistent Claude worker pod is active), or 'delegate' (delegate from session worker to platform agent and wait for wake synthesis).",
		}
	}
	return map[string]any{
		"type":        "string",
		"enum":        []string{sendModeAuto},
		"description": "Routing mode: 'auto' (the default) sends the turn on the conversation as it stands. Start a /session worker with manage_session session_on.",
	}
}

// taskControlDefinition is task_control's schema. The list, status and steer actions, and the
// arguments only they take, are advertised only once the in-cluster server offers them
// (upstreamTaskListAndSteer).
func taskControlDefinition() ToolDefinition {
	actions := []string{taskActionGet, taskActionStop}
	description := "Inspect or control tasks on the TASKS JetStream stream: get a task's state and answer (optionally waiting for it to finish), or stop/cancel a conversation's running task."
	props := map[string]any{
		"action": map[string]any{
			"type":        "string",
			"enum":        actions,
			"description": "Task control action to perform.",
		},
		"task_id": map[string]any{
			"type":        "string",
			"description": "Task ID to inspect when action is 'get'. With 'stop' and no conversation, the stop goes to the conversation that started this task (refused if this bridge is not tracking it).",
		},
		"conversation": map[string]any{
			"type":        "string",
			"description": "Conversation alias or token whose running task to stop when action is 'stop' (defaults to task_id's conversation when task_id is given, else the active conversation).",
		},
		"wait_timeout_seconds": map[string]any{
			"type":        "integer",
			"description": "Optional seconds to wait for an in-flight task to finish when action is 'get'.",
		},
	}
	if upstreamDebug {
		props["debug"] = debugProperty()
	}
	if upstreamTaskListAndSteer {
		actions = []string{taskActionGet, actionList, taskActionStatus, taskActionSteer, taskActionStop}
		props["action"].(map[string]any)["enum"] = actions
		description = "Inspect or control tasks on the TASKS JetStream stream: get a task's full folded state (thinking, tool activities, progress, delegation chain, result), list recent/active tasks, trigger gateway status replay, steer an in-flight task, or stop/cancel a running task."
		props["message"] = map[string]any{
			"type":        "string",
			"description": "Steering instruction text when action is 'steer'.",
		}
		props["only_active"] = map[string]any{
			"type":        "boolean",
			"description": "When action is 'list', only return non-terminal in-flight tasks.",
		}
		props["limit"] = map[string]any{
			"type":        "integer",
			"description": "Maximum number of tasks to return when action is 'list' (default: 20).",
		}
	}
	return ToolDefinition{
		Name:        ToolTaskControl,
		Description: description,
		Annotations: &ToolAnnotations{
			ReadOnlyHint:    boolPtr(false),
			DestructiveHint: boolPtr(false),
			IdempotentHint:  boolPtr(false),
			OpenWorldHint:   boolPtr(true),
		},
		InputSchema: map[string]any{
			"type":       "object",
			"properties": props,
		},
	}
}
