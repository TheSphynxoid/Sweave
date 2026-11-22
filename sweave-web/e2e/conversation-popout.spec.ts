/**
 * Session tree e2e (session-tree spec §3-§5): open a specialist
 * conversation from the tree, pop it out, dock it.
 *
 * The project and session are real (backend on :8100, as in the other
 * specs). The conversation endpoints are routed in the page: a real
 * conversation needs a specialist run, which an e2e cannot start.
 *
 * Browser: set PW_CHANNEL=msedge to use the installed Edge where the
 * pinned chromium build is missing (see foundation-nav.spec.ts).
 */
import { test, expect, type Page } from "@playwright/test";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

const BACKEND = "http://127.0.0.1:8100";
const SPA = "http://127.0.0.1:3000";

if (process.env.PW_CHANNEL) test.use({ channel: process.env.PW_CHANNEL });

const CONV = "eng_e2e_conv";

/** /api needs the shared token (sweave/web/auth.py). The dev proxy reads
 * `~/.sweave/mcp_token`; SWEAVE_E2E_HOME points this spec at a backend run
 * under another home (the browser itself keeps the real profile). */
function authHeaders(): Record<string, string> {
  try {
    const home = process.env.SWEAVE_E2E_HOME || os.homedir();
    const token = fs.readFileSync(path.join(home, ".sweave", "mcp_token"), "utf-8").trim();
    return token ? { "X-Sweave-MCP-Token": token } : {};
  } catch {
    return {};
  }
}

async function routeConversations(page: Page) {
  await page.route(/\/api\/sessions\/[^/]+\/conversations(\/[^/?]+)?(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/conversations")) {
      await route.fulfill({
        json: [
          {
            conversation_id: CONV,
            agent: "backend",
            harness: "engine",
            latest_status: "done",
            task_count: 1,
            last_activity: "2026-11-22T00:00:00Z",
            earlier: false,
          },
        ],
      });
      return;
    }
    await route.fulfill({
      json: {
        conversation_id: CONV,
        agent: "backend",
        harness: "engine",
        transcript_available: true,
        blocks: [{ user_message_id: "m1", prompt: "Add the endpoint", text: "Endpoint added." }],
        tasks: [
          {
            delegation_id: "d-e2e",
            title: "Add the endpoint",
            status: "done",
            branch: null,
            block_index: 0,
            placement: "exact",
          },
        ],
      },
    });
  });
}

async function visible(page: Page, testId: string): Promise<boolean> {
  return page
    .getByTestId(testId)
    .first()
    .evaluate((el) => (el as HTMLElement).offsetParent !== null);
}

test("open a conversation from the tree, pop it out, dock it", async ({ page, request }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));

  const stamp = Date.now().toString(36);
  const name = `e2e-tree-${stamp}`;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "sweave-e2e-"));
  const headers = authHeaders();
  const project = await request.post(`${BACKEND}/api/projects`, {
    data: { name, path: dir },
    headers,
  });
  expect(project.ok(), await project.text()).toBe(true);
  const active = await request.post(`${BACKEND}/api/projects/${name}/active`, {
    data: {},
    headers,
  });
  expect(active.ok()).toBe(true);
  const created = await request.post(`${BACKEND}/api/sessions`, {
    data: { name: `orch-${stamp}`, project_name: name },
    headers,
  });
  expect(created.ok()).toBe(true);
  const sessionId = (await created.json()).session.id as string;

  await routeConversations(page);
  await page.goto(`${SPA}/chat/${sessionId}`);
  await page.evaluate(() => {
    try {
      localStorage.removeItem("sweave.panel.v1");
    } catch {
      /* storage optional */
    }
  });

  // Expand the session and open the conversation in the main view.
  await page.getByRole("button", { name: `Show specialists of orch-${stamp}` }).click();
  const row = page.getByTestId(`conversation-row-${CONV}`);
  await expect(row).toBeVisible();
  await row.click();
  await expect(page).toHaveURL(new RegExp(`/chat/${sessionId}/conversations/${CONV}$`));
  await expect(page.getByTestId("task-marker-d-e2e")).toBeVisible();
  expect(await visible(page, "conversation-block-0")).toBe(true);

  // Pop it out from the view's header: the panel shows it as a tab.
  await page.getByTestId("main").getByRole("button", { name: "Pop out backend" }).click();
  const panel = page.getByTestId("popout-panel");
  await expect(panel).toBeVisible();
  expect(await visible(page, "popout-panel")).toBe(true);
  await expect(panel.getByRole("tab", { name: "backend" })).toBeVisible();
  await expect(panel.getByTestId("task-marker-d-e2e")).toBeVisible();

  // Leave the conversation, then dock it back into the main view.
  await page.goto(`${SPA}/chat/${sessionId}`);
  await expect(page.getByTestId("popout-panel")).toBeVisible();
  await page.getByRole("button", { name: "Dock backend" }).click();
  await expect(page).toHaveURL(new RegExp(`/chat/${sessionId}/conversations/${CONV}$`));
  await expect(page.getByTestId("popout-panel")).toHaveCount(0);
  await expect(page.getByTestId("main").getByTestId("task-marker-d-e2e")).toBeVisible();

  expect(errors).toEqual([]);
});
