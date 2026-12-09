import { describe, expect, it } from "vitest";
import {
  CONSOLE_TEXT_CAP,
  delegateRest,
  encodeInFrame,
  isSessionOffArg,
  isStopTurn,
  normalizeTurn,
  sessionCommandRest,
  turnFate,
  inSubject,
  mintConversation,
  mintMessageId,
  outSubject,
  paneShows,
  parseOutFrame,
  textBytes,
  tokenOf,
} from "./console.ts";

const zeros = (buf: Uint8Array) => buf.fill(0);
const ones = (buf: Uint8Array) => buf.fill(0xab);

describe("console conversation ids", () => {
  it("accepts a console id and returns its token", () => {
    expect(tokenOf("console:abc-123")).toBe("abc-123");
  });

  it("rejects anything the gateway's token rule rejects", () => {
    for (const bad of [
      "discord:abc",
      "console:",
      "console:a.b",
      "console:ABC",
      "console:-abc",
      "console:abc-",
      "console:a b",
      "console:>",
      `console:${"a".repeat(64)}`,
    ]) {
      expect(tokenOf(bad), bad).toBeNull();
    }
    expect(tokenOf(`console:${"a".repeat(63)}`)).toBe("a".repeat(63));
  });

  it("builds the in and out subjects, and throws rather than build a bad one", () => {
    expect(inSubject("console:abc")).toBe("chat.console.abc.in");
    expect(outSubject("console:abc")).toBe("chat.console.abc.out");
    expect(() => inSubject("console:a.b")).toThrow(/not a console conversation id/);
    expect(() => outSubject("gchat:spaces/x")).toThrow(/not a console conversation id/);
  });

  it("mints ids from the random source it is given", () => {
    expect(mintConversation(zeros)).toBe("console:0000000000000000");
    expect(mintConversation(ones)).toBe("console:abababababababab");
    expect(mintMessageId(zeros)).toBe("m-000000000000");
  });

  it("mints a valid token with the real random source", () => {
    const conv = mintConversation();
    expect(tokenOf(conv)).not.toBeNull();
    expect(mintConversation()).not.toBe(conv);
  });

  it("never mints a token ending in a hyphen", () => {
    // Minted tokens are hex ([0-9a-f]) end to end, which can never produce a
    // trailing hyphen -- but the rule that would reject one if it did is the
    // same rule this asserts against, so a change to either stays honest.
    for (const fill of [0x00, 0xff, 0xab, 0x0a, 0x1f]) {
      const conv = mintConversation((buf) => buf.fill(fill));
      expect(conv.endsWith("-")).toBe(false);
      expect(tokenOf(conv)).not.toBeNull();
    }
  });
});

describe("console frames", () => {
  it("measures text in UTF-8 bytes, the way the gateway's len() does", () => {
    expect(textBytes("abc")).toBe(3);
    expect(textBytes("€")).toBe(3);
    expect(textBytes("€".repeat(6000))).toBeGreaterThan(CONSOLE_TEXT_CAP);
  });

  it("encodes an inbound frame without a kind", () => {
    const decoded = JSON.parse(
      new TextDecoder().decode(encodeInFrame({ messageId: "m-1", text: "hi" })),
    );
    expect(decoded).toEqual({ messageId: "m-1", text: "hi" });
  });

  it("names the report a reply answers, and only then", () => {
    const decode = (frame: Parameters<typeof encodeInFrame>[0]) =>
      JSON.parse(new TextDecoder().decode(encodeInFrame(frame)));
    expect(decode({ messageId: "m-2", text: "and the second pod?", replyTo: "task-root" })).toEqual({
      messageId: "m-2",
      text: "and the second pod?",
      replyTo: "task-root",
    });
    // An empty id is no reply: the gateway would read it as one and warn.
    expect(decode({ messageId: "m-3", text: "hi", replyTo: "" })).toEqual({ messageId: "m-3", text: "hi" });
  });

  it("keeps a notify frame's replyTo and drops one that is not a task id", () => {
    expect(
      parseOutFrame('{"messageId":"n-1","text":"the card reported","kind":"notify","replyTo":"task-root","report":true}'),
    ).toEqual({ messageId: "n-1", text: "the card reported", edit: false, kind: "notify", replyTo: "task-root", report: true });
    // A progress note names the same task without the report mark; the mark is read as a strict true.
    expect(parseOutFrame('{"messageId":"n-5","text":"⏳ working","kind":"notify","replyTo":"task-root"}')).toEqual({
      messageId: "n-5", text: "⏳ working", edit: false, kind: "notify", replyTo: "task-root",
    });
    expect(parseOutFrame('{"messageId":"n-6","text":"x","kind":"notify","replyTo":"task-root","report":"yes"}')?.report).toBeUndefined();
    expect(parseOutFrame('{"messageId":"t-3","text":"x","kind":"status","report":true}')?.report).toBeUndefined();
    expect(parseOutFrame('{"messageId":"n-2","text":"x","kind":"notify","replyTo":""}')?.replyTo).toBeUndefined();
    expect(parseOutFrame('{"messageId":"n-3","text":"x","kind":"notify","replyTo":7}')?.replyTo).toBeUndefined();
    expect(parseOutFrame('{"messageId":"n-4","text":"x","kind":"notify","replyTo":"not a task"}')?.replyTo).toBeUndefined();
    // The gateway sets replyTo on notify frames only; on any other kind it is not a reply target.
    expect(parseOutFrame('{"messageId":"t-1","text":"x","kind":"status","replyTo":"task-root"}')?.replyTo).toBeUndefined();
    expect(parseOutFrame('{"messageId":"t-2","text":"x","replyTo":"task-root"}')?.replyTo).toBeUndefined();
    expect(parseOutFrame('{"messageId":"c-1","text":"⏳ submitted…"}')?.replyTo).toBeUndefined();
  });

  it("parses an outbound frame and normalizes edit", () => {
    expect(parseOutFrame('{"messageId":"c-1","text":"⏳ submitted…"}')).toEqual({
      messageId: "c-1",
      text: "⏳ submitted…",
      edit: false,
    });
    expect(parseOutFrame('{"messageId":"c-1","text":"x","edit":true}')?.edit).toBe(true);
    expect(parseOutFrame('{"messageId":"c-1","text":"x","edit":"yes"}')?.edit).toBe(false);
  });

  it("parses a terminal frame's kind and state", () => {
    const frame = parseOutFrame(
      '{"messageId":"r-task-1","text":"all green","kind":"result","state":"completed","addressee":"platform","taskId":"task-1"}',
    );
    expect(frame?.kind).toBe("result");
    expect(frame?.state).toBe("completed");
  });

  it("keeps every terminal frame out of the pane and every notice in", () => {
    // The pane renders answers from TASKS and gets the gateway's notice for a
    // failure or a cancel, so a terminal frame would print either twice.
    expect(paneShows(parseOutFrame('{"messageId":"r-t","text":"a","kind":"result","state":"completed"}')!)).toBe(false);
    expect(paneShows(parseOutFrame('{"messageId":"r-t","text":"❌","kind":"result","state":"failed"}')!)).toBe(false);
    // A notice carries no kind.
    expect(paneShows(parseOutFrame('{"messageId":"c-1","text":"❌ the task failed"}')!)).toBe(true);
    expect(paneShows(parseOutFrame('{"messageId":"c-1","text":"⏳ submitted…"}')!)).toBe(true);
  });

  it("returns null for a frame it cannot use", () => {
    for (const bad of ["not json", "[]", "null", '{"text":"x"}', '{"messageId":"","text":"x"}', '{"messageId":"c-1"}']) {
      expect(parseOutFrame(bad), bad).toBeNull();
    }
  });
});

describe("gateway text mirrors", () => {
  it("normalizes like chattext.Normalize", () => {
    expect(normalizeTurn("  What's it DOING?!  ")).toBe("whats it doing");
    expect(normalizeTurn("a\t\n  b")).toBe("a b");
    expect(normalizeTurn("a\rb")).toBe("ab");
  });

  it("reads the stop words like chattext.IsStop", () => {
    for (const t of ["stop", "STOP", " cancel. ", "abort!"]) expect(isStopTurn(t)).toBe(true);
    for (const t of ["stop it", "stopped", "please stop"]) expect(isStopTurn(t)).toBe(false);
  });

  it("strips a delegate turn like chattext.IsDelegate", () => {
    expect(delegateRest("delegate: check the nodes")).toBe("check the nodes");
    expect(delegateRest("  Delegate - Check It")).toBe("Check It");
    expect(delegateRest("DELEGATE\u2014 x")).toBe("x");
    expect(delegateRest("delegate,:-  x ")).toBe("x");
    expect(delegateRest("delegate\tx")).toBe("x");
    expect(delegateRest("delegate")).toBeNull();
    expect(delegateRest("delegate:  ")).toBeNull();
    expect(delegateRest("delegated tasks are neat")).toBeNull();
    expect(delegateRest("delegate.x")).toBeNull();
  });

  it("reads /session like chattext.IsSessionCommand and IsSessionOff", () => {
    expect(sessionCommandRest("/session")).toBe("");
    expect(sessionCommandRest("  /Session   off  ")).toBe("off");
    expect(sessionCommandRest("/session\u00a0check it")).toBe("check it");
    expect(sessionCommandRest("/\u017fession")).toBe("");
    expect(sessionCommandRest("/sessions")).toBeNull();
    expect(sessionCommandRest("session")).toBeNull();
    expect(sessionCommandRest("/var/log/messages is full")).toBeNull();
    expect(isSessionOffArg("Off!")).toBe(true);
    expect(isSessionOffArg("off now")).toBe(false);
  });

  it("settles only the turns no gateway branch makes a task of", () => {
    for (const t of ["stop", "/session", "/session off", "/session stop", "/feedback", "/FEEDBACK  ", "/feedback summary", "/Feedback  SUMMARY ", "/feedback \u017fummary"]) {
      expect(turnFate(t)).toEqual({ kind: "settled" });
    }
    expect(turnFate("/feedback the report posted twice")).toEqual({ kind: "task", texts: ["/feedback the report posted twice"] });
    expect(turnFate("/feedback summary please")).toEqual({ kind: "task", texts: ["/feedback summary please"] });
    // Pre-flip the gateway runs a bare /feedback behind /session as the session's first turn; the page reads it that way.
    expect(turnFate("/session /feedback")).toEqual({ kind: "task", texts: ["/feedback"] });
    expect(turnFate("is acme-prod ready?")).toEqual({ kind: "task", texts: ["is acme-prod ready?"] });
    // Settled on the session route only, which the page can't see: read conservatively as a task.
    expect(turnFate("/new")).toEqual({ kind: "task", texts: ["/new"] });
    expect(turnFate("delegate: x")).toEqual({ kind: "task", texts: ["delegate: x", "x"] });
    expect(turnFate("/session delegate: x")).toEqual({ kind: "task", texts: ["delegate: x", "x"] });
    expect(turnFate("/session check it")).toEqual({ kind: "task", texts: ["check it"] });
  });
});
