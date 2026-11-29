/**
 * One provider's page (spend limits, 2026-11-29): billing type,
 * Sweave-measured spend (today / month / all time), the provider's own
 * balance where it publishes one (OpenRouter), and the models table
 * with rates per 1M tokens including cache. The key is never shown —
 * the server never sends it.
 */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { fmtTok } from "@/components/thread/SessionUsageBar";
import { fmtUsd } from "@/components/thread/SpendMeter";
import type { BillingType, ProviderBalance, ProviderDetail } from "@/types";

function rate(v: number | null): string {
  return v == null ? "—" : `$${v}`;
}

function BalanceLine({ balance }: { balance: ProviderBalance | undefined }) {
  if (!balance) return <span className="text-muted-foreground">Checking…</span>;
  if (!balance.available) {
    return (
      <span className="text-muted-foreground">
        {balance.error ?? "Balance not available from this provider"}
      </span>
    );
  }
  return (
    <span className="tabular-nums">
      {fmtUsd(balance.remaining_usd ?? null)} left
      {balance.limit_usd != null && <> of {fmtUsd(balance.limit_usd)} key limit</>}
      {balance.used_usd != null && <> · {fmtUsd(balance.used_usd)} used</>}
    </span>
  );
}

export function ProviderPage({ providerId }: { providerId: string }) {
  const qc = useQueryClient();
  const { data, isError } = useQuery<ProviderDetail>({
    queryKey: ["provider", providerId],
    queryFn: () => api.getProvider(providerId),
  });
  const { data: balance } = useQuery<ProviderBalance>({
    queryKey: ["provider-balance", providerId],
    queryFn: () => api.getProviderBalance(providerId),
  });

  if (isError) return <p className="text-xs text-destructive">Could not load {providerId}.</p>;
  if (!data) return <p className="text-xs text-muted-foreground">Loading…</p>;

  const setBilling = async (billing: BillingType) => {
    await api.putBilling(providerId, billing);
    void qc.invalidateQueries({ queryKey: ["provider", providerId] });
    void qc.invalidateQueries({ queryKey: ["spend-status"] });
  };

  return (
    <div className="space-y-3 text-xs" data-testid={`provider-page-${providerId}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">Billing</span>
        <select
          value={data.billing}
          onChange={(e) => void setBilling(e.target.value as BillingType)}
          data-testid="provider-billing"
          aria-label={`Billing type for ${providerId}`}
          className="h-7 rounded-md border border-input bg-background px-2"
        >
          <option value="pay_per_use">pay per use</option>
          <option value="subscription">subscription</option>
        </select>
        {data.billing === "subscription" && (
          <span className="text-muted-foreground">subscription — not limited (spend is still shown)</span>
        )}
      </div>

      <div className="grid gap-1 sm:grid-cols-2">
        <div data-testid="provider-spend">
          <span className="text-muted-foreground">Measured by Sweave: </span>
          <span className="tabular-nums">
            today {fmtUsd(data.spend.today)} · month {fmtUsd(data.spend.month)} · all time{" "}
            {fmtUsd(data.spend.all_time)}
          </span>
          <span className="text-muted-foreground"> ({data.spend.source === "provider" ? "provider-reported" : "from rates"})</span>
        </div>
        <div data-testid="provider-balance">
          <span className="text-muted-foreground">Balance: </span>
          <BalanceLine balance={balance} />
        </div>
      </div>

      {data.models.length === 0 ? (
        <p className="text-muted-foreground">No models in the catalog for this provider.</p>
      ) : (
        <div className="max-h-72 overflow-auto rounded-md border border-border">
          <table className="w-full text-left tabular-nums">
            <thead className="sticky top-0 bg-muted/60 text-[11px] text-muted-foreground">
              <tr>
                <th className="px-2 py-1 font-medium">Model</th>
                <th className="px-2 py-1 font-medium">Context</th>
                <th className="px-2 py-1 font-medium">Max out</th>
                <th className="px-2 py-1 font-medium">In / 1M</th>
                <th className="px-2 py-1 font-medium">Out / 1M</th>
                <th className="px-2 py-1 font-medium">Cache read</th>
                <th className="px-2 py-1 font-medium">Cache write</th>
                <th className="px-2 py-1 font-medium">Effort</th>
              </tr>
            </thead>
            <tbody>
              {data.models.map((m) => (
                <tr key={m.id} data-testid={`provider-model-${m.id}`} className="border-t border-border">
                  <td className="px-2 py-1 font-mono">{m.id.slice(providerId.length + 1)}</td>
                  <td className="px-2 py-1">{m.context ? fmtTok(m.context) : "—"}</td>
                  <td className="px-2 py-1">{m.max_output ? fmtTok(m.max_output) : "—"}</td>
                  <td className="px-2 py-1">{rate(m.rates.input)}</td>
                  <td className="px-2 py-1">{rate(m.rates.output)}</td>
                  <td className="px-2 py-1">{rate(m.rates.cache_read)}</td>
                  <td className="px-2 py-1">{rate(m.rates.cache_write)}</td>
                  <td className="px-2 py-1">{m.variants.length ? m.variants.join(", ") : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
