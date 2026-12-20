import { ApiError, getProject, subscribeProjectEvents, type StreamHandlers } from "./client";
import type { ProjectDetailResponse, ProjectEvent } from "../types/api";

function appendEvents(detail: ProjectDetailResponse, added: ProjectEvent[]) {
  const next = {...detail, events: detail.events.concat(added)};
  for (const {event_type, payload} of added) {
    if (event_type === "delivery.progress" && payload?.status === "running" &&
        typeof payload.stage === "string" && typeof payload.summary === "string") {
      next.delivery = {stage: payload.stage, summary: payload.summary, status: "running",
        retryable: false, commit: typeof payload.commit === "string" ? payload.commit : null};
    }
  }
  return next;
}

// A burst during a read needs one trailing read. Don't continually discard
// completed requests when the data changes faster than the network responds.
export function coalesceReads<T>(read: () => Promise<T>) {
  let pending: Promise<T> | undefined;
  let again = false;
  async function run() {
    try {
      while (true) {
        again = false;
        try {
          const value = await read();
          if (!again) return value;
        } catch (err) {
          if (!again) throw err;
        }
      }
    } finally {
      pending = undefined;
    }
  }
  return () => {
    if (pending) again = true;
    return pending ??= run();
  };
}

interface ProjectHandlers {
  onDetail: (detail: ProjectDetailResponse) => void;
  onError: (message: string) => void;
  onConnected: (connected: boolean) => void;
  onClosed: () => void;
  onListChange: () => void;
}

export function projectSync(id: string, handlers: ProjectHandlers) {
  const controller = new AbortController();
  const { signal } = controller;
  let unsubscribe: (() => void) | undefined;
  let snapshot: ProjectDetailResponse | undefined;
  let revision = 0;
  let timer: number | undefined;
  let queued: ProjectEvent[] = [];
  let dirty = false;
  let poll: number | undefined;
  let pollDelay = 0;
  let connected = false;
  let reading = false;
  let failures = 0;
  let reconnect = false;
  let firstState = true;
  let lastFrame = 0;

  function watchProgress() {
    if (signal.aborted) return;
    // Even an open EventSource can stall behind a proxy. Reconcile active
    // jobs periodically and back off when the snapshot endpoint is down.
    const active = snapshot?.running || snapshot?.delivery?.status === "running";
    const delay = failures ? Math.min(30_000, 1500 * 2 ** (failures - 1))
      : snapshot?.workspace_busy ? 5000
      : connected ? (active ? 15_000 : 30_000) : active ? 1500 : 5000;
    if (poll !== undefined && pollDelay === delay) return;
    window.clearInterval(poll);
    poll = undefined;
    pollDelay = delay;
    poll = window.setInterval(() => {
      if (reading || signal.aborted) return;
      const working = snapshot?.running || snapshot?.delivery?.status === "running";
      if (unsubscribe && Date.now() - lastFrame > (working ? 20_000 : 45_000)) {
        unsubscribe?.();
        unsubscribe = undefined;
        connected = false;
        handlers.onConnected(false);
        watchProgress();
      }
      // Healthy idle connections only need a heartbeat check, no GET.
      if (connected && !working && !snapshot?.workspace_busy && !failures) return;
      void refresh();
    }, delay);
  }

  function publish(next: ProjectDetailResponse) {
    // Activity may have arrived while the server was preparing this snapshot.
    const seq = next.events.at(-1)?.seq ?? 0;
    if (snapshot && (snapshot.events.at(-1)?.seq ?? 0) > seq) {
      next = appendEvents(next, snapshot.events.filter(event => event.seq > seq));
    }
    // A slow GET or a 202 acknowledgement can predate a message already streamed.
    if (snapshot && (snapshot.messages?.length ?? 0) > (next.messages?.length ?? 0)) {
      next = {...next, messages: snapshot.messages};
    }
    const prev = snapshot;
    snapshot = next;
    revision++;
    failures = 0;
    watchProgress();
    handlers.onDetail(next);
    handlers.onError("");
    if (prev && (prev.view.status !== next.view.status || prev.running !== next.running ||
      prev.view.deployed_to_production !== next.view.deployed_to_production ||
      prev.discussing !== next.discussing || prev.executing !== next.executing ||
      prev.view.pending_approvals.length !== next.view.pending_approvals.length ||
      prev.view.current_spec_version !== next.view.current_spec_version)) {
      handlers.onListChange();
    }
  }

  const refresh = coalesceReads(async () => {
    if (signal.aborted) return;
    const before = revision;
    reading = true;
    try {
      const next = await getProject(id, signal);
      if (signal.aborted) return;
      if (revision === before) publish(next);
      else schedule();
      if (!unsubscribe && typeof EventSource !== "undefined") {
        lastFrame = Date.now();
        unsubscribe = subscribeProjectEvents(id, next.events.at(-1)?.seq ?? 0, next.messages?.length ?? 0, stream);
      }
    } catch (err) {
      if (!signal.aborted && revision === before) {
        if (err instanceof ApiError && err.status === 404) return stream.onClosed();
        handlers.onError(err instanceof Error ? err.message : "加载项目详情失败");
        if (!(err instanceof ApiError) || err.status >= 500 || [408, 429].includes(err.status)) {
          failures++;
          watchProgress();
        } else {
          window.clearInterval(poll);
          poll = undefined;
        }
      }
    } finally {
      reading = false;
    }
  });

  function schedule(reload = true) {
    dirty ||= reload;
    if (timer !== undefined) return;
    timer = window.setTimeout(() => {
      timer = undefined;
      const seq = snapshot?.events.at(-1)?.seq ?? 0;
      const added = queued.filter(event => event.seq > seq);
      queued = [];
      if (snapshot && added.length) {
        snapshot = appendEvents(snapshot, added);
        watchProgress();
        handlers.onDetail(snapshot);
      }
      if (dirty) void refresh();
      dirty = false;
    }, 150);
  }

  const stream: StreamHandlers = {
    onOpen() {
      if (signal.aborted) return;
      lastFrame = Date.now();
      connected = true;
      handlers.onConnected(true);
      watchProgress();
      if (reconnect) schedule();
      reconnect = false;
    },
    onError(closed) {
      if (signal.aborted) return;
      connected = false;
      handlers.onConnected(false);
      reconnect = true;
      if (closed) unsubscribe = undefined;
      watchProgress();
    },
    onClosed() {
      if (signal.aborted) return;
      close();
      handlers.onClosed();
    },
    onHeartbeat() {
      lastFrame = Date.now();
    },
    onGap() {
      if (!signal.aborted) schedule();
    },
    onMessage(seq, message) {
      if (signal.aborted || !snapshot || message.project_id !== id) return;
      lastFrame = Date.now();
      const messages = snapshot.messages ?? [];
      if (seq <= messages.length) return;
      if (seq !== messages.length + 1 || messages.some(m => m.message_id === message.message_id)) {
        schedule();
        return;
      }
      snapshot = {...snapshot, messages: [...messages, message]};
      handlers.onDetail(snapshot);
    },
    onEvent(event) {
      if (signal.aborted || !snapshot) return;
      if (event.project_id !== id || !Number.isSafeInteger(event.seq)) return schedule();
      lastFrame = Date.now();
      const cursor = Math.max(snapshot.events.at(-1)?.seq ?? 0, queued.at(-1)?.seq ?? 0);
      if (event.seq <= cursor) return;
      if (event.seq !== cursor + 1) return schedule();
      queued.push(event);
      const incremental = event.event_type === "harness.activity" || event.event_type === "conversation.read" ||
        (event.event_type === "delivery.progress" && event.payload?.status === "running" && snapshot.executing);
      schedule(!incremental);
    },
    onState(state) {
      if (signal.aborted || !snapshot) return;
      lastFrame = Date.now();
      // After the initial state the server only sends transitions. Even a
      // return to the old state can overtake a read of the intermediate one.
      if (!firstState || state.status !== snapshot.view.status || state.current_step !== snapshot.current_step ||
        state.running !== snapshot.running || state.executing !== snapshot.executing ||
        state.discussing !== snapshot.discussing) schedule();
      firstState = false;
    },
  };

  function catchUp() {
    if (!signal.aborted && !document.hidden) void refresh();
  }
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", catchUp);
    window.addEventListener("online", catchUp);
  }

  async function update(action: (id: string) => Promise<ProjectDetailResponse>) {
    if (signal.aborted) return;
    const before = revision;
    let next: ProjectDetailResponse;
    try {
      next = await action(id);
    } catch (error) {
      // A missing acknowledgement does not mean a mutation was rejected.
      // Reconcile without ever replaying the action.
      if (!signal.aborted) void refresh();
      throw error;
    }
    if (signal.aborted) return;
    // POST responses may be placeholders from before a fast job completed.
    if (before !== revision) return refresh();
    publish(next);
  }

  function close() {
    if (signal.aborted) return;
    controller.abort();
    unsubscribe?.();
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", catchUp);
      window.removeEventListener("online", catchUp);
    }
    window.clearTimeout(timer);
    window.clearInterval(poll);
  }

  return { refresh, update, close };
}
