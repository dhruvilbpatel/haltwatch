import { useState } from "react";
import { toast } from "sonner";
import { useDeleteOverride, usePrices, usePriceStatus, useRefreshPrices } from "@/api/queries/prices";
import { useWorkspace } from "@/api/queries/workspaces";
import type { Price } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { LoadMore } from "@/components/common/load-more";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { OverrideDialog } from "@/components/prices/override-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { showError } from "@/lib/errors";
import { formatRelative, formatUnitPrice } from "@/lib/format";
import { useDebouncedValue } from "@/lib/use-debounced-value";

export function PricesPage({ workspaceId }: { workspaceId: string }) {
  const workspace = useWorkspace(workspaceId);
  const canWrite = workspace.data?.role === "owner";
  const [search, setSearch] = useState("");
  const model = useDebouncedValue(search.trim(), 300);
  const prices = usePrices(workspaceId, model);
  const remove = useDeleteOverride(workspaceId);
  const status = usePriceStatus(workspaceId);
  const refresh = useRefreshPrices(workspaceId);
  const [adding, setAdding] = useState(false);
  const [deleting, setDeleting] = useState<Price | null>(null);

  const items = prices.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <div className="grid gap-6">
      <PageHeader
        title="Model prices"
        description="USD per million tokens. A workspace override wins over the global price."
        actions={
          canWrite && (
            <div className="flex gap-2">
              <Button
                type="button"
                variant="outline"
                disabled={refresh.isPending}
                onClick={() =>
                  refresh.mutate(undefined, {
                    onSuccess: (result) =>
                      toast.success(
                        result.changed === 0
                          ? "Prices are already up to date"
                          : `${result.changed} price${result.changed === 1 ? "" : "s"} updated`,
                      ),
                    onError: showError,
                  })
                }
              >
                {refresh.isPending ? "Refreshing…" : "Refresh now"}
              </Button>
              <Button type="button" onClick={() => setAdding(true)}>
                Add override
              </Button>
            </div>
          )
        }
      />
      {status.data && (
        <p className="text-sm text-muted-foreground">
          {status.data.last_refreshed_at
            ? `Prices last updated ${formatRelative(status.data.last_refreshed_at, Date.now())} from LiteLLM`
            : "Prices have not been refreshed yet"}
          {`; refreshed automatically every ${status.data.refresh_every_hours} hours.`}
        </p>
      )}
      <Input
        aria-label="Search models"
        placeholder="Enter model name"
        className="max-w-sm"
        value={search}
        onChange={(event) => setSearch(event.target.value)}
      />
      {prices.isPending ? (
        <Skeleton className="h-64 w-full" />
      ) : prices.isError ? (
        <QueryError error={prices.error} onRetry={() => void prices.refetch()} />
      ) : items.length === 0 ? (
        <p className="text-sm text-muted-foreground">No prices match "{model}".</p>
      ) : (
        <div>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Model</TableHead>
                <TableHead>Provider</TableHead>
                <TableHead className="text-right">Input</TableHead>
                <TableHead className="text-right">Output</TableHead>
                <TableHead className="text-right">Cached input</TableHead>
                <TableHead className="text-right">Cache write per M</TableHead>
                <TableHead>Source</TableHead>
                {canWrite && <TableHead className="sr-only">Actions</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((price) => (
                <TableRow key={price.id}>
                  <TableCell>
                    <span className="flex items-center gap-2">
                      <span className="font-medium">{price.model}</span>
                      {price.scope === "workspace" && <Badge variant="secondary">Override</Badge>}
                    </span>
                  </TableCell>
                  <TableCell>{price.provider}</TableCell>
                  <TableCell className="tabular text-right">
                    {formatUnitPrice(price.input_per_mtok_usd)}
                  </TableCell>
                  <TableCell className="tabular text-right">
                    {formatUnitPrice(price.output_per_mtok_usd)}
                  </TableCell>
                  <TableCell className="tabular text-right">
                    {formatUnitPrice(price.cached_input_per_mtok_usd)}
                  </TableCell>
                  <TableCell className="tabular text-right">
                    {formatUnitPrice(price.cache_write_input_per_mtok_usd)}
                  </TableCell>
                  <TableCell className="text-muted-foreground">{price.source}</TableCell>
                  {canWrite && (
                    <TableCell className="text-right">
                      {price.scope === "workspace" && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          aria-label={`Delete override for ${price.provider} ${price.model}`}
                          onClick={() => setDeleting(price)}
                        >
                          Delete
                        </Button>
                      )}
                    </TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <LoadMore
            hasNextPage={prices.hasNextPage}
            isFetchingNextPage={prices.isFetchingNextPage}
            onLoadMore={() => void prices.fetchNextPage()}
          />
        </div>
      )}
      {canWrite && <OverrideDialog workspaceId={workspaceId} open={adding} onOpenChange={setAdding} />}
      <ConfirmDialog
        open={deleting !== null}
        onOpenChange={(open) => !open && setDeleting(null)}
        title="Delete this override?"
        description={
          deleting
            ? `${deleting.provider} ${deleting.model} goes back to the global price for spans that start from now on. Spans already recorded keep their cost.`
            : ""
        }
        confirmLabel="Delete override"
        destructive
        pending={remove.isPending}
        onConfirm={() => {
          if (!deleting) return;
          remove.mutate(deleting.id, {
            onSuccess: () => {
              toast.success("Override deleted");
              setDeleting(null);
            },
            onError: showError,
          });
        }}
      />
    </div>
  );
}
