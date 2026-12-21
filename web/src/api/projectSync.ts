import { ApiError, earlierHistory, getProject, subscribeProjectEvents, type StreamHandlers } from "./client";
import type { HistoryKind, ProjectDetailResponse, ProjectEvent } from "../types/api";

export function messageCursor(detail: ProjectDetailResponse) {
  return (detail.history?.message_offset ?? 0) + (detail.messages?.length ?? 0);
}

// A new GET normally overlaps the previous tail. Preserve pages the reader opened,
// and never splice disjoint windows together after an extended disconnect.
function retainHistory(previous: ProjectDetailResponse, next: ProjectDetailResponse) {
  const prev = previous.history;
  if (!prev || !next.history) return next;
  const history = {...next.history};
  let {messages, events} = next;
  if (prev.message_offset < history.message_offset && history.message_offset <= messageCursor(previous)) {
    messages = previous.messages.slice(0, history.message_offset - prev.message_offset).concat(messages);
    history.message_offset = prev.message_offset;
  }
  if (prev.event_offset < history.event_offset && history.event_offset <= (previous.events.at(-1)?.seq ?? 0)) {
    // Older milestones in the new projection are already present in the previous one.
    events = previous.events.filter(e => e.seq <= history.event_offset)
      .concat(events.filter(e => e.seq > history.event_offset));
    history.event_offset = prev.event_offset;
  }
  return {...next, history, messages, events};
}

function appendEvents(detail: ProjectDetailResponse, added: ProjectEvent[]) {
  const next = {...detail, events: detail.events.concat(added)};
  for (const {event_type, payload} of added) {
    if (event_type === "queue.changed") {
      next.queueSyncing = true;
      if (payload?.action === "pause") {
        next.pending_turns = next.pending_turns?.map(item => ({...item, paused: true}));
      } else if (payload?.action === "cancel" || payload?.action === "sent") {
        next.pending_turns = next.pending_turns?.filter(item => item.queued_id !== payload.queued_id);
      }
    }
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

export function projectSync(id: string, handlers: ProjectHandlers, createdAt?: string) {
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
  const loading: Partial<Record<HistoryKind, Promise<void>>> = {};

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

  function publish(next: ProjectDetailResponse, fromRead = false) {
    // A reused project ID must never inherit a previous session's message or queue cursors.
    const expected = snapshot?.created_at || createdAt;
    if ((expected && next.created_at && expected !== next.created_at) ||
      (snapshot?.workspace_path && next.workspace_path && snapshot.workspace_path !== next.workspace_path)) {
      return fromRead ? stream.onClosed() : schedule();
    }
    function staleQueue() {
      if (!fromRead) return schedule();
      // Repeated stale reads should back off like other transient failures.
      failures++;
      watchProgress();
    }
    // Activity may have arrived while the server was preparing this snapshot.
    const seq = next.events.at(-1)?.seq ?? 0;
    if (snapshot && (snapshot.events.at(-1)?.seq ?? 0) > seq) {
      if (seq < (snapshot.history?.event_offset ?? 0)) return staleQueue();
      const newer = snapshot.events.filter(event => event.seq > seq);
      // An old response cannot recover a newly added turn from the text-free event,
      // and its activity flags could trigger another send of a paused or cancelled turn.
      if (newer.some(event => event.event_type === "queue.changed")) return staleQueue();
      next = appendEvents(next, newer);
    }
    // A slow GET or a 202 acknowledgement can predate a message already streamed.
    if (snapshot && messageCursor(snapshot) > messageCursor(next)) {
      const start = messageCursor(next) - (snapshot.history?.message_offset ?? 0);
      if (start < 0 || snapshot.messages.slice(start).some(m => m.role === "user" && m.metadata.queued_id)) {
        return staleQueue();
      }
      next = {...next, messages: next.messages.concat(snapshot.messages.slice(start))};
    }
    const prev = snapshot;
    if (prev) next = retainHistory(prev, next);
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
      const next = await getProject(id, signal, snapshot?.created_at || createdAt);
      if (signal.aborted) return;
      if (revision === before) publish(next, true);
      else schedule();
      if (!signal.aborted && snapshot && !unsubscribe && typeof EventSource !== "undefined") {
        lastFrame = Date.now();
        unsubscribe = subscribeProjectEvents(id, snapshot.events.at(-1)?.seq ?? 0, messageCursor(snapshot), stream,
          snapshot.history ? snapshot.created_at : undefined);
      }
    } catch (err) {
      if (!signal.aborted && revision === before) {
        // A 409 on this read means that a different session now owns the ID.
        if (err instanceof ApiError && [404, 409].includes(err.status)) return stream.onClosed();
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
      const cursor = messageCursor(snapshot);
      if (seq <= cursor) return;
      if (seq !== cursor + 1 || messages.some(m => m.message_id === message.message_id)) {
        schedule();
        return;
      }
      snapshot = {...snapshot, messages: [...messages, message]};
      // Message and event cursors resume independently. A receipt can arrive first.
      if (message.role === "user" && typeof message.metadata.queued_id === "string") {
        snapshot.queueSyncing = true;
        snapshot.pending_turns = snapshot.pending_turns?.filter(item => item.queued_id !== message.metadata.queued_id);
        revision++;
        schedule();
      }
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
      if (event.event_type === "queue.changed") {
        // Invalidate in-flight writes and reads now, before the debounced GET.
        const seq = snapshot.events.at(-1)?.seq ?? 0;
        snapshot = appendEvents(snapshot, queued.filter(item => item.seq > seq));
        queued = [];
        revision++;
        handlers.onDetail(snapshot);
        return schedule();
      }
      const incremental = event.event_type === "harness.activity" || event.event_type === "conversation.read" ||
        event.event_type === "work.routed" ||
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

  async function prepend(kind: HistoryKind) {
    const current = snapshot;
    if (signal.aborted || !current?.history) return;
    const key = kind === "messages" ? "message_offset" : "event_offset";
    const offset = current.history[key];
    if (!offset) return;
    const page = await earlierHistory(id, current, kind, offset + 1, signal);
    if (signal.aborted || !snapshot?.history || offset !== snapshot.history[key]) return;
    if (page.project_id !== id || page.created_at !== snapshot.created_at || page.workspace !== snapshot.workspace_path ||
      page.kind !== kind || page.before_seq !== offset + 1 || !Number.isSafeInteger(page.offset) || page.offset < 0 ||
      !page.rows.length || page.offset + page.rows.length !== offset || page.rows.some(row => row.project_id !== id)) {
      throw new Error("历史记录与会话不一致，请刷新后重试");
    }
    const history = {...snapshot.history, [key]: page.offset};
    if (page.kind === "messages") {
      snapshot = {...snapshot, history, messages: page.rows.concat(snapshot.messages)};
    } else {
      if (page.rows.some((e, i) => e.seq !== page.offset + i + 1)) throw new Error("事件序号不连续，请刷新后重试");
      // Do not replay queue changes, delivery events or any other historical side effects.
      snapshot = {...snapshot, history, events: snapshot.events.filter(e => e.seq <= page.offset)
        .concat(page.rows, snapshot.events.filter(e => e.seq > offset))};
    }
    handlers.onDetail(snapshot);
  }

  function loadEarlier(kind: HistoryKind) {
    return loading[kind] ??= prepend(kind).finally(() => { delete loading[kind]; });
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

  return { refresh, update, loadEarlier, close };
}
