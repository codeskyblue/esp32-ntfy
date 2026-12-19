// Send Morse commands to an esp32-ntfy device when OpenCode needs your attention
// or finishes a turn:
//   - waiting for permission / an answer -> "m AT"
//   - execution finished                -> "m OK"
//
// Configure in ~/.config/opencode/opencode.json(c):
//   "plugins": [
//     {
//       "package": "./plugins/esp32-ntfy",
//       "options": {
//         "ntfyUrl": "https://ntfy.sh",   // optional, this is the default
//         "topic": "your-topic"           // required, must match the ESP32 topic
//       }
//     }
//   ]
//
// ESP32_NTFY_URL / ESP32_NTFY_TOPIC can be used as environment fallbacks.

const PLUGIN_ID = "esp32-ntfy"
const DEFAULT_NTFY_URL = "https://ntfy.sh"
const SEND_TIMEOUT_MS = 8000
const ACTIVE = Symbol.for("opencode.esp32-ntfy-notify.active.v1")
const WARNED_CONFIG = Symbol.for("opencode.esp32-ntfy-notify.warned-config.v1")

// Event names accepted by OpenCode 2's ctx.event.subscribe().
const EVENT_TYPES = [
  "session.created",
  "session.deleted",
  "session.status",
  "session.idle",
  "session.execution.started",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
  "permission.asked",
  "permission.replied",
  "form.created",
  "form.replied",
  "form.cancelled",
]

const pickString = (...values) => {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim()
  }
  return ""
}

function readConfig(options) {
  const opts = options && typeof options === "object" ? options : {}
  const ntfyUrl = pickString(
    opts.ntfyUrl,
    opts.url,
    opts.server,
    process.env.ESP32_NTFY_URL,
    DEFAULT_NTFY_URL,
  ).replace(/\/+$/, "")
  const topic = pickString(
    opts.topic,
    opts.channel,
    opts.topicName,
    process.env.ESP32_NTFY_TOPIC,
  ).replace(/^\/+|\/+$/g, "")
  return { ntfyUrl, topic }
}

function warn(message, error) {
  const detail = error && error.message ? `: ${error.message}` : ""
  console.warn(`[${PLUGIN_ID}] ${message}${detail}`)
}

function publishUrl(config) {
  return `${config.ntfyUrl}/${encodeURIComponent(config.topic)}`
}

async function publish(config, message) {
  const response = await fetch(publishUrl(config), {
    method: "POST",
    headers: { "Content-Type": "text/plain; charset=utf-8" },
    body: message,
    signal: AbortSignal.timeout(SEND_TIMEOUT_MS),
  })
  // Drain the body so the connection can be reused/closed cleanly.
  const body = await response.text().catch(() => "")
  if (!response.ok) {
    throw new Error(`ntfy responded ${response.status}: ${body.slice(0, 200)}`)
  }
}

// Extract the session and request identifiers from either the current V2 event
// payloads or the older permission/question payloads.
function readEvent(type, data) {
  const d = data && typeof data === "object" ? data : {}
  const info = d.info && typeof d.info === "object" ? d.info : {}

  if (type === "form.created") {
    const form = d.form && typeof d.form === "object" ? d.form : d
    return {
      sessionID: pickString(form.sessionID, d.sessionID),
      requestID: pickString(form.id, d.id),
    }
  }
  if (type === "form.replied" || type === "form.cancelled") {
    const form = d.form && typeof d.form === "object" ? d.form : {}
    return {
      sessionID: pickString(d.sessionID, form.sessionID),
      requestID: pickString(d.requestID, d.id, form.id),
    }
  }
  if (type.startsWith("permission.") || type.startsWith("question.")) {
    return {
      sessionID: pickString(d.sessionID),
      requestID: pickString(d.requestID, d.id),
    }
  }
  return {
    sessionID: pickString(d.sessionID, d.id, info.id),
    parentID: pickString(d.parentID, info.parentID),
  }
}

function statusType(value) {
  if (typeof value === "string") return value.toLowerCase()
  if (value && typeof value === "object" && typeof value.type === "string") {
    return value.type.toLowerCase()
  }
  return ""
}

function createNotifier(config, ctx) {
  const queue = []
  let sending = false
  let stopped = false

  const flush = async () => {
    if (sending) return
    sending = true
    try {
      while (queue.length && !stopped) {
        const message = queue.shift()
        try {
          await publish(config, message)
        } catch (error) {
          warn(`failed to send "${message}"`, error)
        }
      }
    } finally {
      sending = false
    }
  }

  const enqueue = (message) => {
    if (stopped) return
    // Collapse an already pending identical notification (e.g. duplicate events).
    if (queue.length && queue[queue.length - 1] === message) return
    queue.push(message)
    void flush()
  }

  const states = new Map()
  const rootBySession = new Map()
  const MAX_CACHE = 256

  const rememberRoot = (sessionID, rootID) => {
    if (rootBySession.size >= MAX_CACHE && !rootBySession.has(sessionID)) {
      rootBySession.delete(rootBySession.keys().next().value)
    }
    rootBySession.set(sessionID, rootID)
  }

  const stateFor = (rootID) => {
    let state = states.get(rootID)
    if (!state) {
      state = { status: "unknown", pending: new Set() }
      if (states.size >= MAX_CACHE && !states.has(rootID)) {
        states.delete(states.keys().next().value)
      }
      states.set(rootID, state)
    }
    return state
  }

  // Subagent sessions report the same permission/question prompts but their
  // completion is not the end of the user's turn. Walk parentID to the root.
  const resolveRoot = async (sessionID) => {
    if (rootBySession.has(sessionID)) return rootBySession.get(sessionID)
    let current = sessionID
    const lineage = []
    try {
      for (let depth = 0; depth < 32; depth++) {
        if (rootBySession.has(current)) {
          current = rootBySession.get(current)
          break
        }
        if (lineage.includes(current)) break
        lineage.push(current)
        if (typeof ctx?.session?.get !== "function") break
        const session = await ctx.session.get({ sessionID: current })
        const record = session && typeof session.id === "string" ? session : session?.data
        if (!record || typeof record !== "object") break
        if (!record.parentID) {
          current = typeof record.id === "string" ? record.id : current
          break
        }
        current = record.parentID
      }
    } catch {
      current = sessionID
    }
    for (const id of lineage) rememberRoot(id, current)
    rememberRoot(sessionID, current)
    return current
  }

  const markWorking = (state, { newTurn = false } = {}) => {
    if (newTurn) state.pending.clear()
    if (state.pending.size > 0) return
    state.status = "working"
  }

  const markAttention = (state, kind, requestID) => {
    const key = `${kind}:${requestID || "pending"}`
    const duplicate = state.pending.has(key)
    state.pending.add(key)
    state.status = "attention"
    if (!duplicate) enqueue("m AT")
  }

  const markResolved = (state, kind) => {
    for (const key of [...state.pending]) {
      if (key.startsWith(`${kind}:`)) state.pending.delete(key)
    }
    if (state.pending.size === 0) state.status = "working"
  }

  const markFinished = (state) => {
    // A terminal event while a prompt is still pending is not a real finish.
    if (state.pending.size > 0) return
    // Some versions emit session.status idle, session.idle and execution end
    // for one turn; only the first one notifies.
    if (state.status === "idle") return
    state.status = "idle"
    enqueue("m OK")
  }

  const handle = async (type, data) => {
    if (!type || stopped) return
    const event = readEvent(type, data)
    const { sessionID } = event

    if (type === "session.deleted") {
      if (sessionID) {
        states.delete(sessionID)
        rootBySession.delete(sessionID)
      }
      return
    }

    if (type === "session.created") {
      if (sessionID && event.parentID) rememberRoot(sessionID, event.parentID)
      return
    }

    if (!sessionID) return

    if (type === "permission.asked" || type === "question.asked" || type === "permission.v2.asked") {
      const rootID = await resolveRoot(sessionID)
      markAttention(stateFor(rootID), "permission", event.requestID)
      return
    }
    if (type === "permission.replied" || type === "permission.v2.replied") {
      const rootID = await resolveRoot(sessionID)
      markResolved(stateFor(rootID), "permission")
      return
    }
    if (type === "form.created") {
      const rootID = await resolveRoot(sessionID)
      markAttention(stateFor(rootID), "form", event.requestID)
      return
    }
    if (type === "form.replied" || type === "form.cancelled") {
      const rootID = await resolveRoot(sessionID)
      markResolved(stateFor(rootID), "form")
      return
    }
    if (type === "question.asked" || type === "question.v2.asked") {
      const rootID = await resolveRoot(sessionID)
      markAttention(stateFor(rootID), "question", event.requestID)
      return
    }
    if (type === "question.replied" || type === "question.rejected" || type === "question.v2.replied" || type === "question.v2.rejected") {
      const rootID = await resolveRoot(sessionID)
      markResolved(stateFor(rootID), "question")
      return
    }

    const rootID = await resolveRoot(sessionID)
    // Child work rolls up into the root turn; only root lifecycle ends it.
    if (rootID !== sessionID) return
    const state = stateFor(rootID)

    if (type === "session.execution.started") {
      markWorking(state, { newTurn: true })
      return
    }
    if (
      type === "session.execution.succeeded" ||
      type === "session.execution.failed" ||
      type === "session.execution.interrupted" ||
      type === "session.idle"
    ) {
      markFinished(state)
      return
    }
    if (type === "session.status") {
      const kind = statusType(data?.status)
      if (kind === "idle") markFinished(state)
      else if (kind === "busy" || kind === "retry" || kind === "active" || kind === "pending" || kind === "running" || kind === "working" || kind === "streaming") {
        markWorking(state, { newTurn: state.status === "idle" })
      }
    }
  }

  const stop = () => {
    stopped = true
    queue.length = 0
  }

  return { handle, stop }
}

export default {
  id: PLUGIN_ID,

  setup(ctx) {
    if (!ctx?.event?.subscribe) return

    const config = readConfig(ctx.options)
    if (!config.topic) {
      if (!globalThis[WARNED_CONFIG]) {
        globalThis[WARNED_CONFIG] = true
        warn(`no topic configured; set plugins[].options.topic to your ntfy channel (default server ${DEFAULT_NTFY_URL})`)
      }
      return
    }

    // OpenCode probes setup in multiple contexts; keep a single live
    // subscription so each event is delivered once.
    const previous = globalThis[ACTIVE]
    if (previous?.controller) {
      try {
        previous.controller.abort()
      } catch {}
      previous.stop?.()
    }

    const controller = new AbortController()
    const notifier = createNotifier(config, ctx)
    const token = { controller, stop: notifier.stop }
    globalThis[ACTIVE] = token

    const consume = async () => {
      try {
        for await (const input of ctx.event.subscribe({ types: EVENT_TYPES, signal: controller.signal })) {
          if (controller.signal.aborted) break
          await notifier.handle(input?.type, input?.data)
        }
      } catch (error) {
        if (!controller.signal.aborted) warn("event subscription failed", error)
      }
    }
    void consume()

    return () => {
      try {
        controller.abort()
      } catch {}
      notifier.stop()
      if (globalThis[ACTIVE] === token) globalThis[ACTIVE] = undefined
    }
  },
}
