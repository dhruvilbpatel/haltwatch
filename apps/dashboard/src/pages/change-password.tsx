import { zodResolver } from "@hookform/resolvers/zod";
import { useRouter } from "@tanstack/react-router";
import { KeyRoundIcon } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { ApiError } from "@/api/client";
import { useChangePassword, useLogout } from "@/api/queries/auth";
import { FieldError } from "@/components/common/field-error";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { errorMessage } from "@/lib/errors";

export const MIN_PASSWORD_LENGTH = 12; // the server's auth.passwords.MIN_PASSWORD_LENGTH

const schema = z
  .object({
    current: z.string().min(1, "Enter your current password"),
    next: z
      .string()
      .min(MIN_PASSWORD_LENGTH, `Use at least ${MIN_PASSWORD_LENGTH} characters`)
      .max(1024, "Use at most 1024 characters"),
    confirm: z.string(),
  })
  .refine((v) => v.next === v.confirm, { message: "The passwords don't match", path: ["confirm"] })
  .refine((v) => v.next !== v.current, {
    message: "Choose a password different from the current one",
    path: ["next"],
  });
type Values = z.infer<typeof schema>;

export function ChangePasswordPage({ forced }: { forced: boolean }) {
  const router = useRouter();
  const change = useChangePassword();
  const logout = useLogout();
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: { current: "", next: "", confirm: "" },
  });
  const { errors, isSubmitting } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      await change.mutateAsync({ current_password: values.current, new_password: values.next });
      toast.success("Password changed");
      router.history.replace("/");
    } catch (error) {
      if (error instanceof ApiError && error.status === 403) {
        form.setError("current", { message: error.message });
      } else if (error instanceof ApiError && error.status === 429) {
        setFormError(`Too many attempts, try again in ${error.retryAfter ?? 60} s`);
      } else {
        setFormError(errorMessage(error));
      }
    }
  });

  return (
    <main className="flex min-h-svh items-center justify-center bg-muted/40 p-4">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle className="text-xl">Change your password</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4">
          {forced && (
            <Alert>
              <KeyRoundIcon />
              <AlertTitle>Choose your own password</AlertTitle>
              <AlertDescription>
                You signed in with a temporary password. Pick a new one to continue.
              </AlertDescription>
            </Alert>
          )}
          <form className="grid gap-4" onSubmit={onSubmit} noValidate>
            <div className="grid gap-2">
              <Label htmlFor="current">Current password</Label>
              <Input id="current" type="password" autoComplete="current-password" {...form.register("current")} />
              <FieldError message={errors.current?.message} />
            </div>
            <div className="grid gap-2">
              <Label htmlFor="next">New password</Label>
              <Input id="next" type="password" autoComplete="new-password" {...form.register("next")} />
              <FieldError message={errors.next?.message} />
            </div>
            <div className="grid gap-2">
              <Label htmlFor="confirm">Confirm new password</Label>
              <Input id="confirm" type="password" autoComplete="new-password" {...form.register("confirm")} />
              <FieldError message={errors.confirm?.message} />
            </div>
            <FieldError message={formError ?? undefined} />
            <div className="flex items-center justify-between gap-2">
              {forced ? (
                <Button
                  type="button"
                  variant="ghost"
                  onClick={async () => {
                    await logout.mutateAsync().catch(() => undefined);
                    router.history.replace("/login");
                  }}
                >
                  Sign out
                </Button>
              ) : (
                <Button type="button" variant="ghost" onClick={() => router.history.back()}>
                  Cancel
                </Button>
              )}
              <Button type="submit" disabled={isSubmitting}>
                {isSubmitting ? "Saving…" : "Change password"}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>
    </main>
  );
}
