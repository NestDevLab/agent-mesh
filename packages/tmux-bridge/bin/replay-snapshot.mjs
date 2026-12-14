import { closeSync, fstatSync, openSync, readSync, statSync } from "node:fs";

/** Keep the opened generation pinned until the retained journal has been read. */
export function withReplaySnapshot(path, schema, replay) {
  let fd;
  try {
    fd = openSync(path, "r");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  try {
    const before = fd === undefined ? undefined : fstatSync(fd, { bigint: true });
    const graph = fd === undefined ? null : readActiveGraph(fd, schema);
    const result = replay(graph);
    // Compaction replaces the snapshot before replacing the journal. Both
    // the old and trimmed journal work with the new snapshot's watermark.
    const after = statSync(path, { throwIfNoEntry: false, bigint: true });
    if (before?.ino !== after?.ino || before?.dev !== after?.dev) {
      throw new Error("graph compacted during change read");
    }
    return result;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

// Compacted stores use one JSON document, including older one-line snapshots.
// Read the needed members one value at a time and skip whole history arrays.
function readActiveGraph(fd, schema) {
  const invalid = () => { throw new Error("invalid graph snapshot"); };
  const chunk = Buffer.allocUnsafe(64 * 1024);
  let length = 0, index = 0, start = 0, capture;
  const peek = () => {
    if (index === length) {
      if (capture && index > start) capture.push(Buffer.from(chunk.subarray(start, index)));
      length = readSync(fd, chunk, 0, chunk.length, null);
      index = start = 0;
    }
    return index < length ? chunk[index] : -1;
  };
  const whitespace = () => {
    while ([9, 10, 13, 32].includes(peek())) index++;
  };
  const take = byte => {
    if (peek() !== byte) invalid();
    index++;
  };
  const skipString = () => {
    take(34);
    while (peek() !== 34) {
      if (peek() < 0) invalid();
      if (chunk[index++] === 92) {
        if (peek() < 0) invalid();
        index++;
      }
    }
    index++;
  };
  const skipValue = () => {
    const first = peek();
    if (first === 34) return skipString();
    if (first !== 91 && first !== 123) {
      while (peek() > 32 && ![44, 93, 125].includes(peek())) index++;
      return;
    }
    let depth = 0;
    do {
      const byte = peek();
      if (byte < 0) invalid();
      if (byte === 34) {
        skipString();
        continue;
      }
      if (byte === 91 || byte === 123) depth++;
      if (byte === 93 || byte === 125) depth--;
      index++;
    } while (depth);
  };
  const readValue = () => {
    peek();
    start = index;
    capture = [];
    skipValue();
    const slices = capture;
    capture = undefined;
    slices.push(chunk.subarray(start, index));
    return JSON.parse(Buffer.concat(slices).toString("utf8"));
  };
  const readEntries = (open, close, readEntry) => {
    take(open);
    whitespace();
    if (peek() !== close) {
      for (;;) {
        readEntry();
        whitespace();
        if (peek() !== 44) break;
        index++;
        whitespace();
      }
    }
    take(close);
  };
  const readObject = readMember => readEntries(123, 125, () => {
    const key = readValue();
    if (typeof key !== "string") invalid();
    whitespace();
    take(58);
    whitespace();
    readMember(key);
  });

  let foundSchema, lastEventId, graph;
  whitespace();
  readObject(key => {
    if (key === "schema") foundSchema = readValue();
    else if (key === "lastEventId") lastEventId = readValue();
    else if (key === "graph") {
      graph = {};
      readObject(field => {
        if (field === "lastSeq" || field === "unnumbered") {
          graph[field] = readValue();
        } else if (field === "nodes" || field === "links" || field === "edges") {
          const rows = [];
          readEntries(91, 93, () => {
            const row = readValue();
            if (field === "nodes" || (field === "links" && row.until === null) ||
                (field === "edges" && !row.endedAt)) rows.push(row);
          });
          graph[field] = rows;
        } else skipValue();
      });
    } else skipValue();
  });
  whitespace();
  if (peek() !== -1 || foundSchema !== schema || typeof lastEventId !== "string" || !graph) invalid();
  return graph;
}
