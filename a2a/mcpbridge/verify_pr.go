package mcpbridge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const (
	// envVerifyScript points the workstation bridge at scripts/kube_agents_verify.py
	// so verify_pr runs offline without cluster credentials.
	envVerifyScript           = "KUBE_AGENTS_VERIFY_SCRIPT"
	verifyBinaryName          = "kube-agents-verify"
	pythonBinaryName          = "python3"
	verifyTimeout             = 30 * time.Second
	maxVerifyOutputBytes      = 512 << 10
	verifyTruncatedSuffix     = "\n\n_(output truncated at size cap)_\n"
	verifyFlagRepoRoot        = "--repo-root"
	verifyFlagBaseRef         = "--base-ref"
	verifyFlagHeadRef         = "--head-ref"
	verifyFlagWorktree        = "--worktree"
	verifyFlagFiles           = "--files"
	verifyFlagKnowledgeRoot   = "--knowledge-root"
	verifyFlagMaxRisk         = "--max-risk"
	verifyFlagPostMergeMarker = "--post-merge-marker"
	verifyFlagPostMergeMode   = "--post-merge-mode"
	verifyFlagFormat          = "--format"
	verifyFlagFailOn          = "--fail-on"
	verifyFailOnNever         = "never"
	verifyFormatMarkdown      = "markdown"
	verifyFormatJSON          = "json"
	verifyFormatGitHubSummary = "github-summary"
	verifyPostMergeReport     = "report"
	verifyPostMergeSilent     = "silent"
	verifyRiskLow             = "low"
	verifyRiskMedium          = "medium"
	verifyRiskHigh            = "high"
	verifyRiskCritical        = "critical"
	verifyOptionPrefix        = "-"
	verifyNULChar             = "\x00"
)

var (
	errVerifyNotConfigured = fmt.Errorf(
		"verify_pr is not configured: set %s to the path of scripts/kube_agents_verify.py, "+
			"place %s on PATH, or run `python3 scripts/kube_agents_verify.py --mcp` directly",
		envVerifyScript,
		verifyBinaryName,
	)
	allowedVerifyFormats = map[string]bool{
		verifyFormatMarkdown:      true,
		verifyFormatJSON:          true,
		verifyFormatGitHubSummary: true,
	}
	allowedVerifyMaxRisks = map[string]bool{
		verifyRiskLow:      true,
		verifyRiskMedium:   true,
		verifyRiskHigh:     true,
		verifyRiskCritical: true,
	}
	allowedVerifyPostMergeModes = map[string]bool{
		verifyPostMergeReport: true,
		verifyPostMergeSilent: true,
	}
)

type verifyPRArgs struct {
	RepoRoot        string   `json:"repo_root"`
	BaseRef         string   `json:"base_ref"`
	HeadRef         string   `json:"head_ref"`
	Worktree        bool     `json:"worktree"`
	Files           []string `json:"files"`
	KnowledgeRoot   string   `json:"knowledge_root"`
	MaxRisk         string   `json:"max_risk"`
	PostMergeMarker bool     `json:"post_merge_marker"`
	PostMergeMode   string   `json:"post_merge_mode"`
	Format          string   `json:"format"`
}

func verifyPRDefinition() ToolDefinition {
	return ToolDefinition{
		Name: ToolVerifyPR,
		Description: "Run deterministic kube-agents pre-merge verification (Decision Memory OKF DEC-*/LES-* guards " +
			"plus 4-axis PR risk classification) against a local GitOps repository or manifest paths. " +
			"Runs offline on the workstation with zero LLM calls and zero cluster permissions.",
		InputSchema: map[string]any{
			"type":     "object",
			"required": []string{"repo_root"},
			"properties": map[string]any{
				"repo_root": map[string]any{
					"type":        "string",
					"description": "Path to the local GitOps repository root.",
				},
				"base_ref": map[string]any{
					"type":        "string",
					"description": "Git base revision to diff against (for example 'main' or a commit SHA). Provide base_ref, files, or both.",
				},
				"head_ref": map[string]any{
					"type":        "string",
					"description": "Git head revision when using base_ref (default: 'HEAD'). Ignored when worktree is true.",
				},
				"worktree": map[string]any{
					"type":        "boolean",
					"description": "When true with base_ref, verify uncommitted working-tree changes against base_ref instead of committed HEAD.",
				},
				"files": map[string]any{
					"type":        "array",
					"items":       map[string]any{"type": "string"},
					"description": "Explicit repository-relative manifest files or directories to verify.",
				},
				"knowledge_root": map[string]any{
					"type":        "string",
					"description": "Optional directory holding OKF knowledge/ records (defaults to base_ref in git mode, else repo_root).",
				},
				"max_risk": map[string]any{
					"type":        "string",
					"enum":        []string{verifyRiskLow, verifyRiskMedium, verifyRiskHigh, verifyRiskCritical},
					"description": "Optional deterministic risk ceiling; a higher tier or unknown produces a block verdict.",
				},
				"post_merge_marker": map[string]any{
					"type":        "boolean",
					"description": "Include a structured <!-- kube-agents:verify-pr ... --> pre-merge verification metadata trailer (recording post_merge_check_mode for external or future post-merge watchers; automatic in-cluster post_merge_records enrollment currently applies only to broker-authored submit-suggestion PRs).",
				},
				"post_merge_mode": map[string]any{
					"type":        "string",
					"enum":        []string{verifyPostMergeReport, verifyPostMergeSilent},
					"description": "Value for post_merge_check_mode recorded in the verification trailer ('report' or 'silent'; default: 'report').",
				},
				"format": map[string]any{
					"type":        "string",
					"enum":        []string{verifyFormatMarkdown, verifyFormatJSON, verifyFormatGitHubSummary},
					"description": "Output format ('markdown', 'json', or 'github-summary'; default: 'markdown').",
				},
			},
		},
	}
}

func (s *Server) resolveVerifyCommand() ([]string, error) {
	if s != nil && len(s.verifyCommand) > 0 {
		out := make([]string, len(s.verifyCommand))
		copy(out, s.verifyCommand)
		return out, nil
	}
	if script := strings.TrimSpace(os.Getenv(envVerifyScript)); script != "" {
		if err := validateVerifyArgValue(envVerifyScript, script); err != nil {
			return nil, err
		}
		cleanScript := filepath.Clean(script)
		info, err := os.Stat(cleanScript) // #nosec G703 -- operator-configured KUBE_AGENTS_VERIFY_SCRIPT env var
		if err != nil {
			return nil, fmt.Errorf("%s %q is not accessible: %w", envVerifyScript, cleanScript, err)
		}
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("%s %q must be a regular file", envVerifyScript, cleanScript)
		}
		return []string{pythonBinaryName, cleanScript}, nil
	}
	if bin, err := exec.LookPath(verifyBinaryName); err == nil && bin != "" {
		return []string{bin}, nil
	}
	return nil, errVerifyNotConfigured
}

func (s *Server) verifyEnabled() bool {
	_, err := s.resolveVerifyCommand()
	return err == nil
}

func validateVerifyArgValue(field, value string) error {
	if strings.Contains(value, verifyNULChar) {
		return fmt.Errorf("%s contains NUL byte", field)
	}
	if strings.HasPrefix(value, verifyOptionPrefix) {
		return fmt.Errorf("%s %q must not start with %q", field, value, verifyOptionPrefix)
	}
	return nil
}

func buildVerifyCLIArgs(args verifyPRArgs) ([]string, error) {
	repoRoot := strings.TrimSpace(args.RepoRoot)
	if repoRoot == "" {
		return nil, errors.New("verify_pr requires repo_root")
	}
	if err := validateVerifyArgValue("repo_root", repoRoot); err != nil {
		return nil, err
	}

	baseRef := strings.TrimSpace(args.BaseRef)
	headRef := strings.TrimSpace(args.HeadRef)
	knowledgeRoot := strings.TrimSpace(args.KnowledgeRoot)
	maxRisk := strings.TrimSpace(args.MaxRisk)
	postMergeMode := strings.TrimSpace(args.PostMergeMode)
	format := strings.TrimSpace(args.Format)
	if format == "" {
		format = verifyFormatMarkdown
	}
	if !allowedVerifyFormats[format] {
		return nil, fmt.Errorf("invalid format %q: want markdown, json, or github-summary", format)
	}
	if maxRisk != "" && !allowedVerifyMaxRisks[maxRisk] {
		return nil, fmt.Errorf("invalid max_risk %q: want low, medium, high, or critical", maxRisk)
	}
	if postMergeMode == "" {
		postMergeMode = verifyPostMergeReport
	}
	if !allowedVerifyPostMergeModes[postMergeMode] {
		return nil, fmt.Errorf("invalid post_merge_mode %q: want report or silent", postMergeMode)
	}

	cleanFiles := make([]string, 0, len(args.Files))
	for _, f := range args.Files {
		trimmed := strings.TrimSpace(f)
		if trimmed == "" {
			continue
		}
		if err := validateVerifyArgValue("files", trimmed); err != nil {
			return nil, err
		}
		cleanFiles = append(cleanFiles, trimmed)
	}
	if baseRef == "" && len(cleanFiles) == 0 {
		return nil, errors.New("verify_pr requires base_ref, files, or both")
	}
	if args.Worktree && baseRef == "" {
		return nil, errors.New("worktree requires base_ref")
	}
	if baseRef != "" {
		if err := validateVerifyArgValue("base_ref", baseRef); err != nil {
			return nil, err
		}
	}
	if headRef != "" {
		if err := validateVerifyArgValue("head_ref", headRef); err != nil {
			return nil, err
		}
	}
	if knowledgeRoot != "" {
		if err := validateVerifyArgValue("knowledge_root", knowledgeRoot); err != nil {
			return nil, err
		}
	}

	cliArgs := []string{
		verifyFlagRepoRoot, repoRoot,
		verifyFlagFormat, format,
		verifyFlagFailOn, verifyFailOnNever,
	}
	if baseRef != "" {
		cliArgs = append(cliArgs, verifyFlagBaseRef, baseRef)
		if args.Worktree {
			cliArgs = append(cliArgs, verifyFlagWorktree)
		} else if headRef != "" {
			cliArgs = append(cliArgs, verifyFlagHeadRef, headRef)
		}
	}
	if knowledgeRoot != "" {
		cliArgs = append(cliArgs, verifyFlagKnowledgeRoot, knowledgeRoot)
	}
	if maxRisk != "" {
		cliArgs = append(cliArgs, verifyFlagMaxRisk, maxRisk)
	}
	if args.PostMergeMarker {
		cliArgs = append(cliArgs, verifyFlagPostMergeMarker, verifyFlagPostMergeMode, postMergeMode)
	}
	if len(cleanFiles) > 0 {
		cliArgs = append(cliArgs, verifyFlagFiles)
		cliArgs = append(cliArgs, cleanFiles...)
	}
	return cliArgs, nil
}

func (s *Server) handleVerifyPR(ctx context.Context, rawArgs json.RawMessage) (string, error) {
	var args verifyPRArgs
	if len(rawArgs) > 0 {
		if err := json.Unmarshal(rawArgs, &args); err != nil {
			return "", fmt.Errorf("invalid verify_pr arguments: %w", err)
		}
	}
	cmdPrefix, err := s.resolveVerifyCommand()
	if err != nil {
		return "", err
	}
	cliArgs, err := buildVerifyCLIArgs(args)
	if err != nil {
		return "", err
	}

	runner := s.runner
	if runner == nil {
		runner = DefaultCommandRunner
	}
	runCtx, cancel := context.WithTimeout(ctx, verifyTimeout)
	defer cancel()

	fullArgs := append(cmdPrefix[1:], cliArgs...)
	out, err := runner(runCtx, cmdPrefix[0], fullArgs...)
	if err != nil {
		return "", fmt.Errorf("running verifier: %w", err)
	}
	if len(out) > maxVerifyOutputBytes {
		return string(out[:maxVerifyOutputBytes]) + verifyTruncatedSuffix, nil
	}
	return string(out), nil
}
