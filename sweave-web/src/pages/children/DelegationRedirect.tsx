/**
 * `/delegations/:id` (retired 2026-11-28).
 *
 * The R4.1 scaffold page grew into the Children detail
 * (`/children/:id`), so the old address only forwards there. It stays
 * so links already pasted into chats, notes or bookmarks keep working.
 */
import { Navigate, useParams } from "react-router-dom";

export function DelegationRedirect() {
  const { id } = useParams<{ id: string }>();
  return <Navigate to={id ? `/children/${encodeURIComponent(id)}` : "/children"} replace />;
}
