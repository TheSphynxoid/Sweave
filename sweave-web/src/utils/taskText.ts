/**
 * Short, readable labels for a delegation's task and error text.
 *
 * A task is the whole brief an agent was given (often pages of it), so
 * list surfaces show its first meaningful line, not the prompt. The full
 * text stays one click away in the detail view.
 */

/** The first non-empty line of a brief, without markdown heading/list marks. */
export function taskTitle(task: string, max = 120): string {
  const line =
    task
      .split(/\r?\n/)
      .map((l) => l.replace(/^\s*(#{1,6}\s+|[-*>]\s+)/, "").trim())
      .find((l) => l.length > 0) ?? "";
  return line.length > max ? `${line.slice(0, max - 1).trimEnd()}…` : line;
}

/**
 * The gist of an error: the engine wraps chat failures as
 * "[chat error: <kind>: <detail>]", which is noise on a card.
 */
export function errorSummary(error: string, max = 140): string {
  let s = error.trim();
  const wrapped = /^\[chat error:\s*([\s\S]*?)\]?$/.exec(s);
  if (wrapped) s = wrapped[1].trim();
  s = s.split(/\r?\n/).find((l) => l.trim().length > 0)?.trim() ?? s;
  return s.length > max ? `${s.slice(0, max - 1).trimEnd()}…` : s;
}
