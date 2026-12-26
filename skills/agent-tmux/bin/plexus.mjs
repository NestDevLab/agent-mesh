/**
 * Plexus: session <-> ledger links, neighbours, resume info and the change feed,
 * derived from the mesh-graph event stream. Pure functions; mesh-graph.mjs owns I/O.
 * Contract: docs/design/plexus.md.
 */

import { createHmac, randomUUID } from "node:crypto";
import { posix } from "node:path";
import { createHash } from "node:crypto";
import {
  LEDGER_VIEW_SCHEMA, LEDGER_VIEW_SORT, buildLedgerViewRows,
  ledgerViewProfileRevision, ledgerViewValue, validateLedgerViewProfile
} from "./ledger-view.mjs";
export { renderLedgerView, ledgerViewProfileRevision, validateLedgerViewProfile } from "./ledger-view.mjs";

export const LINK_ROLES = new Set(["owns", "works-on", "reviews", "coordinates", "discusses", "observes", "mentioned"]);
export const LINK_SOURCES = /^(bridge-launch|hook|ledger-write|reconciler|operator|legacy-node-refs|ui:[A-Za-z0-9._:-]{1,128}|hook:[a-z-]{1,32})$/;
export const ROLE_WEIGHTS = { owns: 1, "works-on": 1, coordinates: 0.8, reviews: 0.7, discusses: 0.6, observes: 0.3, mentioned: 0.2 };
export const HALF_LIFE_DAYS = 7;
export const TOUCH_COALESCE_MS = 10 * 60 * 1000;
export const PLEXUS_EVENTS = new Set(["role.changed", "link.opened", "link.touched", "link.closed", "link.resolved", "edge.ended", "session.renewed", "store.migrated"]);
const HARNESSES = new Set(["codex", "claude"]);
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const SESSION_ID = /^(codex|claude):[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const CLOUD_SESSION_ID = /^(claude-cloud):([a-z][a-z0-9-]{0,63}):((?:session|cse)_[A-Za-z0-9]{1,128})$/;
const LIVE_ATTENTION = ["working", "waiting-user", "waiting-joseph"];

export function hostLabel() {
  return process.env.MESH_PLEXUS_HOST || "local";
}

export function isHarness(agent) {
  return HARNESSES.has(agent);
}

export function sessionIdOf(node) {
  if (node?.cloudIdentity || node?.origin === "cloud") return cloudSessionIdOf(node);
  return node && HARNESSES.has(node.agent) && UUID.test(node.runtimeUuid || "") ? `${node.agent}:${node.runtimeUuid.toLowerCase()}` : null;
}

export function parseCloudSessionId(value) {
  const match = typeof value === "string" && CLOUD_SESSION_ID.exec(value);
  if (!match || match[0] !== value) throw new Error("session must be claude-cloud:<account-scope>:<exact cloud ID>");
  return { provider: match[1], accountScope: match[2], nativeId: match[3] };
}

export function cloudSessionIdOf(node) {
  const { provider, accountScope, nativeId } = node?.cloudIdentity || {};
  if (node?.origin !== "cloud" || ![provider, accountScope, nativeId].every((value) => typeof value === "string")) return null;
  const value = `${provider}:${accountScope}:${nativeId}`;
  return CLOUD_SESSION_ID.exec(value)?.[0] === value ? value : null;
}

function isCloudSessionId(value) {
  return typeof value === "string" && value.startsWith("claude-cloud:");
}

function parseGraphSessionId(value) {
  if (!isCloudSessionId(value)) return parseSessionId(value);
  parseCloudSessionId(value);
  return value;
}

export function linkSubject(node) {
  return sessionIdOf(node) || `pending:${node.id}`;
}

export function parseSessionId(value) {
  if (typeof value !== "string" || !SESSION_ID.test(value.toLowerCase())) throw new Error("session must be <codex|claude>:<uuid>");
  return value.toLowerCase();
}

export function validateLink(link) {
  if (!link || typeof link !== "object") throw new Error("link event is missing a link");
  for (const key of ["id", "session", "ref", "role", "since", "source"]) {
    if (typeof link[key] !== "string") throw new Error(`link '${link.id || "?"}' has invalid ${key}`);
  }
  if (!LINK_ROLES.has(link.role)) throw new Error(`link '${link.id}' has invalid role`);
  if (!(link.until === null || typeof link.until === "string")) throw new Error(`link '${link.id}' has invalid until`);
}

export function currentRenewal(graph, session) {
  return graph.renewals?.findLast(r => r.from === session && !r.endedAt);
}

/** Applies one Plexus event to the mutable projection state and returns its effects for the feed. */
export function applyPlexusEvent(state, item) {
  const effects = [];
  const setLink = link => {
    if (state.activeOnly && link.until !== null) state.links.delete(link.id);
    else state.links.set(link.id, link);
  };
  const setEdge = edge => {
    if (state.activeOnly && edge.endedAt) state.edges.delete(edge.id);
    else state.edges.set(edge.id, edge);
  };
  const openLinks = () => [...state.links.values()].filter((link) => link.until === null);
  switch (item.type) {
    case "role.changed":
      // Only the grant carries nodes. Later heartbeats and release reuse the claim.
      if (item.claim.reinstated && item.nodes.length && state.renewals) {
        state.renewals = state.renewals.map(r => r.from === item.claim.session && !r.endedAt
          ? { ...r, endedAt: item.at, endedBy: item.claim.id } : r);
      }
      if (item.previous) state.roleClaims?.set(item.previous.id, item.previous);
      state.roleClaims?.set(item.claim.id, item.claim);
      for (const node of item.nodes) {
        const previous = state.nodes.get(node.id);
        const id = sessionIdOf(node);
        if (id || previous) effects.push({ kind: "session.updated", node, previous });
        state.nodes.set(node.id, node);
      }
      for (const link of item.links) {
        const prior = state.links.get(link.id);
        setLink(link);
        if (link.until !== null && prior?.until === null) effects.push({ kind: "link.ended", link });
        else if (link.until === null) effects.push({ kind: "link.added", link });
      }
      for (const edge of item.edges) {
        setEdge(edge);
        effects.push({ kind: edge.endedAt ? "edge.ended" : "edge.added", edge });
      }
      break;
    case "link.opened":
      validateLink(item.link);
      setLink(item.link);
      effects.push({ kind: "link.added", link: item.link });
      break;
    case "link.touched": {
      const link = state.links.get(item.linkId);
      if (!link && state.activeOnly) break;
      if (!link) throw new Error(`link.touched names unknown link ${item.linkId}`);
      state.links.set(link.id, { ...link, lastActivityAt: maxTime(link.lastActivityAt, item.at), evidence: union(link.evidence, item.evidence) });
      break;
    }
    case "link.closed": {
      const link = state.links.get(item.linkId);
      if (!link && !state.activeOnly) throw new Error(`link.closed names unknown link ${item.linkId}`);
      if (!link || link.until !== null) break;
      const closed = { ...link, until: item.at, ...(item.closedBy ? { closedBy: item.closedBy } : {}) };
      setLink(closed);
      effects.push({ kind: "link.ended", link: closed });
      break;
    }
    case "link.resolved":
      for (const link of openLinks().filter((candidate) => candidate.session === item.from)) {
        const target = openLinks().find((other) => other.session === item.to && other.ref === link.ref && other.role === link.role);
        if (target) {
          state.links.set(target.id, {
            ...target,
            since: minTime(target.since, link.since),
            lastActivityAt: maxTime(target.lastActivityAt, link.lastActivityAt),
            evidence: union(target.evidence, link.evidence),
          });
          setLink({ ...link, until: item.at, mergedInto: target.id });
        } else {
          const resolved = { ...link, session: item.to, resolvedFrom: item.from };
          state.links.set(link.id, resolved);
          effects.push({ kind: "link.added", link: resolved });
        }
      }
      break;
    case "edge.ended": {
      const edge = state.edges.get(item.edgeId);
      if (!edge && !state.activeOnly) throw new Error(`edge.ended names unknown edge ${item.edgeId}`);
      if (!edge || edge.endedAt) break;
      const ended = { ...edge, endedAt: item.at, ...(item.source ? { endedBy: item.source } : {}) };
      setEdge(ended);
      effects.push({ kind: "edge.ended", edge: ended });
      break;
    }
    case "session.renewed": {
      const from = parseSessionId(item.from), to = parseSessionId(item.to);
      state.renewals?.push({ from, to, at: item.at });
      effects.push({ kind: "session.renewed", from: item.from, to: item.to });
      break;
    }
    case "store.migrated":
      state.migrated = true;
      break;
    default:
      throw new Error(`unsupported event type '${item.type}'`);
  }
  return effects;
}

/** node.refs is a derived projection of open links once the store is migrated. */
export function projectNodeRefs(nodes, links) {
  const bySubject = new Map();
  for (const link of links) {
    if (link.until !== null) continue;
    if (!bySubject.has(link.session)) bySubject.set(link.session, new Set());
    bySubject.get(link.session).add(link.ref);
  }
  return nodes.map((node) => {
    const refs = new Set([...(bySubject.get(sessionIdOf(node)) || []), ...(bySubject.get(`pending:${node.id}`) || [])]);
    return { ...node, refs: [...refs].sort() };
  });
}

/** Link events that move a subject's open refs to `desired`, the legacy `--refs` / `ref add|remove` contract. */
export function refDiffEvents(graph, subjects, desired, makeEvent, source = "operator") {
  const list = Array.isArray(subjects) ? subjects : [subjects];
  const subject = list[0];
  const open = graph.links.filter((link) => list.includes(link.session) && link.until === null);
  const events = [];
  for (const ref of desired) {
    if (open.some((link) => link.ref === ref)) continue;
    events.push(makeEvent("link.opened", { link: newLink({ session: subject, ref, role: "works-on", source }) }));
  }
  for (const link of open) if (!desired.includes(link.ref)) events.push(makeEvent("link.closed", { linkId: link.id, closedBy: source }));
  return events;
}

export function newLink({ session, ref, role, source, title, evidence, createdBy, at }) {
  const timestamp = at || new Date().toISOString();
  return {
    id: `link-${randomUUID()}`,
    session, ref, role, since: timestamp, until: null, source,
    lastActivityAt: null, evidence: evidence ? [...new Set(evidence)] : [],
    host: hostLabel(),
    ...(title ? { title } : {}),
    ...(createdBy ? { createdBy } : {}),
  };
}

// ---------------------------------------------------------------------------
// Sessions and scope

export function sessionIndex(graph, identify = sessionIdOf) {
  const groups = new Map();
  for (const node of graph.nodes) {
    const id = identify(node);
    if (!id) continue;
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(node);
  }
  const sessions = new Map();
  for (const [id, nodes] of groups) {
    nodes.sort((a, b) => String(b.lastSeenAt || b.updatedAt).localeCompare(String(a.lastSeenAt || a.updatedAt)) || a.id.localeCompare(b.id));
    const newest = nodes[0];
    sessions.set(id, {
      sessionId: id,
      harness: newest.agent,
      nativeId: newest.cloudIdentity ? newest.cloudIdentity.nativeId : newest.runtimeUuid.toLowerCase(),
      ...(newest.cloudIdentity ? { cloudIdentity: newest.cloudIdentity } : {}),
      nodeIds: nodes.map((node) => node.id).sort(),
      cwd: newest.cwd,
      title: newest.catalogTitle || newest.title,
      role: newest.catalogRole || "unclassified", project: newest.catalogProject || null,
      catalogStatus: newest.cloudIdentity && newest.status !== "closed" ? "registered" : newest.catalogStatus || newest.status,
      status: newest.cloudIdentity && newest.status !== "closed" ? null : newest.status,
      attention: nodes.map((node) => node.attention).find((item) => item && LIVE_ATTENTION.includes(item.state)) || newest.attention || null,
      lifecycle: newest.lifecycle || null,
      class: newest.class, origin: newest.origin, surface: newest.surface || {},
      domains: [...new Set(nodes.flatMap((node) => node.domains || []))].sort(),
      lastSeenAt: newest.cloudIdentity ? null : newest.lastSeenAt || newest.updatedAt,
      archived: nodes.some((node) => node.surface?.archived === true),
      resumable: newest.resumable,
      resumabilityReasons: newest.resumabilityReasons || [],
    });
  }
  return sessions;
}

/**
 * Scope for one gateway principal (one UI Space). `null` means the local operator view.
 * { refPrefixes: string[], targets: [{ id, harness, roots: string[], domains?: string[] }], handleKey: string }
 */
export function makeScope(scope) {
  if (scope === null || scope === undefined) {
    return { scoped: false, refVisible: () => true, target: () => null, handle: (id) => id };
  }
  if (typeof scope !== "object") throw new Error("scope must be an object");
  const prefixes = Array.isArray(scope.refPrefixes) ? scope.refPrefixes.filter((item) => typeof item === "string" && item) : [];
  const targets = Array.isArray(scope.targets) ? scope.targets : [];
  if (typeof scope.handleKey !== "string" || scope.handleKey.length < 16) throw new Error("scope.handleKey must be at least 16 characters");
  if (scope.exact !== undefined) {
    const { refs, sessions, domains } = scope.exact;
    const allowedRefs = new Set(refs), allowedSessions = new Set(sessions);
    const target = (node, id) => allowedSessions.has(id) &&
      (!domains.length || domains.some(domain => node.domains?.includes(domain))) ? true : undefined;
    return {
      scoped: true,
      cloud: true,
      refVisible: (ref) => allowedRefs.has(ref),
      target,
      identifyNode(node) {
        const id = sessionIdOf(node);
        return id && target(node, id) ? id : null;
      },
      handle: (id) => redactedHandle(scope, id),
    };
  }
  const clean = (path) => typeof path === "string" && path.startsWith("/") ? posix.resolve(path) : null;
  const within = (cwd, root) => {
    const [left, right] = [clean(cwd), clean(root)];
    return left !== null && right !== null && (left === right || left.startsWith(right === "/" ? "/" : `${right}/`));
  };
  return {
    scoped: true,
    refVisible: (ref) => prefixes.some((prefix) => ref.startsWith(prefix)),
    target: (session) => {
      if (!session || session.cloudIdentity) return undefined;
      const match = targets.find((target) => target && target.harness === session.harness &&
        (target.roots || []).some((root) => within(session.cwd, root)) &&
        (!Array.isArray(target.domains) || target.domains.some((domain) => session.domains.includes(domain))));
      return match ? match.id : undefined;
    },
    handle: (id) => redactedHandle(scope, id),
  };
}

function redactedHandle(scope, id) {
  return `h-${createHmac("sha256", scope.handleKey).update(id).digest("hex").slice(0, 24)}`;
}

function visible(view, session, id = session?.sessionId) {
  return session !== undefined && view.target(session, id) !== undefined;
}

function sessionView(view, session, sessionId) {
  if (!session || !visible(view, session)) {
    return { handle: view.handle(sessionId), harness: session?.harness || sessionId.split(":")[0], redacted: true };
  }
  const target = view.target(session);
  return {
    sessionId: session.sessionId, harness: session.harness, nativeId: session.nativeId, host: hostLabel(),
    title: session.title, cwd: session.cwd, status: session.status, attention: session.attention?.state || null,
    lastSeenAt: session.lastSeenAt, domains: session.domains,
    // Detailed transcript facts remain local; scoped gateway queries keep their existing DTO.
    ...(!view.scoped ? { lifecycle: session.lifecycle, archived: session.archived,
      resumable: session.resumable, resumabilityReasons: session.resumabilityReasons,
      role: session.role, project: session.project, catalogStatus: session.catalogStatus,
      class: session.class, origin: session.origin, surface: session.surface, nodeIds: session.nodeIds,
      ...(session.cloudIdentity ? { cloudIdentity: session.cloudIdentity } : {}) } : {}), ...(target ? { target } : {}),
  };
}

function linkView(link) {
  return {
    id: link.id, session: link.session, ref: link.ref, role: link.role, since: link.since, until: link.until,
    source: link.source, lastActivityAt: link.lastActivityAt, host: link.host || hostLabel(),
    ...(link.title ? { title: link.title } : {}),
  };
}

function context(graph, scope, activeRefs = false) {
  const view = makeScope(scope);
  const sessions = sessionIndex(graph, view.identifyNode);
  const links = graph.links.filter((link) => (!activeRefs || link.until === null) && !link.session.startsWith("pending:") &&
    (!view.scoped || view.cloud || !isCloudSessionId(link.session)) && view.refVisible(link.ref));
  // A ref is shown only if the principal sees at least one session linked to it.
  const shownRefs = new Set(links.filter((link) => visible(view, sessions.get(link.session))).map((link) => link.ref));
  return { view, sessions, links: links.filter((link) => shownRefs.has(link.ref)), shownRefs };
}

function notFound() {
  return new Error("not found");
}

// ---------------------------------------------------------------------------
// Queries Q1-Q6

export function ledgerSessions(graph, input = {}, scope = null) {
  const ctx = context(graph, scope);
  if (input.launchId !== undefined) return { sessions: [] };
  const refs = [input.ref, ...(input.descendantRefs || [])].filter((ref) => typeof ref === "string" && ctx.shownRefs.has(ref));
  const roles = Array.isArray(input.roles) ? new Set(input.roles) : null;
  const grouped = new Map();
  for (const link of ctx.links) {
    if (!refs.includes(link.ref) || (roles && !roles.has(link.role)) || (!input.history && link.until !== null)) continue;
    if (!grouped.has(link.session)) grouped.set(link.session, []);
    grouped.get(link.session).push(link);
  }
  const sessions = [...grouped].sort(([a], [b]) => a.localeCompare(b)).map(([id, links]) => {
    const session = ctx.sessions.get(id);
    const item = sessionView(ctx.view, session, id);
    return item.redacted ? item : { ...item, links: links.map(linkView) };
  });
  return { refs, sessions };
}

// ---------------------------------------------------------------------------
// Work items: the ledgers own every field, the graph only adds who works on what.

const CLOSED_ITEM_STATUSES = new Set(["done", "cancelled", "deleted"]);
const DEFAULT_ITEM_SORT = ["due:asc", "priority:asc", "size:asc"];
const ITEM_SORT_KEY = /^([A-Za-z0-9._-]{1,128})(?::(asc|desc))?$/;
const ITEM_FILTER_OPERATORS = new Set(["eq", "ne", "in", "lt", "lte", "gt", "gte", "contains", "exists"]);
const ITEM_COLLATOR = new Intl.Collator("en", { numeric: true, sensitivity: "base" });

function itemValue(item, field) {
  if (field === "sessions") return item.sessions.length;
  if (field === "groups") return item.groups.join(",") || undefined;
  const value = item.fields?.[field] ?? item[field];
  return value === "" || value === null || typeof value === "object" ? undefined : value;
}

function compareItemValues(a, b) {
  if (Array.isArray(a)) a = a.map(String).join("\u0000");
  if (Array.isArray(b)) b = b.map(String).join("\u0000");
  if (typeof a === "string" && typeof b === "string") return ITEM_COLLATOR.compare(a, b);
  if (typeof a === typeof b) return Number(a) - Number(b);
  // Ranked values sort before anything an adapter could not rank.
  if (typeof a === "number") return -1;
  if (typeof b === "number") return 1;
  return ITEM_COLLATOR.compare(String(a), String(b));
}

function parseItemSort(sort = DEFAULT_ITEM_SORT, arbitraryFields = false) {
  const keys = typeof sort === "string" ? sort.split(",") : sort;
  if (!Array.isArray(keys) || !keys.length || keys.length > 8) throw new Error("sort must list 1 to 8 fields");
  return keys.map((key) => {
    const match = typeof key === "string" && (arbitraryFields ? /^(.*?)(?::(asc|desc))?$/.exec(key.trim()) : ITEM_SORT_KEY.exec(key.trim()));
    if (arbitraryFields && match) ledgerViewValue({}, match[1]);
    if (!match) throw new Error("sort entries must be field or field:asc|desc");
    return { field: match[1], direction: match[2] || "asc" };
  });
}

function compareItems(keys, valueOf = itemValue) {
  return (a, b) => {
    for (const { field, direction } of keys) {
      const [x, y] = [a, b].map((item) => item.sortKeys?.[field] ?? valueOf(item, field));
      // Missing values stay last in both directions, otherwise desc would lead with blanks.
      if (x === undefined || y === undefined) {
        if (x !== y) return x === undefined ? 1 : -1;
        continue;
      }
      const order = compareItemValues(x, y);
      if (order) return direction === "desc" ? -order : order;
    }
    const order = ITEM_COLLATOR.compare(a.ref, b.ref);
    if (order || a.ref === b.ref) return order;
    return a.ref < b.ref ? -1 : 1;
  };
}

function checkItemFilter(filter) {
  if (!filter || typeof filter !== "object" || Array.isArray(filter)) throw new Error("filter must be an object");
  for (const condition of Object.values(filter)) {
    if (!condition || typeof condition !== "object" || Array.isArray(condition)) continue;
    for (const operator of Object.keys(condition)) {
      if (!ITEM_FILTER_OPERATORS.has(operator)) throw new Error(`unknown filter operator '${operator}'`);
    }
  }
  return filter;
}

function matchesItemFilter(item, field, condition, valueOf = itemValue) {
  const value = valueOf(item, field);
  const values = Array.isArray(value) ? value : [value];
  const same = (expected) => values.some(entry => entry !== undefined && String(entry) === String(expected));
  if (Array.isArray(condition)) return condition.some(same);
  if (condition === null || typeof condition !== "object") return same(condition);
  const range = (operand, compare) => values.some(entry => entry !== undefined && compare(compareItemValues(entry, operand)));
  return Object.entries(condition).every(([operator, operand]) => ({
    eq: () => same(operand),
    ne: () => !same(operand),
    in: () => Array.isArray(operand) && operand.some(same),
    lt: () => range(operand, order => order < 0),
    lte: () => range(operand, order => order <= 0),
    gt: () => range(operand, order => order > 0),
    gte: () => range(operand, order => order >= 0),
    contains: () => values.some(entry => entry !== undefined && String(entry).toLowerCase().includes(String(operand).toLowerCase())),
    exists: () => (value !== undefined) === Boolean(operand),
  })[operator]());
}

function itemSessionView(link, sessions, remoteSessions) {
  const session = sessions.get(link.session);
  const nativeId = session?.nativeId || link.session.split(":").at(-1);
  const remote = session?.cloudIdentity?.nativeId || (session?.harness === "claude" ? remoteSessions[nativeId] : null);
  return {
    session: link.session, role: link.role, harness: session?.harness || link.session.split(":")[0], nativeId,
    title: session?.title ?? null, status: session?.status ?? null,
    ...(remote ? { url: `https://claude.ai/code/${remote.replace(/^cse_/, "session_")}` } : {}),
  };
}

/** `read` is called once the input is known to be valid and returns {items, errors, remoteSessions}. */
export function workItems(graph, input = {}, scope = null, read) {
  if (scope) throw new Error("work items are available to local callers only");
  const sort = parseItemSort(input.sort);
  const filter = checkItemFilter(input.filter ?? {});
  if (input.limit !== undefined && !(Number.isInteger(input.limit) && input.limit > 0)) throw new Error("limit must be a positive integer");
  const { items, errors = [], remoteSessions = {} } = read();
  const ctx = context(graph);
  const live = ctx.links.filter((link) => link.until === null);
  const roleOrder = [...LINK_ROLES];
  const groupsOf = new Map();
  const linksOf = new Map();
  for (const link of live) {
    if (link.ref.startsWith("group:")) groupsOf.set(link.session, [...(groupsOf.get(link.session) || []), link.ref]);
    linksOf.set(link.ref, [...(linksOf.get(link.ref) || []), link]);
  }
  const joined = items.map(({ sessions: _declared, ...item }) => {
    const links = (linksOf.get(item.ref) || []).sort((a, b) =>
      roleOrder.indexOf(a.role) - roleOrder.indexOf(b.role) || a.session.localeCompare(b.session));
    const groups = [...new Set(links.flatMap((link) => groupsOf.get(link.session) || []))].sort();
    return { ...item, sessions: links.map((link) => itemSessionView(link, ctx.sessions, remoteSessions)), groups };
  });
  const matched = joined
    .filter((item) => "status" in filter || input.includeClosed || !CLOSED_ITEM_STATUSES.has(item.status))
    .filter((item) => Object.entries(filter).every(([field, condition]) => matchesItemFilter(item, field, condition)))
    .sort(compareItems(sort));
  const shown = input.limit ? matched.slice(0, input.limit) : matched;
  return {
    total: matched.length, count: shown.length, sort: sort.map(({ field, direction }) => `${field}:${direction}`),
    items: shown.map(({ sortKeys: _ranks, ...item }) => item), errors,
  };
}

function validateViewInput(input, profile) {
  validateLedgerViewProfile(profile);
  const sort = parseItemSort(input.sort ?? LEDGER_VIEW_SORT, true);
  const filter = checkItemFilter(input.filter ?? {});
  for (const field of [...sort.map(key => key.field), ...Object.keys(filter)]) ledgerViewValue({}, field);
  if (input.limit !== undefined && !(Number.isInteger(input.limit) && input.limit > 0)) throw new Error("limit must be a positive integer");
  if (input.fallback !== undefined && !["director", "project"].includes(input.fallback)) throw new Error("Invalid app thread fallback.");
  return { sort, filter };
}

/** The view reuses the same joins, filter operators and comparator as query items. */
export function ledgerView(graph, input = {}, scope = null, read, profile = {}) {
  if (scope) throw new Error("ledger views are available to local callers only");
  validateViewInput(input, profile);
  const source = read();
  const includeClosed = input.includeClosed || Object.hasOwn(input.filter ?? {}, "status") || Object.hasOwn(input.filter ?? {}, "state");
  const joined = workItems(graph, { includeClosed }, null, () => source);
  return ledgerViewRows({ ...joined, sourceItems: source.items, groupMetadata: source.groups,
    graphRevision: graph.lastSeq ?? null, groupsRevision: source.groupsRevision ?? null }, input, profile);
}

/** Accepts already joined records for deterministic historical fixture replay. */
export function ledgerViewRows(joined, input = {}, profile = {}) {
  const { sort, filter } = validateViewInput(input, profile);
  const rows = buildLedgerViewRows(joined.items, profile, { groups: joined.groupMetadata ?? [],
    sourceItems: joined.sourceItems ?? joined.items, fallback: input.fallback ?? "director" });
  const excluded = new Set(input.includeClosed || Object.hasOwn(filter, "state") || Object.hasOwn(filter, "status") ? [] : profile.excludeStates ?? []);
  const matched = rows.filter(row => !excluded.has(row.state))
    .filter(row => Object.entries(filter).every(([field, condition]) => matchesItemFilter(row, field, condition, ledgerViewValue)))
    .sort(compareItems(sort, ledgerViewValue));
  const shown = input.limit === undefined ? matched : matched.slice(0, input.limit);
  const summary = { sourceItems: rows.length, excludedItems: rows.length - matched.length,
    waitingItems: matched.filter(row => row.waitingOnOwner === true).length,
    otherItems: matched.filter(row => row.waitingOnOwner !== true).length,
    withThread: matched.filter(row => ["item", "session"].includes(row.thread.resolution)).length,
    withoutThread: matched.filter(row => !["item", "session"].includes(row.thread.resolution)).length };
  for (const reason of ["unassigned", "native-only", "session-closed", "app-thread-unmapped"]) {
    summary[reason] = matched.filter(row => row.thread.missingReason === reason).length;
  }
  const result = { schema: LEDGER_VIEW_SCHEMA, profile_revision: ledgerViewProfileRevision(profile),
    graph_revision: joined.graphRevision ?? null, groups_revision: joined.groupsRevision ?? null,
    sort: sort.map(key => `${key.field}:${key.direction}`), total: matched.length, count: shown.length,
    summary, items: shown.map(({ sortKeys, ...row }) => row), errors: joined.errors ?? [] };
  return { ...result, result_revision: "sha256:" + createHash("sha256").update(JSON.stringify(result)).digest("hex") };
}

export function sessionLedgers(graph, input = {}, scope = null) {
  const ctx = context(graph, scope);
  if (input.launchId !== undefined) return { links: [] };
  const id = parseGraphSessionId(input.session);
  const session = ctx.sessions.get(id);
  if (scope && !visible(ctx.view, session)) throw notFound();
  const links = ctx.links.filter((link) => link.session === id && (input.history || link.until === null));
  return { session: session ? sessionView(ctx.view, session, id) : { sessionId: id }, links: links.map(linkView) };
}

function decay(time, nowMs, halfLifeDays) {
  const age = Math.max(0, nowMs - Date.parse(time));
  return 0.5 ** (age / (halfLifeDays * 86_400_000));
}

function lineageEdges(graph, history, includeCloud, identify = sessionIdOf) {
  const sessionOfNode = new Map(graph.nodes.map((node) => [node.id, identify(node)]));
  return graph.edges.flatMap((edge) => {
    if (!history && edge.endedAt) return [];
    const from = sessionOfNode.get(edge.from), to = sessionOfNode.get(edge.to);
    if (!includeCloud && (isCloudSessionId(from) || isCloudSessionId(to))) return [];
    return from && to && from !== to ? [{ id: edge.id, from, to, type: edge.type, endedAt: edge.endedAt || null }] : [];
  });
}

function scoreFrom(ctx, graph, id, options) {
  const { nowMs, history, kinds, weights, halfLifeDays } = options;
  const useLedger = !kinds || kinds.has("ledger");
  const strongest = (session) => {
    const byRef = new Map();
    for (const link of ctx.links) {
      if (link.session !== session || (!history && link.until !== null)) continue;
      const weight = weights[link.role] ?? 0;
      const activity = link.lastActivityAt || link.since;
      const current = byRef.get(link.ref);
      byRef.set(link.ref, current
        ? { weight: Math.max(current.weight, weight), activity: maxTime(current.activity, activity) }
        : { weight, activity });
    }
    return byRef;
  };
  const mine = strongest(id);
  const results = new Map();
  const entry = (other) => {
    if (!results.has(other)) results.set(other, { score: 0, refs: [], edges: [] });
    return results.get(other);
  };
  if (useLedger) {
    const others = new Set(ctx.links.filter((link) => mine.has(link.ref) && link.session !== id).map((link) => link.session));
    for (const other of others) {
      const theirs = strongest(other);
      for (const [ref, a] of mine) {
        const b = theirs.get(ref);
        if (!b) continue;
        const factor = decay(minTime(a.activity, b.activity), nowMs, halfLifeDays);
        const contribution = a.weight * b.weight * factor;
        const item = entry(other);
        item.score += contribution;
        item.refs.push({ ref, weight: a.weight, otherWeight: b.weight, decay: round(factor), contribution: round(contribution) });
      }
    }
  }
  for (const edge of lineageEdges(graph, history, !ctx.view.scoped || ctx.view.cloud, ctx.view.identifyNode)) {
    if (kinds && !kinds.has(edge.type)) continue;
    const other = edge.from === id ? edge.to : edge.to === id ? edge.from : null;
    if (!other) continue;
    const item = entry(other);
    item.score += 0.5;
    item.edges.push({ id: edge.id, type: edge.type, direction: edge.from === id ? "out" : "in" });
  }
  return results;
}

export function neighbours(graph, input = {}, scope = null, config = {}) {
  const ctx = context(graph, scope);
  const id = parseGraphSessionId(input.session);
  if (scope && !visible(ctx.view, ctx.sessions.get(id))) throw notFound();
  const depth = input.depth === undefined ? 1 : Number(input.depth);
  if (depth !== 1 && depth !== 2) throw new Error("depth must be 1 or 2");
  const options = {
    nowMs: Date.now(), history: input.history === true,
    kinds: Array.isArray(input.edgeKinds) ? new Set(input.edgeKinds) : null,
    weights: { ...ROLE_WEIGHTS, ...(config.weights || {}) }, halfLifeDays: config.halfLifeDays || HALF_LIFE_DAYS,
  };
  const first = scoreFrom(ctx, graph, id, options);
  const found = new Map([...first].map(([other, item]) => [other, { ...item, depth: 1 }]));
  if (depth === 2) {
    for (const [middle, viaScore] of first) {
      if (!visible(ctx.view, ctx.sessions.get(middle)) && scope) continue;
      for (const [other, item] of scoreFrom(ctx, graph, middle, options)) {
        if (other === id || first.has(other)) continue;
        const score = viaScore.score * item.score;
        if (score > (found.get(other)?.score ?? 0)) found.set(other, { score, refs: item.refs, edges: item.edges, depth: 2, via: middle });
      }
    }
  }
  const result = [...found].map(([other, item]) => {
    const session = sessionView(ctx.view, ctx.sessions.get(other), other);
    if (session.redacted) return session;
    const base = { ...session, depth: item.depth, score: round(item.score) };
    return { ...base, breakdown: { refs: item.refs, edges: item.edges }, ...(item.via ? { via: item.via } : {}) };
  });
  result.sort((a, b) => (b.score ?? -1) - (a.score ?? -1) || String(a.sessionId || a.handle).localeCompare(String(b.sessionId || b.handle)));
  return { session: id, depth, neighbours: result };
}

export function subgraph(graph, input = {}, scope = null) {
  const ctx = context(graph, scope, Boolean(scope?.exact));
  const depth = input.depth === undefined ? 1 : Number(input.depth);
  if (![0, 1, 2].includes(depth)) throw new Error("depth must be 0, 1 or 2");
  const refs = (input.refs || []).filter((ref) => ctx.shownRefs.has(ref));
  // Exact-grant snapshots traverse only admitted relationships.
  const allowedInSnapshot = id => !scope?.exact || visible(ctx.view, ctx.sessions.get(id));
  const activeLinks = ctx.links.filter(link => link.until === null && allowedInSnapshot(link.session));
  const seeds = new Set(activeLinks.filter(link => refs.includes(link.ref)).map(link => link.session));
  for (const value of input.sessions || []) {
    const id = parseGraphSessionId(value);
    if (!scope || visible(ctx.view, ctx.sessions.get(id))) seeds.add(id);
  }
  const included = new Set(seeds);
  const redacted = new Map();
  const limit = input.limit ?? Infinity;
  if (included.size > limit) return { tooLarge: true };
  const activeEdges = lineageEdges(graph, false, !ctx.view.scoped || ctx.view.cloud, ctx.view.identifyNode)
    .filter(edge => allowedInSnapshot(edge.from) && allowedInSnapshot(edge.to));
  // Only adjacency matters here. Neighbour ranking remains a separate query.
  const adjacent = new Map();
  const connect = (index, from, to) => {
    if (!index.has(from)) index.set(from, new Set());
    index.get(from).add(to);
  };
  const sessionRefs = new Map(), refSessions = new Map();
  if (depth > 0) {
    for (const edge of activeEdges) {
      connect(adjacent, edge.from, edge.to);
      connect(adjacent, edge.to, edge.from);
    }
    for (const link of activeLinks) {
      connect(sessionRefs, link.session, link.ref);
      connect(refSessions, link.ref, link.session);
    }
  }
  const expandedRefs = new Set();
  let frontier = [...seeds];
  for (let hop = 0; hop < depth; hop++) {
    const next = [];
    for (const id of frontier) {
      if (scope && !visible(ctx.view, ctx.sessions.get(id))) continue;
      const neighbours = new Set(adjacent.get(id));
      for (const ref of sessionRefs.get(id) || []) {
        if (expandedRefs.has(ref)) continue;
        expandedRefs.add(ref);
        for (const other of refSessions.get(ref)) neighbours.add(other);
      }
      for (const other of neighbours) {
        if (included.has(other) || redacted.has(other)) continue;
        if (!visible(ctx.view, ctx.sessions.get(other))) {
          redacted.set(other, sessionView(ctx.view, ctx.sessions.get(other), other));
        } else {
          included.add(other);
          next.push(other);
        }
        if (included.size + redacted.size > limit) return { tooLarge: true };
      }
    }
    frontier = next;
  }
  const shownSessions = [...included].filter((id) => !scope || visible(ctx.view, ctx.sessions.get(id))).sort();
  const shown = new Set(shownSessions);
  const links = activeLinks.filter(link => shown.has(link.session));
  const ledgers = [...new Set([...refs, ...links.map((link) => link.ref)])].sort();
  const edges = activeEdges.filter(edge => shown.has(edge.from) && shown.has(edge.to));
  if (shown.size + redacted.size + ledgers.length + links.length + edges.length > limit) return { tooLarge: true };
  return {
    sessions: [...shownSessions.map((id) => sessionView(ctx.view, ctx.sessions.get(id), id)), ...[...redacted.values()].sort((a, b) => a.handle.localeCompare(b.handle))],
    ledgers: ledgers.map((ref) => ({ ref, ...(links.find((link) => link.ref === ref && link.title)?.title ? { title: links.find((link) => link.ref === ref && link.title).title } : {}) })),
    links: links.map(linkView),
    edges: edges.map((edge) => ({ id: edge.id, from: edge.from, to: edge.to, type: edge.type })),
  };
}

const WRITER_REASON = { occupied: "occupied", unknown: "writer-unknown" };

export function writerState(harness, status) {
  if (!status) return { state: "unknown" };
  const writers = Array.isArray(status.writers) ? status.writers : [];
  const process = writers[0]?.kind;
  if (harness === "claude") {
    const state = status.state === "owned" ? "occupied" : status.state === "free" ? "free" : "unknown";
    return { state, ...(process ? { process } : {}) };
  }
  return { state: writers.length ? "occupied" : "free", ...(process ? { process } : {}) };
}

export function resumeInfo(graph, input = {}, scope = null, probeWriter = () => null) {
  const ctx = context(graph, scope);
  const id = parseGraphSessionId(input.session);
  const session = ctx.sessions.get(id);
  if (!session || (scope && !visible(ctx.view, session))) throw notFound();
  if (session.cloudIdentity) return {
    sessionId: id, harness: session.harness, nativeId: session.nativeId, host: hostLabel(), workspace: null,
    resumable: false, reason: "cloud-session", reasons: ["cloud-session"], writer: { state: "unknown" },
    commands: [], deepLinks: [], hints: [], successor: null,
  };
  const writer = writerState(session.harness, probeWriter(session));
  const renewal = currentRenewal(graph, id);
  const successor = renewal ? sessionView(ctx.view, ctx.sessions.get(renewal.to), renewal.to) : null;
  const reasons = [...session.resumabilityReasons];
  if (session.archived) reasons.push("archived");
  if (WRITER_REASON[writer.state]) reasons.push(WRITER_REASON[writer.state]);
  if (/desktop/.test(writer.process || "")) reasons.push("desktop-owned");
  if (successor) reasons.push("superseded");
  const unique = [...new Set(reasons)];
  const uuid = session.nativeId;
  const commands = session.harness === "claude"
    ? [{ label: "Claude Code CLI", command: `claude --resume ${uuid}`, argv: ["claude", "--resume", uuid], cwd: session.cwd }]
    : [{ label: "Codex CLI", command: `codex resume ${uuid} --cd ${session.cwd}`, argv: ["codex", "resume", uuid, "--cd", session.cwd], cwd: session.cwd }];
  return {
    sessionId: id, harness: session.harness, nativeId: uuid, host: hostLabel(), workspace: session.cwd,
    resumable: unique.length === 0, ...(unique.length ? { reason: unique[0] } : {}), reasons: unique,
    writer, commands, deepLinks: [],
    hints: session.harness === "codex" && session.archived ? [`codex unarchive ${uuid}`] : [],
    successor: successor ? (successor.redacted ? successor : { sessionId: successor.sessionId }) : null,
  };
}

export function searchSessions(graph, input = {}, scope = null) {
  const ctx = context(graph, scope);
  const limit = Math.min(Math.max(Number(input.limit) || 50, 1), 200);
  const after = input.cursor ? decodeCursor(input.cursor, "search").after : null;
  const text = typeof input.text === "string" ? input.text.toLowerCase() : null;
  const matches = [...ctx.sessions.values()]
    .filter((session) => !scope || visible(ctx.view, session))
    .filter((session) => !input.harness || session.harness === input.harness)
    .filter((session) => !input.state || session.status === input.state || session.attention?.state === input.state)
    .filter((session) => !text || `${session.title}\n${session.cwd}`.toLowerCase().includes(text))
    .sort((a, b) => a.sessionId.localeCompare(b.sessionId))
    .filter((session) => !after || session.sessionId > after);
  const page = matches.slice(0, limit);
  return {
    sessions: page.map((session) => ({ ...sessionView(ctx.view, session, session.sessionId),
      ...(!ctx.view.scoped ? { links: ctx.links.filter(link => link.session === session.sessionId && link.until === null).map(linkView) } : {}) })),
    ...(!ctx.view.scoped ? { linkCoverage: graph.migrated === true && graph.unnumbered !== true } : {}),
    cursor: matches.length > limit ? encodeCursor({ kind: "search", after: page.at(-1).sessionId }) : null,
  };
}

// ---------------------------------------------------------------------------
// Q7 change feed

export function encodeCursor(value) {
  return Buffer.from(JSON.stringify({ v: 1, ...value }), "utf8").toString("base64url");
}

export function decodeCursor(cursor, kind) {
  let value;
  try {
    value = JSON.parse(Buffer.from(String(cursor), "base64url").toString("utf8"));
  } catch {
    throw new Error("invalid cursor");
  }
  if (!value || value.v !== 1 || value.kind !== kind) throw new Error("invalid cursor");
  return value;
}

// The gateway encrypts this position. Fixed-width fields keep the ciphertext length
// independent of the global position and of where the page stopped within the record.
function packReplayPosition(...values) {
  return values.map(value => value.toString(16).padStart(14, "0")).join("");
}

function readReplayPosition(token, host, exact) {
  const cursor = decodeCursor(token, "changes");
  if (cursor.host !== host) throw new Error("cursor belongs to another host");
  if (exact) {
    if (typeof cursor.position !== "string" || !/^[0-9a-f]{42}$/.test(cursor.position)) throw new Error("invalid cursor");
    const values = cursor.position.match(/.{14}/g).map(value => Number.parseInt(value, 16));
    if (!values.every(Number.isSafeInteger)) throw new Error("invalid cursor");
    return [...values, cursor.selection];
  }
  const values = [cursor.seq, cursor.offset ?? 0, 0];
  if (!values.every(value => Number.isSafeInteger(value) && value >= 0)) throw new Error("invalid cursor");
  return values;
}

// Snapshot membership is encoded as four hex digits per session in grant order.
// Up to 200 rows fit in the cursor even when the granted session IDs are long.
function packReplaySelection(sessions, grants) {
  const selected = new Set(sessions);
  return grants.flatMap((id, index) => selected.has(id) ? [index.toString(16).padStart(4, "0")] : []).join("");
}

function readReplaySelection(selection, grants) {
  if (typeof selection !== "string" || !/^(?:[0-9a-f]{4}){0,200}$/.test(selection)) return null;
  const sessions = (selection.match(/.{4}/g) || []).map(index => grants[Number.parseInt(index, 16)]);
  return sessions.includes(undefined) ? null : new Set(sessions);
}

// Every write to an input of the exact snapshot goes through these maps.
class ReplayProjectionMap extends Map {
  constructor(entries, affectsSnapshot, changed) {
    super();
    for (const [id, value] of entries) super.set(id, value);
    this.affectsSnapshot = affectsSnapshot;
    this.changed = changed;
  }

  set(id, value) {
    if (this.affectsSnapshot(this.get(id)) || this.affectsSnapshot(value)) this.changed();
    return super.set(id, value);
  }

  delete(id) {
    if (this.affectsSnapshot(this.get(id))) this.changed();
    return super.delete(id);
  }
}

function snapshotFingerprint(state, selection, scope) {
  // Match the graph store's row order, including which link provides a ledger title.
  const sorted = rows => [...rows.values()].sort((left, right) => left.id.localeCompare(right.id));
  return JSON.stringify(subgraph({
    nodes: sorted(state.nodes), links: sorted(state.links), edges: sorted(state.edges),
  }, selection, scope));
}

/** Rebuild the projection from retained records and resume after the last delivered effect. */
export function changes(snapshotGraph, events, input = {}, scope = null) {
  const host = hostLabel();
  const exact = Boolean(scope?.exact);
  const watermark = snapshotGraph?.lastSeq || 0;
  const limit = Math.min(Math.max(Math.trunc(Number(input.limit)) || 100, 1), exact ? 200 : 1000);
  let selection;
  const cursorAt = (seq, offset = 0, visibleSeq = 0) => encodeCursor({
    kind: "changes", host, ...(exact ? { position: packReplayPosition(seq, offset, visibleSeq) } : { seq, ...(offset ? { offset } : {}) }),
    ...(selection === undefined ? {} : { selection })
  });
  const head = () => {
    let seq = watermark;
    for (const item of events) seq = Math.max(seq, item.seq || 0);
    return seq;
  };
  if (input.initial !== undefined) {
    if (input.initial !== "head" || input.sinceCursor !== undefined) throw new Error("initial must be head without sinceCursor");
    if (exact && input.snapshot !== undefined) {
      const { sessions, members, depth, limit } = input.snapshot;
      selection = {
        seeds: packReplaySelection((sessions || []).map(parseGraphSessionId), scope.exact.sessions),
        members: packReplaySelection(members, scope.exact.sessions),
        depth: depth ?? 1, limit: limit ?? 200,
      };
    }
    return { reset: false, events: [], cursor: cursorAt(head()) };
  }
  const [since, offset, visibleSeq, savedSelection] = input.sinceCursor
    ? readReplayPosition(input.sinceCursor, host, exact) : [watermark, 0, 0];
  selection = savedSelection;
  const reset = seq => ({ reset: true, events: [], cursor: cursorAt(seq) });
  if (since < watermark || (since === watermark && offset > 0)) {
    return reset(Array.isArray(events) ? head() : watermark);
  }
  const view = makeScope(scope);
  const refsFilter = Array.isArray(input.refs) ? new Set(input.refs.filter(ref => view.refVisible(ref))) : null;
  let snapshotSessions, snapshotQuery;
  if (exact && input.sinceCursor) {
    const members = readReplaySelection(selection?.members, scope.exact.sessions);
    const seeds = readReplaySelection(selection?.seeds, scope.exact.sessions);
    if (!members || !seeds || ![0, 1, 2].includes(selection.depth) ||
        !Number.isInteger(selection.limit) || selection.limit < 1 || selection.limit > 200) return reset(watermark);
    snapshotSessions = members;
    snapshotQuery = { refs: input.refs, sessions: [...seeds], depth: selection.depth, limit: selection.limit };
  }
  // Feed transitions use current nodes and open relationships. The full graph
  // projection separately retains historical rows for its history queries.
  const state = {
    activeOnly: true,
    nodes: new Map((snapshotGraph?.nodes || []).map((node) => [node.id, node])),
    links: new Map((snapshotGraph?.links || []).filter(link => link.until === null).map(link => [link.id, link])),
    edges: new Map((snapshotGraph?.edges || []).filter(edge => !edge.endedAt).map(edge => [edge.id, edge])),
  };
  let fingerprint, dirty = true;
  if (snapshotQuery) {
    const changed = () => { dirty = true; };
    const grantedSessions = new Set(scope.exact.sessions);
    const admittedEdge = edge => edge && view.identifyNode(state.nodes.get(edge.from)) &&
      view.identifyNode(state.nodes.get(edge.to));
    state.nodes = new ReplayProjectionMap(state.nodes, view.identifyNode, changed);
    state.links = new ReplayProjectionMap(state.links,
      link => link && view.refVisible(link.ref) && grantedSessions.has(link.session), changed);
    state.edges = new ReplayProjectionMap(state.edges, admittedEdge, changed);
  }
  const output = [];
  let streamHead = watermark;
  let next = [since, offset];
  let resumeFound = offset === 0;
  for (const item of events) {
    const seq = item.seq || 0;
    streamHead = Math.max(streamHead, seq);
    if (!seq || seq < since || (seq === since && offset === 0)) {
      applyReplay(state, item);
      continue;
    }
    if (!resumeFound && seq !== since) break;
    if (snapshotQuery && fingerprint === undefined) {
      fingerprint = snapshotFingerprint(state, snapshotQuery, scope);
      dirty = false;
    }
    const emitted = feedFor(state, item, view.identifyNode);
    applyReplay(state, item, emitted);
    const sessions = emitted.length ? sessionIndex({ nodes: state.nodes.values() }, view.identifyNode) : null;
    const effects = emitted.filter(feed => admitted(feed, view, sessions, state, refsFilter, scope, snapshotSessions));
    if (snapshotQuery && dirty) {
      const after = snapshotFingerprint(state, snapshotQuery, scope);
      if (after !== fingerprint && effects.length === 0) effects.push({ type: "snapshot.invalidated" });
      fingerprint = after;
      dirty = false;
    }
    const skip = seq === since ? offset : 0;
    for (let index = skip; index < effects.length; index++) {
      const feed = effects[index];
      if (output.length === limit) {
        return { reset: false, events: output, cursor: cursorAt(seq, index, visibleSeq + output.length) };
      }
      const { subject, lastKnown: _lastKnown, ...payload } = feed;
      const eventId = createHash("sha256").update(JSON.stringify([
        item.id, item.at, item.purgeEventId, feed.type, subject, feed.ref
      ])).digest("hex");
      output.push({ eventId, seq: exact ? visibleSeq + output.length + 1 : seq, at: item.at, host, ...payload });
    }
    if (skip > 0 && effects.length <= skip) return reset(streamHead);
    resumeFound = true;
    if (!exact || effects.length > skip) next = [seq, 0];
    if (output.length === limit) break;
  }
  if (!resumeFound || since > streamHead) return reset(streamHead);
  return { reset: false, events: output, cursor: cursorAt(...next, visibleSeq + output.length) };
}

function applyReplay(state, item, emitted) {
  if (item.type === "node.upserted") {
    state.nodes.set(item.node.id, item.node);
    return;
  }
  if (item.type === "node.purged") {
    state.nodes.delete(item.id);
    for (const [id, edge] of state.edges) if (edge.from === item.id || edge.to === item.id) state.edges.delete(id);
    return;
  }
  if (item.type === "edge.added") {
    state.edges.set(item.edge.id, item.edge);
    return;
  }
  if (PLEXUS_EVENTS.has(item.type) && !emitted) applyPlexusEvent(state, item);
}

function feedFor(state, item, identifyNode) {
  const out = [];
  const identify = identifyNode ?? sessionIdOf;
  const known = (node, harness = node?.agent) => node ? { cwd: node.cwd, domains: node.domains, harness } : null;
  const departure = (nodeId, session, lastKnown, subject = session) => {
    const remaining = [...state.nodes.values()].some(node => node.id !== nodeId && identify(node) === session);
    out.push({ type: remaining ? "session.updated" : "session.removed", session, subject, lastKnown });
  };
  const lineage = (type, edge) => {
    const from = identify(state.nodes.get(edge.from)), to = identify(state.nodes.get(edge.to));
    if (from && to && (!identifyNode || from !== to)) {
      out.push({ type, edgeId: edge.id, kind: edge.type, from, to, subject: edge.id });
    }
  };
  if (item.type === "node.upserted") {
    const id = identify(item.node);
    const previous = state.nodes.get(item.node.id);
    const previousId = identify(previous);
    const before = () => sessionIndex({ nodes: state.nodes.values() }, identify);
    if (previousId && previousId !== id) {
      const prior = before().get(previousId);
      departure(item.node.id, previousId, known(prior, prior.harness));
    }
    if (!id) return out;
    if (!previous || JSON.stringify(previous) !== JSON.stringify(item.node)) {
      const prior = before().get(id);
      if (prior) {
        out.push({ type: "session.updated", session: id, subject: id,
          lastKnown: known(prior, prior.harness) });
      } else {
        out.push({ type: "session.created", session: id, subject: id });
      }
    }
    if (previous && (!identifyNode || previousId === id)) {
      if (previous.status !== item.node.status || previous.attention?.state !== item.node.attention?.state) {
        out.push({ type: "session.state_changed", session: id, status: item.node.status, attention: item.node.attention?.state || null, subject: id });
      }
      const ended = (node) => node.status === "closed" || node.surface?.archived === true;
      if (!ended(previous) && ended(item.node)) out.push({ type: "session.ended", session: id, subject: id });
      if (previous.resumable !== item.node.resumable ||
        JSON.stringify(previous.resumabilityReasons || []) !== JSON.stringify(item.node.resumabilityReasons || [])) {
        out.push({ type: "resume.changed", session: id, resumable: item.node.resumable ?? null, subject: id });
      }
    }
    return out;
  }
  if (item.type === "node.purged") {
    const previous = state.nodes.get(item.id);
    const id = identify(previous);
    if (!id) return out;
    const prior = sessionIndex({ nodes: state.nodes.values() }, identify).get(id);
    departure(item.id, id, known(prior, prior.harness));
    return out;
  }
  if (item.type === "edge.added") {
    lineage("edge.added", item.edge);
    return out;
  }
  if (!PLEXUS_EVENTS.has(item.type)) return out;
  for (const effect of applyPlexusEvent(state, item)) {
    if (effect.kind === "link.added" || effect.kind === "link.ended") {
      if (effect.link.session.startsWith("pending:")) continue;
      out.push({ type: effect.kind === "link.added" ? "edge.added" : "edge.ended", edgeId: effect.link.id, kind: effect.link.role, from: effect.link.session, to: effect.link.ref, ref: effect.link.ref, subject: effect.link.id });
    } else if (effect.kind === "session.updated") {
      const id = identify(effect.node);
      const previousId = identify(effect.previous);
      if (identifyNode && previousId && previousId !== id) {
        departure(effect.node.id, previousId, known(effect.previous), [effect.node.id, previousId]);
      }
      if (id) out.push({ type: "session.updated", session: id, subject: effect.node.id, lastKnown: known(effect.previous) });
    } else if (effect.kind === "edge.ended" || effect.kind === "edge.added") {
      lineage(effect.kind, effect.edge);
    } else if (effect.kind === "session.renewed") {
      out.push({ type: "session.renewed", from: effect.from, to: effect.to, subject: effect.to });
    }
  }
  return out;
}

function admitted(feed, view, sessions, state, refsFilter, scope, snapshotSessions) {
  if (feed.ref !== undefined) {
    if (!view.refVisible(feed.ref)) return false;
    if (refsFilter && !refsFilter.has(feed.ref) && !snapshotSessions?.has(feed.from)) return false;
  }
  const subjects = feed.ref !== undefined ? [feed.from] : [feed.session, feed.from, feed.to].filter(Boolean);
  if (scope && !view.cloud && subjects.some(isCloudSessionId)) return false;
  if (scope && subjects.some((id) => !visible(view, sessions.get(id)) && !(["session.removed", "session.updated"].includes(feed.type) && id === feed.session && feed.lastKnown && visible(view, feed.lastKnown, id)))) return false;
  if (refsFilter && feed.ref === undefined && !subjects.some(id => snapshotSessions?.has(id))) {
    const linked = [...state.links.values()].some((link) => link.until === null && refsFilter.has(link.ref) && subjects.includes(link.session));
    if (!linked) return false;
  }
  return true;
}

// ---------------------------------------------------------------------------

function union(left, right) {
  return [...new Set([...(left || []), ...(right || [])])];
}

function maxTime(left, right) {
  if (!left) return right || null;
  if (!right) return left;
  return Date.parse(left) >= Date.parse(right) ? left : right;
}

function minTime(left, right) {
  if (!left) return right || null;
  if (!right) return left;
  return Date.parse(left) <= Date.parse(right) ? left : right;
}

function round(value) {
  return Math.round(value * 1e6) / 1e6;
}

/** Plan a ledger-owned link reconciliation; the graph lock owns application. */
export function ledgerSyncEvents(graph, items, at = new Date().toISOString()) {
  if (!Array.isArray(items) || items.length > 200) throw new Error('ledger sync requires at most 200 items');
  const sessions = [...sessionIndex(graph).keys()];
  const events = [], unresolved = [], refs = new Set();
  for (const item of items) {
    if (!item || typeof item.ref !== 'string' || !/^[a-z][a-z0-9-]{0,63}:[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$/.test(item.ref) || refs.has(item.ref)) throw new Error('invalid or duplicate ledger ref');
    refs.add(item.ref);
    if (typeof item.title !== 'string' || item.title.length > 512 || /[\r\n]/.test(item.title) || !['open', 'active', 'waiting', 'blocked', 'done', 'cancelled', 'deleted'].includes(item.status)) throw new Error('invalid ledger item');
    const terminal = ['done', 'cancelled', 'deleted'].includes(item.status);
    const desired = new Map();
    const unresolvedBefore = unresolved.length;
    if (!terminal) {
      // Omission is not evidence of removal; only a present sessions array asserts links.
      if (item.sessions === undefined) continue;
      if (!Array.isArray(item.sessions) || item.sessions.length > 200) throw new Error('invalid ledger sessions');
      for (const row of item.sessions) {
        if (!row || typeof row.session !== 'string') throw new Error('invalid ledger session');
        const role = row.role === undefined ? 'works-on' : row.role;
        if (!LINK_ROLES.has(role)) throw new Error('invalid ledger session role');
        const match = /^(?:(codex|claude):)?([0-9a-f-]{8,36})$/i.exec(row.session);
        if (!match) throw new Error('invalid ledger session prefix');
        const prefix = match[2].toLowerCase();
        const matches = sessions.filter(id => (!match[1] || id.startsWith(match[1].toLowerCase() + ':')) && id.split(':')[1].startsWith(prefix));
        if (matches.length !== 1) { unresolved.push({ ref: item.ref, session: row.session, reason: matches.length ? 'ambiguous' : 'not-found' }); continue; }
        desired.set(matches[0] + '/' + role, { session: matches[0], role });
      }
    }
    // An incomplete list cannot establish that an existing link was removed.
    const complete = unresolved.length === unresolvedBefore;
    const open = (graph.links || []).filter(link => link.ref === item.ref && link.until === null);
    for (const link of open) {
      if (link.source !== 'ledger-write') continue;
      if (!desired.has(link.session + '/' + link.role)) {
        if (complete) events.push({ type: 'link.closed', linkId: link.id, closedBy: 'ledger-write' });
        continue;
      }
      if (!link.lastActivityAt || Date.parse(at) - Date.parse(link.lastActivityAt) >= TOUCH_COALESCE_MS) events.push({ type: 'link.touched', linkId: link.id, evidence: item.updatedAt ? [item.ref + '@' + item.updatedAt] : [] });
    }
    for (const value of desired.values()) {
      // The existing unique link may belong to an operator or bridge; do not adopt it.
      if (open.some(link => link.session === value.session && link.role === value.role)) continue;
      events.push({ type: 'link.opened', link: newLink({ ...value, ref: item.ref, source: 'ledger-write', title: item.title, at }) });
    }
  }
  const blocked = unresolved.some(row => row.reason !== 'not-found');
  return { events: blocked ? [] : events, unresolved };
}
