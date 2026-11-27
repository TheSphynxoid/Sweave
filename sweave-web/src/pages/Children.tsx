/**
 * Children page (M1.9 Step 3; redesigned 2026-11-27).
 *
 * The output funnel: every delegation, with the selected one in full.
 * The selection lives in the URL (`/children/:id`), so a record can be
 * linked to and the back button works.
 *
 * Layout: from `lg` up, the list (LiveTree) on the left and the record
 * (DelegationBody) on the right, each scrolling on its own. Below `lg`
 * one of the two fills the screen: the list, or the record with a back
 * arrow.
 *
 * Freshness: WS status/escalation events invalidate the list; while any
 * record is queued/running the list also polls (~4s) and stops once
 * everything settles. The record pane runs its own live poll.
 */
import { useEffect } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Network } from "lucide-react";
import { api } from "@/api/client";
import { useApp } from "@/context/AppProvider";
import { useWS } from "@/context/WSProvider";
import { anyLive, useLivePollTick } from "@/lib/delegation/livePoll";
import { cn } from "@/utils/cn";
import { LiveTree } from "./children/LiveTree";
import { ArchivedGroup } from "./children/ArchivedGroup";
import { DelegationBody } from "./children/detail/DelegationBody";
import type { Delegation } from "@/types";

export function ChildrenPage() {
  const { activeProject } = useApp();
  const { subscribe } = useWS();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const { id: selectedId = null } = useParams<{ id?: string }>();

  const { data: delegations = [] } = useQuery<Delegation[]>({
    queryKey: ["delegations"],
    queryFn: () => api.listDelegations(),
  });
  // M1.13 step 5: per-project archive aggregates for the Archived group.
  const { data: archive } = useQuery({
    queryKey: ["archivedProjects"],
    queryFn: () => api.listDelegationsWithArchive(),
  });

  useEffect(() => {
    const invalidate = () => void qc.invalidateQueries({ queryKey: ["delegations"] });
    const offs = [
      subscribe("delegation.status_changed", invalidate),
      subscribe("specialist.escalated", invalidate),
      subscribe("specialist.escalation_resolved", invalidate),
    ];
    return () => offs.forEach((off) => off());
  }, [subscribe, qc]);

  useLivePollTick(anyLive(delegations), () => {
    void qc.invalidateQueries({ queryKey: ["delegations"] });
  });

  const open = (id: string) => navigate(`/children/${id}`);

  return (
    <div data-testid="children-page" className="flex h-full min-h-0">
      <div
        className={cn(
          "min-h-0 w-full flex-col overflow-y-auto border-border lg:flex lg:w-[28rem] lg:shrink-0 lg:border-r xl:w-[32rem]",
          selectedId ? "hidden" : "flex",
        )}
      >
        <div className="space-y-4 p-4 sm:p-5">
          <header>
            <h1 className="text-xl font-semibold">Children</h1>
            <p className="text-sm text-muted-foreground">
              Every delegation the orchestrator and its agents started.
            </p>
          </header>
          <LiveTree
            delegations={delegations}
            activeProjectName={activeProject?.name ?? null}
            onOpen={open}
            selectedId={selectedId}
          />
          <ArchivedGroup archivedProjects={archive?.archived_projects ?? []} />
        </div>
      </div>
      <div className={cn("min-h-0 min-w-0 flex-1", selectedId ? "flex" : "hidden lg:flex")}>
        {selectedId ? (
          <div className="flex min-h-0 w-full flex-col">
            <DelegationBody
              key={selectedId}
              delegationId={selectedId}
              onBack={() => navigate("/children")}
            />
          </div>
        ) : (
          <div className="m-auto max-w-xs space-y-2 p-6 text-center text-sm text-muted-foreground" data-testid="children-placeholder">
            <Network size={28} className="mx-auto opacity-50" />
            <p>Pick a delegation to see its result, its activity and what it cost.</p>
          </div>
        )}
      </div>
    </div>
  );
}
