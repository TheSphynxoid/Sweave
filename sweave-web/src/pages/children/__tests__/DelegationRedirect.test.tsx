/**
 * The retired `/delegations/:id` address forwards to the Children
 * detail, so old links keep working.
 */
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { DelegationRedirect } from "../DelegationRedirect";

function Where() {
  const { pathname } = useLocation();
  return <div data-testid="where">{pathname}</div>;
}

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/delegations/:id" element={<DelegationRedirect />} />
        <Route path="/children/:id?" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("DelegationRedirect", () => {
  it("forwards a record address to the Children detail", () => {
    renderAt("/delegations/chat-e060dcbff4c8");
    expect(screen.getByTestId("where").textContent).toBe("/children/chat-e060dcbff4c8");
  });

  it("keeps an id that needs escaping intact", () => {
    renderAt("/delegations/a%20b");
    expect(screen.getByTestId("where").textContent).toBe("/children/a%20b");
  });
});
