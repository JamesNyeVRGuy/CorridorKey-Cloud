import assert from "node:assert/strict";
import test from "node:test";
import {
  BACKOFF_CAP_MS,
  FRESH_FETCH_MS,
  HIDDEN_CLOSE_MS,
  RELEASE_GRACE_MS,
  RESTART_SPREAD_MS,
  STABLE_AFTER_MS,
  backoffDelay,
  createLiveSocket,
  skipResync,
} from "../lib/liveSocket.ts";

const flush = () => new Promise((resolve) => setImmediate(resolve));

class FakeSocket {
  readyState = 0;
  sent = [];
  onopen = null;
  onmessage = null;
  onclose = null;
  onerror = null;
  send(data) {
    this.sent.push(JSON.parse(data));
  }
  subscriptions() {
    return this.sent.filter((msg) => msg.type === "subscribe").map((msg) => msg.topics);
  }
  /** Confirm the latest subscription, as the server does. */
  ack() {
    const topics = this.subscriptions().at(-1);
    this.message({ type: "subscribed", data: { topics } });
  }
  close() {
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.();
  }
  message(msg) {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
  ready() {
    this.open();
    this.message({ type: "ready", data: {} });
    if (this.subscriptions().length) this.ack();
  }
  drop(code = 1006) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

/** A socket client on fake timers; `random` is pinned just under 1. */
function setup(t, { token = "jwt", recover = "ok", hidden = false } = {}) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const env = { sockets: [], expired: 0, recoveries: 0, hidden, listener: null };
  env.client = createLiveSocket({
    createSocket() {
      const socket = new FakeSocket();
      env.sockets.push(socket);
      return socket;
    },
    getToken: async () => token,
    recoverAuth: async () => {
      env.recoveries++;
      return recover;
    },
    expireSession: () => env.expired++,
    isHidden: () => env.hidden,
    onVisibilityChange(listener) {
      env.listener = listener;
      return () => (env.listener = null);
    },
    random: () => 0.999999,
  });
  env.tick = (ms) => t.mock.timers.tick(ms);
  env.setHidden = (value) => {
    env.hidden = value;
    env.listener?.();
  };
  env.last = () => env.sockets.at(-1);
  return env;
}

test("backoff doubles from 1s to a 30s cap with full jitter", () => {
  const ceilings = [1000, 2000, 4000, 8000, 16000, 30000, 30000];
  ceilings.forEach((ceiling, attempt) => {
    assert.equal(backoffDelay(attempt, () => 0), 0);
    assert.equal(backoffDelay(attempt, () => 0.5), ceiling / 2);
    assert.ok(backoffDelay(attempt, () => 0.999999) < ceiling);
  });
  assert.equal(backoffDelay(5000, () => 1), BACKOFF_CAP_MS);
});

test("consumers share one socket, closed after the last release", (t) => {
  const env = setup(t);
  const first = env.client.acquire();
  const second = env.client.acquire();
  assert.equal(env.sockets.length, 1);
  first();
  first(); // releasing twice must not drop the other consumer
  env.tick(RELEASE_GRACE_MS);
  assert.equal(env.last().readyState, 0);
  second();
  env.tick(RELEASE_GRACE_MS);
  assert.equal(env.last().readyState, 3);
  assert.equal(env.client.getStatus().active, false);
  assert.equal(env.listener, null);
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 1);
  env.client.acquire();
  assert.equal(env.sockets.length, 2);
});

test("navigating between live pages keeps the socket", (t) => {
  const env = setup(t);
  const release = env.client.acquire();
  env.last().ready();
  release();
  env.client.acquire();
  env.tick(RELEASE_GRACE_MS * 2);
  assert.equal(env.sockets.length, 1);
  assert.equal(env.client.getStatus().connected, true);
});

test("the token is sent as the first message", async (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().open();
  await flush();
  assert.deepEqual(env.last().sent, [{ type: "auth", token: "jwt" }]);
});

test("ready marks the connection and fires on every reconnect", (t) => {
  const env = setup(t);
  let ready = 0;
  const messages = [];
  const firsts = [];
  env.client.onSync((_gained, first) => {
    ready++;
    firsts.push(first);
  });
  env.client.onMessage((msg) => messages.push(msg.type));
  env.client.acquire(["jobs"]);
  env.last().open();
  assert.equal(env.client.getStatus().connected, false);
  env.last().message({ type: "ready", data: {} });
  env.last().ack();
  env.last().message({ type: "job:status", data: {} });
  env.last().drop();
  assert.equal(env.client.getStatus().connected, false);
  env.tick(1000);
  env.last().ready();
  assert.equal(ready, 2);
  assert.deepEqual(firsts, [true, false]);
  assert.deepEqual(messages, ["job:status"]);
});

test("reconnects back off and reset only after a stable connection", (t) => {
  const env = setup(t);
  env.client.acquire();
  const expectReconnectWithin = (ceiling) => {
    const count = env.sockets.length;
    env.tick(ceiling / 2);
    assert.equal(env.sockets.length, count);
    env.tick(ceiling / 2);
    assert.equal(env.sockets.length, count + 1);
  };
  env.last().drop();
  expectReconnectWithin(1000);
  env.last().drop();
  expectReconnectWithin(2000);
  // Open but dropped before it proved stable: the backoff keeps growing.
  env.last().ready();
  env.tick(STABLE_AFTER_MS - 1);
  env.last().drop();
  expectReconnectWithin(4000);
  env.last().ready();
  env.tick(STABLE_AFTER_MS);
  env.last().drop();
  expectReconnectWithin(1000);
});

test("a tab hidden long enough closes and reconnects when visible", (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().ready();
  env.setHidden(true);
  env.tick(HIDDEN_CLOSE_MS - 1);
  assert.equal(env.last().readyState, 1);
  env.tick(1);
  assert.equal(env.last().readyState, 3);
  assert.equal(env.client.getStatus().connected, false);
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 1);
  env.setHidden(false);
  assert.equal(env.sockets.length, 2);
});

test("a short hide leaves the socket alone", (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().ready();
  env.setHidden(true);
  env.tick(HIDDEN_CLOSE_MS - 1);
  env.setHidden(false);
  env.tick(HIDDEN_CLOSE_MS);
  assert.equal(env.last().readyState, 1);
  assert.equal(env.sockets.length, 1);
});

test("a page opened in a background tab is closed after the delay", (t) => {
  const env = setup(t, { hidden: true });
  env.client.acquire();
  env.tick(HIDDEN_CLOSE_MS);
  assert.equal(env.last().readyState, 3);
});

test("hiding cancels a pending reconnect once the delay passes", (t) => {
  const env = setup(t);
  env.client.acquire();
  env.setHidden(true);
  env.tick(HIDDEN_CLOSE_MS - 100);
  env.last().drop();
  env.tick(100);
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 1);
});

test("a socket refused again after a renewal stops without signing out", async (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().drop(4001);
  await flush();
  env.tick(1000);
  assert.equal(env.sockets.length, 2);
  env.last().drop(4001);
  await flush();
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 2);
  assert.equal(env.recoveries, 1);
  assert.equal(env.expired, 0);
});

test("a sign-in that cannot be renewed yet keeps reconnecting", async (t) => {
  const env = setup(t, { recover: "later" });
  env.client.acquire();
  for (let i = 1; i <= 5; i++) {
    env.last().drop(4001);
    await flush();
    env.tick(BACKOFF_CAP_MS);
    assert.equal(env.sockets.length, i + 1);
  }
  assert.equal(env.recoveries, 5);
  assert.equal(env.expired, 0);
  env.last().ready();
  assert.equal(env.client.getStatus().connected, true);
});

test("a session that is over ends the socket and signs out", async (t) => {
  const env = setup(t, { recover: "over" });
  env.client.acquire();
  env.last().drop(4001);
  await flush();
  env.setHidden(true);
  env.tick(HIDDEN_CLOSE_MS);
  env.setHidden(false);
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 1);
  assert.equal(env.expired, 1);
});

test("an expiry after a good connection gets a fresh refresh attempt", async (t) => {
  const env = setup(t);
  env.client.acquire();
  for (let i = 0; i < 2; i++) {
    env.last().ready();
    env.last().drop(4001);
    await flush();
    env.tick(BACKOFF_CAP_MS);
  }
  assert.equal(env.sockets.length, 3);
  assert.equal(env.expired, 0);
});

test("a ban close does not retry", (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().drop(4003);
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.sockets.length, 1);
});

test("only a first connection over freshly loaded data skips the refetch", () => {
  assert.equal(skipResync(true, 1000, 1000 + FRESH_FETCH_MS - 1), true);
  assert.equal(skipResync(true, 1000, 1000 + FRESH_FETCH_MS), false);
  assert.equal(skipResync(false, 1000, 1001), false);
});

test("a socket reopened after its last release counts as a first connection", (t) => {
  const env = setup(t);
  const firsts = [];
  env.client.onSync((_gained, first) => firsts.push(first));
  const release = env.client.acquire(["jobs"]);
  env.last().ready();
  release();
  env.tick(RELEASE_GRACE_MS);
  env.client.acquire(["jobs"]);
  env.last().ready();
  assert.deepEqual(firsts, [true, true]);
});

test("a repeated ready frame changes nothing", async (t) => {
  const env = setup(t);
  let ready = 0;
  env.client.onSync(() => ready++);
  env.client.acquire(["jobs"]);
  env.last().drop();
  env.tick(1000);
  env.last().ready();
  env.tick(STABLE_AFTER_MS - 1);
  env.last().message({ type: "ready", data: {} });
  assert.equal(ready, 1);
  // The first stability timer still stands, so the backoff resets on schedule.
  env.tick(1);
  env.last().drop();
  env.tick(1000);
  assert.equal(env.sockets.length, 3);
});

test("a repeated ready frame does not renew the auth retry budget", async (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().ready();
  env.last().message({ type: "ready", data: {} });
  env.last().drop(4001);
  await flush();
  env.tick(BACKOFF_CAP_MS);
  // Refused before ready: a stray ready from the old socket must not help.
  env.sockets[0].message({ type: "ready", data: {} });
  env.last().drop(4001);
  await flush();
  env.tick(BACKOFF_CAP_MS);
  assert.equal(env.recoveries, 1);
  assert.equal(env.sockets.length, 2);
});

test("subscribes to the union of what consumers want", async (t) => {
  const env = setup(t);
  env.client.acquire(["jobs", "uploads"]);
  const release = env.client.acquire(["jobs", "clip:a"]);
  env.last().ready();
  assert.deepEqual(env.last().subscriptions(), [["clip:a", "jobs", "uploads"]]);
  release();
  await flush();
  assert.deepEqual(env.last().subscriptions().at(-1), ["jobs", "uploads"]);
  assert.deepEqual([...env.client.getTopics()].sort(), ["jobs", "uploads"]);
});

test("resubscribes only when the union changes", async (t) => {
  const env = setup(t);
  env.client.acquire(["jobs"]);
  env.last().ready();
  const release = env.client.acquire(["jobs"]);
  await flush();
  release();
  await flush();
  assert.equal(env.last().subscriptions().length, 1);
  env.client.acquire(["nodes"]);
  await flush();
  assert.deepEqual(env.last().subscriptions().at(-1), ["jobs", "nodes"]);
});

test("swapping one page for another sends only the new set", async (t) => {
  const env = setup(t);
  const release = env.client.acquire(["jobs", "clip:a"]);
  env.last().ready();
  release();
  env.client.acquire(["jobs", "clip:b"]);
  await flush();
  assert.deepEqual(env.last().subscriptions(), [
    ["clip:a", "jobs"],
    ["clip:b", "jobs"],
  ]);
});

test("nothing is subscribed before the server is ready", async (t) => {
  const env = setup(t);
  env.client.acquire(["jobs"]);
  env.last().open();
  env.client.acquire(["nodes"]);
  await flush();
  assert.deepEqual(env.last().subscriptions(), []);
  env.last().message({ type: "ready", data: {} });
  assert.deepEqual(env.last().subscriptions(), [["jobs", "nodes"]]);
});

test("a reconnect subscribes again with the current union", async (t) => {
  const env = setup(t);
  env.client.acquire(["jobs"]);
  env.last().ready();
  env.last().drop();
  env.client.acquire(["nodes"]);
  await flush();
  env.tick(1000);
  env.last().ready();
  assert.deepEqual(env.last().subscriptions(), [["jobs", "nodes"]]);
});

test("sync reports the topics the server started sending", async (t) => {
  const env = setup(t);
  const syncs = [];
  env.client.onSync((gained, first) => syncs.push([[...gained].sort(), first]));
  env.client.acquire(["jobs"]);
  env.last().ready();
  const release = env.client.acquire(["nodes"]);
  await flush();
  assert.equal(syncs.length, 1); // not before the server confirms
  env.last().ack();
  release();
  await flush();
  env.last().ack();
  env.last().drop();
  env.tick(1000);
  env.last().ready();
  assert.deepEqual(syncs, [
    [["jobs"], true],
    [["nodes"], true],
    [["jobs"], false],
  ]);
});

test("a service restart spreads the first reconnect over 5s, then backs off", (t) => {
  const env = setup(t);
  env.client.acquire();
  env.last().ready();
  env.last().drop(1012);
  env.tick(RESTART_SPREAD_MS - 1);
  assert.equal(env.sockets.length, 1);
  env.tick(1);
  assert.equal(env.sockets.length, 2);
  // Still restarting: the second step of the usual backoff.
  env.last().drop();
  env.tick(1999);
  assert.equal(env.sockets.length, 2);
  env.tick(1);
  assert.equal(env.sockets.length, 3);
});

test("the restart spread is uniform from zero", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const [roll, delay] of [
    [0, 0],
    [0.5, RESTART_SPREAD_MS / 2],
  ]) {
    const sockets = [];
    const client = createLiveSocket({
      createSocket: () => sockets[sockets.push(new FakeSocket()) - 1],
      getToken: async () => null,
      recoverAuth: async () => "over",
      expireSession() {},
      isHidden: () => false,
      onVisibilityChange: () => () => {},
      random: () => roll,
    });
    client.acquire();
    sockets[0].drop(1012);
    if (delay) t.mock.timers.tick(delay - 1);
    assert.equal(sockets.length, 1);
    t.mock.timers.tick(delay ? 1 : 0);
    assert.equal(sockets.length, 2);
  }
});
