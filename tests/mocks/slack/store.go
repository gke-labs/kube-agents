package main

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"

	_ "modernc.org/sqlite"
)

const (
	sqliteDriverName    = "sqlite"
	sqliteDirMode       = 0o750
	sqliteMaxOpenConns  = 1
	sqliteBusyTimeoutMS = 5000
	sqlitePragmaSQL     = "PRAGMA journal_mode=DELETE; PRAGMA busy_timeout=5000;"
	sqliteSchemaSQL     = `
CREATE TABLE IF NOT EXISTS users (
	seq INTEGER NOT NULL,
	id TEXT PRIMARY KEY,
	name TEXT NOT NULL,
	display_name TEXT NOT NULL,
	email TEXT NOT NULL,
	is_bot INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS channels (
	seq INTEGER NOT NULL,
	id TEXT PRIMARY KEY,
	name TEXT NOT NULL,
	topic TEXT NOT NULL,
	type TEXT NOT NULL,
	owner TEXT NOT NULL,
	members_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
	seq INTEGER PRIMARY KEY AUTOINCREMENT,
	ts TEXT NOT NULL,
	channel_id TEXT NOT NULL,
	thread_ts TEXT NOT NULL,
	user_id TEXT NOT NULL,
	bot_id TEXT NOT NULL,
	text TEXT NOT NULL,
	blocks_json TEXT NOT NULL,
	attachments_json TEXT NOT NULL,
	reactions_json TEXT NOT NULL,
	edited_json TEXT NOT NULL,
	broadcast INTEGER NOT NULL,
	ephemeral_to TEXT NOT NULL,
	created_at_ns INTEGER NOT NULL,
	UNIQUE(channel_id, ts)
);
CREATE TABLE IF NOT EXISTS thread_meta (
	thread_key TEXT PRIMARY KEY,
	status TEXT NOT NULL,
	title TEXT NOT NULL
);`
)

type persistedState struct {
	users        []User
	channels     []Channel
	messages     []Message
	threadStatus map[string]string
	threadTitles map[string]string
}

type sqliteStore struct {
	db *sql.DB
}

func openSQLiteStore(dbPath string) (*sqliteStore, error) {
	dir := filepath.Dir(dbPath)
	if dir != "" && dir != "." {
		if err := os.MkdirAll(dir, sqliteDirMode); err != nil {
			return nil, fmt.Errorf("create sqlite parent directory %q: %w", dir, err)
		}
	}
	db, err := sql.Open(sqliteDriverName, dbPath)
	if err != nil {
		return nil, fmt.Errorf("open sqlite %q: %w", dbPath, err)
	}
	db.SetMaxOpenConns(sqliteMaxOpenConns)
	if _, err := db.Exec(sqlitePragmaSQL); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("configure sqlite pragmas: %w", err)
	}
	if _, err := db.Exec(sqliteSchemaSQL); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("initialize sqlite schema: %w", err)
	}
	return &sqliteStore{db: db}, nil
}

func (st *sqliteStore) close() error {
	if st == nil || st.db == nil {
		return nil
	}
	return st.db.Close()
}

func (st *sqliteStore) loadAll() (*persistedState, error) {
	out := &persistedState{
		threadStatus: map[string]string{},
		threadTitles: map[string]string{},
	}

	userRows, err := st.db.Query(`SELECT id, name, display_name, email, is_bot FROM users ORDER BY seq ASC`)
	if err != nil {
		return nil, fmt.Errorf("query users: %w", err)
	}
	for userRows.Next() {
		var u User
		var isBot int
		if err := userRows.Scan(&u.ID, &u.Name, &u.DisplayName, &u.Email, &isBot); err != nil {
			_ = userRows.Close()
			return nil, fmt.Errorf("scan user: %w", err)
		}
		u.IsBot = isBot != 0
		out.users = append(out.users, u)
	}
	if err := errors.Join(userRows.Err(), userRows.Close()); err != nil {
		return nil, fmt.Errorf("read users: %w", err)
	}

	channelRows, err := st.db.Query(`SELECT id, name, topic, type, owner, members_json FROM channels ORDER BY seq ASC`)
	if err != nil {
		return nil, fmt.Errorf("query channels: %w", err)
	}
	for channelRows.Next() {
		var c Channel
		var membersJSON string
		if err := channelRows.Scan(&c.ID, &c.Name, &c.Topic, &c.Type, &c.Owner, &membersJSON); err != nil {
			_ = channelRows.Close()
			return nil, fmt.Errorf("scan channel: %w", err)
		}
		if membersJSON != "" {
			if err := json.Unmarshal([]byte(membersJSON), &c.Members); err != nil {
				_ = channelRows.Close()
				return nil, fmt.Errorf("unmarshal channel %s members: %w", c.ID, err)
			}
		}
		out.channels = append(out.channels, c)
	}
	if err := errors.Join(channelRows.Err(), channelRows.Close()); err != nil {
		return nil, fmt.Errorf("read channels: %w", err)
	}

	msgRows, err := st.db.Query(`
SELECT ts, channel_id, thread_ts, user_id, bot_id, text,
       blocks_json, attachments_json, reactions_json, edited_json,
       broadcast, ephemeral_to, created_at_ns
FROM messages
ORDER BY seq ASC`)
	if err != nil {
		return nil, fmt.Errorf("query messages: %w", err)
	}
	for msgRows.Next() {
		var m Message
		var blocksJSON, attachmentsJSON, reactionsJSON, editedJSON string
		var broadcastInt int
		var createdAtNS int64
		if err := msgRows.Scan(
			&m.TS, &m.Channel, &m.ThreadTS, &m.User, &m.BotID, &m.Text,
			&blocksJSON, &attachmentsJSON, &reactionsJSON, &editedJSON,
			&broadcastInt, &m.EphemeralTo, &createdAtNS,
		); err != nil {
			_ = msgRows.Close()
			return nil, fmt.Errorf("scan message: %w", err)
		}
		m.Broadcast = broadcastInt != 0
		m.CreatedAt = time.Unix(0, createdAtNS)
		if blocksJSON != "" {
			m.Blocks = json.RawMessage(blocksJSON)
		}
		if attachmentsJSON != "" {
			m.Attachments = json.RawMessage(attachmentsJSON)
		}
		if reactionsJSON != "" {
			if err := json.Unmarshal([]byte(reactionsJSON), &m.Reactions); err != nil {
				_ = msgRows.Close()
				return nil, fmt.Errorf("unmarshal reactions for %s/%s: %w", m.Channel, m.TS, err)
			}
		}
		if editedJSON != "" {
			var edited EditedInfo
			if err := json.Unmarshal([]byte(editedJSON), &edited); err != nil {
				_ = msgRows.Close()
				return nil, fmt.Errorf("unmarshal edited for %s/%s: %w", m.Channel, m.TS, err)
			}
			m.Edited = &edited
		}
		out.messages = append(out.messages, m)
	}
	if err := errors.Join(msgRows.Err(), msgRows.Close()); err != nil {
		return nil, fmt.Errorf("read messages: %w", err)
	}

	metaRows, err := st.db.Query(`SELECT thread_key, status, title FROM thread_meta`)
	if err != nil {
		return nil, fmt.Errorf("query thread_meta: %w", err)
	}
	for metaRows.Next() {
		var key, status, title string
		if err := metaRows.Scan(&key, &status, &title); err != nil {
			_ = metaRows.Close()
			return nil, fmt.Errorf("scan thread_meta: %w", err)
		}
		if status != "" {
			out.threadStatus[key] = status
		}
		if title != "" {
			out.threadTitles[key] = title
		}
	}
	if err := errors.Join(metaRows.Err(), metaRows.Close()); err != nil {
		return nil, fmt.Errorf("read thread_meta: %w", err)
	}

	return out, nil
}

func (st *sqliteStore) upsertUser(seq int, u User) error {
	if st == nil {
		return nil
	}
	isBot := 0
	if u.IsBot {
		isBot = 1
	}
	_, err := st.db.Exec(`
INSERT INTO users (seq, id, name, display_name, email, is_bot)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
	name = excluded.name,
	display_name = excluded.display_name,
	email = excluded.email,
	is_bot = excluded.is_bot`,
		seq, u.ID, u.Name, u.DisplayName, u.Email, isBot,
	)
	return err
}

func (st *sqliteStore) upsertChannel(seq int, c Channel) error {
	if st == nil {
		return nil
	}
	membersJSON, err := json.Marshal(c.Members)
	if err != nil {
		return fmt.Errorf("marshal members for %s: %w", c.ID, err)
	}
	_, err = st.db.Exec(`
INSERT INTO channels (seq, id, name, topic, type, owner, members_json)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
	name = excluded.name,
	topic = excluded.topic,
	type = excluded.type,
	owner = excluded.owner,
	members_json = excluded.members_json`,
		seq, c.ID, c.Name, c.Topic, c.Type, c.Owner, string(membersJSON),
	)
	return err
}

func (st *sqliteStore) insertMessage(m Message) error {
	if st == nil {
		return nil
	}
	reactionsJSON, editedJSON, err := marshalMessageExtras(m)
	if err != nil {
		return err
	}
	broadcast := 0
	if m.Broadcast {
		broadcast = 1
	}
	_, err = st.db.Exec(`
INSERT INTO messages (
	ts, channel_id, thread_ts, user_id, bot_id, text,
	blocks_json, attachments_json, reactions_json, edited_json,
	broadcast, ephemeral_to, created_at_ns
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
		m.TS, m.Channel, m.ThreadTS, m.User, m.BotID, m.Text,
		string(m.Blocks), string(m.Attachments), reactionsJSON, editedJSON,
		broadcast, m.EphemeralTo, m.CreatedAt.UnixNano(),
	)
	return err
}

func (st *sqliteStore) updateMessage(m Message) error {
	if st == nil {
		return nil
	}
	reactionsJSON, editedJSON, err := marshalMessageExtras(m)
	if err != nil {
		return err
	}
	_, err = st.db.Exec(`
UPDATE messages
SET text = ?, blocks_json = ?, attachments_json = ?, reactions_json = ?, edited_json = ?
WHERE channel_id = ? AND ts = ?`,
		m.Text, string(m.Blocks), string(m.Attachments), reactionsJSON, editedJSON,
		m.Channel, m.TS,
	)
	return err
}

func (st *sqliteStore) setThreadStatus(key, status string) error {
	if st == nil {
		return nil
	}
	_, err := st.db.Exec(`
INSERT INTO thread_meta (thread_key, status, title)
VALUES (?, ?, '')
ON CONFLICT(thread_key) DO UPDATE SET status = excluded.status`,
		key, status,
	)
	return err
}

func (st *sqliteStore) setThreadTitle(key, title string) error {
	if st == nil {
		return nil
	}
	_, err := st.db.Exec(`
INSERT INTO thread_meta (thread_key, status, title)
VALUES (?, '', ?)
ON CONFLICT(thread_key) DO UPDATE SET title = excluded.title`,
		key, title,
	)
	return err
}

func marshalMessageExtras(m Message) (string, string, error) {
	var reactionsJSON string
	if len(m.Reactions) > 0 {
		raw, err := json.Marshal(m.Reactions)
		if err != nil {
			return "", "", fmt.Errorf("marshal reactions: %w", err)
		}
		reactionsJSON = string(raw)
	}
	var editedJSON string
	if m.Edited != nil {
		raw, err := json.Marshal(m.Edited)
		if err != nil {
			return "", "", fmt.Errorf("marshal edited: %w", err)
		}
		editedJSON = string(raw)
	}
	return reactionsJSON, editedJSON, nil
}
