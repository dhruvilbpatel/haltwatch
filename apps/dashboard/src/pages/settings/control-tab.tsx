import { TriangleAlertIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useFx } from "@/api/queries/fx";
import { useUpdateWorkspace, type WorkspaceChanges } from "@/api/queries/workspaces";
import type { Fx, Workspace } from "@/api/types";
import { FieldError } from "@/components/common/field-error";
import { QueryError } from "@/components/common/query-error";
import { HealthDefaultsCard } from "@/components/settings/health-defaults-card";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import { compareDecimals, decimalToString, parseDecimal } from "@/lib/decimal";
import { fieldErrors, showError } from "@/lib/errors";
import { formatRelative } from "@/lib/format";
import { formatAmount } from "@/lib/money";
import { useNow } from "@/lib/use-now";

// USD plus the ECB reference currencies Haltwatch has rates for.
const CURRENCIES = [
  "USD", "AUD", "BGN", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP", "HKD", "HUF",
  "IDR", "ILS", "INR", "ISK", "JPY", "KRW", "MXN", "MYR", "NOK", "NZD", "PHP", "PLN", "RON",
  "SEK", "SGD", "THB", "TRY", "ZAR",
];
const SOURCE: Record<NonNullable<Fx["source"]>, string> = {
  identity: "No conversion needed",
  override: "Your rate",
  ecb: "ECB reference rate",
  bundled: "Built-in snapshot",
};
const POSITIVE = /^\d{1,10}(\.\d{1,8})?$/;

function plain(value: string | null): string {
  const parsed = value ? parseDecimal(value) : null;
  return parsed ? decimalToString(parsed) : "";
}

function isPositive(value: string): boolean {
  return POSITIVE.test(value) && compareDecimals(value, "0") > 0;
}

export function ControlTab({ workspace }: { workspace: Workspace }) {
  const fx = useFx(workspace.id);
  const update = useUpdateWorkspace(workspace.id);
  const now = useNow();
  const canWrite = workspace.role === "owner";
  const [currency, setCurrency] = useState(workspace.currency);
  const [rate, setRate] = useState(plain(workspace.fx_override_per_usd));
  const [cap, setCap] = useState(plain(workspace.lease_cap));
  const [rateError, setRateError] = useState<string | null>(null);
  const [capError, setCapError] = useState<string | null>(null);

  if (fx.isPending) return <Skeleton className="h-64 w-full" />;
  if (fx.isError) return <QueryError error={fx.error} onRetry={() => void fx.refetch()} />;
  const data = fx.data;

  const save = (
    changes: WorkspaceChanges,
    message: string,
    setFieldError?: (message: string | null) => void,
    field?: string,
  ) =>
    update.mutate(changes, {
      onSuccess: (saved) => {
        // The server may clear more than was sent (a currency change clears the rate and
        // the cap), so show what it saved.
        setCurrency(saved.currency);
        setRate(plain(saved.fx_override_per_usd));
        setCap(plain(saved.lease_cap));
        toast.success(message);
      },
      onError: (error) => {
        const message = field ? fieldErrors(error)[field] : undefined;
        if (message && setFieldError) setFieldError(message);
        else showError(error);
      },
    });

  return (
    <div className="grid gap-6 pt-4">
      <Card>
        <CardHeader>
          <CardTitle>Currency</CardTitle>
          <CardDescription>Budgets and their limits use this currency.</CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3">
          <div className="grid max-w-60 gap-2">
            <Label htmlFor="control-currency">Currency</Label>
            <NativeSelect
              id="control-currency"
              value={currency}
              disabled={!canWrite || data.has_budgets}
              onChange={(e) => setCurrency(e.target.value)}
            >
              {CURRENCIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </NativeSelect>
          </div>
          {data.has_budgets && (
            <p className="text-sm text-muted-foreground">
              Delete this workspace's budgets to change its currency.
            </p>
          )}
          {canWrite && !data.has_budgets && currency !== workspace.currency && (
            <Button
              type="button"
              className="w-fit"
              disabled={update.isPending}
              onClick={() => save({ currency }, "Currency saved")}
            >
              Save currency
            </Button>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Exchange rate</CardTitle>
          <CardDescription>
            Costs arrive in USD and are converted with this rate for budgets.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3">
          {data.rate_per_usd ? (
            <div>
              <div className="tabular text-lg font-semibold">
                {`1 USD = ${plain(data.rate_per_usd)} ${data.currency}`}
              </div>
              <div className="text-sm text-muted-foreground">
                {data.source ? SOURCE[data.source] : ""}
                {data.fetched_at && data.source !== "override"
                  ? `, updated ${formatRelative(data.fetched_at, now)}`
                  : ""}
              </div>
            </div>
          ) : (
            <p className="text-sm">
              Haltwatch has no rate for {data.currency}. Set one below to use budgets.
            </p>
          )}
          {data.stale && (
            <Alert>
              <TriangleAlertIcon />
              <AlertDescription>
                This rate is more than 7 days old. Set your own rate if it matters.
              </AlertDescription>
            </Alert>
          )}
          {data.currency !== "USD" && canWrite && (
            <div className="grid max-w-80 gap-2">
              <Label htmlFor="control-rate">Your rate ({data.currency} per 1 USD)</Label>
              <Input
                id="control-rate"
                inputMode="decimal"
                value={rate}
                onChange={(e) => setRate(e.target.value.trim())}
              />
              <FieldError message={rateError ?? undefined} />
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  disabled={update.isPending}
                  onClick={() => {
                    if (!isPositive(rate)) return setRateError("Enter a rate above zero, like 84.5");
                    setRateError(null);
                    save({ fx_override_per_usd: rate }, "Rate saved", setRateError, "fx_override_per_usd");
                  }}
                >
                  Save rate
                </Button>
                {workspace.fx_override_per_usd && (
                  <Button
                    type="button"
                    variant="outline"
                    disabled={update.isPending}
                    onClick={() => {
                      setRate("");
                      setRateError(null);
                      save({ fx_override_per_usd: null }, "Using the fetched rate");
                    }}
                  >
                    Use the fetched rate
                  </Button>
                )}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Lease cap</CardTitle>
          <CardDescription>
            Each agent run holds a small allowance locally, so most checks need no network call.
            This caps it. Smaller is stricter; larger is faster.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid max-w-80 gap-2">
          <Label htmlFor="control-cap">Largest lease ({data.currency})</Label>
          <Input
            id="control-cap"
            inputMode="decimal"
            value={cap}
            disabled={!canWrite}
            placeholder={
              data.default_lease_cap
                ? `Default: ${formatAmount(data.default_lease_cap, data.currency)}`
                : ""
            }
            onChange={(e) => setCap(e.target.value.trim())}
          />
          <FieldError message={capError ?? undefined} />
          {canWrite && (
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                disabled={update.isPending}
                onClick={() => {
                  if (!isPositive(cap)) return setCapError("Enter an amount above zero, like 10");
                  setCapError(null);
                  save({ lease_cap: cap }, "Lease cap saved", setCapError, "lease_cap");
                }}
              >
                Save lease cap
              </Button>
              {workspace.lease_cap && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={update.isPending}
                  onClick={() => {
                    setCap("");
                    setCapError(null);
                    save({ lease_cap: null }, "Using the default lease cap");
                  }}
                >
                  Use the default
                </Button>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      <HealthDefaultsCard
        key={`${workspace.dead_after_s}:${workspace.stuck_after_min}:${workspace.loop_threshold}`}
        workspace={workspace}
      />
    </div>
  );
}
