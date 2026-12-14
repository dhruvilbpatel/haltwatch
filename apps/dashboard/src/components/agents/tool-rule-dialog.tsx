import { useState } from "react";
import { toast } from "sonner";
import { useCreateToolRule, useToolNames, useUpdateToolRule } from "@/api/queries/tool-rules";
import type { RuleAction, ToolRule } from "@/api/types";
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
import { errorMessage, fieldErrors } from "@/lib/errors";
import { matchingTools, PATTERN } from "@/lib/tool-match";

export const RULE_ACTION_LABEL: Record<RuleAction, string> = {
  allow: "Allow",
  deny: "Deny",
  approve: "Needs approval",
};
const PATTERN_HELP = "Use letters, digits, _ . : / - and * (up to 100 characters)";

export function ToolRuleDialog({
  workspaceId,
  agentId,
  rule,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  agentId: string;
  rule?: ToolRule;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const names = useToolNames(workspaceId, agentId, open);
  const create = useCreateToolRule(workspaceId, agentId);
  const update = useUpdateToolRule(workspaceId, agentId);
  const [pattern, setPattern] = useState(rule?.pattern ?? "");
  const [action, setAction] = useState<RuleAction>(rule?.action ?? "approve");
  const [minutes, setMinutes] = useState(String(Math.round((rule?.timeout_s ?? 600) / 60)));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const known = names.data?.names ?? [];
  const matches = matchingTools(pattern, known);

  const close = () => {
    setErrors({});
    setFormError(null);
    onOpenChange(false);
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const next: Record<string, string> = {};
    if (!PATTERN.test(pattern)) next.pattern = PATTERN_HELP;
    const m = Number(minutes);
    if (action === "approve" && !(Number.isInteger(m) && m >= 1 && m <= 60)) {
      next.timeout_s = "1 to 60 minutes";
    }
    setErrors(next);
    setFormError(null);
    if (Object.keys(next).length) return;
    const body = {
      pattern,
      action,
      ...(action === "approve" ? { timeout_s: m * 60 } : {}),
    };
    try {
      if (rule) await update.mutateAsync({ id: rule.id, ...body });
      else await create.mutateAsync(body);
      toast.success(rule ? "Rule saved" : "Rule added");
      close();
    } catch (error) {
      const fields = fieldErrors(error);
      if (fields.pattern || fields.timeout_s) setErrors(fields);
      else setFormError(errorMessage(error));
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{rule ? "Edit rule" : "Add a rule"}</DialogTitle>
          <DialogDescription>
            The most specific rule wins: an exact name, then the pattern with the most letters.
            Tools no rule matches run as before.
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-4" onSubmit={(e) => void submit(e)} noValidate>
          <div className="grid gap-2">
            <Label htmlFor="rule-tool">Tool</Label>
            <Input
              id="rule-tool"
              list="rule-tool-names"
              autoComplete="off"
              value={pattern}
              onChange={(e) => setPattern(e.target.value.trim())}
              placeholder="send_email or send_*"
            />
            <datalist id="rule-tool-names">
              {known.map((name) => (
                <option key={name} value={name} />
              ))}
            </datalist>
            <p className="text-sm text-muted-foreground" aria-live="polite">
              {pattern === ""
                ? "Type a tool name, or use * to match several."
                : matches.length
                  ? `Matches: ${matches.join(", ")}`
                  : "Matches no tool this agent has used yet"}
            </p>
            <FieldError message={errors.pattern} />
          </div>
          <div className="grid gap-2">
            <Label htmlFor="rule-action">Action</Label>
            <NativeSelect
              id="rule-action"
              value={action}
              onChange={(e) => setAction(e.target.value as RuleAction)}
            >
              <option value="approve">Needs approval</option>
              <option value="deny">Deny</option>
              <option value="allow">Allow</option>
            </NativeSelect>
          </div>
          {action === "approve" && (
            <div className="grid gap-2">
              <Label htmlFor="rule-timeout">Timeout (minutes)</Label>
              <Input
                id="rule-timeout"
                inputMode="numeric"
                value={minutes}
                onChange={(e) => setMinutes(e.target.value)}
              />
              <p className="text-sm text-muted-foreground">No answer in time means deny.</p>
              <FieldError message={errors.timeout_s} />
            </div>
          )}
          {formError && <FieldError message={formError} />}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button type="submit" disabled={create.isPending || update.isPending}>
              Save rule
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
