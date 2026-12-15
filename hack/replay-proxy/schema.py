"""The shadow proxy's log line: event names, field names and unstorable reasons.

replay_proxy.py writes these lines and analyze_shadow.py and analyze_replay.py
read them; all use the names here, so a renamed field breaks the tests instead
of the analysis.
"""

# 2: litellm_config_checksum became model_behaviour_checksum, a checksum that
#    treated the Gemini Developer API and Vertex AI routes as one.
# 3: back to litellm_config_checksum, the LiteLLM pods' checksum/config. Not 1
#    again, since the bucket holds schema-2 lines. The readers group lines by
#    fingerprint and read neither name, so schema-2 lines still read.
LOG_SCHEMA_VERSION = 3

REQUEST_EVENT = "replay_shadow_request"
START_EVENT = "replay_shadow_start"

# Fields of a request line.
EVENT = "event"
SCHEMA = "schema"
REQUEST_ID = "request_id"
TS = "ts"
JOB = "job"
MODEL = "model"
STREAM = "stream"
NORMALIZER_VERSION = "normalizer_version"
LITELLM_CONFIG_CHECKSUM = "litellm_config_checksum"
LITELLM_IMAGE = "litellm_image"
# What the key holds of LiteLLM in their place under the answer key
# (litellm_key.py); None under the full key. litellm_redaction is `none` while
# the redaction hook is off, else the hash of its whole input.
LITELLM_ANSWER_CONFIG = "litellm_answer_config"
LITELLM_IMAGE_TAG = "litellm_image_tag"
LITELLM_REDACTION = "litellm_redaction"
# The start line's account of how the key was chosen: the mode in force
# (`answer` or `full`), why it fell back to `full` (None when it did not), the
# neutral settings and files found, the known keyed files found, the neutral
# files keyed because their bytes are not the pinned ones, and how many files
# were never classified. Names and counts only, never anything read from the
# ConfigMap.
LITELLM_KEY = "litellm_key"
LITELLM_KEY_FALLBACK = "litellm_key_fallback"
LITELLM_KEY_NEUTRAL = "litellm_key_neutral"
LITELLM_KEY_FILES = "litellm_key_files"
LITELLM_KEY_UNPINNED = "litellm_key_unpinned"
LITELLM_KEY_UNKNOWN_FILES = "litellm_key_unknown_files"
STATUS = "status"
LATENCY_MS = "latency_ms"
CLIENT_DISCONNECTED = "client_disconnected"
UPSTREAM_INCOMPLETE = "upstream_incomplete"
OBSERVE_FAILED = "observe_failed"
# LiteLLM's headers; null on a served line, which never reached LiteLLM.
LITELLM_MODEL_GROUP = "litellm_model_group"
LITELLM_ATTEMPTED_FALLBACKS = "litellm_attempted_fallbacks"
# The deployment's model behind the alias (x-litellm-model-name), the retries
# LiteLLM made inside this request (x-litellm-attempted-retries), and its own
# cost for the request in USD: usage.cost, else x-litellm-response-cost on a
# non-streamed response only (a stream's headers go out before the cost is
# known and say 0.0). All three are null on a served line.
LITELLM_MODEL_NAME = "litellm_model_name"
LITELLM_ATTEMPTED_RETRIES = "litellm_attempted_retries"
LITELLM_COST_USD = "litellm_cost_usd"
PROMPT_TOKENS = "prompt_tokens"
# True when the response carried no usage and prompt_tokens is estimated from
# the request's size.
TOKENS_ESTIMATED = "tokens_estimated"
CACHED_TOKENS = "cached_tokens"
COMPLETION_TOKENS = "completion_tokens"
# From usage.completion_tokens_details.reasoning_tokens; part of completion_tokens.
# Null on a served line, as is CACHE_WRITE_TOKENS.
REASONING_TOKENS = "reasoning_tokens"
# From usage.cache_creation_input_tokens (Anthropic-style prompt cache writes).
CACHE_WRITE_TOKENS = "cache_write_tokens"
FINGERPRINT = "fingerprint"
SETTINGS_HASH = "settings_hash"
MESSAGE_HASHES = "message_hashes"
# Per-message hashes for the closest-earlier-request search only: each message
# frozen as it normalized when this proxy first saw it (diagnosis.py).
DIAG_MESSAGE_HASHES = "diag_message_hashes"
# The settings' own hash for that search: no message context (diagnosis.py).
DIAG_SETTINGS_HASH = "diag_settings_hash"
ROLES = "roles"
ANSWER_HASH = "answer_hash"
# In record mode: replay_cache.stored_hash of the answer as it would be saved,
# on every line with an answer, saved or not: the name of its alternate.
STORED_ANSWER_HASH = "stored_answer_hash"
# On a line the model answered (not a served one): the response's raw
# finish_reason, null when it named none, so cut-off and filtered replies can be
# counted from the lines.
FINISH_REASON = "finish_reason"
# Why replay would not have saved the answer; empty on a served line, whose
# answer is a saved one and is never judged as a new one.
UNSTORABLE = "unstorable"
STORED = "stored"
STORE_SKIPPED = "store_skipped"
ERROR = "error"
# The `error` of a line whose analysis was dropped because the queue was full.
ERROR_ANALYSIS_DROPPED = "analysis_dropped"

# Fields of the start line.
SCRUBBERS_LOADED = "scrubbers_loaded"
SCRUBBERS_ERROR = "scrubbers_error"
# Whether lines also go to segment files (REPLAY_LOG_DIR), why not when that
# was asked for and failed, how many segments a previous run left open and
# this one closed, and the data budget in bytes (0: none).
LOG_FILE = "log_file"
LOG_FILE_ERROR = "log_file_error"
LOG_SEGMENTS_RECOVERED = "log_segments_recovered"
DATA_MAX_BYTES = "data_max_bytes"
# The cases replay mode serves (REPLAY_SERVE_CASES), sorted; empty serves all.
SERVE_CASES = "serve_cases"

# Fields of `job`.
JOB_KIND = "kind"
JOB_PROJECT = "project"
JOB_BUILD = "build"
JOB_PR = "pr"

# Why replay would not have saved an answer, in `unstorable`.
UNSTORABLE_OBSERVE_FAILED = "observe_failed"
UNSTORABLE_OBSERVE_TOO_LARGE = "observe_too_large"
UNSTORABLE_UPSTREAM_INCOMPLETE = "upstream_incomplete"
UNSTORABLE_CLIENT_DISCONNECTED = "client_disconnected"
UNSTORABLE_NO_ANSWER = "no_answer"
# The response names a finish_reason other than `stop` or `tool_calls`
# (replay_proxy.STORABLE_FINISH_REASONS): cut off at the token limit
# (`length`), filtered (`content_filter`), a reply the model did not finish.
# A response that was not streamed naming none is stored, served as `stop`.
UNSTORABLE_UNFINISHED = "unfinished_reply"
# A stream that carried an error event (LiteLLM ends a stream it cannot finish
# with one, after the deltas it had sent), and a stream that ended naming no
# finish_reason: either way the model did not finish the answer.
UNSTORABLE_STREAM_ERROR = "stream_error"
UNSTORABLE_STREAM_UNFINISHED = "stream_without_finish_reason"
UNSTORABLE_NO_MODEL_GROUP = "no_model_group_header"
UNSTORABLE_OTHER_MODEL_GROUP = "answered_by_other_model_group"
UNSTORABLE_FALLBACK = "fallback_attempted"
UNSTORABLE_REPEATS_NUMBER = "repeats_swapped_number"
# The answer repeats an age the key swapped (`--since 5m` after `AGE 5m`),
# which is never put back: this run's age would change what it does.
UNSTORABLE_REPEATS_AGE = "repeats_swapped_age"
# Normalized, the answer still names an identifier or IP the request bound, so
# it would be served with the recording's value.
UNSTORABLE_BOUND_VALUE_LEFT_LITERAL = "bound_value_left_literal"
# Normalized, the answer still holds an identifier shape (a card, a pod, a
# session) the request never bound, so it would be served as recorded.
UNSTORABLE_UNBOUND_IDENTIFIER = "unbound_identifier"
# The answer names a file the request's read_file `similar_files` listed, which
# the key drops: served to a run whose list lacked it, it would act on a file
# that run was never shown.
UNSTORABLE_NAMES_DROPPED_FILE = "names_dropped_similar_file"
# The answer talks about a queue or a slot (`queued`, `frees up`, `slot`, `in
# use`) after a kanban_create result whose `queued` the key drops: served to a
# run whose card had a free slot, it would tell the user of a wait that run
# does not have.
UNSTORABLE_TALKS_ABOUT_DROPPED_QUEUE = "talks_about_dropped_queue"
# The answer quotes a timestamp the request does not hold verbatim (one the
# model made), which no placeholder can bring up to date.
UNSTORABLE_UNBOUND_TIMESTAMP = "unbound_timestamp"
UNSTORABLE_REPEATS_DATE = "repeats_swapped_date"
UNSTORABLE_SCRUB_MASKS_CREDENTIAL = "scrub_masks_credential"
# The request holds the result of a tool call that printed a secret's value,
# which the answer may repeat in a form no scrubber recognises; the
# conversation runs live from the read on.
UNSTORABLE_FOLLOWS_SECRET_READ = "follows_secret_read"
UNSTORABLE_SCRUBBERS_UNAVAILABLE = "scrubbers_unavailable"
UNSTORABLE_SCRUB_FAILED = "scrub_failed"

# Proxy modes (REPLAY_MODE). Shadow and record never serve a saved answer.
MODE_SHADOW = "shadow"
MODE_RECORD = "record"
MODE_REPLAY = "replay"
MODES = (MODE_SHADOW, MODE_RECORD, MODE_REPLAY)

# Fields every request line carries in every mode.
MODE = "mode"
# True when replay mode served a saved answer and the model was not called.
SERVED = "served"
# On a served line: the job that recorded the answer (its `job` block).
SERVED_FROM = "served_from"
# A served line's: the config checksum and image its answer was recorded
# under, None for an entry saved before entries carried them.
SERVED_LITELLM_CONFIG_CHECKSUM = "served_litellm_config_checksum"
SERVED_LITELLM_IMAGE = "served_litellm_image"
# How a served answer matched: the exact key, or the answer-slot key.
SERVED_VIA = "served_via"
# On every request line: the eval run, case and repetition the request serves
# (`<run>/<case>/<rep>`, from X-Kube-Agents-Eval-Run) and the agent that sent
# it (`<profile>;<source>`, from X-Kube-Agents-Eval-Agent), as the agent's
# eval_run_tag plugin set them; null when the request carried none or a
# malformed one. Neither is forwarded upstream or read by the key.
EVAL_RUN = "eval_run"
EVAL_AGENT = "eval_agent"
VIA_EXACT = "exact"
VIA_ANSWER_SLOTS = "answer_slots"
# On a served line: which of the key's saved answers was served (the
# alternate's name, the STORED_ANSWER_HASH of the line that saved it; empty for the
# older layout's single answer), and how
# many answers the key had. Replay picks among a key's answers by a seeded weighted draw.
SERVED_ALTERNATE = "served_alternate"
ALTERNATES = "alternates"
# On a served line: the key the answer was served from, its own FINGERPRINT on
# an exact hit and the slot's key on an answer_slots hit; the key whose
# answers SERVED_ALTERNATE and ALTERNATES count.
SERVED_KEY = "served_key"
# On a served line: the served answer's weight, how often graded runs
# produced it (1 when the replay cache gave no count), and the sum over the
# key's answers. Replay draws each answer in proportion to its weight, so over
# many lookups an answer's share is about SERVED_WEIGHT / ALTERNATES_WEIGHT.
SERVED_WEIGHT = "served_weight"
ALTERNATES_WEIGHT = "alternates_weight"
# On a served line: what seeded the draw (replay_proxy.SEED_EVAL_RUN, the
# request's eval run tag, the key and the pod's count of that pair's lookups;
# replay_proxy.SEED_TURN, the key and the pod's count of untagged lookups of it).
SERVED_SEED = "served_seed"
# In record mode: whether this request's answer was saved (false when the same
# answer to the key was already saved, or the answer was unstorable).
RECORDED = "recorded"
# In record mode, when writing the cache failed: the exception's type name, or
# RECORD_ERROR_BUDGET when the data budget is spent and nothing was saved.
RECORD_ERROR = "record_error"
RECORD_ERROR_BUDGET = "budget_spent"
# In record mode: [context, answer] identifying this request's answer as a
# later request's history holds it (normalizer.answer_variant), and the same
# pair for the last assistant message this request holds. A later request's
# PRIOR_ANSWER equal to an earlier line's ANSWER_VARIANT says its conversation
# went on from that answer, up to what answer_variant renames. Diagnostic only:
# nothing reads PRIOR_ANSWER now that run_attribution.py ties lines to runs by
# card and eval run tag.
ANSWER_VARIANT = "answer_variant"
PRIOR_ANSWER = "prior_answer"
# On a replay miss: the closest saved request and where this one differed.
MISS = "miss"
MISS_CLOSEST_FINGERPRINT = "closest_fingerprint"
MISS_MATCHED_MESSAGES = "matched_messages"
MISS_INDEX = "index"
MISS_ROLE = "role"
# The normalized, scrubbed text of the differing message on each side, cut to
# a short window around the first difference.
MISS_SAVED_SNIPPET = "saved_snippet"
MISS_CURRENT_SNIPPET = "current_snippet"
# The two windows with digit and hex runs collapsed, for grouping misses.
MISS_SIGNATURE = "signature"
# On a replay miss whose request did match a saved answer that a guard then
# refused to serve: which key matched (VIA_EXACT or VIA_ANSWER_SLOTS) and why.
MISS_REFUSED = "refused"
REFUSED_VIA = "via"
REFUSED_GUARD = "guard"
# When the key had several saved answers and guards refused every one: how
# many. REFUSED_GUARD is then the first one's guard.
REFUSED_ALTERNATES = "alternates"
# A slot held an answer no recording stored for its context.
GUARD_ANSWER_NOT_RECORDED = "answer_not_recorded"
# A slot matched, but an earlier assistant message, in this request or in the
# one the recording answered, carries words or thinking, which the slot key
# blanks: slots bridge only answers that differ in what the key keeps (a
# kanban_show call's arguments).
GUARD_ANSWER_HAS_TEXT = "answer_has_text"
# A slot matched, but the saved messages of the request the recording answered
# are not in the cache (or unreadable), so whether its earlier answers were
# silent is unknown: refused rather than assumed.
GUARD_RECORDED_HISTORY_UNKNOWN = "recorded_history_unknown"
# Through a slot, the saved answer names a value only an assistant message binds.
GUARD_VALUE_ONLY_IN_ANSWERS = "value_only_in_answers"
# The saved answer names a placeholder this request does not bind.
GUARD_UNBOUND_PLACEHOLDER = "unbound_placeholder"
# The saved answer is missing or not an answer.
GUARD_UNREADABLE_ENTRY = "unreadable_entry"
# The saved answer names a file this request's read_file `similar_files`
# listed, which the key drops: the recording may have acted on that file not
# being there (written it, reported it missing).
GUARD_NAMES_DROPPED_FILE = "names_dropped_similar_file"
# Where the first difference is when it is not a message.
MISS_ROLE_SETTINGS = "settings"
MISS_ROLE_NONE = "none"
MISS_ROLE_NO_CACHE = "no_saved_request"
# REPLAY_SERVE_CASES is set and the request's eval run tag names no listed
# case (or is absent or malformed): the cache was not read.
MISS_ROLE_CASE_NOT_SERVED = "case_not_served"
