import { useRouter } from "@tanstack/react-router";
import { ApiError } from "@/api/client";
import { Button } from "@/components/ui/button";
import { errorMessage } from "@/lib/errors";

export function RouteError({ error, reset }: { error: unknown; reset?: () => void }) {
  const router = useRouter();
  const requestId = error instanceof ApiError ? error.requestId : null;
  return (
    <div className="mx-auto flex max-w-md flex-col items-center gap-3 py-24 text-center">
      <h1 className="text-xl font-semibold">Something went wrong</h1>
      <p className="text-sm text-muted-foreground">{errorMessage(error)}</p>
      {requestId && <p className="font-mono text-xs text-muted-foreground">Request ID: {requestId}</p>}
      <Button
        type="button"
        onClick={() => {
          reset?.();
          void router.invalidate();
        }}
      >
        Try again
      </Button>
    </div>
  );
}
