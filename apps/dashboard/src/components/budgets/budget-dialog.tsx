import { zodResolver } from "@hookform/resolvers/zod";
import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { useAgents } from "@/api/queries/agents";
import { useCreateBudget, useUpdateBudget } from "@/api/queries/budgets";
import type { Budget, BudgetAction, BudgetPeriod } from "@/api/types";
import { FieldError } from "@/components/common/field-error";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { compareDecimals } from "@/lib/decimal";
import { errorMessage, fieldErrors } from "@/lib/errors";

export const PERIOD_LABEL: Record<BudgetPeriod, string> = {
  day: "Daily",
  month: "Monthly",
  run: "Per run",
};
export const ACTION_LABEL: Record<BudgetAction, string> = {
  pause: "Pause the agent",
  kill: "Kill the agent",
  alert: "Alert only",
  stop_run: "Stop the run",
};
const ACTIONS: Record<BudgetPeriod, BudgetAction[]> = {
  day: ["pause", "kill", "alert"],
  month: ["pause", "kill", "alert"],
  run: ["stop_run", "alert"],
};
const AMOUNT = /^\d{1,12}(\.\d{1,2})?$/;
const AMOUNT_MESSAGE = "Enter an amount above zero, like 200 or 49.50";

const schema = z.object({
  scope: z.string(),
  period: z.enum(["day", "month", "run"]),
  limit: z
    .string()
    .trim()
    .refine(
      (v) => AMOUNT.test(v) && compareDecimals(v, "0") > 0,
      AMOUNT_MESSAGE,
    ),
  softAlertPct: z.coerce.number().int().min(1, "1 to 100").max(100, "1 to 100"),
  action: z.enum(["pause", "kill", "alert", "stop_run"]),
});
type Values = z.input<typeof schema>;
type Parsed = z.output<typeof schema>;
const WORKSPACE = "workspace";

export function BudgetDialog({
  workspaceId,
  currency,
  budget,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  currency: string;
  budget?: Budget;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const agents = useAgents(workspaceId);
  const create = useCreateBudget(workspaceId);
  const update = useUpdateBudget(workspaceId);
  const [formError, setFormError] = useState<string | null>(null);
  const defaults: Values = {
    scope: budget?.scope.agent_id ?? WORKSPACE,
    period: budget?.period ?? "day",
    limit: budget?.limit ?? "",
    softAlertPct: budget?.soft_alert_pct ?? 80,
    action: budget?.action_on_exceed ?? "pause",
  };
  const form = useForm<Values, unknown, Parsed>({
    resolver: zodResolver(schema),
    defaultValues: defaults,
  });
  const period = form.watch("period");
  const scope = form.watch("scope");
  const allowed = ACTIONS[period];
  const action = form.watch("action");
  useEffect(() => {
    if (!allowed.includes(action as BudgetAction))
      form.setValue("action", allowed[0]!);
  }, [allowed, action, form]);
  const agent = agents.data?.items.find((a) => a.id === scope);
  const watchOnly = agent !== undefined && agent.connection !== "sdk";

  const close = () => {
    form.reset(defaults);
    setFormError(null);
    onOpenChange(false);
  };

  const onSubmit = form.handleSubmit(async (parsed) => {
    setFormError(null);
    try {
      if (budget) {
        await update.mutateAsync({
          id: budget.id,
          changes: {
            limit: parsed.limit,
            soft_alert_pct: parsed.softAlertPct,
            action_on_exceed: parsed.action,
          },
        });
        toast.success("Budget saved");
      } else {
        await create.mutateAsync({
          agent_id: parsed.scope === WORKSPACE ? null : parsed.scope,
          period: parsed.period,
          limit: parsed.limit,
          soft_alert_pct: parsed.softAlertPct,
          action_on_exceed: parsed.action,
        });
        toast.success("Budget added");
      }
      close();
    } catch (error) {
      const fields = fieldErrors(error);
      if (fields.limit) form.setError("limit", { message: fields.limit });
      else setFormError(errorMessage(error));
    }
  });

  const { errors, isSubmitting } = form.formState;
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => (next ? onOpenChange(true) : close())}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{budget ? "Edit budget" : "Add a budget"}</DialogTitle>
          <DialogDescription>
            Haltwatch checks budgets before each model call. Raising a limit
            doesn't resume a paused agent; resume it from its page.
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-4" onSubmit={onSubmit} noValidate>
          <div className="grid gap-2">
            <Label htmlFor="budget-scope">Applies to</Label>
            {budget ? (
              <p id="budget-scope" className="text-sm">
                {budget.scope.agent_name ?? "The whole workspace"}
              </p>
            ) : (
              <NativeSelect id="budget-scope" {...form.register("scope")}>
                <option value={WORKSPACE}>The whole workspace</option>
                {agents.data?.items.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                  </option>
                ))}
              </NativeSelect>
            )}
            {watchOnly && (
              <p className="text-sm text-muted-foreground">
                This agent connects through OpenTelemetry only, so its budgets
                can only alert.
              </p>
            )}
          </div>
          <div className="grid gap-2">
            <Label htmlFor="budget-period">Period</Label>
            {budget ? (
              <p id="budget-period" className="text-sm">
                {PERIOD_LABEL[budget.period]}
              </p>
            ) : (
              <NativeSelect id="budget-period" {...form.register("period")}>
                <option value="day">Daily</option>
                <option value="month">Monthly</option>
                <option value="run">Per run</option>
              </NativeSelect>
            )}
          </div>
          <div className="grid gap-2">
            <Label htmlFor="budget-limit">Limit ({currency})</Label>
            <Input
              id="budget-limit"
              inputMode="decimal"
              autoComplete="off"
              {...form.register("limit")}
            />
            <FieldError message={errors.limit?.message} />
          </div>
          <div className="grid gap-2">
            <Label htmlFor="budget-soft">Warn at (% of the limit)</Label>
            <Input
              id="budget-soft"
              inputMode="numeric"
              {...form.register("softAlertPct")}
            />
            <FieldError message={errors.softAlertPct?.message} />
          </div>
          <div className="grid gap-2">
            <Label htmlFor="budget-action">When it runs out</Label>
            <NativeSelect id="budget-action" {...form.register("action")}>
              {allowed.map((value) => (
                <option key={value} value={value}>
                  {ACTION_LABEL[value]}
                </option>
              ))}
            </NativeSelect>
          </div>
          <FieldError message={formError ?? undefined} />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button type="submit" disabled={isSubmitting}>
              Save budget
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
