import { zodResolver } from "@hookform/resolvers/zod";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { useSetOverride } from "@/api/queries/prices";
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
import { compareDecimals } from "@/lib/decimal";
import { errorMessage, fieldErrors } from "@/lib/errors";

export const PRICE_PATTERN = /^\d{1,7}(\.\d{1,8})?$/;
const PRICE_MESSAGE = "Enter a price like 2.5";

const MAX_PRICE = "1000000";
const MAX_MESSAGE = "At most 1,000,000";
const price = z
  .string()
  .trim()
  .regex(PRICE_PATTERN, PRICE_MESSAGE)
  .refine((value) => compareDecimals(value, MAX_PRICE) <= 0, MAX_MESSAGE);

const optionalPrice = z
  .string()
  .trim()
  .refine((value) => value === "" || PRICE_PATTERN.test(value), PRICE_MESSAGE)
  .refine(
    (value) =>
      value === "" || !PRICE_PATTERN.test(value) || compareDecimals(value, MAX_PRICE) <= 0,
    MAX_MESSAGE,
  );

const schema = z.object({
  provider: z.string().trim().min(1, "Enter a provider").max(100),
  model: z.string().trim().min(1, "Enter a model").max(200),
  input: price,
  output: price,
  cached: optionalPrice,
  cacheWrite: optionalPrice,
});
type Values = z.infer<typeof schema>;

const SERVER_FIELDS: Record<string, keyof Values> = {
  provider: "provider",
  model: "model",
  input_per_mtok_usd: "input",
  output_per_mtok_usd: "output",
  cached_input_per_mtok_usd: "cached",
  cache_write_input_per_mtok_usd: "cacheWrite",
};

const FIELDS: { name: keyof Values; label: string; placeholder: string }[] = [
  { name: "provider", label: "Provider", placeholder: "openai" },
  { name: "model", label: "Model", placeholder: "gpt-4o" },
  { name: "input", label: "Input (USD per 1M tokens)", placeholder: "2.5" },
  { name: "output", label: "Output (USD per 1M tokens)", placeholder: "10" },
  {
    name: "cached",
    label: "Cached input (USD per 1M tokens, optional)",
    placeholder: "1.25",
  },
  { name: "cacheWrite", label: "Cache write per M (USD)", placeholder: "3.75" },
];

export function OverrideDialog({
  workspaceId,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const save = useSetOverride(workspaceId);
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: {
      provider: "",
      model: "",
      input: "",
      output: "",
      cached: "",
      cacheWrite: "",
    },
  });
  const { errors, isSubmitting } = form.formState;

  const close = () => {
    form.reset();
    setFormError(null);
    onOpenChange(false);
  };

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      await save.mutateAsync({
        provider: values.provider,
        model: values.model,
        input_per_mtok_usd: values.input,
        output_per_mtok_usd: values.output,
        cached_input_per_mtok_usd: values.cached === "" ? null : values.cached,
        cache_write_input_per_mtok_usd: values.cacheWrite === "" ? null : values.cacheWrite,
      });
      toast.success("Override saved. New spans use it from now on.");
      close();
    } catch (error) {
      const fields = fieldErrors(error);
      let mapped = false;
      for (const [field, message] of Object.entries(fields)) {
        const name = SERVER_FIELDS[field];
        if (name) {
          form.setError(name, { message });
          mapped = true;
        }
      }
      if (!mapped) setFormError(errorMessage(error));
    }
  });

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => (next ? onOpenChange(true) : close())}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add a price override</DialogTitle>
          <DialogDescription>
            An override applies only to spans that start after you save it.
            Spans already recorded keep the price they were given.
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-4" onSubmit={onSubmit} noValidate>
          {FIELDS.map((field) => (
            <div key={field.name} className="grid gap-2">
              <Label htmlFor={`override-${field.name}`}>{field.label}</Label>
              <Input
                id={`override-${field.name}`}
                placeholder={field.placeholder}
                autoComplete="off"
                inputMode={
                  field.name === "provider" || field.name === "model"
                    ? "text"
                    : "decimal"
                }
                {...form.register(field.name)}
              />
              <FieldError message={errors[field.name]?.message} />
            </div>
          ))}
          <FieldError message={formError ?? undefined} />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button type="submit" disabled={isSubmitting}>
              Save override
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
